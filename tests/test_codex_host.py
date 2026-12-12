"""总指挥是 Codex 客户端时的情形：沙箱里运行要说清楚、安装脚本、skill 的 Codex 专用文件。"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

from test_wrappers import BIN, ROOT, Base, git

sys.path.insert(0, str(ROOT / "lib"))
from multi_model_team import common  # noqa: E402


class CodexSandboxTest(Base):
    def run_raw(self, *cmd, env):
        return subprocess.run(
            [str(BIN / cmd[0]), *cmd[1:]], env={**self.env, **env}, capture_output=True, text=True, cwd=self.repo
        )

    def test_commands_stop_early_with_a_clear_reason(self):
        repo = str(self.repo)
        commands = [
            ("team-models",),
            ("team-config", "save"),
            ("team-config", "probe"),
            ("role-ask", repo, "问题"),
            ("role-work", repo, "任务"),
            ("role-review", repo, "--all"),
            ("codex-worktree", "create", repo, "x"),
            ("review-gate", "install", repo),
        ]
        for env in ({"CODEX_SANDBOX": "seatbelt"}, {"CODEX_SANDBOX_NETWORK_DISABLED": "1"}):
            for cmd in commands:
                res = self.run_raw(*cmd, env=env)
                self.assertEqual(res.returncode, 2, (cmd, res.stdout + res.stderr))
                self.assertIn("沙箱外运行", res.stdout, cmd)
        self.assertEqual(self.calls(), [], "不能启动任何模型")
        self.assertFalse(self.runs.exists(), "不能留下半截记录")

    def test_codex_session_outside_the_sandbox_works(self):
        env = {"CODEX_THREAD_ID": "t", "CODEX_PERMISSION_PROFILE": ":workspace-write"}
        self.assertEqual(self.run_raw("role-ask", str(self.repo), "问题", env=env).returncode, 0)

    def test_push_inside_the_sandbox_is_blocked_by_the_gate(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        git(self.repo, "remote", "add", "origin", str(remote))
        self.assertEqual(self.run_raw("review-gate", "install", str(self.repo), env={}).returncode, 0)
        res = subprocess.run(
            ["git", "push", "-q", "origin", "main"],
            cwd=self.repo,
            env={**self.env, "CODEX_SANDBOX": "seatbelt"},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("沙箱外运行", res.stdout + res.stderr)


class ProtectedDirsTest(Base):
    def work(self, path, *args):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        role = ["--provider", "gemini", "--model", "g"]
        return self.run_bin("role-work", str(self.repo), "任务", *role, *args, env={"FAKE_AGY_WRITE": path})

    def test_nested_settings_are_rejected(self):
        for path in (
            ".codex/config.toml",
            ".agents/skills/x/SKILL.md",
            "模块/.codex/config.toml",
            "a b/.Claude/settings.json",
        ):
            with self.subTest(path):
                code, r, _ = self.work(path, "--allow-dirty")
                self.assertEqual((code, r["status"]), (1, "FAILED"))
                self.assertIn(path, r["protected_files"])
                self.assertTrue(any(path in w for w in r["warnings"]))

    def test_ignored_settings_are_found(self):
        (self.repo / ".gitignore").write_text(".codex/\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "ignore")
        mine = self.repo / ".codex/mine.toml"
        mine.parent.mkdir()
        mine.write_text("用户自己的")
        code, r, _ = self.work("ok.txt")
        self.assertEqual((code, r["protected_files"]), (0, []), "原本就有的、没动过的不算")
        code, r, _ = self.work("m/.codex/config.toml", "--allow-dirty")
        self.assertEqual((code, r["protected_files"]), (1, ["m/.codex/config.toml"]))

    def test_changing_the_target_of_a_linked_setting_is_found(self):
        (self.repo / "shared/skill").mkdir(parents=True)
        (self.repo / "shared/codex.toml").write_text("a=1")
        (self.repo / "shared/skill/SKILL.md").write_text("原文")
        (self.repo / ".codex").mkdir()
        (self.repo / ".codex/config.toml").symlink_to("../shared/codex.toml")
        (self.repo / ".agents").symlink_to("shared", target_is_directory=True)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "links")
        code, r, _ = self.work("shared/codex.toml")
        self.assertEqual((code, r["protected_files"]), (1, [".agents", ".codex/config.toml"]))
        code, r, _ = self.work("shared/skill/SKILL.md", "--allow-dirty")
        self.assertEqual((code, r["protected_files"]), (1, [".agents"]))

    def test_earlier_settings_changes_only_warn(self):
        self.work(".codex/config.toml")
        code, r, _ = self.work("ok.txt", "--allow-dirty")
        self.assertEqual((code, r["status"], r["protected_files"]), (0, "DONE", []))
        self.assertTrue(any("开工前就有" in w and ".codex/config.toml" in w for w in r["warnings"]))

    def test_undecodable_file_names_still_give_a_result(self):
        # macOS 的文件系统不许建这种文件名，直接写进 git 的提交里
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input=b"x", capture_output=True, check=True
        ).stdout.strip()
        base = common.git_head(self.repo)
        entry = b"100644 " + blob + b"\tm/.codex/\xff.toml\0"
        subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=self.repo, input=entry, check=True)
        git(self.repo, "commit", "-qm", "x")
        self.assertEqual(common.git_changed_paths(self.repo, base), ["m/.codex/\\xff.toml"])

    def test_ordinary_changes_pass(self):
        code, r, _ = self.work("codex/config.toml")
        self.assertEqual((code, r["status"], r["protected_files"]), (0, "DONE", []))

    def test_committed_settings_are_found(self):
        base = common.git_head(self.repo)
        (self.repo / "m/.codex").mkdir(parents=True)
        (self.repo / "m/.codex/config.toml").write_text("x")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "x")
        self.assertEqual(common.git_changed_paths(self.repo, base), ["m/.codex/config.toml"])


class TeamConfigPathTest(Base):
    def test_save_never_writes_outside_the_records(self):
        mine = self.tmp / "mine.json"
        mine.write_text("keep")
        link = self.tmp / "runs/x"
        link.parent.mkdir()
        link.symlink_to(self.tmp / "elsewhere", target_is_directory=True)
        (self.tmp / "elsewhere").mkdir()
        for args in (["--file", str(mine)], ["--file", str(link / "team.json")], ["--run-dir", str(link)]):
            code, _, res = self.run_bin("team-config", "save", *args)
            self.assertEqual(code, 2, res.stdout)
        self.assertEqual(mine.read_text(), "keep")
        self.assertEqual(list((self.tmp / "elsewhere").iterdir()), [])

    def test_run_dir_itself_must_be_inside_the_records(self):
        outside = self.tmp / "shared"
        outside.mkdir(mode=0o755)
        (self.runs / "t").mkdir(parents=True)
        (self.runs / "t/team.json").write_text("{}")
        (outside / "team.json").symlink_to(self.runs / "t/team.json")
        for target in (self.runs / "t/team.json", self.tmp / "last-team.json"):
            (outside / "team.json").unlink()
            (outside / "team.json").symlink_to(target)
            code, _, _ = self.run_bin("team-config", "save", "--run-dir", str(outside))
            self.assertEqual((code, outside.stat().st_mode & 0o777), (2, 0o755), target)

    def test_runs_root_follows_the_config(self):
        res = subprocess.run([str(BIN / "team-config"), "runs-root"], env=self.env, capture_output=True, text=True)
        self.assertEqual(res.stdout.strip(), str(self.runs.resolve()))


class InstallTest(Base):
    def install(self, *args):
        home = self.tmp / "home"
        home.mkdir(exist_ok=True)
        env = {**self.env, "HOME": str(home), "LC_ALL": "en_US.UTF-8"}
        res = subprocess.run(["bash", str(ROOT / "scripts/install.sh"), *args], env=env, capture_output=True, text=True)
        return home, res

    def test_codex_only_when_asked(self):
        home, res = self.install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue((home / ".claude/skills/multi-model-team/SKILL.md").exists())
        self.assertFalse((home / ".codex").exists(), "没要求就不往 Codex 里装")
        for _ in range(2):  # 可重复运行
            home, res = self.install("--codex")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(
            os.path.realpath(home / ".codex/skills/multi-model-team"), str((ROOT / "skill/multi-model-team").resolve())
        )
        self.assertIn("$multi-model-team", res.stdout)

    def test_shell_variables_are_not_glued_to_chinese_text(self):
        # macOS 自带的 bash 3.2 会把紧跟在变量名后面的中文标点当成变量名的一部分，输出丢字、乱码：要写成 ${x}
        for script in (ROOT / "scripts").glob("*.sh"):
            for n, line in enumerate(script.read_text().splitlines(), 1):
                self.assertNotRegex(line, r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", f"{script.name}:{n}")

    def test_does_not_overwrite_a_foreign_skill(self):
        mine = self.tmp / "home/.codex/skills/multi-model-team"
        mine.mkdir(parents=True)
        _, res = self.install("--codex")
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(mine.is_symlink())

    def test_missing_option_value_is_a_usage_error(self):
        _, res = self.install("--skills-dir")
        self.assertEqual(res.returncode, 2)
        self.assertIn("--skills-dir", res.stderr)


class SkillFilesTest(unittest.TestCase):
    def test_codex_only_runs_it_when_the_user_asks(self):
        skill = Path(ROOT) / "skill/multi-model-team"
        self.assertIn("allow_implicit_invocation: false", (skill / "agents/openai.yaml").read_text())
        text = (skill / "SKILL.md").read_text()
        self.assertIn("disable-model-invocation: true", text)
        self.assertIn("references/codex.md", text)
        self.assertTrue((skill / "references/codex.md").exists())


if __name__ == "__main__":
    unittest.main()
