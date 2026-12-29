import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .adapters import ADAPTERS
from .adapters.openai_api import fetch_provider_models
from .db import Database
from .paths import DATA_DIR, ENV_FILE, FRONTEND_DIR
from .models import Agent, AgentInput, BinaryStatus, Group, GroupInput, Message, Send
from .models import ProviderRequest, provider_base, public_agent
from .orchestrator import Orchestrator
from .workspace import inspect_workspace, list_dirs, validate_workspace, workspace_diff


def local(request):
    origin = request.headers.get("origin")
    return not origin or urlsplit(origin).netloc == request.headers.get("host")


def merge(schema, row, changes):
    fields = {k: row[k] for k in schema.model_fields}
    try:
        return schema.model_validate(fields | changes)
    except ValidationError as exc:
        raise HTTPException(422, " / ".join(e["msg"] for e in exc.errors())) from exc


def create_app(path: Path = DATA_DIR / "atoa.db") -> FastAPI:
    load_dotenv(ENV_FILE, override=False)
    db = Database(path)
    chat = Orchestrator(db)

    @asynccontextmanager
    async def lifespan(app):
        await db.init()
        yield
        for gid, state in list(chat.states.items()):
            if state.busy:
                await chat.stop_group(gid)

    app = FastAPI(lifespan=lifespan)
    app.state.chat = chat
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.middleware("http")
    async def check_origin(request: Request, call_next):
        if not local(request) or request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "仅允许本地同源请求"}, 403)
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's input and context can contain the entire submitted member.
        return JSONResponse({"detail": [{"msg": e["msg"], "loc": e["loc"], "type": e["type"]}
                                        for e in exc.errors()]}, 422)

    @app.exception_handler(LookupError)
    async def missing(request, exc):
        return JSONResponse({"detail": str(exc)}, 404)

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, 422)

    @app.exception_handler(sqlite3.IntegrityError)
    async def duplicate(request, exc):
        return JSONResponse({"detail": "群内 @标识已存在或群聊已删除"}, 409)

    @asynccontextmanager
    async def editing(gid):
        state = chat.states[gid]
        async with state.lock:
            group = await db.group(gid)
            if state.busy:
                raise HTTPException(409, "讨论进行中，请先停止再修改")
            yield group
            state.publish("group_status", busy=False, statuses=state.status, refresh=True)

    async def member(gid, aid):
        return await db.one("SELECT * FROM agents WHERE group_id=? AND id=?", gid, aid)

    model_cache: dict = {"data": None, "at": 0.0}

    @app.get("/api/diagnostics")
    async def diagnostics() -> dict[str, BinaryStatus]:
        names = ["codex", "agy", "ark", "claude"]
        values = await asyncio.gather(*(ADAPTERS[k]().detect(db.sandbox) for k in names))
        return dict(zip(names, values))

    @app.get("/api/models")
    async def models(refresh: bool = False) -> dict:
        now = time.monotonic()
        if not refresh and model_cache["data"] is not None and now < model_cache["at"]:
            return model_cache["data"]
        names = list(ADAPTERS)
        values = await asyncio.gather(*(ADAPTERS[k]().list_models(db.sandbox) for k in names))
        result = dict(zip(names, values))
        ttl = 300 if result["agy"]["models"] else 10
        model_cache["data"] = result
        model_cache["at"] = now + ttl
        return result

    @app.post("/api/providers/models")
    async def discover(body: ProviderRequest):
        base = provider_base(body.api_base_url)
        key = body.api_key.strip()
        if not key and body.agent_id is not None and body.group_id is not None:
            saved = await member(body.group_id, body.agent_id)
            if saved["api_key"] and saved["api_base_url"] != base:
                raise HTTPException(422, "服务地址已更改，请重新填写 API Key")
            key = saved["api_key"]
        try:
            return {"models": await fetch_provider_models(base, key)}
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/api/groups")
    async def groups() -> list[Group]:
        return await db.query("SELECT * FROM groups ORDER BY id")

    @app.post("/api/groups")
    async def create(group: GroupInput) -> Group:
        group.workspace_path = await asyncio.to_thread(validate_workspace, group.workspace_path)
        return await db.save(group)

    @app.get("/api/fs/dirs")
    def directories(path: str = ""):
        return list_dirs(path)

    @app.get("/api/groups/{gid}/workspace")
    async def workspace(gid: int):
        return await inspect_workspace((await db.group(gid))["workspace_path"])

    @app.get("/api/groups/{gid}/workspace/diff")
    async def diff(gid: int, file: str | None = None):
        return await workspace_diff((await db.group(gid))["workspace_path"], file)

    @app.post("/api/groups/demo-mock")
    async def demo() -> Group:
        return await db.group(await db.run(lambda conn: db._seed(conn, True)))

    @app.get("/api/groups/{gid}")
    async def get_group(gid: int) -> Group:
        return await db.group(gid)

    @app.patch("/api/groups/{gid}")
    async def patch_group(gid: int, changes: dict) -> Group:
        async with editing(gid) as row:
            value = merge(GroupInput, row, changes)
            value.workspace_path = await asyncio.to_thread(validate_workspace, value.workspace_path)
            if any(getattr(value, k) != row[k] for k in ("name", "topic", "workspace_path")):
                await db.reset(gid)
            return await db.save(value, gid)

    @app.delete("/api/groups/{gid}")
    async def delete_group(gid: int):
        async with editing(gid):
            await db.query("DELETE FROM groups WHERE id=?", gid)
        return {"ok": True}

    @app.post("/api/groups/{gid}/clear")
    async def clear(gid: int):
        async with editing(gid):
            await db.reset(gid, clear=True)
        return {"ok": True}

    @app.post("/api/groups/{gid}/stop")
    async def stop(gid: int):
        await db.group(gid)
        await chat.stop_group(gid)
        return {"ok": True}

    @app.get("/api/groups/{gid}/agents")
    async def members(gid: int) -> list[Agent]:
        await db.group(gid)
        return [public_agent(row) for row in await db.members(gid)]

    @app.post("/api/groups/{gid}/agents")
    async def add(gid: int, agent: AgentInput) -> Agent:
        async with editing(gid):
            row = await db.save(agent, gid)
            await db.reset(gid)
            return public_agent(row)

    @app.get("/api/groups/{gid}/agents/{aid}")
    async def get_agent(gid: int, aid: int) -> Agent:
        return public_agent(await member(gid, aid))

    @app.patch("/api/groups/{gid}/agents/{aid}")
    async def edit(gid: int, aid: int, changes: dict) -> Agent:
        async with editing(gid):
            old = await member(gid, aid)
            clear = changes.pop("clear_api_key", False)
            if not isinstance(clear, bool):
                raise HTTPException(422, "clear_api_key 必须为布尔值")
            if clear:
                changes["api_key"] = ""
            elif not str(changes.get("api_key", "")).strip():
                changes.pop("api_key", None)
                if changes.get("adapter_type", old["adapter_type"]) != old["adapter_type"]:
                    changes["api_key"] = ""
            value = merge(AgentInput, old, changes)
            if (value.adapter_type == "api" and value.api_key and "api_key" not in changes
                    and value.api_base_url != old["api_base_url"]):
                raise HTTPException(422, "服务地址已更改，请重新填写或清除 API Key")
            await db.save(value, gid, aid)
            roster_changed = any(getattr(value, k) != old[k] for k in ("handle", "display_name", "enabled"))
            await db.reset(gid, None if roster_changed else aid)
            return public_agent(await member(gid, aid))

    @app.delete("/api/groups/{gid}/agents/{aid}")
    async def remove(gid: int, aid: int):
        async with editing(gid):
            await member(gid, aid)
            await db.query("DELETE FROM agents WHERE id=? AND group_id=?", aid, gid)
            await db.reset(gid)
        return {"ok": True}

    @app.post("/api/groups/{gid}/agents/{aid}/reset-session")
    async def reset(gid: int, aid: int):
        async with editing(gid):
            await member(gid, aid)
            await db.reset(gid, aid)
        return {"ok": True}

    @app.get("/api/groups/{gid}/messages")
    async def history(gid: int) -> list[Message]:
        await db.group(gid)
        state = chat.states[gid]
        async with state.lock:
            return [state.streaming.get(row["id"], row).copy() for row in await db.history(gid)]

    @app.post("/api/groups/{gid}/messages")
    async def send(gid: int, body: Send) -> Message:
        try:
            return await chat.send(gid, body.content, body.reply_to_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.websocket("/ws/groups/{gid}")
    async def socket(ws: WebSocket, gid: int):
        if not local(ws) or not await db.query("SELECT id FROM groups WHERE id=?", gid):
            await ws.close(code=1008)
            return
        state = chat.states[gid]
        events = asyncio.Queue()
        state.listeners.add(events)

        async def push():
            while True:
                await ws.send_json(await events.get())

        try:
            await ws.accept()
            await ws.send_json({"type": "group_status", "data": {
                "busy": state.busy, "statuses": state.status, "notes": state.notes}})
            sender = asyncio.create_task(push())
            receiver = asyncio.create_task(ws.receive_text())
            while True:
                done, _ = await asyncio.wait([receiver, sender], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                receiver = asyncio.create_task(ws.receive_text())
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            state.listeners.discard(events)
            for task in (locals().get("sender"), locals().get("receiver")):
                if task:
                    task.cancel()

    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="ui")
    return app


app = create_app()
