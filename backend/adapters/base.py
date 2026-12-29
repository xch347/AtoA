import asyncio
import json
import os
import re
import shutil
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..models import BinaryStatus
from ..process import SUBPROCESS_FLAGS


@dataclass
class AdapterEvent:
    text: str = ""  # Current snapshot, including previously received deltas.
    activity: str = ""


@dataclass
class TurnResult:
    text: str = ""
    session_id: str | None = None
    usage: dict = field(default_factory=dict)
    activities: list[dict] = field(default_factory=list)


Emit = Callable[[AdapterEvent], Awaitable[None]]


def group_line(m):
    quote = f"（回复 #{m['reply_to_id']}）" if m.get("reply_to_id") else ""
    return f"[#{m['id']} {m['sender_name']}]: {quote}{m['content']}"


async def kill_tree(proc: asyncio.subprocess.Process):
    if proc.returncode is not None:
        return
    if os.name == "nt":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill.exe", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, **SUBPROCESS_FLAGS)
            await killer.wait()
        except OSError:
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    await proc.wait()


class AgentAdapter(ABC):
    process: asyncio.subprocess.Process | None = None

    @abstractmethod
    async def turn(self, agent: dict, prompt: str, cwd: Path, emit: Emit) -> TurnResult:
        ...

    async def list_models(self, cwd: Path) -> dict:
        return {"models": [], "efforts": []}


class CLI(AgentAdapter):
    name: str
    install = "请安装官方 CLI 并登录，或设置可执行文件路径。"

    def resolve(self, custom: str = "") -> str:
        names = [self.name + ext for ext in (".exe", ".cmd", "")]
        for name in ([custom] if custom else names):
            path = shutil.which(name)
            if path and not path.lower().endswith(".ps1"):
                if os.name != "nt" or Path(path).suffix.lower() in (".exe", ".cmd"):
                    return str(Path(path).absolute())
        raise RuntimeError(f"未找到 {self.name}。{self.install}")

    async def detect(self, cwd: Path) -> BinaryStatus:
        path = ""
        try:
            path = self.resolve()
            proc = await asyncio.create_subprocess_exec(
                path, "--version", cwd=cwd, stdin=-3, stdout=-1, stderr=-1, **SUBPROCESS_FLAGS)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), 5)
            finally:
                await kill_tree(proc)
            version = (out or err).decode("utf8", "replace").strip()[:200]
            return BinaryStatus(available=proc.returncode == 0, path=path, version=version)
        except (OSError, RuntimeError, TimeoutError) as exc:
            return BinaryStatus(available=False, path=path, error=str(exc) or "检测超时")

    @abstractmethod
    def command(self, exe: str, agent: dict, prompt: str, cwd: Path,
                permission: str | None = None) -> tuple[list[str], str]:
        ...

    @abstractmethod
    def parse(self, event: dict, result: TurnResult):
        ...

    def extra_env(self, agent: dict) -> dict[str, str]:
        return {}

    async def turn(self, agent, prompt, cwd, emit):
        exe = self.resolve(agent["cli_path"])
        args, stdin = self.command(exe, agent, prompt, cwd, agent.get("effective_permission", "chat"))
        if exe.lower().endswith(".cmd") and any(re.search(r'[%!&|<>^"\r\n]', v) for v in args):
            raise RuntimeError("批处理路径或参数含特殊字符，请改用 .exe")
        env = {k: v for k, v in os.environ.items() if k.upper() not in {
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"}}
        extra = self.extra_env(agent)
        env.update(extra)
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=8 << 20,
            **SUBPROCESS_FLAGS))
        try:
            self.process = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            await kill_tree(await spawn)
            raise
        proc = self.process
        result = TurnResult(session_id=agent["session_id"])

        async def feed():
            try:
                proc.stdin.write(stdin.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        writer = asyncio.create_task(feed())
        errors = asyncio.create_task(proc.stderr.read())
        try:
            async with asyncio.timeout(600):
                async for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    before_text, before_acts = result.text, len(result.activities)
                    self.parse(event, result)
                    for act in result.activities[before_acts:]:
                        await emit(AdapterEvent(result.text, act["summary"]))
                    if result.text != before_text and len(result.activities) == before_acts:
                        await emit(AdapterEvent(result.text))
                code = await proc.wait()
                stderr = (await errors).decode("utf8", "replace").strip()
                if code or not result.text.strip():
                    for secret in sorted(extra.values(), key=len, reverse=True):
                        if secret:
                            stderr = stderr.replace(secret, "****")
                    raise RuntimeError(stderr[-3000:] or f"{self.name} 没有有效回复（退出码 {code}）")
                return result
        finally:
            await kill_tree(proc)
            await asyncio.gather(writer, errors, return_exceptions=True)
            self.process = None


def session(value):
    if value and not re.fullmatch(r"[\w][\w.:-]{0,255}", value):
        raise RuntimeError("CLI 返回了无效的会话标识")
    return value


def content(value) -> str:
    if isinstance(value, list):
        return "".join(map(content, value))
    if isinstance(value, dict):
        return content(value.get("text") or value.get("content"))
    return value if isinstance(value, str) else ""
