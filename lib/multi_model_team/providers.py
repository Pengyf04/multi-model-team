"""模型适配层：把"角色 + 模型 + 参数"翻译成 Codex / Gemini（agy）/ Claude 三家 CLI 的调用，并把输出整理成同一种结果。

角色决定权限，和用哪家模型无关：
- ask    只读顾问：不能写文件、不能执行命令
- work   写代码：只能写工作目录（工作台），不能联网
- review 审查：只读，按固定格式（schema）输出
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import common as c

PROVIDERS = ("codex", "gemini", "claude")
LABELS = {"codex": "Codex", "gemini": "Gemini", "claude": "Claude"}
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")

# 速度档只有 Codex 有：写法 -> service_tier 的值（None 表示不传，即标准档）
SPEEDS = {"standard": None, "fast": "priority", "ultrafast": "ultrafast"}

GEMINI_EFFORT = re.compile(r"-(low|medium|high|xhigh|max)$")  # Gemini 的档位写在型号末尾
GEMINI_READONLY = {"useG1Credits": False, "permissions": {"deny": ["write_file(*)", "command(*)"]}}
CLAUDE_READ_TOOLS = "Read Grep Glob"
# 写代码角色不许改的目录：git 内部文件，以及各家工具的项目设置和项目 skill（Codex 从 .agents 读 skill）。
# 子目录里的同名目录也会被读取，所以任意层级都算。用命令写不一定拦得住（各家沙箱只保证根目录那几处），
# 由 role-work 事后再查一遍改动
PROTECTED_DIRS = (".git", ".claude", ".codex", ".agents", ".gemini")
PROTECTED_GLOBS = tuple(f"{prefix}{d}/**" for d in PROTECTED_DIRS for prefix in ("", "**/"))


def _content_digest(path: Path) -> str:
    """文件的内容指纹；目录则把里面全部文件算在一起（不再跟进里面的链接，免得绕圈）。"""
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted([*filenames, *(d for d in dirnames if os.path.islink(os.path.join(dirpath, d)))]):
            p = Path(dirpath) / name
            h.update(os.fsencode(p.relative_to(path)) + b"\0")
            if p.is_symlink():
                h.update(os.fsencode(os.readlink(p)) + b"\0")
            if p.is_file():
                h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def settings_snapshot(root: Path) -> dict[str, str]:
    """工作台里各层设置目录的内容指纹。包括被 git 忽略的（不进 diff，但工具照样会读），
    符号链接连指向的内容一起算：只改链接指向的文件，设置同样变了。"""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.casefold() != ".git"]
        here = Path(dirpath)
        inside = bool(protected_paths([here.relative_to(root).as_posix()]))
        for name in [*filenames, *(d for d in dirnames if (here / d).is_symlink())]:
            p = here / name
            if not inside and name.casefold() not in PROTECTED_DIRS[1:]:
                continue
            try:
                if p.is_symlink():
                    mark = f"-> {os.readlink(p)} {_content_digest(p)}"
                elif p.is_file():
                    mark = hashlib.sha256(p.read_bytes()).hexdigest()
                else:
                    mark = "special"
            except OSError as e:
                mark = f"unreadable {e.errno}"
            rel = os.fsencode(p.relative_to(root).as_posix()).decode("utf-8", errors="backslashreplace")
            snap[rel] = mark
    return snap


def protected_paths(paths: list[str]) -> list[str]:
    """挑出落在受保护目录里的改动。不分大小写：macOS 上 .Codex 和 .codex 是同一个目录。"""
    return sorted({p for p in paths if any(part.casefold() in PROTECTED_DIRS for part in p.split("/"))})


CLAUDE_SANDBOX = {
    "sandbox": {
        "enabled": True,
        "failIfUnavailable": True,  # 沙箱起不来就报错，不能退回到无沙箱执行
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "network": {"allowedDomains": []},
    }
}
# 隔离副本里的 Codex 顾问：只能读副本和系统运行必需的路径，读不到原目录和用户主目录。
# 普通的 read-only 沙箱只禁写，全盘都能读，副本挡不住它按绝对路径去读原目录。
CODEX_ISOLATED = [
    "-c",
    'default_permissions="mmt_isolated"',
    "-c",
    'permissions.mmt_isolated.filesystem={":minimal"="read",":workspace_roots"={"."="read"}}',
]
# 路径里出现这些字符时，权限规则会被截断或当成通配符
RULE_UNSAFE = set("()[]{}*?!,")


@dataclass
class Choice:
    """一个角色这次用哪家的哪个模型、什么参数。"""

    provider: str
    model: str
    effort: str | None = None
    speed: str | None = None

    def describe(self) -> str:
        parts = [x for x in (self.effort, speed_label(self.speed)) if x]
        return f"{LABELS[self.provider]} {self.model}" + (f"（{'，'.join(parts)}）" if parts else "")


@dataclass
class Outcome:
    ok: bool
    returncode: int | None
    timed_out: bool
    final: str = ""
    session_id: str | None = None
    commands: list | None = None  # None：这家 CLI 不提供执行过的命令清单
    usage: dict | None = None
    errors: list = field(default_factory=list)
    actual_models: list = field(default_factory=list)
    structured: dict | None = None
    duration_seconds: float | None = None
    stderr_path: Path | None = None
    denied: list = field(default_factory=list)  # 被权限规则拒绝的工具（只有 Claude 会报告）


def speed_label(speed: str | None) -> str | None:
    return {"standard": "标准", "fast": "快速", "ultrafast": "超快"}.get(speed or "")


def add_arguments(p, with_effort: bool = True) -> None:
    p.add_argument("--provider", choices=PROVIDERS, help="用哪家模型（默认取配置）")
    p.add_argument("--model", help="覆盖配置里的模型名")
    if with_effort:
        p.add_argument("--effort", help=f"推理档位，如 {' / '.join(EFFORTS[:5])}（默认取配置）")
    p.add_argument(
        "--speed", choices=tuple(SPEEDS), help="速度档，只有 Codex 支持：standard 标准 / fast 快速 / ultrafast 超快"
    )
    p.add_argument(
        "--team-file",
        metavar="TEAM_JSON",
        help="从 team-config 保存的组队文件里取本角色的模型和参数（不能和上面几个参数同时用）；该角色没指派时拒绝运行",
    )


def resolve(section: dict, args, default_provider: str, role: str | None = None) -> Choice:
    """命令行参数优先，其次取配置。换了模型类别就必须同时给出模型名，配置里那家的档位也不沿用。

    给了 --team-file 时只认组队文件：读不了、或本角色没指派，都拒绝运行，绝不退回配置里的默认模型。"""
    if getattr(args, "team_file", None):
        if args.provider or args.model or getattr(args, "effort", None) or args.speed:
            raise c.UsageError("--team-file 不能和 --provider / --model / --effort / --speed 同时用")
        from . import team  # 放在这里引入，避免两个模块互相依赖

        chosen = team.load_team(Path(args.team_file).expanduser())["roles"][role]
        if not chosen:
            raise c.UsageError(f"{team.ROLES[role][2]}这个角色本次没有指派，这部分工作由总指挥自己做，不要调用本命令")
        return Choice(chosen["provider"], chosen["model"], chosen.get("effort"), chosen.get("speed") or "standard")
    configured = section.get("provider", default_provider)
    if configured not in PROVIDERS:
        raise c.UsageError(f"配置里的 provider 写错了：{configured}（可选 {' / '.join(PROVIDERS)}）")
    provider = args.provider or configured
    same = provider == configured
    model = args.model or (section.get("model") if same else None)
    if not model:
        raise c.UsageError(f"换用 {LABELS[provider]} 时必须用 --model 指定模型名")
    effort = getattr(args, "effort", None) or (section.get("effort") if same else None)
    speed = args.speed or (section.get("speed") if same else None)
    if speed and speed not in SPEEDS:
        raise c.UsageError(f"无法识别的速度档：{speed}（可选 {' / '.join(SPEEDS)}）")
    if speed and speed != "standard" and provider != "codex":
        raise c.UsageError(f"速度档只有 Codex 支持，{LABELS[provider]} 不能设速度档 {speed}")
    return Choice(provider, model, effort, speed)


def gemini_model(model: str, effort: str | None) -> str:
    """Gemini 的档位写在模型名末尾：给了 effort 就替换或补上这一段。"""
    if not effort:
        return model
    return f"{GEMINI_EFFORT.sub('', model)}-{effort}"


def rule_path(cwd: Path) -> str:
    """写进权限规则的工作目录路径；含特殊字符时规则会失效或放宽，直接拒绝。"""
    text = str(cwd)
    bad = sorted(RULE_UNSAFE & set(text))
    if bad:
        raise c.UsageError(f"工作目录路径含有 {' '.join(bad)}，无法为它写出可靠的权限规则，请换一个目录名：{text}")
    return text


def executable(cfg: dict, provider: str) -> str:
    key = {"codex": "codex", "gemini": "agy", "claude": "claude"}[provider]
    return cfg["paths"][key]


# ---------- 命令 ----------


def codex_command(
    exe: str,
    role: str,
    choice: Choice,
    last_path: Path,
    resume: str | None = None,
    schema: Path | None = None,
    isolated: bool = False,
) -> list[str]:
    # 不用 `codex exec review`：它不支持自定义要求与范围参数同时使用，也会忽略 --output-schema。
    cmd = [exe, "exec"]
    if resume:
        cmd.append("resume")
    cmd += ["--ignore-user-config", "-m", choice.model]
    if choice.effort:
        cmd += ["-c", f'model_reasoning_effort="{choice.effort}"']
    if role == "work":
        cmd += ["-c", 'sandbox_mode="workspace-write"', "-c", "sandbox_workspace_write.network_access=false"]
    elif isolated:
        cmd += CODEX_ISOLATED  # 和 sandbox_mode 不能同时给
    else:
        cmd += ["-c", 'sandbox_mode="read-only"']
    if role == "ask":
        cmd.append("--skip-git-repo-check")  # 顾问可能在不带 .git 的隔离副本里读代码
    cmd += ["-c", 'approval_policy="never"']
    tier = SPEEDS.get(choice.speed or "standard")
    if tier:
        cmd += ["-c", f'service_tier="{tier}"']
    cmd += ["--json", "-o", str(last_path)]
    if schema:
        cmd += ["--output-schema", str(schema)]
    if resume:
        cmd.append(resume)
    cmd.append("-")  # 任务从标准输入传入
    return cmd


def gemini_command(
    exe: str,
    role: str,
    choice: Choice,
    cwd: Path,
    timeout: int,
    resume: str | None = None,
    schema: Path | None = None,
    isolated_from: Path | None = None,
) -> list[str]:
    if role == "work":
        # 写文件只放行工作目录；命令在 agy 的沙箱里执行（实测不能联网、写不到工作目录外）
        root = rule_path(cwd)
        settings = {
            "useG1Credits": False,
            "permissions": {
                "allow": [f"write_file({root}/**)", "command(*)"],
                # 不许动 git 内部文件（含推送关卡的钩子）和各家工具的项目设置。
                # 要写目录本身：2026-12-12 实测（agy 1.5.29），带 /** 的禁写规则不生效，写目录名会连里面的文件一起拦；
                # 子目录里的同名目录没有通配写法能拦，靠 role-work 事后检查改动
                # 命令这一路由 agy 的沙箱把关：2026-12-06 实测，主仓库和链接工作台里
                # 用命令写 .git/**、改 git config、改名或删除 .git 都被拒绝（operation not permitted）
                "deny": [f"write_file({root}/{d})" for d in PROTECTED_DIRS],
            },
        }
    elif isolated_from is not None:
        # 隔离副本：agy 的读文件工具不限路径，按绝对路径能读到原目录（2026-12-06 实测），这里明确禁掉。
        # deny 优先于 allow，所以写不成"只许读副本"的白名单，只能点名禁止原目录；命令本来就全禁。
        origin = rule_path(isolated_from)
        deny = [*GEMINI_READONLY["permissions"]["deny"], f"read_file({origin}/**)", f"read_file({origin})"]
        settings = {**GEMINI_READONLY, "permissions": {"deny": deny}}
    else:
        settings = GEMINI_READONLY
    # 任务内容走标准输入（见 gemini_stdin），不放进进程参数：同一台机器上的其他账号看得到进程参数
    cmd = [
        exe,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        gemini_model(choice.model, choice.effort),
        "--settings",
        json.dumps(settings),
        "--sandbox",
        "--disable-slash-commands",
        "--print-timeout",
        f"{timeout}s",
    ]
    if role == "work":
        cmd += ["--mode", "accept-edits"]
    if schema:
        cmd += ["--json-schema", str(schema)]
    if resume:
        cmd += ["--conversation", resume]
    return cmd


def gemini_stdin(prompt: str) -> str:
    """agy 的 stream-json 输入：每行一条消息，标准输入关闭后跑完这一轮就退出。"""
    return json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n"


def parse_gemini_stream(raw: str) -> tuple[dict, list]:
    """从 agy 的事件流里取最终结果；启动阶段就出错时它只打印一个不带 event 的对象，也认。"""
    data, seen = {}, False
    for line in raw.splitlines():
        ev = _as_dict(line)
        if ev is None:
            continue
        seen = True
        if ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            data = ev["result"]
        elif "event" not in ev and "status" in ev:
            data = ev
    errors = []
    if raw.strip() and not data:
        errors.append("agy 没有给出最终结果" if seen else "agy 输出不是合法 JSON")
    return data, errors


def codex_isolation_error(exe: str, cwd: Path, env: dict, original: Path) -> str | None:
    """隔离模式开工前的自检（不调用模型）：用同一份权限配置在 Codex 的沙箱里跑几条命令，
    确认沙箱能跑命令、读不到副本以外的文件、也列不出原目录。确认不了就返回原因，调用方不许开工。

    `codex sandbox` 没有 --ignore-user-config，会叠加用户自己的 Codex 配置；配置冲突时自检失败、不开工。"""
    token = secrets.token_hex(8)
    outside = Path(tempfile.mkdtemp(prefix="mmt-canary-"))
    try:
        canary = outside / "canary.txt"
        canary.write_text(token, encoding="utf-8")

        def probe(*command: str):
            return subprocess.run(
                [exe, "sandbox", *CODEX_ISOLATED, "--", *command],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,
                stdin=subprocess.DEVNULL,
            )

        try:
            alive = probe("/bin/echo", token)
            leak = probe("/bin/cat", str(canary))
            listing = probe("/bin/ls", "-a", str(original))
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"无法确认读取隔离是否生效（{e}）"
        if alive.returncode != 0 or token not in alive.stdout:
            return f"这个版本的 Codex 跑不了带读取限制的沙箱（{(alive.stderr or alive.stdout).strip()[-300:]}）"
        if leak.returncode == 0 or token in leak.stdout:
            return "读取限制没有生效：副本以外的文件仍然读得到"
        if listing.returncode == 0:
            return "读取限制没有生效：原目录仍然读得到"
        return None
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def claude_command(
    exe: str, role: str, choice: Choice, cwd: Path, resume: str | None = None, schema: Path | None = None
) -> list[str]:
    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--model", choice.model]
    if choice.effort:
        cmd += ["--effort", choice.effort]
    # --restricted：不读用户/项目/本地设置（目标项目的 .claude/settings.json 放宽不了权限），
    # 文件工具只能碰工作目录，去掉联网和执行类工具；--strict-mcp-config：不加载任何 MCP 服务。
    # dontAsk：没明确放行的操作一律拒绝，不会停下来等人批准。
    cmd += ["--restricted", "--strict-mcp-config", "--permission-mode", "dontAsk"]
    if role == "work":
        # 开头的 // 表示绝对路径：写文件只放行工作目录；命令强制在沙箱里跑，不能联网
        root = rule_path(cwd)
        cmd += ["--tools", f"{CLAUDE_READ_TOOLS} Edit Write Bash"]
        cmd += ["--allowedTools", f"{CLAUDE_READ_TOOLS} Bash Edit(/{root}/**) Write(/{root}/**)"]
        protected = " ".join(f"{t}(/{root}/{g})" for g in PROTECTED_GLOBS for t in ("Edit", "Write"))
        cmd += ["--disallowedTools", protected, "--settings", json.dumps(CLAUDE_SANDBOX)]
    else:
        cmd += ["--tools", CLAUDE_READ_TOOLS, "--allowedTools", CLAUDE_READ_TOOLS]
        cmd += ["--disallowedTools", "Bash Edit Write NotebookEdit WebFetch WebSearch"]
    if schema:
        cmd += ["--json-schema", schema.read_text(encoding="utf-8")]
    if resume:
        cmd += ["--resume", resume]
    return cmd


def claude_env(cfg: dict) -> dict:
    """终端版 Claude 用自己的登录：去掉会把它引到别处的环境变量，按配置指定它的配置目录。"""
    section = cfg.get("claude", {})
    # 当前会话注入的 ANTHROPIC_* / CLAUDE* 变量（密钥、网关、会话身份、档位）会把它引到别处，全部不带；
    # 连继承来的 CLAUDE_CONFIG_DIR 也去掉，只认配置里写的那个
    env = c.child_env()
    if section.get("config_dir"):
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(section["config_dir"])
    return env


# ---------- 输出解析 ----------


def parse_codex_events(path: Path) -> dict:
    info = {"thread_id": None, "commands": [], "messages": [], "usage": None, "errors": []}
    if not path.exists():
        return info
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "thread.started":
            info["thread_id"] = ev.get("thread_id")
        elif t == "item.completed":
            item = ev.get("item", {})
            if item.get("type") == "command_execution":
                info["commands"].append({"command": item.get("command"), "exit_code": item.get("exit_code")})
            elif item.get("type") == "agent_message":
                info["messages"].append(item.get("text", ""))
        elif t == "turn.completed":
            info["usage"] = ev.get("usage")
        elif t in ("turn.failed", "error"):
            err = ev.get("error") or ev.get("message") or ev
            info["errors"].append(err.get("message") if isinstance(err, dict) else str(err))
    return info


def parse_claude_stream(path: Path) -> dict:
    info = {"session_id": None, "commands": [], "result": None}
    if not path.exists():
        return info
    pending = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        info["session_id"] = ev.get("session_id") or info["session_id"]
        message = ev.get("message")  # system 事件里它是一段文字，不是对象
        content = message.get("content") if isinstance(message, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if ev.get("type") == "assistant":
            for b in blocks:
                if b.get("type") == "tool_use" and b.get("name") == "Bash":
                    entry = {"command": (b.get("input") or {}).get("command"), "exit_code": None}
                    pending[b.get("id")] = entry
                    info["commands"].append(entry)
        elif ev.get("type") == "user":
            for b in blocks:
                if b.get("type") == "tool_result" and b.get("tool_use_id") in pending:
                    # Claude 不给出退出码：只能区分成功（0）与失败（1）
                    pending[b["tool_use_id"]]["exit_code"] = 1 if b.get("is_error") else 0
        elif ev.get("type") == "result":
            info["result"] = ev
    return info


def _as_dict(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


# ---------- 运行 ----------


def run(
    choice: Choice,
    role: str,
    *,
    cfg: dict,
    cwd: Path,
    prompt: str,
    timeout: int,
    run_dir: Path,
    resume: str | None = None,
    schema: Path | None = None,
    grace: int = 0,
    isolated_from: Path | None = None,
) -> Outcome:
    """isolated_from：cwd 是它的隔离副本，这个原目录不能暴露给模型（只读顾问的 --isolate）。"""
    exe = executable(cfg, choice.provider)
    if choice.provider == "codex":
        isolated = isolated_from is not None
        if isolated and resume:
            # 续接会恢复旧会话的工作目录和工作区根，读取白名单就不再只指向这个副本，而自检只测了新副本
            return Outcome(
                ok=False,
                returncode=None,
                timed_out=False,
                errors=["Codex 在隔离副本里不能续接会话（续接会恢复旧会话的工作目录，隔离保证不了），没有开工"],
            )
        if isolated:
            problem = codex_isolation_error(exe, cwd, c.codex_env(), isolated_from)
            if problem:
                return Outcome(
                    ok=False,
                    returncode=None,
                    timed_out=False,
                    errors=[f"Codex 没能建立隔离，没有开工：{problem}。请换一类模型当顾问，或升级 Codex"],
                )
        last_path = run_dir / ("last-message.json" if schema else "last-message.md")
        last_path.unlink(missing_ok=True)  # 复用记录目录时，旧的结论不能被当成本轮结果
        events, stderr = run_dir / "events.jsonl", run_dir / "codex.stderr.txt"
        res = c.run_logged(
            codex_command(exe, role, choice, last_path, resume, schema, isolated),
            cwd=cwd,
            timeout=timeout,
            stdout_path=events,
            stderr_path=stderr,
            stdin_text=prompt,
            env=c.codex_env(),
        )
        ev = parse_codex_events(events)
        if last_path.exists():
            final = last_path.read_text(encoding="utf-8")
        else:
            final = ev["messages"][-1] if ev["messages"] and not schema else ""
        return Outcome(
            ok=res.returncode == 0 and not ev["errors"],
            returncode=res.returncode,
            timed_out=res.timed_out,
            final=final,
            session_id=ev["thread_id"] or resume,
            commands=ev["commands"],
            usage=ev["usage"],
            errors=ev["errors"],
            stderr_path=stderr,
        )

    if choice.provider == "gemini":
        stdout, stderr = run_dir / "agy.stdout.jsonl", run_dir / "agy.stderr.txt"
        res = c.run_logged(
            gemini_command(exe, role, choice, cwd, timeout, resume, schema, isolated_from),
            cwd=cwd,
            timeout=timeout + grace,
            stdout_path=stdout,
            stderr_path=stderr,
            stdin_text=gemini_stdin(prompt),
            env=c.child_env(),
        )
        data, errors = parse_gemini_stream(stdout.read_text(encoding="utf-8", errors="replace"))
        if data.get("error"):
            errors.append(str(data["error"]))
        structured = data.get("structured_output")
        return Outcome(
            ok=data.get("status") == "SUCCESS" and res.returncode == 0,
            returncode=res.returncode,
            timed_out=res.timed_out,
            final=data.get("response", "") or "",
            session_id=data.get("conversation_id") or resume,
            commands=None,
            usage=data.get("usage"),
            errors=errors,
            structured=structured if isinstance(structured, dict) else None,
            duration_seconds=data.get("duration_seconds"),
            stderr_path=stderr,
        )

    stream, stderr = run_dir / "claude.stream.jsonl", run_dir / "claude.stderr.txt"
    res = c.run_logged(
        claude_command(exe, role, choice, cwd, resume, schema),
        cwd=cwd,
        timeout=timeout,
        stdout_path=stream,
        stderr_path=stderr,
        stdin_text=prompt,
        env=claude_env(cfg),
    )
    info = parse_claude_stream(stream)
    result = info["result"] or {}
    errors = []
    if not info["result"]:
        errors.append("claude 没有给出最终结果")
    elif result.get("is_error") or result.get("subtype") != "success":
        errors.append(str(result.get("result") or result.get("subtype") or "claude 报告出错"))
    denied = sorted({str(d.get("tool_name")) for d in result.get("permission_denials") or [] if isinstance(d, dict)})
    structured = result.get("structured_output")
    duration = result.get("duration_ms")
    return Outcome(
        ok=bool(info["result"]) and not errors and res.returncode == 0,
        denied=denied,
        returncode=res.returncode,
        timed_out=res.timed_out,
        final=str(result.get("result") or ""),
        session_id=info["session_id"] or resume,
        commands=info["commands"],
        usage=result.get("usage"),
        errors=errors,
        actual_models=sorted((result.get("modelUsage") or {}).keys()),
        structured=structured if isinstance(structured, dict) else None,
        duration_seconds=duration / 1000 if isinstance(duration, (int, float)) else None,
        stderr_path=stderr,
    )


def model_mismatch(choice: Choice, outcome: Outcome) -> str | None:
    """实际跑的模型和指定的对不上时给出提醒（只有能报告实际模型的 CLI 才检查）。"""
    if not outcome.actual_models:
        return None
    want = re.sub(r"\[[^\]]*\]$", "", choice.model.lower())  # sonnet[1m] 这类写法：方括号里是选项，不是型号
    if want == "default" or any(want in m.lower() for m in outcome.actual_models):
        return None
    return f"指定的模型是 {choice.model}，实际使用的是 {'、'.join(outcome.actual_models)}"


def denied_warning(outcome: Outcome) -> str | None:
    if not outcome.denied:
        return None
    # 只覆盖工具级的拒绝；命令在沙箱里被拒（写不进去、连不上网）不会出现在这里，要看命令的退出码
    return f"有操作被权限规则拒绝（{'、'.join(outcome.denied)}），任务可能没做完，请核对"


def stderr_tail(outcome: Outcome, limit: int = 1500) -> str:
    p = outcome.stderr_path
    return p.read_text(encoding="utf-8", errors="replace")[-limit:] if p and p.exists() else ""
