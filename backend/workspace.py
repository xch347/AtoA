import asyncio
import os
import string
import subprocess
from threading import Timer
from pathlib import Path

from .process import SUBPROCESS_FLAGS


def validate_workspace(path: str) -> str:
    if not path.strip():
        return ""
    try:
        folder = Path(path.strip()).expanduser().resolve()
        if folder.is_dir():
            if len(str(folder)) > 500:
                raise ValueError("目录路径过长")
            return str(folder)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("项目目录路径无效或无法访问") from exc
    raise ValueError("项目目录不存在或不是文件夹")


def list_dirs(path: str = "") -> dict:
    current = validate_workspace(path)
    if not current:
        roots = [f"{letter}:\\" for letter in string.ascii_uppercase
                 if os.path.exists(f"{letter}:\\")] if os.name == "nt" else ["/"]
        return {"current": "", "parent": "", "dirs": [{"name": r, "path": r} for r in roots]}
    folder = Path(current)
    dirs = []
    try:
        for d in folder.iterdir():
            if d.name.casefold() in {".git", ".venv", "__pycache__", "node_modules"}:
                continue
            try:
                if d.is_dir() and os.access(d, os.R_OK):
                    dirs.append({"name": d.name, "path": str(d)})
            except OSError:
                continue
    except OSError as exc:
        raise ValueError("无法读取该目录") from exc
    dirs.sort(key=lambda d: d["name"].casefold())
    return {"current": current, "parent": str(folder.parent) if folder.parent != folder else "",
            "dirs": dirs[:200]}


def _git(path, *args):
    command = ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args]
    io = dict(cwd=path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        if args[0] != "diff":
            return subprocess.run(command, **io, timeout=3, check=True, **SUBPROCESS_FLAGS).stdout
        # Stop Git once the preview is full, even for very large patches.
        with subprocess.Popen(command, **io, **SUBPROCESS_FLAGS) as proc:
            timer = Timer(3, proc.kill)
            timer.start()
            try:
                data = proc.stdout.read(32 * 1024 + 1)
                if len(data) > 32 * 1024:
                    proc.kill()
                    return data
                return data if proc.wait() == 0 else None
            finally:
                timer.cancel()
    except (OSError, subprocess.SubprocessError):
        return None


def _inspect(path):
    info = dict(bound=bool(path), path=path, exists=False, name="", is_git=False,
                branch="", dirty_count=0, changes=[])
    if not path or not Path(path).is_dir():
        return info
    info.update(exists=True, name=Path(path).name or path)
    raw = _git(path, "status", "--porcelain=v1", "-b", "-z", "-uall", "--", ".")
    if not raw:
        return info
    # Porcelain paths are repository-relative even when only a subdirectory is bound.
    prefix = _git(path, "rev-parse", "--show-prefix")
    if prefix is None:
        return info
    prefix = prefix.rstrip(b"\r\n").decode("utf8", "replace")
    records = iter(raw.decode("utf8", "replace").split("\0"))
    branch = next(records)[3:].split("...", 1)[0]
    info.update(is_git=True, branch=branch.removeprefix("No commits yet on ").removeprefix("Initial commit on "))
    for record in records:
        if not record:
            continue
        status, name = record[:2].strip(), record[3:]
        if "R" in status or "C" in status:
            next(records, None)
        if name.startswith(prefix):
            info["dirty_count"] += 1
            if len(info["changes"]) < 50:
                info["changes"].append({"status": status, "path": name[len(prefix):]})
    return info


async def inspect_workspace(path: str) -> dict:
    return await asyncio.to_thread(_inspect, path)


def _diff(path, file_path):
    root = validate_workspace(path)
    if not root:
        raise ValueError("请先绑定项目目录")
    target = "."
    if file_path is not None:
        if not file_path or file_path.startswith("-") or Path(file_path).anchor or "\0" in file_path:
            raise ValueError("文件路径无效")
        file = Path(root) / file_path
        try:
            if not file.resolve().is_relative_to(root) or ".." in Path(file_path).parts:
                raise ValueError("文件必须位于项目目录内")
        except (RuntimeError, OSError) as exc:
            raise ValueError("文件路径无效") from exc
        target = file_path
        status = _git(root, "status", "--porcelain=v1", "-z", "-uall", "--", target)
        if status and status.startswith(b"?? ") and file.is_file() and not file.is_symlink():
            try:
                with file.open("rb") as stream:
                    return _preview(stream.read(30 * 1024 + 1), 30 * 1024)
            except OSError as exc:
                raise ValueError("无法读取文件") from exc

    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--relative"]
    data = _git(root, *args, "--", target)
    if data is None:
        raise ValueError("无法获取 Git 改动，请检查仓库或稍后重试")
    if not data:
        data = _git(root, *args, "--cached", "--", target) or b""
    return _preview(data, 32 * 1024)


def _preview(data, limit):
    text = "二进制文件，无法预览" if b"\0" in data else data[:limit].decode("utf8", "ignore")
    return {"diff": text, "truncated": len(data) > limit}


async def workspace_diff(path: str, file_path: str | None = None) -> dict:
    return await asyncio.to_thread(_diff, path, file_path)
