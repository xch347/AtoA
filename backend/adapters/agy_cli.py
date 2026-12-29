import asyncio
import os
from pathlib import Path

from ..paths import ADAPTER_ASSETS_DIR
from ..process import SUBPROCESS_FLAGS
from .base import CLI, TurnResult, content, kill_tree, session


class Agy(CLI):
    name = "agy"
    install = "请在 PowerShell 安装：irm https://antigravity.google/cli/install.ps1 | iex，登录后重启 AtoA。"
    default_efforts = ["none", "low", "medium", "high", "xhigh", "max"]

    def resolve(self, custom: str = "") -> str:
        if not custom and os.name == "nt":
            try:
                return super().resolve("")
            except RuntimeError:
                local = os.environ.get("LOCALAPPDATA", "")
                candidate = Path(local) / "agy" / "bin" / "agy.exe"
                if local and candidate.is_file():
                    return str(candidate.absolute())
                raise
        return super().resolve(custom)

    async def list_models(self, cwd: Path) -> dict:
        models = []
        try:
            exe = self.resolve()
            proc = await asyncio.create_subprocess_exec(
                exe, "models", cwd=cwd, stdin=-3, stdout=-1, stderr=-1, **SUBPROCESS_FLAGS)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 25)
            finally:
                await kill_tree(proc)
            if proc.returncode == 0:
                models = self.parse_models_output(out.decode("utf8", "replace"))
        except (OSError, RuntimeError, TimeoutError):
            pass
        return {"models": models, "efforts": list(self.default_efforts)}

    @staticmethod
    def parse_models_output(text: str) -> list[dict]:
        models = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.lower().startswith("fetching"):
                continue
            parts = line.split("\t", 1) if "\t" in line else line.split(None, 1)
            mid = parts[0].strip()
            label = parts[1].strip() if len(parts) > 1 else mid
            if mid:
                models.append({"id": mid, "label": label, "efforts": []})
        return models

    def command(self, exe, agent, prompt, cwd, permission=None):
        permission = permission or agent.get("effective_permission", "chat")
        settings = "agy-settings.json" if permission == "chat" else f"agy-settings-{permission}.json"
        pipe = len(prompt.encode()) > 6000 or exe.lower().endswith(".cmd")
        args = [exe, "-p", "请回复标准输入中的群聊消息" if pipe else prompt,
                "--output-format", "stream-json", "--no-server",
                "--disable-slash-commands", "--settings", str(ADAPTER_ASSETS_DIR / settings)]
        if permission == "edit":
            args.extend(["--mode", "accept-edits"])
        if permission == "dev":
            args.append("--dangerously-skip-permissions")
        if permission != "chat":
            args.append("--sandbox")
        if agent["session_id"]:
            args.extend(["--conversation", session(agent["session_id"])])
        if agent["model"]:
            args.extend(["--model", agent["model"]])
        if agent.get("effort"):
            args.extend(["--effort", agent["effort"]])
        return args, prompt if pipe else ""

    def parse(self, event: dict, result: TurnResult):
        ev = event.get("event") or event.get("type") or ""
        step = event.get("step_update") if isinstance(event.get("step_update"), dict) else None
        res = event.get("result") if isinstance(event.get("result"), dict) else None

        cid = (event.get("conversation_id") or event.get("session_id")
               or (step.get("conversation_id") if step else None)
               or (res.get("conversation_id") if res else None))
        result.session_id = session(cid or result.session_id)

        if ev == "error" or event.get("is_error"):
            raise RuntimeError(str(event.get("message") or event.get("error") or event))

        if ev == "step_update" and step:
            if step.get("step_type") == "agent_response":
                delta = step.get("text_delta")
                if isinstance(delta, str) and delta:
                    result.text += delta
                if isinstance(step.get("usage"), dict):
                    result.usage = step["usage"]
            elif step.get("step_type") not in (None, "", "user_input", "thinking"):
                index = step.get("step_index")
                if index is None or not any(a.get("step_index") == index for a in result.activities):
                    tool = step.get("tool_name") or step["step_type"]
                    params = (step.get("tool_info") or {}).get("parameters") or {}
                    detail = ""
                    if isinstance(params, dict):
                        target = params.get("Path") or params.get("TargetFile") or params.get("AbsolutePath") or ""
                        cmd = params.get("CommandLine") or params.get("Query") or ""
                        detail = Path(str(target)).name if target else " ".join(str(cmd).split())[:80]
                    summary = f"{tool} {detail}".strip()[:140]
                    result.activities.append(dict(kind="tool", summary=summary, step_index=index))
            return

        if ev == "result" and res:
            status = str(res.get("status") or "").upper()
            if status and status not in ("SUCCESS", "OK", "COMPLETED"):
                raise RuntimeError(str(res.get("error") or res.get("message") or f"agy 执行失败 ({status})"))
            if isinstance(res.get("response"), str) and res["response"]:
                result.text = res["response"]
            if isinstance(res.get("usage"), dict):
                result.usage = res["usage"]
            return

        # Fallback for simplified / legacy JSON formats
        if event.get("role") == "user" or ev in ("init", "user", "tool_call", "tool_result", "thinking"):
            return
        delta = event.get("delta")
        value = next((content(event.get(k)) for k in ("result", "response", "text", "content", "message")
                      if content(event.get(k))), "")
        if delta or "delta" in ev:
            result.text += content(delta) or value
        elif value:
            result.text = value
        if isinstance(event.get("usage"), dict):
            result.usage = event["usage"]
