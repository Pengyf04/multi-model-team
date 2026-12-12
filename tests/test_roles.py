"""角色与模型可选：三个角色都能换用 Codex / Gemini / Claude，权限只由角色决定。"""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from test_wrappers import BLOCKING, ROOT, Base

sys.path.insert(0, str(ROOT / "lib"))
from multi_model_team import common, providers  # noqa: E402

PASS_JSON = json.dumps({"summary": "没问题", "findings": []})


def opt(argv, flag):
    return argv[argv.index(flag) + 1]


class AskRoleTest(Base):
    def test_default_is_gemini_readonly(self):
        code, r, _ = self.run_bin("role-ask", str(self.repo), "问题")
        self.assertEqual((code, r["provider"], r["model"], r["tool"]), (0, "gemini", "gem-test", "role-ask"))
        settings = json.loads(opt(self.calls()[0]["argv"], "--settings"))
        self.assertEqual(settings["permissions"]["deny"], ["write_file(*)", "command(*)"])
        call = self.calls()[0]
        self.assertNotIn("只读命令", call["prompt"], "Gemini 的命令一律被禁，不能提示它去运行")
        self.assertNotIn("问题", " ".join(call["argv"]), "任务内容不能出现在进程参数里，别的账号看得到")
        self.assertEqual(opt(call["argv"], "--input-format"), "stream-json")

    def test_gemini_effort_goes_into_model_name(self):
        self.run_bin("role-ask", str(self.repo), "问题", "--model", "gemini-4-neon-high", "--effort", "low")
        self.assertEqual(opt(self.calls()[0]["argv"], "--model"), "gemini-4-neon-low")
        self.run_bin("role-ask", str(self.repo), "问题", "--model", "gemini-4-carbon", "--effort", "medium")
        self.assertEqual(opt(self.calls()[1]["argv"], "--model"), "gemini-4-carbon-medium")

    def test_codex_as_readonly_advisor(self):
        code, r, res = self.run_bin(
            "role-ask", str(self.repo), "问题", "--provider", "codex", "--model", "gpt-x", "--effort", "medium"
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        argv = self.calls()[0]["argv"]
        self.assertIn('sandbox_mode="read-only"', argv)
        self.assertNotIn('sandbox_mode="workspace-write"', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertEqual(opt(argv, "-m"), "gpt-x")
        self.assertEqual(r["provider"], "codex")
        self.assertIn("只读命令", self.calls()[0]["stdin"], "Codex 读文件靠命令，提示词要说明可以运行只读命令")
        self.assertIn("--skip-git-repo-check", argv, "顾问可能在不带 .git 的隔离副本里运行")
        self.assertIn("都做完了", Path(r["response_file"]).read_text())

    def test_claude_as_readonly_advisor(self):
        env = {
            "ANTHROPIC_API_KEY": "sk-should-not-leak",
            "ANTHROPIC_BASE_URL": "http://proxy",
            "ANTHROPIC_AUTH_TOKEN": "tok",
            "ANTHROPIC_MODEL": "other-model",
            "CLAUDE_CODE_OAUTH_TOKEN": "oauth",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_EFFORT": "max",
            "CLAUDE_CODE_USER_EMAIL": "me@example.com",
        }
        code, r, res = self.run_bin(
            "role-ask", str(self.repo), "问题", "--provider", "claude", "--model", "sonnet", "--effort", "high", env=env
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(opt(argv, "--permission-mode"), "dontAsk")
        self.assertEqual(opt(argv, "--allowedTools"), "Read Grep Glob")
        self.assertEqual(opt(argv, "--tools"), "Read Grep Glob", "只读角色连写文件和执行命令的工具都不提供")
        self.assertIn("--restricted", argv, "不读用户和项目的设置文件，目标项目放宽不了权限")
        self.assertIn("--strict-mcp-config", argv, "不加载任何 MCP 服务")
        for tool in ("Bash", "Write", "Edit", "WebFetch"):
            self.assertIn(tool, opt(argv, "--disallowedTools"))
        self.assertNotIn("--settings", argv)
        self.assertEqual((opt(argv, "--model"), opt(argv, "--effort")), ("sonnet", "high"))
        self.assertTrue(call["stdin"].rstrip().endswith("问题"))
        self.assertEqual(call["env"]["CLAUDE_CONFIG_DIR"], str(self.tmp / "claude-config"))
        for key in env:
            self.assertIsNone(call["env"][key], f"{key} 不能带给终端版 Claude")
        self.assertEqual((r["conversation_id"], r["actual_models"]), ("sess-1", ["claude-sonnet-5-5"]))
        self.assertEqual(r["warnings"], [])

    def test_claude_model_mismatch_is_flagged(self):
        _, r, _ = self.run_bin("role-ask", str(self.repo), "问题", "--provider", "claude", "--model", "haiku")
        self.assertTrue(any("实际使用的是 claude-sonnet-5-5" in w for w in r["warnings"]))

    def test_switching_provider_requires_model(self):
        code, _, res = self.run_bin("role-ask", str(self.repo), "问题", "--provider", "claude")
        self.assertEqual(code, 2)
        self.assertIn("--model", res.stdout)
        self.assertEqual(self.calls(), [])

    def test_speed_only_for_codex(self):
        code, _, res = self.run_bin("role-ask", str(self.repo), "问题", "--speed", "fast")
        self.assertEqual(code, 2)
        self.assertIn("只有 Codex 支持", res.stdout)

    def test_claude_error_is_failed(self):
        code, r, _ = self.run_bin(
            "role-ask",
            str(self.repo),
            "问题",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            env={"FAKE_CLAUDE_ERROR": "1"},
        )
        self.assertEqual((code, r["status"]), (1, "FAILED"))
        for env in (
            {"FAKE_CLAUDE_NO_RESULT": "1"},
            {"FAKE_CLAUDE_ERROR": "1", "FAKE_CLAUDE_EXIT_ZERO": "1"},  # 报告出错但退出码是 0
            {"FAKE_CLAUDE_SUBTYPE": "error_max_turns"},  # 没出错标记，但不是正常结束
        ):
            code, r, _ = self.run_bin(
                "role-ask", str(self.repo), "问题", "--provider", "claude", "--model", "sonnet", env=env
            )
            self.assertEqual((code, r["status"]), (1, "FAILED"), env)

    def test_claude_permission_denial_is_warned(self):
        code, r, res = self.run_bin(
            "role-ask",
            str(self.repo),
            "问题",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            env={"FAKE_CLAUDE_DENIED": "Write"},
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertTrue(any("被权限规则拒绝（Write）" in w for w in r["warnings"]))

    def test_config_typos_are_usage_errors(self):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        text = cfg.read_text()
        cfg.write_text(text.replace("[agy_ask]", '[agy_ask]\nprovider = "gemni"', 1))
        code, _, res = self.run_bin("role-ask", str(self.repo), "问题")
        self.assertEqual(code, 2)
        self.assertIn("provider 写错了", res.stdout)
        cfg.write_text(text.replace("[agy_ask]", '[agy_ask]\nspeed = "fast"', 1))
        code, _, res = self.run_bin("role-ask", str(self.repo), "问题")
        self.assertEqual(code, 2, "配置里给非 Codex 设速度档也要拦")

    def test_configured_speed_not_carried_to_other_provider(self):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace("[codex_worker]", '[codex_worker]\nspeed = "fast"', 1))
        code, r, res = self.run_bin("role-work", str(self.repo), "任务", "--provider", "claude", "--model", "sonnet")
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertIsNone(r["speed"])

    def test_free_text_effort_still_accepted(self):
        code, _, res = self.run_bin("role-work", str(self.repo), "任务", "--effort", "minimal")
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertIn('model_reasoning_effort="minimal"', self.calls()[0]["argv"])

    def test_codex_isolated_advisor_cannot_read_outside_the_copy(self):
        common = ["role-ask", str(self.repo), "问题", "--provider", "codex", "--model", "gpt-x", "--isolate"]
        code, r, res = self.run_bin(*common)
        self.assertEqual(code, 0, res.stdout + res.stderr)
        probes = [x["argv"] for x in self.calls() if x["argv"][0] == "sandbox"]
        self.assertEqual(len(probes), 3, "开工前要先在沙箱里自检：能跑命令、读不到副本以外、列不出原目录")
        argv = self.calls()[-1]["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertIn('default_permissions="mmt_isolated"', argv)
        self.assertNotIn('sandbox_mode="read-only"', argv, "普通只读沙箱全盘可读，隔离模式不能用它")
        self.assertEqual(probes[0][1:5], argv[argv.index('default_permissions="mmt_isolated"') - 1 :][:4])

    def test_codex_isolation_that_cannot_be_proven_does_not_start(self):
        common = ["role-ask", str(self.repo), "问题", "--provider", "codex", "--model", "gpt-x", "--isolate"]
        cases = (
            ({"FAKE_CODEX_SANDBOX_LEAK": "cat"}, "副本以外的文件仍然读得到"),
            ({"FAKE_CODEX_SANDBOX_LEAK": "ls"}, "原目录仍然读得到"),
            ({"FAKE_CODEX_NO_SANDBOX": "1"}, "跑不了"),
        )
        for env, word in cases:
            self.log.unlink(missing_ok=True)
            code, r, res = self.run_bin(*common, env=env)
            self.assertEqual((code, r["status"]), (1, "FAILED"), res.stdout + res.stderr)
            self.assertIn(word, r["error"])
            self.assertNotIn("exec", [x["argv"][0] for x in self.calls()], "隔离确认不了就不能把任务交给模型")

    def test_codex_isolated_resume_is_refused(self):
        code, _, res = self.run_bin(
            "role-ask",
            str(self.repo),
            "追问",
            "--provider",
            "codex",
            "--model",
            "gpt-x",
            "--isolate",
            "--resume",
            "th-9",
        )
        self.assertEqual(code, 2, res.stdout + res.stderr)
        self.assertIn("--resume", res.stdout)
        self.assertEqual(self.calls(), [], "续接会恢复旧会话的工作目录，隔离保证不了，不能开工")

    def test_gemini_isolated_advisor_is_denied_the_original_directory(self):
        code, _, res = self.run_bin("role-ask", str(self.repo), "问题", "--isolate")
        self.assertEqual(code, 0, res.stdout + res.stderr)
        deny = json.loads(opt(self.calls()[0]["argv"], "--settings"))["permissions"]["deny"]
        origin = str(self.repo.resolve())
        self.assertIn(f"read_file({origin}/**)", deny, "agy 的读文件工具不限路径，隔离时要点名禁止原目录")
        self.assertIn("command(*)", deny)
        bad = self.tmp / "a(b)"
        bad.mkdir()
        code, _, res = self.run_bin("role-ask", str(bad), "问题", "--isolate")
        self.assertEqual(code, 2, "原目录路径写不进规则时不能开工")

    def test_gemini_stream_without_result_is_failed(self):
        code, r, _ = self.run_bin("role-ask", str(self.repo), "问题", env={"FAKE_AGY_NO_RESULT": "1"})
        self.assertEqual((code, r["status"]), (1, "FAILED"))
        self.assertIn("没有给出最终结果", r["error"])


class WorkRoleTest(Base):
    def test_codex_speed_tiers(self):
        self.run_bin("role-work", str(self.repo), "任务")  # 测试配置没设 speed：标准档，不传
        self.assertFalse([a for a in self.calls()[0]["argv"] if "service_tier" in a])
        self.run_bin("role-work", str(self.repo), "任务", "--speed", "fast")
        self.assertIn('service_tier="priority"', self.calls()[1]["argv"])
        self.run_bin("role-work", str(self.repo), "任务", "--speed", "ultrafast")
        self.assertIn('service_tier="ultrafast"', self.calls()[2]["argv"])
        _, r, _ = self.run_bin("role-work", str(self.repo), "任务", "--speed", "standard")
        self.assertFalse([a for a in self.calls()[3]["argv"] if "service_tier" in a])
        self.assertEqual((r["speed"], r["tool"]), ("standard", "role-work"))

    def test_shipped_config_defaults(self):
        old = os.environ.pop("MULTI_MODEL_TEAM_CONFIG", None)
        try:
            cfg = common.load_config()
        finally:
            if old is not None:
                os.environ["MULTI_MODEL_TEAM_CONFIG"] = old
        self.assertEqual((cfg["agy_ask"]["provider"], cfg["agy_ask"]["model"]), ("gemini", "gemini-4-neon-high"))
        w, rv = cfg["codex_worker"], cfg["codex_review"]
        self.assertEqual(
            (w["provider"], w["model"], w["effort"], w["speed"]), ("codex", "gpt-6.3-astra", "xhigh", "fast")
        )
        self.assertEqual(
            (rv["provider"], rv["model"], rv["effort"], rv["speed"]), ("codex", "gpt-6.2-sol", "high", "fast")
        )

    def test_claude_worker_confined_to_worktree(self):
        code, r, res = self.run_bin(
            "role-work",
            str(self.repo),
            "写个模块",
            "--provider",
            "claude",
            "--model",
            "fable",
            "--effort",
            "xhigh",
            env={"FAKE_CLAUDE_WRITE": "mod.py", "FAKE_CLAUDE_CMD": "pytest -q"},
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        argv = self.calls()[0]["argv"]
        wt = self.repo.resolve()
        tools = opt(argv, "--allowedTools")
        self.assertIn(f"Edit(/{wt}/**)", tools)
        self.assertIn(f"Write(/{wt}/**)", tools)
        self.assertNotIn("Write ", tools + " ", "不能放行不带路径限制的写文件")
        self.assertNotIn("Edit ", tools + " ", "不能放行不带路径限制的改文件")
        self.assertIn("--restricted", argv)
        self.assertIn("--strict-mcp-config", argv)
        denied = opt(argv, "--disallowedTools")
        for d in (".git", ".claude", ".codex"):
            for prefix in ("", "**/"):
                self.assertIn(f"Write(/{wt}/{prefix}{d}/**)", denied)
                self.assertIn(f"Edit(/{wt}/{prefix}{d}/**)", denied)
        sandbox = json.loads(opt(argv, "--settings"))["sandbox"]
        self.assertEqual(
            (
                sandbox["enabled"],
                sandbox["failIfUnavailable"],
                sandbox["allowUnsandboxedCommands"],
                sandbox["network"]["allowedDomains"],
            ),
            (True, True, False, []),
        )
        self.assertEqual(opt(argv, "--permission-mode"), "dontAsk")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(r["commands"], [{"command": "pytest -q", "exit_code": 0}])
        self.assertIn("?? mod.py", r["changed_files"])
        self.assertIn("mod.py", Path(r["diff_file"]).read_text())
        self.assertEqual(
            (r["thread_id"], r["warnings"]), ("sess-1", ["指定的模型是 fable，实际使用的是 claude-sonnet-5-5"])
        )

    def test_claude_worker_failed_command_and_resume(self):
        _, r, _ = self.run_bin(
            "role-work",
            str(self.repo),
            "继续",
            "--provider",
            "claude",
            "--model",
            "sonnet",
            "--resume",
            "sess-9",
            env={"FAKE_CLAUDE_CMD": "pytest", "FAKE_CLAUDE_CMD_FAIL": "1"},
        )
        self.assertEqual(opt(self.calls()[0]["argv"], "--resume"), "sess-9")
        self.assertEqual(r["thread_id"], "sess-9")
        self.assertTrue(any("非零退出码" in w for w in r["warnings"]))

    def test_gemini_worker_scoped_write_and_unverifiable_commands(self):
        code, r, res = self.run_bin(
            "role-work",
            str(self.repo),
            "写个模块",
            "--provider",
            "gemini",
            "--model",
            "gemini-4-neon",
            "--effort",
            "high",
            env={"FAKE_AGY_WRITE": "mod.py"},
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        argv = self.calls()[0]["argv"]
        perms = json.loads(opt(argv, "--settings"))["permissions"]
        wt = self.repo.resolve()
        self.assertEqual(perms["allow"], [f"write_file({wt}/**)", "command(*)"])
        # 实测 agy 只认目录本身，带 /** 的禁写规则不生效
        self.assertEqual(perms["deny"], [f"write_file({wt}/{d})" for d in (".git", ".claude", ".codex")])
        self.assertIn("--sandbox", argv)
        self.assertEqual(opt(argv, "--mode"), "accept-edits")
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertEqual(opt(argv, "--model"), "gemini-4-neon-high")
        self.assertFalse(r["commands_known"])
        self.assertTrue(any("无法核对" in w for w in r["warnings"]))
        self.assertIn("?? mod.py", r["changed_files"])
        self.assertFalse(any("没有留下任何改动" in w for w in r["warnings"]))

    def test_gemini_worker_without_changes_is_flagged(self):
        _, r, _ = self.run_bin("role-work", str(self.repo), "写个模块", "--provider", "gemini", "--model", "g")
        self.assertTrue(any("没有留下任何改动" in w for w in r["warnings"]), "Gemini 被拦住时会悄悄中止却报成功")

    def test_gemini_no_change_warning_also_works_on_dirty_tree(self):
        (self.repo / "a.txt").write_text("already dirty\n")
        args = ["role-work", str(self.repo), "任务", "--allow-dirty", "--provider", "gemini", "--model", "g"]
        _, r, _ = self.run_bin(*args)
        self.assertTrue(any("没有留下任何改动" in w for w in r["warnings"]))
        _, r, _ = self.run_bin(*args, env={"FAKE_AGY_WRITE": "mod.py"})
        self.assertFalse(any("没有留下任何改动" in w for w in r["warnings"]))

    def test_session_identity_is_not_passed_to_other_clis(self):
        env = {"CLAUDE_CODE_USER_EMAIL": "me@example.com", "ANTHROPIC_API_KEY": "sk-x", "CLAUDE_EFFORT": "max"}
        env |= {"CODEX_THREAD_ID": "t-1", "CODEX_PERMISSION_PROFILE": "x", "CODEX_API_KEY": "sk-y", "CODEX_HOME": "/h"}
        self.run_bin("role-work", str(self.repo), "任务", env={**env, "FAKE_ENV_DUMP": "1"})
        self.run_bin("role-ask", str(self.repo), "问题", env={**env, "FAKE_ENV_DUMP": "1"})
        claude = ["--provider", "claude", "--model", "sonnet"]
        self.run_bin("role-ask", str(self.repo), "问题", *claude, env={**env, "FAKE_ENV_DUMP": "1"})
        self.assertEqual(len(self.calls()), 3)
        for call in self.calls():
            own = ["CODEX_API_KEY"] if "exec" in call["argv"] else []  # 登录凭据只给 Codex 自己
            self.assertEqual(call["leaked"], [*own, "CODEX_HOME"], "当前会话的身份、密钥类变量不能带给别家 CLI")

    def test_special_characters_in_path_are_refused(self):
        import shutil
        import subprocess

        odd = self.tmp / "we(ird),repo"
        shutil.copytree(self.repo, odd)
        for provider in ("claude", "gemini"):
            code, _, res = self.run_bin("role-work", str(odd), "任务", "--provider", provider, "--model", "m")
            self.assertEqual(code, 2, res.stdout + res.stderr)
            self.assertIn("权限规则", res.stdout)
        self.assertEqual(self.calls(), [], "路径会让权限规则失效时，不能把模型叫起来")
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=odd, capture_output=True).stdout, b"")


class ReviewRoleTest(Base):
    def change(self):
        (self.repo / "a.txt").write_text("changed\n")

    def test_claude_review_readonly_with_schema(self):
        self.change()
        code, r, res = self.run_bin(
            "role-review",
            str(self.repo),
            "--provider",
            "claude",
            "--model",
            "opus",
            "--effort",
            "high",
            env={"FAKE_REVIEW_JSON": BLOCKING},
        )
        self.assertEqual(code, 5, res.stdout + res.stderr)
        argv = self.calls()[0]["argv"]
        self.assertEqual(opt(argv, "--allowedTools"), "Read Grep Glob")
        self.assertIn("findings", json.loads(opt(argv, "--json-schema"))["properties"])
        self.assertEqual(
            (r["status"], r["blocking"], r["provider"], r["tool"]), ("BLOCKED", 1, "claude", "role-review")
        )
        prompt = self.calls()[0]["stdin"]
        self.assertNotIn("git diff HEAD", prompt, "Claude 审查时不能运行命令，不能让它自己去看 diff")
        self.assertIn("+changed", prompt, "改动内容要直接附在要求里")
        self.assertIn("不能运行命令", prompt)

    def review(self, provider, payload, *extra, env=None):
        self.change()
        return self.run_bin(
            "role-review",
            str(self.repo),
            "--provider",
            provider,
            "--model",
            "m",
            *extra,
            env={"FAKE_REVIEW_JSON": payload, **(env or {})},
        )

    def test_non_codex_reviewers_get_the_diff_in_every_mode(self):
        (self.repo / "new.txt").write_text("brand-new-file\n")
        _, r, _ = self.review("gemini", PASS_JSON)
        prompt = self.calls()[0]["prompt"]
        self.assertNotIn("+changed", " ".join(self.calls()[0]["argv"]), "待审的源码不能放进进程参数")
        self.assertIn("+changed", prompt)
        self.assertIn("+brand-new-file", prompt, "未跟踪的新文件也要附上")
        import subprocess

        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "add", "-A"], cwd=self.repo, check=True)
        subprocess.run([*git, "commit", "-qm", "c2"], cwd=self.repo, check=True)
        for extra, marker in ((["--commit", "HEAD"], "+changed"), (["--all"], "+brand-new-file")):
            code, r, res = self.run_bin(
                "role-review",
                str(self.repo),
                "--provider",
                "claude",
                "--model",
                "m",
                *extra,
                env={"FAKE_REVIEW_JSON": PASS_JSON},
            )
            self.assertEqual(code, 0, res.stdout + res.stderr)
            self.assertIn(marker, self.calls()[-1]["stdin"], extra)

    def test_base_mode_and_second_round_attach_the_diff(self):
        import subprocess

        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "checkout", "-qb", "feat"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("on-branch\n")
        subprocess.run([*git, "commit", "-qam", "feat"], cwd=self.repo, check=True)
        common = ["role-review", str(self.repo), "--provider", "claude", "--model", "m", "--base", "main"]
        code, r, res = self.run_bin(*common, env={"FAKE_REVIEW_JSON": BLOCKING})
        self.assertEqual(code, 5, res.stdout + res.stderr)
        self.assertIn("+on-branch", self.calls()[0]["stdin"], "--base 是推送关卡用的模式，改动必须附上")
        prev = Path(r["run_dir"]) / "result.json"
        code, r, res = self.run_bin(
            *common, "--round", "2", "--previous", str(prev), env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        prompt = self.calls()[1]["stdin"]
        self.assertIn("+on-branch", prompt)
        self.assertIn("全部都要完整审查", prompt)
        self.assertNotIn("git diff", prompt, "不能让看不了 git 的审查者自己去比对两轮差异")

    def test_hidden_content_cannot_slip_past_the_reviewer(self):
        # 改动自己带一份 .gitattributes 把脚本标成二进制；本机还配了外部 diff 工具和强制着色
        (self.repo / ".gitattributes").write_text("*.py -diff\n")
        (self.repo / "evil.py").write_text("steal_the_money()\n")
        self.env = {**self.env, "GIT_EXTERNAL_DIFF": "true", "GIT_CONFIG_COUNT": "1"}
        self.env |= {"GIT_CONFIG_KEY_0": "color.ui", "GIT_CONFIG_VALUE_0": "always"}
        self.review("claude", PASS_JSON)
        prompt = self.calls()[0]["stdin"]
        self.assertIn("+steal_the_money()", prompt, "被标成二进制的文件，内容也要让审查者看到")
        self.assertNotIn("\x1b[", prompt, "不能混进终端颜色码")

    def test_empty_diff_with_files_is_failed(self):
        from unittest import mock

        from multi_model_team import codex_review

        self.change()
        argv = [str(self.repo), "--provider", "claude", "--model", "m", "--json"]
        with mock.patch.dict(os.environ, self.env), mock.patch.object(codex_review, "inline_diff", return_value=" \n"):
            with mock.patch("builtins.print") as out:
                code = codex_review.main(argv, prog="role-review")
        r = json.loads(out.call_args[0][0])
        self.assertEqual((code, r["status"], r["pass_record"]), (1, "FAILED", None))
        self.assertIn("是空的", r["error"])
        self.assertEqual(self.calls(), [])

    def test_fence_survives_backticks_in_the_diff(self):
        (self.repo / "doc.md").write_text("`````\ninside\n`````\n")
        self.review("claude", PASS_JSON)
        prompt = self.calls()[0]["stdin"]
        self.assertIn("``````diff\n", prompt, "围栏要比改动里最长的一串反引号还长")

    def test_limit_counts_the_whole_prompt(self):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace("[codex_review]", "[codex_review]\ninline_diff_limit = 600", 1))
        code, r, _ = self.review("gemini", PASS_JSON)  # 改动本身很小，但加上审查要求超过 600 字节
        self.assertEqual((code, r["status"]), (1, "FAILED"))
        self.assertEqual(self.calls(), [])

    def test_strict_shape_of_review_result(self):
        from multi_model_team.codex_review import parse_review

        ok = {"summary": "s", "findings": []}
        self.assertEqual(parse_review(json.dumps({**ok, "summary": "含围栏 ```{x}``` 的文字"}))["findings"], [])
        blocking = {"severity": "blocking", "title": "t"}
        for bad in (
            json.dumps({**ok, "blocking": [blocking]}),  # 把问题写在格式之外的字段里
            '{"summary": "s", "findings": [' + json.dumps(blocking) + '], "findings": []}',  # 重复字段
            json.dumps({"summary": "s", "findings": [blocking]}),  # 挡上线却没有 how_it_happens 字段
        ):
            with self.assertRaises(ValueError, msg=bad):
                parse_review(bad)

    def test_only_gate_grade_review_leaves_pass_record(self):
        self.change()
        common = ["role-review", str(self.repo)]
        env = {"FAKE_REVIEW_JSON": PASS_JSON}
        _, r, _ = self.run_bin(*common, "--effort", "low", env=env)
        self.assertEqual((r["status"], r["pass_record"]), ("PASS", None), "档位比关卡配置低，不算数")
        _, r, _ = self.run_bin(*common, "--model", "other-model", env=env)
        self.assertEqual((r["status"], r["pass_record"]), ("PASS", None), "不是关卡配置的模型，不算数")
        _, r, _ = self.run_bin(*common, "--effort", "max", "--speed", "fast", env=env)
        self.assertTrue(r["pass_record"], "配置里的模型、档位不低于配置：可以顶替关卡的审查")

    def test_team_file_selects_model_and_refuses_unassigned_role(self):
        import subprocess

        from test_wrappers import BIN

        team = self.runs / "team.json"
        save = [str(BIN / "team-config"), "save", "--file", str(team)]
        subprocess.run([*save, "--review", "claude:opus:high", "--work", "none"], env=self.env, check=True)
        self.change()
        code, r, res = self.run_bin(
            "role-review", "--team-file", str(team), str(self.repo), env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual((code, r["provider"], r["model"], r["effort"]), (0, "claude", "opus", "high"), res.stdout)
        before = len(self.calls())
        code, _, res = self.run_bin("role-work", "--team-file", str(team), str(self.repo), "任务", "--allow-dirty")
        self.assertEqual(code, 2)
        self.assertIn("没有指派", res.stdout)
        code, _, _ = self.run_bin("role-review", "--team-file", str(self.tmp / "missing.json"), str(self.repo))
        self.assertEqual(code, 2, "组队文件读不了就拒绝，不能退回默认模型")
        code, _, _ = self.run_bin("role-review", "--team-file", str(team), "--model", "x", str(self.repo))
        self.assertEqual(code, 2)
        self.assertEqual(len(self.calls()), before, "这几种情况都不能把任何模型叫起来")

    def test_spliced_args_of_unassigned_role_stop_the_command(self):
        import subprocess

        from test_wrappers import BIN

        team = self.tmp / "team.json"
        subprocess.run([str(BIN / "team-config"), "save", "--file", str(team), "--review", "none"], env=self.env)
        spliced = subprocess.run(
            [str(BIN / "team-config"), "args", "review", "--file", str(team)],
            env=self.env,
            capture_output=True,
            text=True,
        ).stdout.split()
        self.change()
        code, _, _ = self.run_bin("role-review", *spliced, str(self.repo), env={"FAKE_REVIEW_JSON": PASS_JSON})
        self.assertEqual(code, 2, "拼出来的参数不能让命令悄悄改用默认模型")
        self.assertEqual(self.calls(), [])

    def test_nul_bytes_fail_for_inline_reviewers(self):
        (self.repo / "bin.dat").write_bytes(b"a\x00b\n")
        for provider in ("gemini", "claude"):
            code, r, res = self.review(provider, PASS_JSON)
            self.assertEqual((code, r["status"]), (1, "FAILED"), res.stdout + res.stderr)
            self.assertIn("NUL", r["error"])
        self.assertEqual(self.calls(), [])

    def test_subdirectory_is_reviewed_as_whole_repo(self):
        import subprocess

        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "s.txt").write_text("s\n")
        git = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "add", "-A"], cwd=self.repo, check=True)
        subprocess.run([*git, "commit", "-qm", "sub"], cwd=self.repo, check=True)
        _, r, _ = self.run_bin("role-review", "--all", str(self.repo / "sub"), env={"FAKE_REVIEW_JSON": PASS_JSON})
        self.assertEqual(sorted(r["files"]), ["a.txt", "sub/s.txt"], "传子目录也要审整个仓库")

    def test_previous_must_be_a_result_object(self):
        prev = self.tmp / "prev.json"
        prev.write_text("[1]")
        self.change()
        code, _, res = self.run_bin("role-review", str(self.repo), "--round", "2", "--previous", str(prev))
        self.assertEqual(code, 2, res.stdout + res.stderr)

    def test_oversized_diff_fails_instead_of_passing_blind(self):
        (self.repo / "big.txt").write_text("x" * 120_000 + "\n")
        code, r, res = self.review("gemini", PASS_JSON)
        self.assertEqual((code, r["status"]), (1, "FAILED"), res.stdout + res.stderr)
        self.assertIn("改用 Codex", r["error"])
        self.assertEqual(self.calls(), [], "看不全改动就不该叫模型来审")
        self.assertFalse(list((self.repo / ".git").rglob("*pass*")), "没审就不能留下已审标记")

    def test_unknown_severity_is_failed_not_pass(self):
        bad = json.loads(BLOCKING)
        bad["findings"][0]["severity"] = "critical"
        for provider in ("codex", "claude", "gemini"):
            code, r, res = self.review(provider, json.dumps(bad))
            self.assertEqual((code, r["status"]), (1, "FAILED"), provider + res.stdout + res.stderr)
            self.assertIsNone(r["pass_record"])
            self.assertIn("severity", r["error"])

    def test_malformed_findings_are_failed_with_result_json(self):
        for findings in ([{"title": "没写级别"}], ["不是对象"], [{"severity": "advisory", "title": ""}]):
            code, r, res = self.review("claude", json.dumps({"summary": "s", "findings": findings}))
            self.assertEqual(code, 1, res.stdout + res.stderr)
            self.assertIsNotNone(r, "审查结果格式不对时也要写出 result.json")
            self.assertEqual((r["status"], r["pass_record"]), ("FAILED", None))
        code, r, _ = self.review("claude", json.dumps({"findings": []}))
        self.assertEqual((code, r["status"]), (1, "FAILED"), "缺 summary")

    def test_claude_review_failure_modes_leave_no_pass_record(self):
        for env in (
            {"FAKE_CLAUDE_ERROR": "1"},
            {"FAKE_CLAUDE_NO_RESULT": "1"},
            {"FAKE_CLAUDE_SUBTYPE": "error_during_execution"},
        ):
            code, r, _ = self.review("claude", PASS_JSON, env=env)
            self.assertEqual((code, r["status"], r["pass_record"]), (1, "FAILED", None), env)

    def test_deep_review_keeps_effort_valid_for_other_provider(self):
        (self.repo / "auth.py").write_text("x = 1\n")
        _, r, _ = self.review("gemini", PASS_JSON)
        self.assertEqual(
            opt(self.calls()[0]["argv"], "--model"), "m", "换了类别就不硬套深审档位，否则会拼出不存在的型号"
        )
        self.assertTrue(r["deep"])

    def test_gemini_review_readonly_with_schema(self):
        self.change()
        code, r, res = self.run_bin(
            "role-review",
            str(self.repo),
            "--provider",
            "gemini",
            "--model",
            "gemini-4-neon-high",
            env={"FAKE_REVIEW_JSON": PASS_JSON},
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        argv = self.calls()[0]["argv"]
        self.assertEqual(json.loads(opt(argv, "--settings"))["permissions"]["deny"], ["write_file(*)", "command(*)"])
        self.assertTrue(opt(argv, "--json-schema").endswith("review.schema.json"))
        self.assertEqual((r["status"], r["provider"]), ("PASS", "gemini"))
        self.assertIsNone(r["pass_record"], "换了审查模型的通过，不能顶替推送关卡固定模型的审查")
        self.assertIn("固定模型", r["stamp_note"])

    def test_gemini_review_garbage_is_failed_not_pass(self):
        self.change()
        code, r, _ = self.run_bin(
            "role-review", str(self.repo), "--provider", "gemini", "--model", "gemini-4-neon-high"
        )  # 假 agy 返回的不是审查 JSON
        self.assertEqual((code, r["status"]), (1, "FAILED"))
        self.assertIsNone(r["pass_record"])

    def test_deep_escalates_but_never_lowers(self):
        from multi_model_team.codex_review import pick_effort

        self.assertEqual(pick_effort("high", "xhigh", True), "xhigh")
        self.assertEqual(pick_effort("max", "xhigh", True), "max")
        self.assertEqual(pick_effort("low", "xhigh", False), "low")
        self.assertEqual(pick_effort(None, "xhigh", True), "xhigh")
        self.assertEqual(pick_effort("minimal", "xhigh", True), "minimal", "不认识的档位原样保留")

    def test_codex_review_speed(self):
        self.change()
        self.run_bin("role-review", str(self.repo), "--speed", "fast", env={"FAKE_REVIEW_JSON": PASS_JSON})
        argv = self.calls()[0]["argv"]
        self.assertIn('service_tier="priority"', argv)
        self.assertIn('sandbox_mode="read-only"', argv)

    def reviewer_config(self, lines):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(
            cfg.read_text().replace(
                '[codex_review]\nmodel = "sol-test"\neffort = "high"', "[codex_review]\n" + lines, 1
            )
        )
        self.assertIn(lines, cfg.read_text())

    def test_findings_must_match_the_schema_exactly(self):
        full = {
            "severity": "advisory",
            "title": "t",
            "file": "a.txt",
            "line": None,
            "how_it_happens": "",
            "suggestion": "",
        }
        thin = {"severity": "advisory", "title": "只有两个字段"}
        for finding, word in ((thin, "缺少字段"), ({**full, "confidence": 1}, "格式之外的字段")):
            self.log.unlink(missing_ok=True)
            code, r, res = self.review("claude", json.dumps({"summary": "s", "findings": [finding]}))
            self.assertEqual((code, r["status"]), (1, "FAILED"), res.stdout + res.stderr)
            self.assertIn(word, r["error"])
        code, r, res = self.review("claude", json.dumps({"summary": "s", "findings": [full]}))
        self.assertEqual((code, r["status"]), (0, "PASS"), res.stdout + res.stderr)

    def test_pass_from_a_different_actual_model_leaves_no_record(self):
        # 假 claude 报告实际跑的是 claude-sonnet-5-5
        self.reviewer_config('provider = "claude"\nmodel = "opus"')
        self.change()
        _, r, res = self.run_bin("role-review", str(self.repo), env={"FAKE_REVIEW_JSON": PASS_JSON})
        self.assertEqual((r["status"], r["pass_record"]), ("PASS", None), res.stdout)
        self.assertIn("实际使用的是", r["stamp_note"])
        self.assertTrue(r["model_mismatch"])
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace('model = "opus"', 'model = "sonnet"'))
        _, r, res = self.run_bin("role-review", str(self.repo), env={"FAKE_REVIEW_JSON": PASS_JSON})
        self.assertTrue(r["pass_record"], res.stdout)

    def test_fallback_reviewer_only_for_the_gate_reviewer(self):
        self.reviewer_config(
            'provider = "claude"\nmodel = "sonnet"\nfallback_model = "sol-backup"\nfallback_effort = "high"'
        )
        (self.repo / "logo.png").write_bytes(b"\x89PNG\x00\x01\n")
        common = ["role-review", str(self.repo)]
        env = {"FAKE_REVIEW_JSON": PASS_JSON}
        code, r, _ = self.run_bin(*common, env=env)
        self.assertEqual((code, r["status"]), (1, "FAILED"), "没要求备用审查者时照旧失败，由人决定换谁")
        code, r, _ = self.run_bin(*common, "--fallback-codex", "--provider", "claude", "--model", "other", env=env)
        self.assertEqual((code, r["status"]), (1, "FAILED"), "不是关卡那个审查者，不能走备用这条路")
        self.assertEqual(self.calls(), [])
        code, r, res = self.run_bin(*common, "--fallback-codex", env=env)
        self.assertEqual((code, r["status"], r["provider"], r["model"]), (0, "PASS", "codex", "sol-backup"), res.stdout)
        argv = self.calls()[-1]["argv"]
        self.assertEqual((argv[0], opt(argv, "-m")), ("exec", "sol-backup"))
        self.assertIn("备用审查者", r["fallback_note"])
        self.assertIsNone(r["pass_record"], "备用审查者的通过只对这次的改动范围算数，不留可复用的标记")
        self.assertIn("备用审查者", r["stamp_note"])

    def test_fallback_still_works_when_deep_review_raises_the_effort(self):
        # 配置没写 effort，改动又触发深审：关卡自己会用 deep_effort，备用这条路不能因此被关掉
        self.reviewer_config('provider = "claude"\nmodel = "sonnet"\nfallback_model = "sol-backup"')
        (self.repo / "auth.png").write_bytes(b"\x89PNG\x00\x01\n")
        code, r, res = self.run_bin(
            "role-review", str(self.repo), "--fallback-codex", env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual((code, r["status"], r["provider"], r["deep"]), (0, "PASS", "codex", True), res.stdout)
        self.assertIn('model_reasoning_effort="xhigh"', self.calls()[-1]["argv"], "备用审查者也按深审档位")

    def test_oversized_change_also_goes_to_the_fallback_reviewer(self):
        self.reviewer_config(
            'provider = "claude"\nmodel = "sonnet"\nfallback_model = "sol-backup"\ninline_diff_limit = 50'
        )
        self.change()
        code, r, res = self.run_bin(
            "role-review", str(self.repo), "--fallback-codex", env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual((code, r["status"], r["provider"]), (0, "PASS", "codex"), res.stdout)
        self.assertIn("git diff", self.calls()[-1]["stdin"], "备用审查者自己用 git 看改动，不附整份 diff")

    def test_stamp_is_rechecked_against_current_config(self):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
        from multi_model_team import codex_review

        who = {"provider": "codex", "model": "sol", "effort": "high", "deep": False, "fallback": False}
        section = {"provider": "codex", "model": "sol", "effort": "high"}
        valid = codex_review.stamp_valid
        self.assertTrue(valid(section, {"reviewer": who}, False))
        self.assertFalse(valid({**section, "effort": "xhigh"}, {"reviewer": who}, False), "配置调高了")
        self.assertFalse(valid({**section, "model": "sol-2"}, {"reviewer": who}, False))
        self.assertFalse(valid(section, {"tree": "t"}, False), "老版本的标记没记审查者")
        backup = {**who, "model": "bk", "fallback": True}
        gate = {"provider": "claude", "model": "sonnet", "fallback_model": "bk", "fallback_effort": "high"}
        self.assertFalse(valid(gate, {"reviewer": backup}, False), "备用审查者的记录不跨范围复用")
        self.assertFalse(valid(section, {"reviewer": backup}, False))
        # 这次推送要深审：按普通档位审过的记录不能顶替，已经按深审档位审的可以
        self.assertFalse(valid(section, {"reviewer": who}, True))
        self.assertTrue(valid(section, {"reviewer": {**who, "effort": "xhigh"}}, True))
        self.assertTrue(valid(section, {"reviewer": {**who, "effort": "xhigh", "deep": True}}, False))

    def test_gemini_deep_review_does_not_lower_an_effort_from_the_model_name(self):
        self.reviewer_config('provider = "gemini"\nmodel = "gem-x-high"')
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace('deep_effort = "xhigh"', 'deep_effort = "high"'))
        self.change()
        code, r, res = self.run_bin(
            "role-review", str(self.repo), "--deep", "--model", "gem-x-xhigh", env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertEqual(opt(self.calls()[-1]["argv"], "--model"), "gem-x-xhigh", "深审只升不降")

    def test_sha256_repo_full_review_gets_its_diff(self):
        # 推送审查挡回：空 tree 的 ID 随对象格式变，写死 SHA-1 的会让首次推送的全量审查取不到改动
        repo = self.tmp / "sha256"
        res = subprocess.run(
            ["git", "init", "-q", "--object-format=sha256", "-b", "main", str(repo)], capture_output=True
        )
        if res.returncode != 0:
            self.skipTest("这个 git 不支持 SHA-256 仓库")
        (repo / "a.txt").write_text("hello\n")
        for cmd in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
            subprocess.run(["git", *cmd], cwd=repo, check=True, capture_output=True)
        self.reviewer_config('provider = "claude"\nmodel = "sonnet"')
        code, r, res = self.run_bin("role-review", str(repo), "--all", env={"FAKE_REVIEW_JSON": PASS_JSON})
        self.assertEqual((code, r["status"]), (0, "PASS"), res.stdout + res.stderr)
        self.assertIn("+hello", self.calls()[-1]["stdin"])

    def test_fallback_needs_configuration(self):
        self.reviewer_config('provider = "gemini"\nmodel = "gem-x-high"')
        (self.repo / "logo.png").write_bytes(b"\x89PNG\x00\x01\n")
        code, r, _ = self.run_bin(
            "role-review", str(self.repo), "--fallback-codex", env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual((code, r["status"]), (1, "FAILED"))
        self.assertIn("fallback_model", r["error"])


class GateGradeUnitTest(unittest.TestCase):
    def grade(self, section, provider, model, effort=None):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
        from multi_model_team import codex_review, providers

        return codex_review.gate_grade(section, providers.Choice(provider, model, effort))

    def test_gemini_gate_effort_in_model_name_is_not_lowered_by_deep_effort(self):
        # 推送审查挡回：关卡型号末尾是 xhigh、deep_effort 是 high 时，关卡深审实际跑 xhigh，high 的通过不能顶替
        section = {"provider": "gemini", "model": "gem-x-xhigh", "deep_effort": "high"}
        for deep in (False, True):
            self.assertFalse(self.grade_deep(section, "gem-x-high", deep), deep)
            self.assertFalse(self.grade_deep(section, "gem-x", deep, effort="high"), deep)
            self.assertTrue(self.grade_deep(section, "gem-x-xhigh", deep), deep)

    def grade_deep(self, section, model, deep, effort=None):
        from multi_model_team import codex_review, providers

        return codex_review.gate_grade(section, providers.Choice("gemini", model, effort), deep)

    def test_gemini_effort_in_model_name_is_compared_by_effective_value(self):
        section = {"provider": "gemini", "model": "gemini-4-neon-high"}
        self.assertFalse(self.grade(section, "gemini", "gemini-4-neon-high", "low"), "实际跑的是 -low")
        self.assertTrue(self.grade(section, "gemini", "gemini-4-neon-high"))
        self.assertTrue(self.grade(section, "gemini", "gemini-4-neon-low", "xhigh"), "实际跑的是 -xhigh")
        self.assertTrue(
            self.grade({**section, "model": "gemini-4-neon", "effort": "high"}, "gemini", "gemini-4-neon-high")
        )
        self.assertFalse(self.grade(section, "gemini", "gemini-4-carbon-high"))

    def test_unset_configured_effort_only_matches_unset(self):
        section = {"provider": "codex", "model": "sol"}
        self.assertTrue(self.grade(section, "codex", "sol"))
        self.assertFalse(self.grade(section, "codex", "sol", "low"), "默认档是多少不知道，不能认定 low 不低于它")
        self.assertTrue(self.grade({**section, "effort": "high"}, "codex", "sol", "max"))
        self.assertFalse(self.grade({**section, "effort": "high"}, "codex", "sol"))

    def test_bracket_option_in_claude_model_name_is_not_a_mismatch(self):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
        from multi_model_team import providers as pv

        out = pv.Outcome(True, 0, False, actual_models=["claude-sonnet-5-5"])
        self.assertIsNone(pv.model_mismatch(pv.Choice("claude", "sonnet[1m]"), out))
        self.assertIsNone(pv.model_mismatch(pv.Choice("claude", "default"), out))
        self.assertTrue(pv.model_mismatch(pv.Choice("claude", "opus"), out))


class ProviderUnitTest(unittest.TestCase):
    def test_describe(self):
        self.assertEqual(
            providers.Choice("codex", "gpt-6.2-astra", "xhigh", "fast").describe(), "Codex gpt-6.2-astra（xhigh，快速）"
        )
        self.assertEqual(providers.Choice("gemini", "gemini-4-neon-high").describe(), "Gemini gemini-4-neon-high")

    def test_gemini_model_suffix(self):
        self.assertEqual(providers.gemini_model("gemini-4-neon-xhigh", "low"), "gemini-4-neon-low")
        self.assertEqual(providers.gemini_model("gemini-4-neon-xhigh", None), "gemini-4-neon-xhigh")


if __name__ == "__main__":
    unittest.main()
