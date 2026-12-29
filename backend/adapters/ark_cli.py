import asyncio
import json
import os
import shutil
import tomllib
from pathlib import Path

import yaml

from ..models import BinaryStatus
from ..process import SUBPROCESS_FLAGS
from .base import kill_tree
from .codex_cli import Codex
from .openai_api import resolve_api_key


PLAN_MODELS = [
    "doubao-seed-evolving",
    "doubao-seed-2.2-turbo",
    "coze-2.2-turbo",
    "doubao-seed-2.1-pro",
    "doubao-seed-2.1-lite",
    "doubao-seed-2.0-mini",
    "kimi-k3.2-flash",
    "kimi-k3.1-pro",
    "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-1214",
    "deepseek-v4.1-flash-economy",
    "minimax-m4",
    "glm-5.4",
    "glm-5.3",
    "glm-5.3-flash",
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "kimi-k2.8-preview",
]


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def find_ark_profile(profile: str = "") -> dict:
    home = _codex_home()
    preferred = home / "ark-agent-plan.config.toml"
    for file in sorted(home.glob("*.config.toml"), key=lambda p: (p != preferred, p.name)):
        name = file.name.removesuffix(".config.toml")
        if profile and name != profile:
            continue
        try:
            cfg = tomllib.loads(file.read_text("utf-8-sig"))
            provider = _text(cfg.get("model_provider"))
            details = cfg.get("model_providers", {}).get(provider, {})
            identity = (provider + " " + _text(details.get("base_url"))).lower()
            if file != preferred and "ark" not in identity and "volc" not in identity:
                continue
            return {
                "profile": name,
                "model": _text(cfg.get("model")),
                "effort": _text(cfg.get("model_reasoning_effort")),
                "env_key": _text(details.get("env_key")) or "ARK_AGENT_PLAN_API_KEY",
            }
        except (OSError, ValueError, AttributeError):
            continue
    return {}


def ensure_ark_profile(profile: str = "") -> dict:
    info = find_ark_profile(profile)
    if info:
        return info
    if profile and profile != "ark-agent-plan":
        raise RuntimeError(f"未找到火山引擎订阅配置 {profile}.config.toml")
    path = _codex_home() / "ark-agent-plan.config.toml"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as file:
            file.write("""model = "doubao-seed-evolving"
model_provider = "volcengine-agent-plan"
model_reasoning_effort = "medium"

[model_providers.volcengine-agent-plan]
name = "Volcengine Ark Agent Plan"
base_url = "https://ark.cn-beijing.volces.com/api/plan/v3"
wire_api = "responses"
env_key = "ARK_AGENT_PLAN_API_KEY"
""")
    except FileExistsError:
        pass  # Never overwrite an existing or concurrently created profile.
    except OSError as exc:
        raise RuntimeError(f"无法创建火山引擎订阅配置 {path}，请检查目录权限") from exc
    info = find_ark_profile("ark-agent-plan")
    if not info:
        raise RuntimeError(f"无法读取火山引擎订阅配置 {path}，请检查文件格式和权限")
    return info


def _ark_home():
    return Path(os.environ.get("ARKCLI_HOME") or Path.home() / ".arkcli")


def read_arkcli_default() -> str:
    try:
        cfg = yaml.safe_load((_ark_home() / "config.yaml").read_text("utf8"))
        profiles = cfg["profiles"]
        active = cfg.get("default_profile")
        for name in dict.fromkeys([active, *profiles]):
            profile = profiles.get(name)
            if not isinstance(profile, dict):
                continue
            if name != active and profile.get("type", name) not in ("agent-plan", "coding-plan"):
                continue
            model = _text(profile.get("resources", {}).get("text", {}).get("default"))
            if model:
                return model
    except Exception:
        pass
    return ""


async def _resources(cwd):
    local = Path.home() / ".local/share/arkcli-npm/volc"
    exe = shutil.which("arkcli") or shutil.which("arkcli", path=str(local))
    if not exe:
        return {}
    try:
        proc = await asyncio.create_subprocess_exec(
            exe, "resources", "list", "--modality", "text", "--format", "json",
            cwd=cwd, env={**os.environ, "ARKCLI_NO_UPDATE_NOTIFIER": "1"},
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, **SUBPROCESS_FLAGS)
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), 12)
        finally:
            await kill_tree(proc)
        if proc.returncode == 0:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data
    except (OSError, TimeoutError, ValueError):
        pass
    return {}


def _resolve_ark_key(agent: dict, env_key: str) -> str:
    if agent.get("api_key", "").strip():
        return resolve_api_key(agent["api_key"])
    key = os.environ.get(env_key, "").strip()
    if not key:
        raise RuntimeError(f"请在该成员设置中填写火山引擎订阅 API Key（或设置环境变量 {env_key}）")
    return key


class ArkSub(Codex):
    default_efforts = ["low", "medium", "high"]
    # Turn adapters are created separately from the catalog adapter.
    _catalog_default = None

    async def list_models(self, cwd: Path) -> dict:
        data = await _resources(cwd)
        info = find_ark_profile()
        profile = info.get("profile", "")
        local = read_arkcli_default()
        items = [item for item in data.get("items", []) if isinstance(item, dict)]
        blocked = {_text(item.get("id")) for item in items if item.get("invocable") is False}
        live = [_text(item.get("id")) for item in items if item.get("invocable") is not False]
        defaults = [_text(data.get("current_default")), local, info.get("model")]
        detected = next((mid for mid in defaults if mid and mid not in blocked), "")
        candidates = live if any(live) else [*PLAN_MODELS, info.get("model")]
        ids = list(dict.fromkeys(mid for mid in [detected, *candidates] if mid and mid not in blocked))
        default = ids[0] if ids else ""
        ArkSub._catalog_default = ((_ark_home(), profile, local, info.get("model")), default)
        models = [{"id": mid, "label": f"{mid} · 套餐默认" if mid == default else mid,
                   "efforts": self.default_efforts} for mid in ids]
        return {"models": models, "efforts": self.default_efforts, "default_model": default,
                "profile": profile, "source": "arkcli" if data else "fallback"}

    async def detect(self, cwd: Path) -> BinaryStatus:
        status = await super().detect(cwd)
        if not status.available:
            return BinaryStatus(available=False, path=status.path,
                                error=f"请检查 Codex CLI 安装和 PATH。{status.error}")
        info = find_ark_profile()
        version = f"就绪（在成员中填 Key 即可用）· {status.version}"
        if info and os.environ.get(info["env_key"], "").strip():
            version = f"{info['profile']} · {status.version}"
        return BinaryStatus(available=True, path=status.path, version=version)

    def extra_env(self, agent: dict) -> dict[str, str]:
        info = ensure_ark_profile(agent.get("profile") or "")
        env_key = info["env_key"]
        return {env_key: _resolve_ark_key(agent, env_key)}

    def command(self, exe, agent, prompt, cwd, permission=None):
        info = ensure_ark_profile(agent.get("profile") or "")
        profile = info["profile"]
        _resolve_ark_key(agent, info["env_key"])
        model = agent.get("model")
        if not model:
            local = read_arkcli_default()
            key = (_ark_home(), profile, local, info.get("model"))
            if self._catalog_default and self._catalog_default[0] == key:
                model = self._catalog_default[1]
                if not model:
                    raise RuntimeError("未找到可调用的套餐模型，请刷新清单")
            else:
                model = local or info.get("model") or PLAN_MODELS[0]
        return super().command(exe, agent | {"profile": profile, "model": model}, prompt, cwd, permission)
