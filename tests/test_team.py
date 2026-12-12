"""组队：实时型号列表（team-models）与选择的保存、读取、探测（team-config）。"""

import json
import sys
import unittest
from pathlib import Path

from test_wrappers import ROOT, Base

sys.path.insert(0, str(ROOT / "lib"))
from multi_model_team import team  # noqa: E402

PASS_JSON = json.dumps({"summary": "没问题", "findings": []})


class TeamModelsTest(Base):
    def test_lists_top_models_per_provider(self):
        code, r, res = self.run_bin("team-models")
        self.assertEqual(code, 0, res.stdout + res.stderr)
        codex = r["providers"]["codex"]
        self.assertEqual(
            [m["id"] for m in codex["models"]], [f"gpt-{i}" for i in range(1, 7)], "按排序取前 6，隐藏的不算"
        )
        self.assertEqual(codex["more"], 2)
        self.assertEqual(codex["models"][0]["efforts"], ["low", "high", "xhigh"], "档位按从低到高排")
        self.assertEqual(codex["models"][0]["speeds"], ["standard", "fast", "ultrafast"])
        self.assertEqual(codex["models"][1]["speeds"], ["standard", "fast"], "不支持超快的型号不列超快")
        gemini = r["providers"]["gemini"]["models"]
        self.assertEqual([m["id"] for m in gemini], ["gemini-4-neon", "gemini-4-carbon", "gemini-pro-orchestrator"])
        self.assertEqual(gemini[0]["efforts"], ["low", "high", "xhigh"], "同一系列的档位合成一项")
        self.assertEqual((gemini[0]["name"], gemini[2]["efforts"]), ("Gemini 4 Neon", []))
        claude = r["providers"]["claude"]["models"]
        self.assertEqual([m["id"] for m in claude], ["opus", "sonnet"], "default 只是别名，不重复列")
        self.assertEqual((claude[0]["efforts"], claude[1]["efforts"]), (["low", "medium", "high"], []))

    def test_claude_listing_uses_its_own_login_and_no_prompt(self):
        self.run_bin("team-models", "--provider", "claude", env={"ANTHROPIC_API_KEY": "sk-x"})
        call = self.calls()[0]
        self.assertIsNone(call["env"]["ANTHROPIC_API_KEY"])
        self.assertEqual(call["env"]["CLAUDE_CONFIG_DIR"], str(self.tmp / "claude-config"))
        self.assertIn("--restricted", call["argv"])
        self.assertEqual(json.loads(call["stdin"])["type"], "control_request", "只握手取列表，不发任何对话")

    def test_one_provider_down_does_not_hide_the_others(self):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace("fake_agy", "no_such_agy"))
        code, r, res = self.run_bin("team-models")
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertFalse(r["providers"]["gemini"]["available"])
        self.assertTrue(r["providers"]["codex"]["available"])
        self.assertTrue(any("只读顾问" in n and "取不到" in n for n in r["notes"]), "默认模型不可用要明说")

    def test_all_down_is_failure_and_default_missing_is_noted(self):
        code, r, _ = self.run_bin("team-models", env={"FAKE_MODELS_FAIL": "1"})
        self.assertEqual(code, 1)
        self.assertIn("not logged in", r["providers"]["codex"]["error"])
        _, r, _ = self.run_bin("team-models", "--provider", "codex")
        self.assertTrue(any("gpt-test" in n and "不在" in n for n in r["notes"]), "默认型号不在列表里要提醒")

    def test_garbage_listing_is_reported_not_crash(self):
        code, r, res = self.run_bin("team-models", "--provider", "codex", env={"FAKE_CODEX_MODELS": "oops"})
        self.assertEqual(code, 1, res.stdout + res.stderr)
        self.assertFalse(r["providers"]["codex"]["available"])

    def test_unexpected_shapes_are_reported_per_provider(self):
        for payload in ("5", '{"models": 5}', '{"models": [{"slug": 5, "visibility": "list"}]}'):
            code, r, res = self.run_bin("team-models", env={"FAKE_CODEX_MODELS": payload})
            self.assertEqual(code, 0, payload + res.stdout + res.stderr)
            self.assertFalse(r["providers"]["codex"]["available"], payload)
            self.assertTrue(r["providers"]["claude"]["available"], "一家的列表坏了，不能连累另外两家")
        bad = '{"models": [{"slug": "m", "visibility": "list", "supported_reasoning_levels": 5}]}'
        _, r, _ = self.run_bin("team-models", env={"FAKE_CODEX_MODELS": bad})
        self.assertFalse(r["providers"]["codex"]["available"])

    def test_default_outside_top_is_not_called_missing(self):
        cfg = Path(self.env["MULTI_MODEL_TEAM_CONFIG"])
        cfg.write_text(cfg.read_text().replace('model = "gpt-test"', 'model = "gpt-7"'))
        _, r, _ = self.run_bin("team-models", "--provider", "codex", "--top", "2")
        self.assertEqual(len(r["providers"]["codex"]["models"]), 2)
        self.assertTrue(any("gpt-7 仍可用" in n for n in r["notes"]))

    def test_text_report(self):
        import subprocess

        from test_wrappers import BIN

        res = subprocess.run([str(BIN / "team-models")], env=self.env, capture_output=True, text=True)
        self.assertIn("速度档：标准 / 快速 / 超快", res.stdout)
        self.assertIn("各角色的默认选择", res.stdout)


class TeamConfigTest(Base):
    def setUp(self):
        super().setUp()
        self.last = self.tmp / "last-team.json"  # runs_root 的上一级

    def config(self, *args, env=None):
        import subprocess

        from test_wrappers import BIN

        return subprocess.run(
            [str(BIN / "team-config"), *args], env={**self.env, **(env or {})}, capture_output=True, text=True
        )

    def test_save_show_and_args(self):
        res = self.config(
            "save", "--ask", "claude:sonnet:high", "--work", "codex:gpt-1:xhigh:ultrafast", "--review", "none", "--json"
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        saved = json.loads(self.last.read_text())
        self.assertEqual(
            saved["roles"]["ask"], {"provider": "claude", "model": "sonnet", "effort": "high", "speed": None}
        )
        self.assertIsNone(saved["roles"]["review"])
        shown = self.config("show").stdout
        self.assertIn("审查：不单独指派，由总指挥", shown)
        self.assertIn("role-work --provider codex --model gpt-1 --effort xhigh --speed ultrafast", shown)
        self.assertEqual(
            self.config("args", "work").stdout.split(),
            ["--provider", "codex", "--model", "gpt-1", "--effort", "xhigh", "--speed", "ultrafast"],
        )
        res = self.config("args", "review")
        self.assertEqual((res.returncode, res.stdout.strip()), (3, team.POISON), "没指派的角色只给出会让命令报错的记号")

    def test_saved_args_drive_the_role_command(self):
        self.config("save", "--ask", "gemini:gemini-4-neon-low:xhigh", "--work", "codex:gpt-1")
        self.assertEqual(json.loads(self.last.read_text())["roles"]["ask"]["model"], "gemini-4-neon", "档位单独记")
        code, r, res = self.run_bin("role-ask", str(self.repo), "问题", *self.config("args", "ask").stdout.split())
        self.assertEqual(code, 0, res.stdout + res.stderr)
        self.assertEqual(self.calls()[0]["argv"][self.calls()[0]["argv"].index("--model") + 1], "gemini-4-neon-xhigh")
        code, r, res = self.run_bin("role-work", str(self.repo), "任务", *self.config("args", "work").stdout.split())
        self.assertEqual((code, r["model"], r["speed"]), (0, "gpt-1", "standard"), res.stdout + res.stderr)
        self.assertFalse([a for a in self.calls()[1]["argv"] if "service_tier" in a], "没选速度档就是标准，不沿用配置")

    def test_defaults_and_run_dir_copy(self):
        res = self.config("save", "--run-dir", str(self.runs / "task"), "--json")
        team_file = self.runs / "task" / "team.json"
        self.assertEqual(json.loads(team_file.read_text())["roles"], json.loads(self.last.read_text())["roles"])
        roles = json.loads(res.stdout)["roles"]
        self.assertEqual((roles["ask"]["provider"], roles["work"]["model"]), ("gemini", "gpt-test"))
        self.assertEqual(json.loads(self.config("defaults", "--json").stdout)["roles"], roles)

    def test_bad_choices_are_refused(self):
        for bad in (
            "gemini:gemini-4-neon:high:fast",
            "gpt:x",
            "codex",
            "codex:a b",
            "codex:m:HIGH!",
            "codex:m:high:warp",
        ):
            res = self.config("save", "--work", bad)
            self.assertEqual(res.returncode, 2, bad + res.stdout)
        self.assertFalse(self.last.exists(), "写错了就什么都不保存")
        self.assertEqual(self.config("show").returncode, 2)
        self.last.write_text(json.dumps({"roles": {"work": {"provider": "codex", "model": "m; rm -rf /"}}}))
        self.assertEqual(self.config("args", "work").returncode, 2, "被改坏的存档不能变成命令参数")

    def test_damaged_file_never_yields_usable_args(self):
        ok = {"provider": "codex", "model": "m", "effort": None, "speed": None}
        for roles in (
            {"ask": ok, "work": ok},  # 缺一个角色
            {"ask": ok, "work": {**ok, "speed": ["fast"]}, "review": ok},  # 速度档不是文字
            "oops",
        ):
            self.last.write_text(json.dumps({"roles": roles}))
            res = self.config("args", "work")
            self.assertEqual((res.returncode, res.stdout.strip()), (2, team.POISON), roles)

    def test_reuse_last_and_effective_effort(self):
        self.config("save", "--ask", "claude:sonnet:high", "--work", "codex:gpt-test", "--review", "none")
        saved = json.loads(self.last.read_text())["roles"]
        self.assertEqual(saved["work"]["effort"], "xhigh", "没写档位又是默认型号：记下实际会生效的档位")
        shown = json.loads(self.config("show", "--json").stdout)["fingerprint"]
        self.assertIn(shown, self.config("show").stdout)
        reuse = ["save", "--reuse-last", "--review", "codex:gpt-1:low", "--run-dir", str(self.runs / "t2")]
        self.assertEqual(self.config(*reuse).returncode, 2, "沿用上次必须说明给用户看过的是哪一份")
        self.assertEqual(self.config(*reuse, "--expect-last", shown).returncode, 0)
        again = json.loads((self.runs / "t2" / "team.json").read_text())["roles"]
        self.assertEqual((again["ask"], again["work"]), (saved["ask"], saved["work"]))
        self.assertEqual(again["review"]["model"], "gpt-1")
        self.last.unlink()
        self.assertEqual(
            self.config("save", "--reuse-last", "--expect-last", shown).returncode, 2, "没有上次的记录就明说"
        )

    def test_reuse_last_refuses_a_lineup_the_user_did_not_see(self):
        # 推送审查挡回：用户确认「沿用上次」期间，另一个任务保存了新阵容，不能把那份悄悄存成本次的
        self.config("save", "--ask", "gemini:gemini-4-neon:high", "--work", "none", "--review", "none")
        shown = json.loads(self.config("show", "--json").stdout)["fingerprint"]
        self.config("save", "--ask", "claude:sonnet:high", "--work", "none", "--review", "none")  # 另一个任务
        res = self.config("save", "--reuse-last", "--expect-last", shown, "--run-dir", str(self.runs / "t3"))
        self.assertEqual(res.returncode, 2, res.stdout)
        self.assertIn("变了", res.stdout)
        self.assertFalse((self.runs / "t3" / "team.json").exists(), "没确认过的阵容不能落到本次任务里")

    def test_base_file_switches_one_role_of_this_task_without_the_shared_record(self):
        # 推送审查挡回：审查者看不了这份改动、换成 Codex 时，以本次任务的 team.json 为底，不读共用的那份
        mine = ["--ask", "gemini:gemini-4-neon:high", "--work", "none", "--review", "claude:sonnet:high"]
        self.config("save", *mine, "--run-dir", str(self.runs / "t4"))
        self.config("save", "--ask", "claude:sonnet:high", "--work", "codex:gpt-1", "--review", "none")  # 另一个任务
        file = self.runs / "t4" / "team.json"
        res = self.config(
            "save", "--base-file", str(file), "--review", "codex:gpt-1:high", "--run-dir", str(file.parent)
        )
        self.assertEqual(res.returncode, 0, res.stdout)
        roles = json.loads(file.read_text())["roles"]
        self.assertEqual(
            (roles["ask"]["provider"], roles["work"], roles["review"]["provider"]), ("gemini", None, "codex")
        )
        code, r, out = self.run_bin(
            "role-review", str(self.repo), "--all", "--team-file", str(file), env={"FAKE_REVIEW_JSON": PASS_JSON}
        )
        self.assertEqual((code, r["provider"], r["model"]), (0, "codex", "gpt-1"), out.stdout + out.stderr)
        bad = self.config("save", "--base-file", str(file), "--reuse-last")
        self.assertEqual(bad.returncode, 2)

    def test_args_keep_an_effort_that_only_lives_in_the_gemini_model_name(self):
        choice = {"provider": "gemini", "model": "gemini-4-neon-low", "effort": None}
        self.assertEqual(team.role_args(choice)[-2:], ["--effort", "low"], "否则角色命令会补上配置里的档位")

    def test_probe_reports_each_role(self):
        self.config(
            "save", "--ask", "claude:sonnet", "--work", "codex:gpt-1:low:fast", "--review", "codex:gpt-1:low:fast"
        )
        res = self.config("probe", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        out = json.loads(res.stdout)
        self.assertTrue(out["ok"] and all(r["ok"] for r in out["roles"].values()))
        self.assertEqual(len(self.calls()), 2, "两个角色选了同一组就只探测一次")
        self.assertIn('sandbox_mode="read-only"', self.calls()[1]["argv"], "探测一律只读")
        res = self.config("probe", "--json", env={"FAKE_CLAUDE_ERROR": "1"})
        out = json.loads(res.stdout)
        self.assertEqual((res.returncode, out["roles"]["ask"]["ok"], out["roles"]["work"]["ok"]), (1, False, True))


class ParserUnitTest(unittest.TestCase):
    def test_split_gemini(self):
        self.assertEqual(team.split_gemini("gemini-4-neon-xhigh"), ("gemini-4-neon", "xhigh"))
        self.assertEqual(team.split_gemini("gemini-pro-orchestrator"), ("gemini-pro-orchestrator", None))

    def test_claude_without_model_list_is_error(self):
        with self.assertRaises(RuntimeError):
            team.parse_claude_models('{"type": "result"}\nnot json')


if __name__ == "__main__":
    unittest.main()
