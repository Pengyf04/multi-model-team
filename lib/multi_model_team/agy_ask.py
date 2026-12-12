"""agy-ask / role-ask：以只读顾问身份调用模型（默认 Gemini，经 Antigravity CLI `agy`）。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import common as c
from . import providers as pv

ROLES = ("ask", "plan", "copywriting")


def build_parser(prog: str = "agy-ask") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=prog,
        description="以只读顾问身份调用模型（默认 Gemini）。任务写 - 则从标准输入读取。",
    )
    p.add_argument("dir", help="让顾问阅读的项目目录")
    p.add_argument("task", help="任务内容，或 - 从标准输入读取")
    p.add_argument(
        "--role", choices=ROLES, default="ask", help="plan=独立出方案；copywriting=文案与交互顾问；ask=一般提问（默认）"
    )
    p.add_argument("--isolate", action="store_true", help="在临时副本里运行，原目录完全不暴露给顾问")
    p.add_argument("--resume", metavar="CONVERSATION_ID", help="续接之前的会话")
    pv.add_arguments(p)
    p.add_argument("--timeout", help="超时，如 15m（默认取配置）")
    p.add_argument("--run-dir", help="本次调用记录的存放目录（默认建在 runs_root 下）")
    p.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    return p


# Codex 没有专门的读文件工具，读代码要靠命令；只读沙箱保证它改不了东西。
CODEX_READ_NOTE = (
    "\n补充：你读文件要靠只读命令（cat、ls、rg 等；目录是 git 仓库时还可以用 git log、git diff），这类命令可以运行；"
    "仍然不能创建、修改、删除任何文件。\n"
)


def build_prompt(role: str, task: str, resume: bool, provider: str = "gemini") -> str:
    if resume:
        return task
    note = CODEX_READ_NOTE if provider == "codex" else ""
    return c.prompt_text("agy-ask/common.md") + note + "\n" + c.prompt_text(f"agy-ask/{role}.md") + "\n---\n\n" + task


def _inside(path: Path, root: Path) -> bool:
    """path 解析后是否在 root 里；循环链接等无法解析的路径一律当作不在。"""
    try:
        path.resolve().relative_to(root)
        return True
    except (ValueError, RuntimeError, OSError):
        return False


def copy_git_listed(src: Path, dst: Path, depth: int = 0, root: Path | None = None) -> None:
    """只复制 git 清单里的文件（已跟踪 + 未跟踪且未被忽略），被忽略的 .env 等不会进副本。
    已检出的子模块在清单里只是一个目录：进入子模块，按它自己的清单和忽略规则递归复制。

    清单里的路径可能经过指向仓库外的符号链接目录（索引还记着原路径）：这类路径一律跳过；
    末级是符号链接时，只保留指向仓库内的链接，免得副本里留下通往仓库外的入口。"""
    root = root or src.resolve()
    out = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=src, capture_output=True, check=True
    ).stdout.decode()
    for rel in filter(None, out.split("\0")):
        s = src / rel
        if not s.exists() and not s.is_symlink():
            continue
        if not _inside(s.parent, root):
            continue  # 上级目录经过符号链接通到了仓库外
        if s.is_symlink() and (os.path.isabs(os.readlink(s)) or not _inside(s, root)):
            continue  # 绝对链接（副本里仍指回原目录）或指向仓库外的链接
        d = dst / rel
        if s.is_dir() and not s.is_symlink():
            if depth < 8 and (s / ".git").exists():
                copy_git_listed(s, d, depth + 1, root)
            continue  # 未检出或非仓库的目录条目：不复制
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(s, d, follow_symlinks=False)


def drop_outside_links(src: Path, dst: Path) -> None:
    """删掉副本里的绝对链接（会指回原目录）和指向原目录以外的链接。"""
    root = src.resolve()
    for dirpath, dirnames, filenames in os.walk(dst):
        for name in dirnames + filenames:
            d = Path(dirpath) / name
            if d.is_symlink() and (os.path.isabs(os.readlink(d)) or not _inside(src / d.relative_to(dst), root)):
                d.unlink()


def copy_for_isolation(src: Path) -> tuple[Path, Path]:
    # resolve：macOS 的 /var 是 /private/var 的链接，统一成真实路径，回答里的路径才能准确换回原目录
    tmp_root = Path(tempfile.mkdtemp(prefix="agy-ask-")).resolve()
    dst = tmp_root / src.name
    try:
        if c.is_git_repo(src):
            copy_git_listed(src, dst)
            dst.mkdir(parents=True, exist_ok=True)
        else:
            shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(*c._SKIP_DIRS))
            drop_outside_links(src, dst)
    except BaseException:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise
    return tmp_root, dst


def main(argv: list[str] | None = None, prog: str = "agy-ask") -> int:
    args = build_parser(prog).parse_args(argv)
    try:
        c.refuse_codex_sandbox()
        cfg = c.load_config()
        section = cfg.get("agy_ask", {})
        choice = pv.resolve(section, args, "gemini", "ask")
        target = Path(args.dir).expanduser().resolve()
        if not target.is_dir():
            raise c.UsageError(f"目录不存在：{target}")
        if args.isolate and args.resume and choice.provider == "codex":
            # 续接会恢复旧会话的工作目录，读取限制就不再只指向这次的副本
            raise c.UsageError("Codex 不能同时用 --isolate 和 --resume：请去掉 --resume 重新提问，或换一类模型当顾问")
        if args.isolate and choice.provider == "gemini":
            pv.rule_path(target)  # 隔离时要写一条"禁止读原目录"的规则，路径写不进规则就不开工
        task = c.read_task(args.task)
        timeout = c.parse_duration(args.timeout or section.get("timeout", "15m"))
        grace = c.parse_duration(section.get("kill_grace", "60s"))
        run_dir = c.make_run_dir(cfg, prog, args.run_dir, target)
    except c.UsageError as e:
        print(f"{prog}：{e}")
        return c.EXIT_USAGE

    who = pv.LABELS[choice.provider]
    prompt = build_prompt(args.role, task, bool(args.resume), choice.provider)
    (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")

    tmp_root = None
    workdir = target
    if args.isolate:
        tmp_root, workdir = copy_for_isolation(target)

    # 检查顾问实际运行的目录：隔离模式下是副本，这样总指挥同时改原目录不会被误判。
    before = c.tree_fingerprint(workdir)
    try:
        out = pv.run(
            choice,
            "ask",
            cfg=cfg,
            cwd=workdir,
            prompt=prompt,
            timeout=timeout,
            run_dir=run_dir,
            resume=args.resume,
            grace=grace,
            isolated_from=target if args.isolate else None,
        )
        modified = c.tree_fingerprint(workdir) != before
    finally:
        if tmp_root:
            shutil.rmtree(tmp_root, ignore_errors=True)

    response = out.final
    if tmp_root:
        response = response.replace(str(workdir), str(target))
    (run_dir / "response.md").write_text(response, encoding="utf-8")

    error = None
    if out.timed_out:
        status, code = "TIMEOUT", c.EXIT_TIMEOUT
        error = f"超过 {timeout + grace} 秒未结束，已终止"
    elif not out.ok:
        status, code = "FAILED", c.EXIT_FAILED
        error = "；".join(str(x) for x in out.errors) or f"{who} 退出码 {out.returncode}"
    else:
        status, code = "SUCCESS", c.EXIT_OK
    if modified:
        status, code = "WORKSPACE_MODIFIED", c.EXIT_WORKSPACE_MODIFIED
        if args.isolate:
            error = f"{who} 在副本里改了文件，只读规则可能失效（副本已删除，原目录不受影响），请检查 CLI 版本和权限设置"
        else:
            error = (
                f"调用期间目录发生了变化：可能是 {who}，也可能是你自己同时在改。需要一边改文件一边调用时请加 --isolate"
            )
    warnings = [w for w in (pv.model_mismatch(choice, out), pv.denied_warning(out)) if w]

    stderr_tail = pv.stderr_tail(out)
    result = {
        "tool": prog,
        "status": status,
        "role": args.role,
        "provider": choice.provider,
        "model": choice.model,
        "effort": choice.effort,
        "speed": choice.speed,
        "actual_models": out.actual_models,
        "dir": str(target),
        "isolated": args.isolate,
        "conversation_id": out.session_id,
        "workspace_modified": modified,
        "duration_seconds": out.duration_seconds,
        "usage": out.usage,
        "warnings": warnings,
        "error": error,
        "stderr_tail": stderr_tail if status != "SUCCESS" else "",
        "response_file": str(run_dir / "response.md"),
        "run_dir": str(run_dir),
    }
    c.write_json(run_dir / "result.json", result)

    lines = [
        f"# {prog} 结果：{status}",
        "",
        f"- 角色：{args.role}　模型：{choice.describe()}　会话 ID：{result['conversation_id'] or '无'}",
        f"- 记录目录：{run_dir}",
    ]
    if error:
        lines.append(f"- ⚠️ {error}")
    lines += [f"- ⚠️ {w}" for w in warnings]
    lines += ["", f"## {who} 回答", "", response or "（无回答）"]
    if status != "SUCCESS" and stderr_tail.strip():
        lines += ["", "## 错误输出（末尾）", "", "```", stderr_tail.strip(), "```"]
    c.emit("\n".join(lines), result, args.json)
    return code
