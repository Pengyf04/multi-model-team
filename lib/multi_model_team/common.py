"""三个包装脚本共用的工具：配置、运行目录、子进程、git。"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]

# 退出码约定（三个脚本一致）
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_WORKSPACE_MODIFIED = 3
EXIT_ESCALATE = 4
EXIT_BLOCKING = 5
EXIT_TIMEOUT = 124


def empty_tree(repo: Path) -> str:
    """git 的空 tree。它的 ID 随仓库的对象格式变（SHA-1 / SHA-256），不能写死。"""
    return subprocess.run(
        ["git", "hash-object", "-t", "tree", os.devnull], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


class UsageError(Exception):
    pass


def load_config() -> dict:
    path = Path(os.environ.get("MULTI_MODEL_TEAM_CONFIG", ROOT / "config" / "models.toml"))
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    paths = cfg.setdefault("paths", {})
    if "runs_root" in paths:
        paths["runs_root"] = os.path.expanduser(paths["runs_root"])
    for key in ("codex", "agy", "claude"):
        paths[key] = resolve_executable(paths.get(key), key)
    return cfg


def resolve_executable(configured: str | None, name: str) -> str:
    """配置里的路径能执行就用它；否则（没配、路径不存在、只写了命令名）回退到 PATH 里找同名命令。
    都找不到时原样返回配置值（或命令名），让后续调用报出清楚的“找不到”错误。"""
    if configured:
        expanded = os.path.expanduser(configured)
        if os.sep in expanded and os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        found = shutil.which(os.path.basename(expanded) or name)
        if found:
            return found
        return expanded
    return shutil.which(name) or name


def prompt_text(name: str) -> str:
    return (ROOT / "prompts" / name).read_text(encoding="utf-8")


def parse_duration(text: str) -> int:
    """'90s' / '15m' / '1h' / '300' -> 秒。"""
    m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", str(text))
    if not m:
        raise UsageError(f"无法识别的时长：{text}（示例：90s、15m、1h）")
    n, unit = int(m.group(1)), m.group(2) or "s"
    return n * {"s": 1, "m": 60, "h": 3600}[unit]


def read_task(arg: str) -> str:
    task = sys.stdin.read() if arg == "-" else arg
    if not task.strip():
        raise UsageError("任务内容为空")
    return task


def project_name(path: Path) -> str:
    """git 仓库（含工作台）取主仓库名，否则取目录名。"""
    res = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path, capture_output=True, text=True
    )
    base = Path(res.stdout.strip()).parent if res.returncode == 0 else path
    return re.sub(r"[^A-Za-z0-9._-]+", "-", base.name) or "project"


def make_run_dir(cfg: dict, kind: str, run_dir: str | None, target: Path) -> Path:
    if run_dir:
        path = Path(run_dir).expanduser().resolve()
    else:
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = Path(cfg["paths"]["runs_root"]) / f"{project_name(target)}-{stamp}-{kind}-{os.getpid()}"
    # 记录里有任务描述、命令输出和源码 diff：目录只允许本人访问，别的本机用户进不来。
    # 复用已有目录（--run-dir）时也收紧权限；不属于当前用户的目录（如共享目录）一律拒绝使用。
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise UsageError(f"记录目录不属于当前用户，拒绝写入（记录含任务和源码）：{path}")
    path.chmod(0o700)
    return path


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@dataclass
class RunResult:
    returncode: int | None  # None 表示超时被杀
    timed_out: bool


def run_logged(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int,
    stdout_path: Path,
    stderr_path: Path,
    stdin_text: str | None = None,
    env: dict | None = None,
) -> RunResult:
    """运行子进程，输出落盘；超时则杀掉整个进程组。stdin 不给内容时接 /dev/null，防止子进程等输入。"""
    with open(stdout_path, "wb") as out, open(stderr_path, "wb") as err:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=out,
            stderr=err,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        try:
            proc.communicate(input=stdin_text.encode("utf-8") if stdin_text is not None else None, timeout=timeout)
            return RunResult(proc.returncode, False)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            return RunResult(None, True)


# ---------- git ----------


def git(cwd: Path, *args: str, check: bool = True) -> str:
    # 文件名可以是任意字节：解不出来的写成 \xNN，不能让整条命令崩掉
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", errors="backslashreplace")
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{res.stderr.strip()}")
    return res.stdout


def redact_url(url: str) -> str:
    """去掉远端地址里的用户名和密码（令牌），用于日志、状态文件和终端显示。"""
    parts = urlsplit(url)
    if parts.scheme and "@" in parts.netloc:
        host = parts.netloc.rsplit("@", 1)[1]
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return url


# 取 diff 一律不走用户配置的外部 diff 工具、文本转换和着色：它们会让内容变样甚至消失
DIFF_PLAIN = ("--no-ext-diff", "--no-textconv", "--no-color")


# Codex 会话注入的变量里只留这两个：登录目录和公司网络的证书路径，都不是会话身份或密钥
CODEX_ENV_KEPT = {"CODEX_HOME", "CODEX_CA_CERTIFICATE"}


def child_env() -> dict:
    """给其他模型的 CLI 用的环境变量：去掉当前会话（Claude Code 或 Codex）注入的身份、会话、沙箱、密钥类变量。"""
    return {
        k: v
        for k, v in os.environ.items()
        if k in CODEX_ENV_KEPT or not k.startswith(("ANTHROPIC_", "CLAUDE", "CODEX_"))
    }


def codex_env() -> dict:
    """给 Codex CLI 用的环境变量：比 child_env 多带它自己的登录凭据（没有本地登录、只靠环境变量认证时要用）。"""
    return child_env() | {k: os.environ[k] for k in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN") if k in os.environ}


def refuse_codex_sandbox() -> None:
    """总指挥是 Codex 时，命令默认在它的沙箱里跑：不能联网、写不了记录目录、也开不了队员自己的沙箱。
    与其半路报出看不懂的底层错误，不如一开始就说清楚（沙箱外运行时没有这两个变量，2026-12-12 实测）。"""
    if os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED"):
        raise UsageError(
            "正运行在 Codex 的沙箱里，没有开工：沙箱里不能联网、写不了记录目录，也启动不了其他模型。"
            "请申请在沙箱外运行这条命令（由用户批准），不要改用别的方式绕过"
        )


def git_diff_all(path: Path, base: str | None, binary: bool = True) -> bytes:
    """工作区相对 base 的完整差异（原始字节），包括未跟踪（未被忽略）的新文件。

    用临时索引和临时对象目录：不动真正的暂存区，新文件的内容也不会写进仓库共享的对象库，
    现有对象库只作为读取来源。"""
    index = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    objects = git(path, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
    with tempfile.TemporaryDirectory() as d:
        tmp_index, tmp_objects = Path(d) / "index", Path(d) / "objects"
        tmp_objects.mkdir()
        if index.exists():
            shutil.copy(index, tmp_index)
        alternates = os.pathsep.join(x for x in (objects, os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES")) if x)
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(tmp_index),
            "GIT_OBJECT_DIRECTORY": str(tmp_objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": alternates,
        }
        subprocess.run(["git", "add", "-A"], cwd=path, env=env, check=True, capture_output=True)
        res = subprocess.run(
            # binary=False 是给人或模型读的：--text 让被标成二进制的文件也按文本列出内容
            ["git", "diff", "--cached", *DIFF_PLAIN, "--binary" if binary else "--text", base or empty_tree(path)],
            cwd=path,
            env=env,
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"取不到改动内容：{res.stderr.decode('utf-8', errors='replace').strip()}")
        return res.stdout


def is_git_repo(path: Path) -> bool:
    res = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=path, capture_output=True, text=True)
    return res.returncode == 0 and res.stdout.strip() == "true"


def git_head(path: Path) -> str | None:
    res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else None


def git_status_entries(path: Path) -> list[str]:
    return [line for line in git(path, "status", "--porcelain=v1", "-uall").splitlines() if line]


def git_changed_paths(path: Path, base: str | None) -> list[str]:
    """相对 base 改过的全部路径（已提交的、没提交的、新建的），原样不转义；改名算删旧加新。"""
    out = git(path, "status", "--porcelain=v1", "-z", "-uall", "--no-renames")
    paths = {entry[3:] for entry in out.split("\0") if entry}
    return sorted(paths | set(git_committed_paths(path, base)))


def git_committed_paths(path: Path, base: str | None) -> list[str]:
    """base 之后的提交改过的路径。"""
    if git_head(path) == base:
        return []
    out = git(path, "diff", "--name-only", "-z", "--no-renames", base or empty_tree(path), "HEAD")
    return [p for p in out.split("\0") if p]


def git_index(path: Path) -> dict[str, str]:
    """暂存区里每个路径对应的内容。"""
    entries = (e.partition("\t") for e in git(path, "ls-files", "-s", "-z").split("\0") if e)
    return {name: meta for meta, _, name in entries}


# ---------- 目录指纹：检测“只读”调用后目录有没有被改 ----------

_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".next", "dist", "build", ".cache"}
_MAX_FILES = 50000


def tree_fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            p = Path(dirpath) / name
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            h.update(f"{p.relative_to(root)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
            count += 1
            if count >= _MAX_FILES:
                return h.hexdigest()
    if (root / ".git").exists() and is_git_repo(root):
        h.update((git_head(root) or "").encode())
    return h.hexdigest()


def emit(report: str, result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(report.rstrip())
