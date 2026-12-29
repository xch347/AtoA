import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Option = Annotated[str, StringConstraints(pattern=r"^[\w./:@+-]{0,120}$")]
ProfileName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{0,80}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GroupInput(Input):
    name: Name
    topic: str = Field("", max_length=2000)
    mode: Literal["mention", "auto"] = "mention"
    max_hops: int = Field(3, ge=0, le=20)
    workspace_path: str = Field("", max_length=500)


class Group(GroupInput):
    id: int


def provider_base(value: str) -> str:
    url = value.strip().rstrip("/")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (not url.startswith(("http://", "https://")) or not host or parts.port == 0
            or parts.username is not None or re.search(r"[\s\\?#\x00-\x1f]", url)
            or (":" not in host and not all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                for label in host.encode("idna").decode().rstrip(".").split(".")))):
        raise ValueError("请填写有效的 http:// 或 https:// API Base URL")
    return url.removesuffix("/chat/completions")


class ProviderRequest(Input):
    api_base_url: str = Field(max_length=500)
    api_key: str = Field("", max_length=500, repr=False)
    agent_id: int | None = None
    group_id: int | None = None


class AgentFields(Input):
    display_name: Name
    handle: str = Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")
    adapter_type: Literal["codex", "agy", "ark", "claude", "api", "mock"]
    api_base_url: str = Field("", max_length=500)
    profile: ProfileName = ""
    model: Option = ""
    effort: Option = ""
    role_prompt: str = Field("", max_length=4000)
    cli_path: str = Field("", max_length=500)
    enabled: bool = True
    permission: Literal["chat", "read", "edit", "dev"] = "chat"

    @field_validator("handle")
    @classmethod
    def normalize(cls, value: str) -> str:
        if value.lower() == "all":
            raise ValueError("all 是保留名称")
        return value.lower()


class AgentInput(AgentFields):
    api_key: str = Field("", max_length=500, repr=False)

    @model_validator(mode="after")
    def configure(self):
        if self.adapter_type in ("api", "ark"):
            self.api_key = self.api_key.strip()
            if self.api_key.startswith("env:") and not re.fullmatch(r"env:[A-Za-z_]\w*", self.api_key):
                raise ValueError("环境变量格式应为 env:VAR_NAME")
        else:
            self.api_key = ""
        if self.adapter_type == "api":
            self.api_base_url = provider_base(self.api_base_url)
            if not self.model.strip():
                raise ValueError("API 成员必须填写模型 ID")
            self.permission = "chat"
            self.profile = self.cli_path = ""
        else:
            self.api_base_url = ""
        return self


class Agent(AgentFields):
    has_api_key: bool = False
    api_key_hint: str = ""
    id: int
    group_id: int
    session_id: str | None = None
    last_seen_msg_id: int = 0


def public_agent(row: dict) -> dict:
    key = row.get("api_key", "")
    hint = key if key.startswith("env:") else ""
    if key and not hint:
        hint = ("sk-" if key.startswith("sk-") else "") + "****" + key[-4:] if len(key) > 10 else "****"
    return {k: row[k] for k in Agent.model_fields if k in row} | {
        "has_api_key": bool(key), "api_key_hint": hint}


class Send(Input):
    reply_to_id: int | None = Field(None, ge=1, le=2**63-1)
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50000)]


class Message(BaseModel):
    reply_to_id: int | None = None
    id: int
    group_id: int
    sender_type: Literal["human", "agent", "system"]
    sender_name: str
    agent_id: int | None = None
    content: str
    status: Literal["completed", "streaming", "passed", "aborted", "error"]
    created_at: str
    meta: dict = Field(default_factory=dict)


class WSEvent(BaseModel):
    type: Literal["message_created", "message_delta", "message_updated",
                  "agent_status", "group_status", "system_notice", "workspace_updated"]
    data: dict


class BinaryStatus(BaseModel):
    available: bool
    path: str = ""
    version: str = ""
    error: str = ""
