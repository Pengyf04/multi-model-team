"""codex-worker / role-work：在 git 工作树里让模型（默认 Codex）在沙箱里写代码。"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import common as c
from . import providers as pv

RESUME_NOTE = "（继续之前的任务，规则不变。完成后按同样的四段结构汇报。）\n\n"


def build_parser(prog: str = "codex-worker") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="在 git 工作树里让模型干活（默认 Codex；只能写该工作树、不能联网）。任务写 - 则从标准输入读取。",
    )
    p.add_argument("worktree", help="干活用的 git 工作树")
    p.add_argument("task", help="任务内容，或 - 从标准输入读取")
    p.add_argument("--resume", metavar="THREAD_ID", help="续接之前的会话，追加任务")
    p.add_argument(
        "--allow-dirty",
        action="store_true",
        help="允许在有未提交改动的工作树上开始（默认要求干净，便于区分模型的改动）",
    )
    pv.add_arguments(p)
    p.add_argument("--timeout", help="超时，如 60m（默认取配置）")
    p.add_argument("--run-dir", help="本次调用记录的存放目录（默认建在 runs_root 下）")
    p.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    return p


def changed_keys(before: dict, after: dict) -> set:
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def main(argv: list[str] | None = None, prog: str = "codex-worker") -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        c.refuse_codex_sandbox()
        cfg = c.load_config()
        section = cfg.get("codex_worker", {})
        choice = pv.resolve(section, args, "codex", "work")
        wt = Path(args.worktree).expanduser().resolve()
        if not wt.is_dir() or not c.is_git_repo(wt):
            raise c.UsageError(f"不是 git 工作树：{wt}")
        if choice.provider != "codex":
            pv.rule_path(wt)  # 路径写不进权限规则就不开工
        if not args.resume and not args.allow_dirty and c.git_status_entries(wt):
            raise c.UsageError("工作树有未提交的改动。请先提交或暂存，或加 --allow-dirty")
        task = c.read_task(args.task)
        timeout = c.parse_duration(args.timeout or section.get("timeout", "60m"))
        run_dir = c.make_run_dir(cfg, prog, args.run_dir, wt)
    except c.UsageError as e:
        print(f"{prog}：{e}")
        return c.EXIT_USAGE

    who = pv.LABELS[choice.provider]
    prompt = (RESUME_NOTE + task) if args.resume else (c.prompt_text("codex-worker.md") + task)
    (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")

    head_before = c.git_head(wt)
    diff_before = c.git_diff_all(wt, head_before)  # 工作树原本就有改动时（--allow-dirty），靠它判断这次有没有新改动
    settings_before, index_before = pv.settings_snapshot(wt), c.git_index(wt)
    out = pv.run(choice, "work", cfg=cfg, cwd=wt, prompt=prompt, timeout=timeout, run_dir=run_dir, resume=args.resume)

    head_after = c.git_head(wt)
    changes = c.git_status_entries(wt)
    diff = c.git_diff_all(wt, head_before)  # 含模型新建但没暂存的文件
    (run_dir / "diff.patch").write_bytes(diff)  # 按原始字节保存：新文件可能不是 UTF-8
    final = out.final
    (run_dir / "last-message.md").write_text(final, encoding="utf-8")

    warnings = []
    if head_after != head_before:
        warnings.append(f"{who} 改动了提交历史（HEAD {head_before} → {head_after}），按规则它不该提交")
    if out.commands is None:
        warnings.append(f"{who} 的 CLI 不提供执行过的命令清单：它汇报里的测试或验证无法核对，必须自己跑一遍")
        if diff == diff_before and head_after == head_before:
            warnings.append(
                f"{who} 没有留下任何改动：它被权限规则拦住时会悄悄中止却仍报告成功"
                "（比如想联网或写工作目录以外的地方），请核对任务是否真的做了"
            )
    else:
        if not out.commands:
            warnings.append(f"{who} 没有执行任何命令：它汇报里提到的测试或验证都没有真正运行")
        failed = [x["command"] for x in out.commands if x["exit_code"] not in (0, None)]
        if failed:
            warnings.append(f"有 {len(failed)} 条命令以非零退出码结束，请核对汇报是否如实")
    warnings += [w for w in (pv.model_mismatch(choice, out), pv.denied_warning(out)) if w]

    # 只有这次动过的才算失败；开工前就有的设置改动（上一轮留下的、用户自己的）单独提醒
    touched = changed_keys(settings_before, pv.settings_snapshot(wt)) | changed_keys(index_before, c.git_index(wt))
    protected = pv.protected_paths([*touched, *c.git_committed_paths(wt, head_before)])
    earlier = [p for p in pv.protected_paths(c.git_changed_paths(wt, head_before)) if p not in protected]

    if out.timed_out:
        status, code, error = "TIMEOUT", c.EXIT_TIMEOUT, f"超过 {timeout} 秒未结束，已终止"
    elif not out.ok:
        status, code = "FAILED", c.EXIT_FAILED
        error = "；".join(str(x) for x in out.errors) or f"{who} 退出码 {out.returncode}"
    elif protected:
        status, code = "FAILED", c.EXIT_FAILED
        error = "改动里有不许写代码角色碰的文件，不能合并"
    else:
        status, code, error = "DONE", c.EXIT_OK, None
    if protected:
        warnings.append(
            f"改动涉及 git 或各家工具的设置目录：{'、'.join(protected)}。"
            "这些设置能让工具自动运行程序，请先在工作台里撤掉再收货"
        )

    if earlier:
        warnings.append(f"开工前就有没提交的设置改动：{'、'.join(earlier)}。这次没动它们，收货前请确认是不是该留")

    stderr_tail = pv.stderr_tail(out)
    commands = out.commands or []
    result = {
        "tool": prog,
        "status": status,
        "provider": choice.provider,
        "model": choice.model,
        "effort": choice.effort,
        "speed": choice.speed,
        "actual_models": out.actual_models,
        "worktree": str(wt),
        "thread_id": out.session_id,
        "changed_files": changes,
        "protected_files": protected,
        "commands": commands,
        "commands_known": out.commands is not None,
        "usage": out.usage,
        "warnings": warnings,
        "error": error,
        "stderr_tail": stderr_tail if status != "DONE" else "",
        "diff_file": str(run_dir / "diff.patch"),
        "run_dir": str(run_dir),
    }
    c.write_json(run_dir / "result.json", result)

    lines = [
        f"# {prog} 结果：{status}",
        "",
        f"- 模型：{choice.describe()}　会话 ID：{result['thread_id'] or '无'}",
        f"- 工作树：{wt}",
        f"- 完整 diff：{run_dir / 'diff.patch'}　记录目录：{run_dir}",
    ]
    if error:
        lines.append(f"- ⚠️ {error}")
    for w in warnings:
        lines.append(f"- ⚠️ {w}")
    lines += ["", "## 改动文件（git status）", ""]
    lines += [f"- `{x}`" for x in changes] or ["- （无改动）"]
    lines += ["", f"## {who} 实际执行的命令", ""]
    if out.commands is None:
        lines.append("- （这家 CLI 不提供）")
    else:
        lines += [f"- [{x['exit_code']}] `{x['command']}`" for x in commands] or ["- （无）"]
    lines += ["", f"## {who} 的汇报（未经核实，以上面的事实为准）", "", final.strip() or "（无）"]
    if status != "DONE" and stderr_tail.strip():
        lines += ["", "## 错误输出（末尾）", "", "```", stderr_tail.strip(), "```"]
    c.emit("\n".join(lines), result, args.json)
    return code
