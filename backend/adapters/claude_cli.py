from pathlib import Path

from .base import CLI, TurnResult, content, session


class Claude(CLI):
    name = "claude"

    async def list_models(self, cwd: Path) -> dict:
        return {
            "models": [
                {"id": "sonnet", "label": "Claude Sonnet", "efforts": []},
                {"id": "opus", "label": "Claude Opus", "efforts": []},
                {"id": "haiku", "label": "Claude Haiku", "efforts": []},
            ],
            "efforts": [],
        }

    def command(self, exe, agent, prompt, cwd, permission=None):
        permission = permission or agent.get("effective_permission", "chat")
        tools = "" if permission == "chat" else "Read,Glob,Grep,LS"
        if permission in ("edit", "dev"):
            tools += ",Edit,Write"
        if permission == "dev":
            tools += ",Bash"
        args = [exe, "-p", "--output-format", "stream-json", "--verbose", "--tools", tools,
                "--include-partial-messages"]
        if permission in ("edit", "dev"):
            args.extend(["--permission-mode", "acceptEdits"])
        if agent["session_id"]:
            args.extend(["--resume", session(agent["session_id"])])
        if agent["model"]:
            args.extend(["--model", agent["model"]])
        return args, prompt

    def parse(self, event: dict, result: TurnResult):
        result.session_id = session(event.get("session_id") or result.session_id)
        if event.get("is_error") or event.get("type") == "error":
            raise RuntimeError(str(event.get("result") or event.get("error")))
        obj = event.get("event") or event
        if obj.get("type") == "content_block_delta":
            result.text += content(obj.get("delta"))
        elif obj.get("type") == "assistant":
            for block in (obj.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    result.activities.append(dict(kind="tool", summary=block.get("name") or "工具"))
            result.text = content(obj.get("message")) or result.text
        elif obj.get("type") == "result":
            result.text = content(obj.get("result")) or result.text
            result.usage = obj.get("usage") or {}
