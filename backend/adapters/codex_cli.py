import json
import os
import tomllib
from pathlib import Path

from .base import CLI, TurnResult, session


class Codex(CLI):
    name = "codex"
    default_efforts = ["low", "medium", "high", "xhigh", "max"]

    async def list_models(self, cwd: Path) -> dict:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        cache = home / "models_cache.json"
        models = []
        if cache.is_file():
            try:
                data = json.loads(cache.read_text("utf8"))
                for item in data.get("models", []):
                    if not isinstance(item, dict) or item.get("visibility") == "hide":
                        continue
                    slug = item.get("slug") or item.get("id")
                    if not slug:
                        continue
                    efforts = [
                        lv["effort"]
                        for lv in (item.get("supported_reasoning_levels") or [])
                        if isinstance(lv, dict) and lv.get("effort")
                    ]
                    models.append({
                        "id": slug,
                        "label": item.get("display_name") or slug,
                        "efforts": efforts or list(self.default_efforts),
                    })
            except (OSError, ValueError):
                pass
        profiles = []
        if home.is_dir():
            for file in sorted(home.glob("*.config.toml")):
                name = file.name.removesuffix(".config.toml")
                if not name:
                    continue
                try:
                    cfg = tomllib.loads(file.read_text("utf8"))
                except (OSError, ValueError):
                    cfg = {}
                model = str(cfg.get("model") or "")
                provider = str(cfg.get("model_provider") or "")
                effort = str(cfg.get("model_reasoning_effort") or "")
                label = f"{name}（{model}）" if model else name
                profiles.append({
                    "id": name,
                    "label": label,
                    "model": model,
                    "provider": provider,
                    "effort": effort,
                })
        return {"models": models, "efforts": list(self.default_efforts), "profiles": profiles}

    def command(self, exe, agent, prompt, cwd, permission=None):
        permission = permission or agent.get("effective_permission", "chat")
        sid = session(agent["session_id"])
        args = [exe, "exec"]
        if agent.get("profile"):
            args.extend(["-p", agent["profile"]])
        if sid:
            args.append("resume")
        args.extend(["--json", "--skip-git-repo-check"])
        if not sid:
            sandbox = "workspace-write" if permission in ("edit", "dev") else "read-only"
            args.extend(["-s", sandbox, "-C", str(cwd)])
        if permission != "chat":
            args.extend(["-c", "approval_policy=never"])
        if agent["model"]:
            args.extend(["-m", agent["model"]])
        if agent["effort"]:
            args.extend(["--effort", agent["effort"]])
        if sid:
            args.append(sid)
        return args + ["-"], prompt

    def parse(self, event: dict, result: TurnResult):
        kind = event.get("type")
        item = event.get("item") or {}
        if kind == "thread.started":
            result.session_id = session(event.get("thread_id"))
        elif kind == "item.completed" and item.get("type") == "file_change":
            verbs = {"add": "新增", "delete": "删除", "update": "修改"}
            changes = [c for c in item.get("changes") or [] if c.get("path")]
            if changes:
                summary = "、".join(f"{verbs.get(c.get('kind'), '修改')} {c['path']}" for c in changes)
                result.activities.append(dict(kind="file", summary=summary[:180],
                                              paths=[c["path"] for c in changes]))
        elif kind in ("item.started", "item.completed") and item.get("type") == "command_execution":
            command = " ".join(str(item.get("command") or "").split())[:140]
            key = item.get("id") or command
            for act in reversed(result.activities):
                if (kind == "item.completed" and act.get("command_id") == key
                        and act.get("exit_code") is None):
                    act["exit_code"] = item.get("exit_code")
                    break
            else:
                result.activities.append(dict(kind="command", summary="运行 " + command,
                                              command_id=key, exit_code=item.get("exit_code")))
        elif kind in ("item.updated", "item.completed"):
            if item.get("type") == "error" and item.get("severity") != "warning":
                msg = str(item.get("message") or "Codex 错误")
                if not msg.startswith("Reconnecting..."):
                    raise RuntimeError(msg)
            if item.get("type") == "agent_message" and item.get("text"):
                result.text = item["text"]
        elif kind == "turn.completed":
            result.usage = event.get("usage") or {}
        elif kind == "turn.failed":
            err = event.get("error")
            msg = err.get("message") if isinstance(err, dict) else (err or event.get("message"))
            raise RuntimeError(str(msg or "Codex 错误"))
        elif kind == "error" and event.get("severity") != "warning":
            msg = str(event.get("error") or event.get("message") or "Codex 错误")
            if not msg.startswith("Reconnecting..."):
                raise RuntimeError(msg)
