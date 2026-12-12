"""组队：列出三类模型当前可选的型号（team-models），保存和读取每个角色的选择（team-config）。"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from . import common as c
from . import providers as pv

# 角色 -> (配置段, 默认类别, 中文名, 对应命令)
ROLES = {
    "ask": ("agy_ask", "gemini", "只读顾问", "role-ask"),
    "work": ("codex_worker", "codex", "写代码", "role-work"),
    "review": ("codex_review", "codex", "审查", "role-review"),
}
TOP = 6
LIST_TIMEOUT = 60
GEMINI_EFFORT = pv.GEMINI_EFFORT
POISON = "--team-config-failed"  # args 失败时输出它：万一被拼进命令行，role-* 会因为不认识这个参数而报错停下
CLAUDE_INIT = {"type": "control_request", "request_id": "models", "request": {"subtype": "initialize"}}
EXIT_NOT_SELECTED = 3


# ---------- 模型列表 ----------


def _capture(cmd: list[str], *, stdin: str | None = None, env: dict | None = None) -> str:
    try:
        res = subprocess.run(
            cmd,
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=LIST_TIMEOUT,
            env=env,
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"找不到命令：{cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"{LIST_TIMEOUT} 秒内没有返回") from e
    if res.returncode != 0 and not res.stdout.strip():
        tail = (res.stderr or "").strip().splitlines()[-1:] or [f"退出码 {res.returncode}"]
        raise RuntimeError(tail[0][:300])
    return res.stdout


def _sorted_efforts(efforts) -> list[str]:
    rank = {e: i for i, e in enumerate(pv.EFFORTS)}
    seen = list(dict.fromkeys(str(e) for e in efforts if e))
    return sorted(seen, key=lambda e: rank.get(e, len(rank)))


def parse_codex_models(text: str) -> list[dict]:
    """`codex debug models` 的输出：只留界面里列出来的型号，按它自己的排序。"""
    data = json.loads(text)
    items = data.get("models") if isinstance(data, dict) else data
    out = []
    for m in sorted(
        (
            x
            for x in items or []
            if isinstance(x, dict) and isinstance(x.get("slug"), str) and x["slug"] and x.get("visibility") == "list"
        ),
        key=lambda x: x.get("priority") if isinstance(x.get("priority"), (int, float)) else 10**9,
    ):
        levels = [x.get("effort") if isinstance(x, dict) else x for x in m.get("supported_reasoning_levels") or []]
        tiers = {t.get("id") if isinstance(t, dict) else t for t in m.get("service_tiers") or []}
        tiers |= {t.get("id") if isinstance(t, dict) else t for t in m.get("additional_speed_tiers") or []}
        speeds = ["standard"] + [name for name, tier in pv.SPEEDS.items() if tier and tier in tiers]
        out.append(
            {
                "id": m["slug"],
                "name": m.get("display_name") or m["slug"],
                "efforts": _sorted_efforts(levels),
                "default_effort": m.get("default_reasoning_level"),
                "speeds": speeds,
            }
        )
    return out


def split_gemini(model: str) -> tuple[str, str | None]:
    """gemini-4-neon-high -> (gemini-4-neon, high)；没有档位后缀的原样返回。"""
    m = GEMINI_EFFORT.search(model)
    return (model[: m.start()], m.group(1)) if m else (model, None)


def parse_gemini_models(text: str) -> list[dict]:
    """`agy models` 的输出：一行一个"型号<TAB>名称"。同一系列的不同档位合成一项；agy 里的 Claude 型号不算。"""
    series: dict[str, dict] = {}
    for line in text.splitlines():
        parts = line.strip().split("\t") if "\t" in line else line.strip().split(None, 1)
        if not parts or not parts[0].startswith("gemini-"):
            continue
        base, effort = split_gemini(parts[0])
        name = re.sub(r"\s*\([^)]*\)\s*$", "", parts[1]).strip() if len(parts) > 1 and effort else ""
        item = series.setdefault(base, {"id": base, "name": name or (parts[1].strip() if len(parts) > 1 else base)})
        item.setdefault("efforts", [])
        if effort:
            item["efforts"].append(effort)
    out = []
    for item in series.values():
        item["efforts"] = _sorted_efforts(item["efforts"])
        item["default_effort"] = "high" if "high" in item["efforts"] else (item["efforts"] or [None])[-1]
        item["speeds"] = []
        out.append(item)
    return out


def parse_claude_models(text: str) -> list[dict]:
    """终端版 Claude 握手响应里的型号列表（就是 /model 看到的那份）。指向同一型号的别名只留第一个。"""
    models = None
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "control_response":
            inner = (ev.get("response") or {}).get("response") or {}
            if isinstance(inner.get("models"), list):
                models = inner["models"]
                break
    if models is None:
        raise RuntimeError("claude 没有返回型号列表（可能没登录，或版本不支持）")
    out, seen = [], set()
    for m in models:
        if not isinstance(m, dict) or not m.get("value") or m["value"] == "default":
            continue
        resolved = m.get("resolvedModel") or m["value"]
        if resolved in seen:
            continue
        seen.add(resolved)
        efforts = _sorted_efforts(m.get("supportedEffortLevels") or [])
        out.append(
            {
                "id": m["value"],
                "name": m.get("displayName") or m["value"],
                "resolved": resolved,
                "efforts": efforts,
                "default_effort": "high" if "high" in efforts else None,
                "speeds": [],
            }
        )
    return out


def list_models(cfg: dict, provider: str) -> list[dict]:
    exe = pv.executable(cfg, provider)
    if provider == "codex":
        return parse_codex_models(_capture([exe, "debug", "models"], env=c.codex_env()))
    if provider == "gemini":
        return parse_gemini_models(_capture([exe, "models"], env=c.child_env()))
    cmd = [exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    cmd += ["--restricted", "--strict-mcp-config"]
    return parse_claude_models(_capture(cmd, stdin=json.dumps(CLAUDE_INIT) + "\n", env=pv.claude_env(cfg)))


def role_default(cfg: dict, role: str) -> dict:
    """配置里这个角色的默认选择。Gemini 的档位从模型名里拆出来，方便和列表对上。"""
    section_name, default_provider, _, _ = ROLES[role]
    section = cfg.get(section_name, {})
    provider = section.get("provider", default_provider)
    model, effort, speed = section.get("model"), section.get("effort"), section.get("speed")
    if provider == "gemini" and model:
        base, suffix = split_gemini(model)
        model, effort = base, effort or suffix
    return {"provider": provider, "model": model, "effort": effort, "speed": speed if provider == "codex" else None}


def collect(cfg: dict, only: list[str] | None = None, top: int = TOP) -> dict:
    result = {"top": top, "providers": {}, "defaults": {r: role_default(cfg, r) for r in ROLES}}
    for provider in only or pv.PROVIDERS:
        entry = {"label": pv.LABELS[provider], "available": True, "error": None, "models": [], "more": 0}
        try:
            models = list_models(cfg, provider)
            if not models:
                raise RuntimeError("列表是空的")
            entry["models"], entry["more"] = models[:top], max(0, len(models) - top)
            entry["all_ids"] = [m["id"] for m in models]
        except (RuntimeError, ValueError, OSError, TypeError, AttributeError, KeyError) as e:
            entry["available"], entry["error"] = False, str(e) or f"列表格式无法识别：{e!r}"
        result["providers"][provider] = entry
    notes = []
    for role, d in result["defaults"].items():
        entry = result["providers"].get(d["provider"])
        if not entry:
            continue
        if not entry["available"]:
            notes.append(f"{ROLES[role][2]}的默认类别 {entry['label']} 现在取不到型号列表：{entry['error']}")
        elif d["model"] not in entry["all_ids"]:
            notes.append(
                f"{ROLES[role][2]}的默认型号 {d['model']} 不在 {entry['label']} 当前的型号列表里，可能已下线或改名"
            )
        elif d["model"] not in [m["id"] for m in entry["models"]]:
            notes.append(f"{ROLES[role][2]}的默认型号 {d['model']} 仍可用，但已不在 {entry['label']} 的前 {top} 个里")
    result["notes"] = notes
    return result


def render_models(data: dict) -> str:
    speed_names = {"standard": "标准", "fast": "快速", "ultrafast": "超快"}
    lines = ["# 当前可选的模型", ""]
    for entry in data["providers"].values():
        lines.append(f"## {entry['label']}")
        lines.append("")
        if not entry["available"]:
            lines += [f"- ⚠️ 取不到型号列表：{entry['error']}", ""]
            continue
        for i, m in enumerate(entry["models"], 1):
            parts = [f"{i}. `{m['id']}`　{m['name']}"]
            if m["efforts"]:
                parts.append(f"档位：{' / '.join(m['efforts'])}")
            if m["speeds"]:
                parts.append(f"速度档：{' / '.join(speed_names.get(s, s) for s in m['speeds'])}")
            lines.append("　".join(parts))
        if entry["more"]:
            lines.append(f"（另有 {entry['more']} 个型号未列出）")
        lines.append("")
    lines += ["## 各角色的默认选择", ""]
    for role, d in data["defaults"].items():
        lines.append(f"- {ROLES[role][2]}：{describe(d)}")
    for note in data["notes"]:
        lines.append(f"- ⚠️ {note}")
    return "\n".join(lines)


def main_models(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="team-models",
        description="实时列出 Codex / Gemini / Claude 三类模型当前排在前面的型号，以及每个型号可选的档位和速度档。",
    )
    p.add_argument("--provider", action="append", choices=pv.PROVIDERS, help="只看某一类（可重复）")
    p.add_argument("--top", type=int, default=TOP, help=f"每类列几个（默认 {TOP}）")
    p.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    args = p.parse_args(argv)
    try:
        c.refuse_codex_sandbox()
        cfg = c.load_config()
    except c.UsageError as e:
        print(f"team-models：{e}")
        return c.EXIT_USAGE
    if args.top < 1:
        print("team-models：--top 至少是 1")
        return c.EXIT_USAGE
    data = collect(cfg, args.provider, args.top)
    c.emit(render_models(data), data, args.json)
    return c.EXIT_OK if any(e["available"] for e in data["providers"].values()) else c.EXIT_FAILED


# ---------- 选择的保存与读取 ----------


def describe(choice: dict | None) -> str:
    if not choice:
        return "不单独指派，由总指挥（当前会话模型）承担"
    return pv.Choice(choice["provider"], choice["model"], choice.get("effort"), choice.get("speed")).describe()


def parse_spec(cfg: dict, role: str, spec: str) -> dict | None:
    """default | none | 类别:型号[:档位[:速度档]]"""
    spec = spec.strip()
    if spec == "none":
        return None
    if spec == "default":
        return validate(role, role_default(cfg, role))
    parts = spec.split(":")
    if not 2 <= len(parts) <= 4:
        raise c.UsageError(f"{ROLES[role][2]}的选择写法不对：{spec}（应为 default、none 或 类别:型号[:档位[:速度档]]）")
    parts += [""] * (4 - len(parts))
    choice = {"provider": parts[0], "model": parts[1], "effort": parts[2] or None, "speed": parts[3] or None}
    choice = validate(role, choice)
    default = role_default(cfg, role)
    if not choice["effort"] and (choice["provider"], choice["model"]) == (default["provider"], default["model"]):
        choice["effort"] = default["effort"]  # 没写档位、型号又是默认的那个：记下实际会生效的档位，显示和实际一致
    return choice


def validate(role: str, choice) -> dict | None:
    name = ROLES[role][2]
    if choice is None:
        return None
    if not isinstance(choice, dict):
        raise c.UsageError(f"{name}的选择格式不对")
    provider, model = choice.get("provider"), choice.get("model")
    effort, speed = choice.get("effort") or None, choice.get("speed") or None
    if speed is not None and not isinstance(speed, str):
        raise c.UsageError(f"{name}的速度档写法不对：{speed!r}")
    if provider not in pv.PROVIDERS:
        raise c.UsageError(f"{name}的类别无法识别：{provider}（可选 {' / '.join(pv.PROVIDERS)}）")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]*", model):
        raise c.UsageError(f"{name}的型号写法不对：{model!r}")
    if effort is not None and not (isinstance(effort, str) and re.fullmatch(r"[a-z]+", effort)):
        raise c.UsageError(f"{name}的档位写法不对：{effort!r}")
    if speed is not None and speed not in pv.SPEEDS:
        raise c.UsageError(f"{name}的速度档无法识别：{speed}（可选 {' / '.join(pv.SPEEDS)}）")
    if speed not in (None, "standard") and provider != "codex":
        raise c.UsageError(f"速度档只有 Codex 支持，{name}选的是 {pv.LABELS[provider]}，不能设速度档 {speed}")
    if provider == "gemini" and effort:
        model = split_gemini(model)[0]  # 档位单独记，型号只留系列名
    return {"provider": provider, "model": model, "effort": effort, "speed": speed if provider == "codex" else None}


def runs_root(cfg: dict) -> Path:
    return Path(cfg["paths"]["runs_root"]).expanduser().resolve()


def state_file(cfg: dict) -> Path:
    return Path(cfg["paths"]["runs_root"]).expanduser().parent / "last-team.json"


def check_save_target(cfg: dict, target: Path, allow_last: bool = True) -> None:
    """组队只许存成「上次的选择」或记录目录里的 team.json。
    这条命令会在沙箱外运行，不能让它换个参数就覆盖别处的文件；所在目录会被收紧权限，也要一起查。"""
    real, last, root = target.resolve(), state_file(cfg), runs_root(cfg)
    in_records = real.name == "team.json" and all(p.is_relative_to(root) for p in (real, target.parent.resolve()))
    is_last = allow_last and real == last.parent.resolve() / last.name  # 只有主保存目标可以是「上次的选择」
    if not in_records and not is_last:
        raise c.UsageError(f"组队只能存成记录目录（{root}）里的 team.json，没有保存：{target}")


def load_team(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise c.UsageError(f"还没有保存过选择：{path}") from e
    except (OSError, json.JSONDecodeError) as e:
        raise c.UsageError(f"读不了保存的选择（{path}）：{e}") from e
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict) or set(roles) != set(ROLES):
        raise c.UsageError(f"保存的选择格式不对（要有 {' / '.join(ROLES)} 三个角色）：{path}")
    return {**data, "roles": {r: validate(r, roles.get(r)) for r in ROLES}}


def fingerprint(roles: dict) -> str:
    """一份组队的指纹：展示给用户看的是哪一份，确认后保存的就必须是哪一份。"""
    return hashlib.sha256(json.dumps(roles, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def role_args(choice: dict) -> list[str]:
    """把一个角色的选择翻译成 role-* 命令的参数。"""
    args = ["--provider", choice["provider"], "--model", choice["model"]]
    effort = choice.get("effort")
    if not effort and choice["provider"] == "gemini":
        # 档位只写在型号末尾时也要明说，否则角色命令会补上配置里的档位，把型号末尾那段换掉
        effort = split_gemini(choice["model"])[1]
    if effort:
        args += ["--effort", effort]
    if choice["provider"] == "codex":
        args += ["--speed", choice.get("speed") or "standard"]
    return args


def render_team(team: dict, title: str = "本次组队") -> str:
    lines = [f"# {title}", "", "- 总指挥：当前会话模型（固定）"]
    for role, (_, _, name, command) in ROLES.items():
        choice = team["roles"].get(role)
        lines.append(
            f"- {name}：{describe(choice)}" + (f"　→ `{command} {' '.join(role_args(choice))}`" if choice else "")
        )
    lines.append("- 调用角色命令时加 `--team-file <这份 team.json>`，不用手写型号")
    if team.get("saved_at"):
        lines.append(f"- 保存时间：{team['saved_at']}")
    return "\n".join(lines)


def probe(cfg: dict, team: dict, timeout: int) -> dict:
    """用每个角色选定的模型和参数各发一句最短的话，确认真的调得通。会消耗极少量额度。"""
    results = {}
    with tempfile.TemporaryDirectory() as d:
        for role, choice in team["roles"].items():
            if not choice:
                continue
            key = json.dumps(choice, sort_keys=True)
            same = next((r for r in results.values() if r["key"] == key), None)
            if same:  # 两个角色选了同一组，不重复探测
                results[role] = dict(same)
                continue
            run_dir = Path(d) / role
            run_dir.mkdir()
            # Codex 只肯在 git 仓库里干活：给它一个空仓库
            subprocess.run(["git", "init", "-q"], cwd=run_dir, capture_output=True)
            ch = pv.Choice(choice["provider"], choice["model"], choice.get("effort"), choice.get("speed"))
            try:
                out = pv.run(
                    ch, "ask", cfg=cfg, cwd=run_dir, prompt="只回复两个字母：ok", timeout=timeout, run_dir=run_dir
                )
                ok = out.ok and bool(out.final.strip())
                if out.timed_out:
                    error = f"{timeout} 秒内没有回应"
                elif ok:
                    error = None
                else:
                    detail = "；".join(str(x) for x in out.errors) or pv.stderr_tail(out).strip()[-300:]
                    error = detail or f"退出码 {out.returncode}"
                warning = pv.model_mismatch(ch, out)
            except (OSError, RuntimeError, c.UsageError) as e:
                ok, error, warning = False, str(e), None
            results[role] = {"key": key, "ok": ok, "error": error, "warning": warning, "choice": choice}
    for r in results.values():
        r.pop("key")
    return results


def main_config(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="team-config", description="保存、读取本次任务每个角色用哪个模型和参数。")
    sub = p.add_subparsers(dest="cmd", required=True)
    spec_help = "default（用配置里的默认）、none（不指派，由总指挥承担）或 类别:型号[:档位[:速度档]]"

    def add_file(sp):
        sp.add_argument("--file", help="读写这个文件（默认是「上次的选择」）")
        sp.add_argument("--json", action="store_true", help="只输出 JSON 结果")

    sp = sub.add_parser("defaults", help="显示配置里各角色的默认选择")
    sp.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    sub.add_parser("runs-root", help="输出记录目录的位置（配置里的 runs_root），各任务的记录都建在它下面")
    sp = sub.add_parser("save", help="保存本次选择（同时记为「上次的选择」）")
    for role, (_, _, name, _) in ROLES.items():
        sp.add_argument(f"--{role}", metavar="SPEC", help=f"{name}：{spec_help}（不写等于 default）")
    sp.add_argument("--reuse-last", action="store_true", help="以「上次的选择」为底，只改这次写明的角色")
    sp.add_argument(
        "--expect-last",
        metavar="指纹",
        help="和 --reuse-last 一起用（必填）：给用户看过的那份「上次的选择」的指纹（team-config show 会给出）",
    )
    sp.add_argument(
        "--base-file",
        metavar="team.json",
        help="以这份已保存的组队为底，只改这次写明的角色（任务中途换某个角色的模型时，用本次任务自己的 team.json）",
    )
    sp.add_argument("--run-dir", help="另存一份 team.json 到这个任务记录目录")
    add_file(sp)
    add_file(sub.add_parser("show", help="显示保存的选择"))
    sp = sub.add_parser("args", help="输出某个角色对应的 role-* 命令参数（每行一个）；该角色没指派时退出码为 3")
    sp.add_argument("role", choices=list(ROLES))
    sp.add_argument("--file", help="读这个文件（默认是「上次的选择」）")
    sp = sub.add_parser("probe", help="用选定的模型各发一句最短的话，确认调得通（消耗极少量额度）")
    sp.add_argument("--timeout", default="3m", help="每个模型最多等多久（默认 3m）")
    add_file(sp)
    args = p.parse_args(argv)

    try:
        if args.cmd in ("save", "probe"):
            c.refuse_codex_sandbox()
        cfg = c.load_config()
        if args.cmd == "runs-root":
            print(runs_root(cfg))
            return c.EXIT_OK
        path = Path(args.file).expanduser() if getattr(args, "file", None) else state_file(cfg)
        if args.cmd == "defaults":
            team = {"roles": {r: validate(r, role_default(cfg, r)) for r in ROLES}}
            c.emit(render_team(team, "配置里的默认组队"), team, args.json)
            return c.EXIT_OK
        if args.cmd == "save":
            if args.reuse_last and args.base_file:
                raise c.UsageError("--reuse-last 和 --base-file 只能用一个")
            if args.reuse_last and not args.expect_last:
                raise c.UsageError(
                    "--reuse-last 要同时给 --expect-last <指纹>（先运行 team-config show，把那份给用户确认）"
                )
            kept = None  # 没写明的角色沿用哪一份；None 表示用配置里的默认
            if args.base_file:  # 本次任务自己的文件，不是共用的那份，不需要指纹
                kept = load_team(Path(args.base_file).expanduser())["roles"]
            elif args.reuse_last:
                kept = load_team(state_file(cfg))["roles"]
                if args.expect_last != fingerprint(kept):
                    # 「上次的选择」是所有任务共用的：用户确认期间别的任务可能保存了新阵容
                    raise c.UsageError(
                        "「上次的选择」在确认之后变了（可能是另一个任务刚保存了新的组队），没有保存。"
                        "请重新运行 team-config show，把现在这份给用户看过、确认后再保存"
                    )
            roles = {}
            for r in ROLES:
                spec = getattr(args, r)
                roles[r] = kept[r] if kept is not None and spec is None else parse_spec(cfg, r, spec or "default")
            team = {"saved_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "roles": roles}
            targets = [path]
            check_save_target(cfg, path)
            if args.run_dir:
                check_save_target(
                    cfg, Path(args.run_dir).expanduser() / "team.json", allow_last=False
                )  # 建目录、改权限之前就要查
                targets.append(c.make_run_dir(cfg, "team", args.run_dir, Path.cwd()) / "team.json")
            for target in targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                c.write_json(target, team)
            team["files"] = [str(t) for t in targets]
            c.emit(render_team(team) + "".join(f"\n- 已保存：{t}" for t in targets), team, args.json)
            return c.EXIT_OK
        team = load_team(path)
        if args.cmd == "show":
            team["fingerprint"] = fingerprint(team["roles"])
            c.emit(render_team(team, "保存的组队") + f"\n- 指纹：{team['fingerprint']}", team, args.json)
            return c.EXIT_OK
        if args.cmd == "args":
            choice = team["roles"][args.role]
            if not choice:
                print(POISON)
                print(f"team-config：{ROLES[args.role][2]}没有单独指派，由总指挥承担", file=sys.stderr)
                return EXIT_NOT_SELECTED
            print("\n".join(role_args(choice)))
            return c.EXIT_OK
        results = probe(cfg, team, c.parse_duration(args.timeout))
        lines = ["# 模型可用性探测", ""]
        for role, r in results.items():
            mark = "✅ 可用" if r["ok"] else f"❌ 调不通：{r['error']}"
            lines.append(f"- {ROLES[role][2]}（{describe(r['choice'])}）：{mark}")
            if r["warning"]:
                lines.append(f"  - ⚠️ {r['warning']}")
        if not results:
            lines.append("- 没有单独指派的角色，不需要探测")
        ok = all(r["ok"] for r in results.values())
        c.emit("\n".join(lines), {"ok": ok, "roles": results}, args.json)
        return c.EXIT_OK if ok else c.EXIT_FAILED
    except (c.UsageError, TypeError, AttributeError) as e:
        if args.cmd == "args":
            print(POISON)
        print(f"team-config：{e}", file=sys.stderr if args.cmd == "args" else sys.stdout)
        return c.EXIT_USAGE
