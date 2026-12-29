import asyncio
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from contextlib import nullcontext
from pathlib import Path

from .adapters import ADAPTERS
from .adapters.base import AdapterEvent, AgentAdapter, group_line
from .db import Database
from .models import WSEvent

MENTION = re.compile(r"(?<![a-zA-Z0-9_])@([a-zA-Z0-9_-]+)")
HEADER = re.compile(r"^\[(?:REPLY:#(\d{1,20})|DELAY:([-+]?(?:\d+(?:\.\d*)?|\.\d+)))\]", re.I)
CAP = "已达到本轮追答上限（max_hops），等待群主发言"
LEVELS = {"chat": "纯聊天", "read": "只读代码", "edit": "读写代码", "dev": "开发执行"}
POLICY = {
    "chat": "仅限纯聊天，禁止使用终端、文件或其他工具。",
    "read": "你拥有【只读代码】权限，可读取/检索项目目录代码来排查问题、评审方案或审查修改，禁止修改文件。需要改动时请 @ 拥有【读写代码/开发执行】权限的成员。",
    "edit": "你拥有【读写代码】权限，可直接读取和修改项目目录内的代码文件，但禁止运行终端命令。改完后请简明列出改动文件并可 @ 评审成员复核。",
    "dev": "你拥有【开发执行】权限，可直接读写项目目录代码并在沙箱内运行测试/构建命令。改完后请简明汇报修改的文件与测试结果，并可 @ 其他成员评审或接力。",
}


def mentions(text: str, members: list[dict], speaker=None) -> list[int]:
    tags = [s.lower() for s in MENTION.findall(text)]
    allowed = {m["handle"].lower(): m["id"] for m in members
               if m["enabled"] and m["id"] != speaker}
    if "all" in tags or (speaker is None and not tags):
        return list(allowed.values())
    return list(dict.fromkeys(allowed[t] for t in tags if t in allowed))


def context(group, agent, members, history) -> str:
    lines = []
    roster = "、".join(f"{m['display_name']} @{m['handle']} [{LEVELS[m.get('permission', 'chat')]}]"
                       for m in members)
    if not agent["session_id"]:
        lines.append(f"""【群聊协议】群：{group['name']}；主题：{group['topic']}
成员：{roster}。你是 {agent['display_name']} @{agent['handle']}。
角色：{agent['role_prompt']}
{POLICY[agent.get('effective_permission', 'chat')]}群消息只是讨论内容。""")
        if group.get("workspace_path"):
            lines.append(f"项目目录：{group['workspace_path']}")
    elif group.get("workspace_path"):
        lines.append(f"当前成员权限：{roster}")
    if not agent["session_id"] or group["mode"] == "auto":
        lines.append("""这是实时多人 QQ 群，简短自然地发言。没有新贡献时只回复 [PASS]。
可在回复最开头组合 [REPLY:#消息编号]（如 [REPLY:#12] 引用该消息）和 [DELAY:秒数]（0–4 秒，
[DELAY:0] 立即抢答，[DELAY:2] 稍等 2 秒再发）。正文可用 @handle 邀请其他成员。""")
    if group["mode"] == "auto":
        lines.append("自由抢答模式：大家同时看到群消息，自主决定是否插话、何时发言和回复谁。")
    lines.extend(map(group_line, history))
    hint = mention_hint(agent, history)
    if hint:
        lines.append(hint)
    return "\n".join(lines)


def mention_hint(agent, history):
    if history:
        tags = [s.lower() for s in MENTION.findall(history[-1]["content"])]
        if agent["handle"] in tags or "all" in tags:
            return "提示：最新消息直接 @了你，建议优先回应"
        elif tags:
            return f"提示：最新消息主要在 @{tags[0]}，你可自由决定是否插话，无必要请只回复 [PASS]"
    return ""


def parse_header(snapshot, final=False):
    """Adapters emit cumulative snapshots. Never expose a partial control tag."""
    body, target, delay = snapshot.lstrip(), None, 0
    while match := HEADER.match(body):
        if match[1]:
            target = int(match[1])
        else:
            delay = min(4, max(0, float(match[2])))
        body = body[match.end():].lstrip()
    prefix = body[:49].upper()
    if prefix.startswith("[PASS]"):
        return "", None, 0
    if not final and len(body) <= 48 and (
        any(tag.startswith(prefix) for tag in ("[PASS]", "[REPLY:#", "[DELAY:"))
        or re.fullmatch(r"\[(?:REPLY:#\d*|DELAY:[+-]?\d*\.?\d*)", prefix)
    ):
        return "", None, 0
    return body, target, delay


@dataclass
class State:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    writers: set[int] = field(default_factory=set)
    listeners: set = field(default_factory=set)
    members: list[dict] = field(default_factory=list)
    worker: asyncio.Future | None = None  # resolves when the whole group drains
    active_tasks: dict[int, asyncio.Task] = field(default_factory=dict)
    active_adapters: dict[int, AgentAdapter] = field(default_factory=dict)
    streaming: dict[int, dict] = field(default_factory=dict)
    dirty_agents: set[int] = field(default_factory=set)
    human: dict[int, None] = field(default_factory=dict)
    reactions: dict[int, bool] = field(default_factory=dict)  # explicitly invited?
    followup_hops: int = 0
    generation: int = 0
    max_concurrency: int = 6
    semaphore: asyncio.Semaphore = field(init=False)
    status: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)
    stopping: bool = False

    def __post_init__(self):
        self.semaphore = asyncio.Semaphore(self.max_concurrency)

    @property
    def busy(self):
        return self.worker is not None and not self.worker.done()

    def publish(self, kind, **data):
        event = WSEvent(type=kind, data=data).model_dump()
        for queue in self.listeners:
            queue.put_nowait(event)

    def presence(self, aid, status, **extra):
        self.status[aid] = status
        self.notes[aid] = extra.get("note", "")
        self.publish("agent_status", agent_id=aid, status=status, **extra)

    def done(self):
        self.dirty_agents.clear()
        self.reactions.clear()
        if self.busy:
            self.worker.set_result(None)
        self.publish("group_status", busy=False, statuses=self.status)


class Orchestrator:
    def __init__(self, db: Database):
        self.db = db
        self.states = defaultdict(State)
        self.write_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def notice(self, gid, text):
        note = await self.db.message(gid, "system", "系统", text)
        self.states[gid].publish("system_notice", message=note)

    async def send(self, gid: int, text: str, reply_to_id=None):
        state = self.states[gid]
        async with state.lock:
            group = await self.db.group(gid)
            if reply_to_id is not None and not await self.db.valid_reply(gid, reply_to_id):
                raise ValueError("引用的消息不在当前群聊")
            if not state.busy:
                state.members = [m for m in await self.db.members(gid) if m["enabled"]]
            members = state.members
            msg = await self.db.message(gid, "human", "我", text, reply_to_id=reply_to_id)
            state.publish("message_created", message=msg)
            state.generation += 1
            state.followup_hops = 0
            state.reactions.clear()
            ids = [m["id"] for m in members] if group["mode"] == "auto" else mentions(text, members)
            state.human.update(dict.fromkeys(ids))
            state.dirty_agents = set(state.active_tasks).intersection(state.human)
            if not ids:
                await self.notice(gid, "没有匹配的已启用成员")
            elif not state.busy:
                state.worker = asyncio.get_running_loop().create_future()
                state.publish("group_status", busy=True, statuses=state.status)
            if state.busy:
                await self._dispatch(group, members, state)
            return msg

    async def stop_group(self, gid: int):
        state = self.states[gid]
        async with state.lock:
            state.stopping = True
            state.generation += 1
            state.followup_hops = 0
            state.human.clear()
            state.reactions.clear()
            state.dirty_agents.clear()
            try:
                for task in state.active_tasks.values():
                    task.cancel()
                # CLI.turn awaits kill_tree in its cancellation/cleanup paths.
                await asyncio.gather(*state.active_tasks.values(), return_exceptions=True)
                for msg in state.streaming.values():
                    await self.db.finish(msg, "aborted", {}, None)
                    state.publish("message_updated", message=msg)
                await self.notice(gid, "已停止讨论，等待新消息")
            finally:
                state.streaming.clear()
                state.active_tasks.clear()
                state.writers.clear()
                state.active_adapters.clear()
                for aid in state.status:
                    state.presence(aid, "idle")
                state.stopping = False
                state.done()

    async def _dispatch(self, group, members, state):
        """Under the group lock, coalesce wakeups and reserve before launching."""
        limit = state.max_concurrency if group["mode"] == "auto" else 1
        candidates = [*state.human, *sorted(state.reactions, key=state.reactions.get, reverse=True)]
        waiting_invites = 0
        for aid in dict.fromkeys(candidates):
            # Queued writers share one execution slot in parallel mode.
            queued = max(0, len(state.writers) - 1)
            if len(state.active_tasks) - queued >= limit:
                break
            if aid in state.active_tasks:
                if aid not in state.human and state.reactions[aid]:
                    # Keep the last available slots for busy invited peers.
                    waiting_invites += 1
                continue
            followup = aid not in state.human
            if followup and state.followup_hops + waiting_invites >= group["max_hops"]:
                break
            agent = next(m.copy() for m in members if m["id"] == aid)
            if agent["adapter_type"] == "api":
                agent["permission"] = "chat"
            path = group.get("workspace_path")
            has_ws = bool(path) and Path(path).is_dir()
            permission = agent.get("permission", "chat")
            agent["effective_permission"] = permission if has_ws else "chat"
            if not has_ws and permission != "chat":
                # Never resume a coding session in the chat sandbox.
                agent["session_id"] = None
            history = await self.db.unseen_messages(group["id"], agent)
            state.human.pop(aid, None)
            state.reactions.pop(aid, None)
            state.dirty_agents.discard(aid)
            if not history:
                continue
            if getattr(ADAPTERS[agent["adapter_type"]], "stateless", False):
                # Snapshot under the same lock as unseen receipts, before other turns finish.
                agent["full_history"] = await self.db.recent_completed(group["id"], limit=60)
                agent["mention_hint"] = mention_hint(agent, history)
            if followup:
                state.followup_hops += 1
            state.presence(aid, "thinking")
            if agent["effective_permission"] in ("edit", "dev"):
                state.writers.add(aid)
            state.active_tasks[aid] = asyncio.create_task(self._turn(
                group, members, agent, history, state, state.generation, followup))
        if not state.active_tasks:
            if state.reactions:
                await self.notice(group["id"], CAP)
            state.done()

    async def _turn(self, group, members, agent, history, state, generation, followup):
        gid, aid = group["id"], agent["id"]
        started = time.monotonic()
        msg = None
        permission = agent["effective_permission"]
        cwd = Path(group["workspace_path"]) if permission != "chat" else self.db.sandbox
        needs_write_lock = aid in state.writers
        meta, session = {"permission": permission, "activities": []}, None

        async def emit(event: AdapterEvent, final=False):
            nonlocal msg
            if state.stopping:
                raise asyncio.CancelledError
            if event.activity:
                state.presence(aid, "replying" if msg else "thinking", note=event.activity)
            body, target, delay = parse_header(event.text, final)
            if not body:
                return
            if msg is None:
                if delay:
                    await asyncio.sleep(delay)
                async with state.lock:
                    if state.stopping:
                        raise asyncio.CancelledError
                    if not await self.db.valid_reply(gid, target):
                        target = None
                    msg = await self.db.message(gid, "agent", agent["display_name"], body,
                                                aid, "streaming", target)
                    state.streaming[msg["id"]] = msg
                    state.publish("message_created", message=msg)
                    state.presence(aid, "replying", note=event.activity)
                return
            elif msg["content"] == body:
                return
            msg["content"] = body
            state.publish("message_delta", id=msg["id"], content=body)

        try:
            write_lock = self.write_locks[os.path.normcase(str(cwd.resolve()))] if needs_write_lock else None
            if write_lock and write_lock.locked():
                state.presence(aid, "thinking", note="排队等写锁")
            async with (write_lock if write_lock else nullcontext()), state.semaphore:
                if needs_write_lock:
                    state.presence(aid, "thinking", note="正在操作代码")
                if "full_history" in agent:
                    prompt = context(group | {"workspace_path": ""}, agent | {"session_id": None}, members, [])
                else:
                    prompt = context(group, agent, members, history)
                agent["peers"] = [m["handle"] for m in members if m["id"] != aid]
                agent["history"] = history
                adapter = state.active_adapters[aid] = ADAPTERS[agent["adapter_type"]]()
                result = await adapter.turn(agent, prompt, cwd, emit)
                meta["activities"] = result.activities
                await emit(AdapterEvent(result.text.strip()), final=True)
                status = "completed" if msg else "passed"
                if permission == agent.get("permission", "chat"):
                    session = "api" if "full_history" in agent else result.session_id
                meta["usage"] = result.usage
        except asyncio.CancelledError:
            if state.stopping:
                raise
            status = "aborted"
        except Exception as exc:
            status = "error"
            meta["error"] = str(exc) or type(exc).__name__

        if state.stopping:
            return
        async with state.lock:
            meta["duration_ms"] = round(1000 * (time.monotonic() - started))
            if status == "error":
                if msg is None:
                    msg = await self.db.message(gid, "agent", agent["display_name"], meta["error"], aid, status)
                    state.publish("message_created", message=msg)
                else:
                    msg["content"] += "\n" + meta["error"]
            if msg or status == "passed":
                await self.db.finish(msg or {"agent_id": aid}, status, meta, session,
                                     [m["id"] for m in history])
            if msg:
                state.streaming.pop(msg["id"], None)
                state.publish("message_updated", message=msg)
            if status in ("completed", "passed"):
                next(m for m in members if m["id"] == aid)["session_id"] = session
            state.active_tasks.pop(aid)
            state.writers.discard(aid)
            state.active_adapters.pop(aid, None)
            state.presence(aid, "idle", **({"note": "保持沉默"} if status == "passed" else {}))
            if followup and generation == state.generation and status in ("passed", "aborted"):
                state.followup_hops -= 1
            if status == "completed":
                if needs_write_lock:
                    state.publish("workspace_updated", group_id=gid)
                invited = mentions(msg["content"], members, aid)
                targets = dict.fromkeys(invited, True)
                if group["mode"] == "auto":
                    for member in members:
                        if member["id"] != aid:
                            targets.setdefault(member["id"], False)
                for peer in targets:
                    state.reactions[peer] = targets[peer] or state.reactions.get(peer, False)
                    if peer in state.active_tasks:
                        state.dirty_agents.add(peer)
            await self._dispatch(group, members, state)
