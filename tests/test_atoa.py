import asyncio
import json
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.adapters import ADAPTERS, Agy, ArkSub, Claude, Codex
from backend.adapters.ark_cli import PLAN_MODELS, find_ark_profile, read_arkcli_default
from backend.adapters.base import AdapterEvent, TurnResult
from backend.adapters.openai_api import OpenAIAPI, resolve_api_key
from backend.db import Database
from backend.models import AgentInput, BinaryStatus, GroupInput
from backend.orchestrator import Orchestrator, mentions
from backend.workspace import validate_workspace

# Importing main also constructs the default app. Keep local secrets out of tests.
with patch("dotenv.load_dotenv"):
    from backend.main import create_app


@pytest.mark.parametrize("frozen", [False, True])
def test_app_paths(monkeypatch, tmp_path, frozen):
    from backend import paths

    source = Path(paths.__file__).resolve().parents[1]
    bundle = tmp_path / "bundle" if frozen else source
    app = tmp_path / "install" if frozen else source
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "install" / "AtoA.exe"))
    values = runpy.run_path(paths.__file__)
    assert values["FROZEN"] is frozen
    assert values["BUNDLE_ROOT"] == bundle
    assert values["APP_ROOT"] == app
    assert values["FRONTEND_DIR"] == bundle / "frontend"
    assert values["ADAPTER_ASSETS_DIR"] == bundle / "backend" / "adapters"
    assert values["DATA_DIR"] == app / "data"
    assert values["ENV_FILE"] == app / ".env"
    assert values["LOG_DIR"] == app / "logs"
    if not frozen:
        assert Database().path == app / "data" / "atoa.db"
        assert Database().sandbox == app / "data" / "chat_sandbox"


def test_subprocess_flags():
    from backend import workspace
    from backend.adapters import agy_cli, ark_cli, base

    expected = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    for module in (base, agy_cli, ark_cli, workspace):
        assert module.SUBPROCESS_FLAGS == expected


def test_desktop_icons(tmp_path):
    import desktop
    import build_exe
    from PIL import Image

    image = desktop.render_icon()
    assert image.size == (64, 64)
    assert image.getpixel((0, 0))[3] == 0
    colors = {color for count, color in image.getcolors(64 * 64)}
    assert {(97, 230, 193, 255), (140, 175, 255, 255), (16, 19, 27, 255)} <= colors
    path = tmp_path / "atoa.ico"
    build_exe.generate_icon(path)
    with Image.open(path) as icon:
        assert icon.ico.sizes() == {(n, n) for n in (16, 32, 48, 64, 128, 256)}


def test_desktop_existing_instance(monkeypatch):
    import desktop

    browser = Mock()
    monkeypatch.setattr(desktop, "ready", lambda: True)
    monkeypatch.setattr(desktop.webbrowser, "open", browser)
    assert desktop.main() == 0
    browser.assert_called_once_with("http://127.0.0.1:8765")


async def setup(path, mode="mention", hops=2, handles="abc"):
    db = Database(path / "test.db")
    await db.init()
    group = await db.save(GroupInput(name="测试", mode=mode, max_hops=hops))
    gid = group["id"]
    for handle in handles:
        await db.save(AgentInput(display_name=handle.upper(), handle=handle, adapter_type="mock"), gid)
    return db, Orchestrator(db), gid


API_MEMBER = dict(display_name="远程", handle="remote", adapter_type="api", permission="dev",
                  api_base_url="https://example.test/api/v3", model="custom/ep-2025",
                  api_key="sk-secret-test-1234")


def mock_provider(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def stream_response(*deltas):
    chunks = [{"choices": [{"delta": d}]} for d in deltas]
    chunks.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}})
    body = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
    return httpx.Response(200, text=": ping\n\n" + body + "data: [DONE]\n\ndata: invalid\n")


def test_api_security_and_discovery(tmp_path, monkeypatch):
    key = API_MEMBER["api_key"]
    requests = []

    def models(request):
        requests.append(request)
        assert str(request.url) == "https://example.test/api/v3/models"
        assert request.method == "GET" and request.headers["Authorization"] == "Bearer " + key
        if len(requests) > 1:
            return httpx.Response(401, json={"error": {"message": "Invalid key " + key}})
        return httpx.Response(200, json={"data": [{"id": "z"}, {"id": "a"}]})

    mock_provider(monkeypatch, models)
    with TestClient(create_app(tmp_path / "api.db")) as client:
        path = "/api/groups/1/agents"
        created = client.post(path, json=API_MEMBER)
        aid = created.json()["id"]
        item = f"{path}/{aid}"
        for res in (created, client.get(item), client.get(path),
                    client.patch(item, json={"api_key": "", "model": "another"}),
                    client.patch(item, json={"display_name": "新名称"})):
            assert res.is_success and key not in res.text and '"api_key"' not in res.text
            member = res.json()[-1] if isinstance(res.json(), list) else res.json()
            assert member["has_api_key"] and member["api_key_hint"] == "sk-****1234"
            assert member["permission"] == "chat"
        for res in (client.post(path, json=API_MEMBER | {"model": ""}),
                    client.patch(item, json={"model": ""}),
                    client.patch(item, json={"api_base_url": "https://other.test"})):
            assert res.status_code == 422 and key not in res.text
        discover = "/api/providers/models"
        body = dict(api_base_url=API_MEMBER["api_base_url"] + "/chat/completions/", group_id=1, agent_id=aid)
        assert client.post(discover, json=body | {"api_base_url": "https://other.test"}).status_code == 422
        assert client.post(discover, json=body).json()["models"] == [
            {"id": "a", "label": "a"}, {"id": "z", "label": "z"}]
        failed = client.post(discover, json=body)
        assert failed.status_code == 502 and key not in failed.text and "401" in failed.text
        assert client.patch(item, json={"api_key": "env:MY_KEY"}).json()["api_key_hint"] == "env:MY_KEY"
        assert not client.patch(item, json={"clear_api_key": True}).json()["has_api_key"]
        assert client.patch(item, json={"api_key": "short"}).json()["api_key_hint"] == "****"
        assert not client.patch(item, json={"adapter_type": "mock"}).json()["has_api_key"]


def test_api_error_is_redacted_on_socket_and_history(tmp_path, monkeypatch):
    key = API_MEMBER["api_key"]
    monkeypatch.setenv("TEST_PROVIDER_KEY", key)

    def denied(request):
        assert request.headers["authorization"] == "Bearer " + key
        return httpx.Response(403, json={"error": {"message": "Denied " + key}})

    mock_provider(monkeypatch, denied)
    with TestClient(create_app(tmp_path / "socket.db")) as client:
        gid = client.post("/api/groups", json={"name": "API"}).json()["id"]
        path = f"/api/groups/{gid}"
        assert client.post(path + "/agents", json=API_MEMBER | {"api_key": "env:TEST_PROVIDER_KEY"}).is_success
        with client.websocket_connect(f"/ws/groups/{gid}") as ws:
            ws.receive_json()
            assert client.post(path + "/messages", json={"content": "@remote hello"}).is_success
            while True:
                event = ws.receive_json()
                assert key not in json.dumps(event)
                if event["type"] == "group_status" and not event["data"]["busy"]:
                    break
        history = client.get(path + "/messages")
        assert key not in history.text and "403" in history.text
        assert history.json()[-1]["status"] == "error"


def test_api_keys_and_validation(monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret")
    assert resolve_api_key("env:TEST_PROVIDER_KEY") == "secret"
    assert resolve_api_key(" raw ") == "raw"
    monkeypatch.delenv("TEST_PROVIDER_KEY")
    with pytest.raises(RuntimeError, match="TEST_PROVIDER_KEY"):
        resolve_api_key("env:TEST_PROVIDER_KEY")
    for url in ("", "ftp://example.com", "https:///bad", "http://a b", "http://x:bad", "http://user:pass@x"):
        with pytest.raises(ValueError):
            AgentInput(**(API_MEMBER | {"api_base_url": url}))


@pytest.mark.parametrize("field,status", [("reasoning_effort", 400), ("stream_options", 422)])
def test_api_stream(tmp_path, monkeypatch, field, status):
    calls = []

    def respond(request):
        assert str(request.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert "authorization" not in request.headers
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(status, json={"error": {"message": "unsupported " + field}})
        return stream_response({"reasoning_content": "private"}, {"reasoning": "private"},
                               {"content": "[REPLY:#1]"}, {"content": "你好"})

    mock_provider(monkeypatch, respond)
    agent = dict(id=3, model="qwen2.5:14b", effort="high", api_base_url="http://127.0.0.1:11434/v1/",
                 mention_hint="回应", full_history=[
                     dict(id=1, agent_id=3, content="之前"),
                     dict(id=2, agent_id=None, sender_name="我", content="a"),
                     dict(id=3, agent_id=2, sender_name="B", content="b", reply_to_id=1)])
    emit = AsyncMock()
    result = asyncio.run(OpenAIAPI().turn(agent, "协议", tmp_path, emit))
    assert len(calls) == 2 and calls[0]["stream_options"]["include_usage"] and calls[0]["stream"]
    assert calls[0]["reasoning_effort"] == "high"
    assert calls[1] == {k: v for k, v in calls[0].items() if k != field}
    assert calls[0]["messages"] == [{"role": "system", "content": "协议"},
                                    {"role": "assistant", "content": "之前"},
                                    {"role": "user", "content": "[#2 我]: a\n[#3 B]: （回复 #1）b\n回应"}]
    events = [c.args[0] for c in emit.await_args_list]
    assert events[:2] == [AdapterEvent("", "深度思考中…")] * 2
    assert [e.text for e in events[2:]] == ["[REPLY:#1]", "[REPLY:#1]你好"]
    assert result.text == events[-1].text
    assert result.usage == {"input_tokens": 10, "output_tokens": 3, "total_tokens": 13}


def test_api_kill_switch(tmp_path, monkeypatch):
    async def run():
        started, closed = asyncio.Event(), asyncio.Event()

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                started.set()
                await asyncio.Event().wait()

            async def aclose(self):
                closed.set()

        mock_provider(monkeypatch, lambda req: httpx.Response(200, stream=Slow()))
        db, chat, gid = await setup(tmp_path, handles="")
        await db.save(AgentInput(**API_MEMBER), gid)
        await chat.send(gid, "hello")
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(chat.stop_group(gid), 2)
        assert closed.is_set()
        assert (await db.history(gid))[1]["status"] == "aborted"
    asyncio.run(run())


def test_api_auto_history(tmp_path, monkeypatch):
    calls = []

    def respond(request):
        assert request.headers["authorization"] == "Bearer " + API_MEMBER["api_key"]
        messages = json.loads(request.content)["messages"]
        calls.append(messages)
        assert messages[0]["role"] == "system" and "群聊协议" in messages[0]["content"]
        assert "@a " in messages[0]["content"] and "[PASS]" in messages[0]["content"]
        return stream_response({"content": "[REPLY:#1]首答" if len(calls) == 1 else "[PASS]"})

    async def run():
        mock_provider(monkeypatch, respond)
        db, chat, gid = await setup(tmp_path, mode="auto", handles="a")
        await db.save(AgentInput(**API_MEMBER), gid)
        for text in ("@remote 开始", "继续"):
            await chat.send(gid, text)
            await asyncio.wait_for(chat.states[gid].worker, 5)
            agent = (await db.members(gid))[-1]
            assert agent["session_id"] == "api"
            assert await db.unseen_messages(gid, agent) == []
        rows = await db.history(gid)
        assert len(rows) == 5 and rows[1]["reply_to_id"] == rows[0]["id"]
        assert rows[1]["meta"]["usage"]["total_tokens"] == 13
        assert len(calls) == 4 and "建议优先回应" in calls[0][-1]["content"]
        assert {"role": "assistant", "content": "首答"} in calls[-1]
        assert "继续" in calls[-1][-1]["content"] and "收到" in calls[-1][-1]["content"]
        await db.message(gid, "human", "我", "X" * 50000)
        assert len((await db.recent_completed(gid))[0]["content"]) == 40000
    asyncio.run(run())


def test_db(tmp_path):
    async def run():
        db, _, gid = await setup(tmp_path)
        await db.init()
        assert [a["handle"] for a in await db.members(1)] == ["codex","agy"]
        assert len(await db.query("SELECT id FROM groups")) == 2
        await db.save(GroupInput(name="编辑"), gid)
        assert (await db.group(gid))["name"] == "编辑"
        await db.message(gid, "human", "我", "测试")
        await db.query("DELETE FROM groups WHERE id=?", gid)
        assert not await db.history(gid) and not await db.members(gid)
    asyncio.run(run())


def test_mentions():
    members = [dict(id=i, handle=h, enabled=i!=3) for i,h in enumerate(["a","bee","c-d","off"])]
    assert mentions("user@example.com", members) == [0,1,2]
    assert mentions("@BEE @bee @A @off", members) == [1,0]
    assert mentions("@ALL", members, 1) == [0,2]
    assert mentions("@C-d @A", members, 2) == [0]
    assert mentions("没有点名", members, 1) == []
    assert mentions("@unknown", members) == []


def test_context_and_concurrent_send(tmp_path, monkeypatch):
    prompts = []
    entered, release = asyncio.Event(), asyncio.Event()

    class Capture:
        async def turn(self, agent, prompt, cwd, emit):
            if agent["handle"] == "c":
                prompts.append(prompt)
                if len(prompts) == 1:
                    entered.set()
                    await release.wait()
            return TurnResult("reply-"+agent["handle"], "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Capture)

    async def run():
        db, chat, gid = await setup(tmp_path)
        first = await chat.send(gid, "first")
        await asyncio.wait_for(entered.wait(), 3)
        mid = await chat.send(gid, "@c second")
        release.set()
        await chat.states[gid].worker
        assert f"[#{first['id']} 我]: first" in prompts[0]
        assert all(t in prompts[0] for t in ("群聊协议","A @a","B @b","C @c","reply-a","reply-b"))
        assert prompts[1].splitlines() == [f"[#{mid['id']} 我]: @c second", "提示：最新消息直接 @了你，建议优先回应"]
        c = (await db.members(gid))[-1]
        assert c["session_id"] == "sid"
        assert c["last_seen_msg_id"] == (await db.history(gid))[-1]["id"]
    asyncio.run(run())


@pytest.mark.parametrize("mode,text,expected,cap", [
    ("mention","@b hi","B",False), ("mention","hello","ABC",False),
    ("mention","@a 接力","ABA",True), ("auto","@a hi","ABC",True),
    ("auto","@a 沉默","",False)
])
def test_rounds(tmp_path, monkeypatch, mode, text, expected, cap):
    class Script:
        async def turn(self, agent, prompt, cwd, emit):
            if "沉默" in text:
                return TurnResult(" [pass] ")
            return TurnResult("@"+agent["peers"][0] if "接力" in text else "ok")

    monkeypatch.setitem(ADAPTERS, "mock", Script)

    async def run():
        db, chat, gid = await setup(tmp_path, mode)
        await chat.send(gid, text)
        await asyncio.wait_for(chat.states[gid].worker, 3)
        rows = await db.history(gid)
        replies = [m for m in rows if m["sender_type"]=="agent"]
        if mode == "auto" and expected:
            assert len(replies) == 5
            assert {m["sender_name"] for m in replies} == set(expected)
        else:
            assert "".join(m["sender_name"] for m in replies) == expected
        assert any("上限" in m["content"] for m in rows) == cap
        if "沉默" in text:
            assert len(rows) == 1
    asyncio.run(run())


def test_abort(tmp_path, monkeypatch):
    started = asyncio.Event()

    class Slow:
        async def turn(self, agent, prompt, cwd, emit):
            await emit(AdapterEvent("partial"))
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setitem(ADAPTERS, "mock", Slow)

    async def run():
        db, chat, gid = await setup(tmp_path)
        await chat.send(gid, "@all")
        await asyncio.wait_for(started.wait(), 3)
        await asyncio.wait_for(chat.stop_group(gid), 3)
        rows = await db.history(gid)
        assert len(rows)==3 and rows[1]["status"]=="aborted"
        assert rows[1]["content"]=="partial" and "已停止" in rows[2]["content"]
        assert not chat.states[gid].active_tasks and not chat.states[gid].busy
        assert not (await db.members(gid))[0]["last_seen_msg_id"]
    asyncio.run(run())


@pytest.mark.parametrize("adapter,events", [
    (Codex(), [
        {"type":"thread.started","thread_id":"sid"},
        {"type":"item.completed","item":{"type":"error","severity":"warning","message":"ignored"}},
        {"type":"error","message":"Reconnecting... 2/5 (request timed out)"},
        {"type":"item.updated","item":{"type":"agent_message","text":"he"}},
        {"type":"item.completed","item":{"type":"agent_message","text":"hello","phase":"final_answer"}},
        {"type":"item.completed","item":{"type":"agent_message","text":""}},
        {"type":"turn.completed","usage":{"output_tokens":2}}
    ]),
    (Agy(), [
        {"event":"init","conversation_id":"sid","init":{"cwd":"D:\\AtoA"}},
        {"event":"step_update","step_update":{"conversation_id":"sid","step_index":0,"state":"DONE","step_type":"user_input"}},
        {"event":"step_update","step_update":{"conversation_id":"sid","step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"he"}},
        {"event":"step_update","step_update":{"conversation_id":"sid","step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"llo","usage":{"output_tokens":2}}},
        {"event":"result","result":{"conversation_id":"sid","status":"SUCCESS","response":"hello","usage":{"output_tokens":2}}}
    ]),
    (Claude(), [
        {"session_id":"sid","type":"stream_event","event":{"type":"content_block_delta","delta":{"text":"he"}}},
        {"type":"assistant","message":{"content":[{"type":"text","text":"hello"}]}},
        {"type":"result","result":"hello","usage":{"output_tokens":2}}
    ])
])
def test_cli(tmp_path, monkeypatch, adapter, events):
    keys = ["OPENAI_API_KEY","ANTHROPIC_API_KEY","GEMINI_API_KEY","GOOGLE_API_KEY"]
    for key in keys:
        monkeypatch.setenv(key, "dummy")
    monkeypatch.setattr(adapter, "resolve", lambda custom: "cli.exe")

    async def run():
        proc = Mock(returncode=0, stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        proc.stdin.drain = AsyncMock()
        proc.wait = AsyncMock(return_value=0)
        proc.stderr.feed_data(b'{"type":"error","message":"stderr"}\n')
        proc.stderr.feed_eof()
        for event in events:
            proc.stdout.feed_data((json.dumps(event)+"\n").encode())
        proc.stdout.feed_eof()
        spawn = AsyncMock(return_value=proc)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        emit = AsyncMock()
        agent = dict(cli_path="", session_id=None, effort="", model="")
        result = await adapter.turn(agent, "prompt", tmp_path, emit)
        assert result == TurnResult("hello","sid",{"output_tokens":2})
        assert [call.args[0].text for call in emit.await_args_list] == ["he","hello"]
        assert not set(keys).intersection(spawn.call_args.kwargs["env"])
        assert spawn.call_args.kwargs["cwd"] == tmp_path
        if os.name == "nt":
            assert spawn.call_args.kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
        if isinstance(adapter, Codex):
            proc.stdin.write.assert_called_once_with(b"prompt")
            assert "read-only" in spawn.call_args.args
            agent["session_id"] = "sid"
            args, _ = adapter.command("cli.exe",agent,"prompt",tmp_path)
            assert args[2]=="resume" and args[-2:]==["sid","-"]
            with pytest.raises(RuntimeError):
                adapter.parse({"type":"item.completed","item":{"type":"error","message":"fatal"}},result)
    asyncio.run(run())


def test_web(tmp_path):
    with TestClient(create_app(tmp_path / "web.db")) as client:
        assert client.get("/").status_code == client.get("/app.js").status_code == 200
        gid = client.post("/api/groups/demo-mock").json()["id"]
        path = f"/api/groups/{gid}"
        agents = client.get(path+"/agents").json()
        assert len(agents)==3 and all(a["adapter_type"]=="mock" for a in agents)
        assert client.get(path).json()["mode"] == "auto"
        with client.websocket_connect(f"/ws/groups/{gid}") as ws:
            assert ws.receive_json()["type"] == "group_status"
            assert client.post(path+"/messages",json={"content":"@blue hello"}).is_success
            kinds = set()
            while True:
                event = ws.receive_json()
                kinds.add(event["type"])
                if event["type"]=="group_status" and not event["data"]["busy"]:
                    break
            assert {"message_created","message_delta","agent_status","message_updated"} <= kinds
        rows = client.get(path+"/messages").json()
        assert len(rows)==5 and rows[1]["status"]=="completed" and "hello" in rows[1]["content"]
        assert rows[1]["reply_to_id"] == rows[0]["id"]
        assert rows[-1]["reply_to_id"] == rows[1]["id"]
        assert client.post("/api/groups/1/messages", json={
            "content":"wrong group", "reply_to_id":rows[0]["id"]}).status_code == 422
        member = path+"/agents/"+str(agents[0]["id"])
        assert client.get(member).json()["session_id"]
        assert client.post(member+"/reset-session").is_success
        assert client.get(member).json()["session_id"] is None
        assert client.patch(member,json={"enabled":False}).json()["enabled"] is False
        assert client.post(path+"/clear").is_success
        assert not client.get(path+"/messages").json()
        assert client.delete(member).is_success
        assert client.delete(path).is_success
        assert client.get(path).status_code==404


def test_ark_turn_private_env_and_bootstrap(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("ARKCLI_HOME", str(tmp_path))
    monkeypatch.delenv("ARK_AGENT_PLAN_API_KEY", raising=False)
    secret = "test-ark-private-1234"
    agent = dict(api_key=secret, cli_path="", session_id=None, model="", effort="")
    adapter = ArkSub()
    monkeypatch.setattr(adapter, "resolve", lambda _: "codex.exe")

    async def run():
        proc = Mock(returncode=1, stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        proc.stdin.drain = AsyncMock()
        proc.wait = AsyncMock(return_value=1)
        proc.stdout.feed_eof()
        proc.stderr.feed_data(f"{secret}{'x' * 2970} failed: {secret}".encode())
        proc.stderr.feed_eof()
        spawn = AsyncMock(return_value=proc)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        with pytest.raises(RuntimeError) as error:
            await adapter.turn(agent, "prompt", tmp_path, AsyncMock())
        assert str(error.value).endswith("failed: ****")
        assert "private-1234" not in str(error.value)
        assert spawn.call_args.kwargs["env"]["ARK_AGENT_PLAN_API_KEY"] == secret
        assert secret not in str(spawn.call_args.args)
        assert spawn.call_args.args[:4] == ("codex.exe", "exec", "-p", "ark-agent-plan")
        proc.stdin.write.assert_called_once_with(b"prompt")

    asyncio.run(run())
    assert "ARK_AGENT_PLAN_API_KEY" not in os.environ
    config = (home / "ark-agent-plan.config.toml").read_text("utf8")
    assert secret not in config
    assert 'base_url = "https://ark.cn-beijing.volces.com/api/plan/v3"' in config
    assert find_ark_profile() == dict(profile="ark-agent-plan", model="doubao-seed-evolving",
                                      effort="medium", env_key="ARK_AGENT_PLAN_API_KEY")


def test_ark_key_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CUSTOM_ARK_KEY", " custom ")
    monkeypatch.setenv("ARK_AGENT_PLAN_API_KEY", " fallback ")
    adapter = ArkSub()
    assert adapter.extra_env({"api_key": "env:CUSTOM_ARK_KEY"}) == {"ARK_AGENT_PLAN_API_KEY": "custom"}
    assert adapter.extra_env({}) == {"ARK_AGENT_PLAN_API_KEY": "fallback"}
    monkeypatch.delenv("CUSTOM_ARK_KEY")
    with pytest.raises(RuntimeError, match="CUSTOM_ARK_KEY"):
        adapter.extra_env({"api_key": "env:CUSTOM_ARK_KEY"})
    with pytest.raises(RuntimeError, match="missing.config.toml"):
        adapter.extra_env({"profile": "missing"})
    config = tmp_path / "ark-agent-plan.config.toml"
    config.write_text("invalid = [")
    with pytest.raises(RuntimeError, match="配置"):
        adapter.extra_env({})
    assert config.read_text() == "invalid = ["


def test_ark_sub_models_and_command(tmp_path, monkeypatch):
    codex = tmp_path / ".codex"
    ark = tmp_path / ".arkcli"
    codex.mkdir()
    ark.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("ARKCLI_HOME", str(ark))
    monkeypatch.setenv("ARK_AGENT_PLAN_API_KEY", "test-only")
    monkeypatch.setattr(Codex, "detect", AsyncMock(return_value=BinaryStatus(
        available=True, path="codex.cmd", version="1.0")))
    adapter = ArkSub()
    status = asyncio.run(adapter.detect(tmp_path))
    assert status.available and status.version == "就绪（在成员中填 Key 即可用）· 1.0"
    assert not list(codex.iterdir())
    (codex / "alt.config.toml").write_text(
        'model_provider="other"\n[model_providers.other]\nbase_url="https://ark.example"\nenv_key="ALT_KEY"')
    assert find_ark_profile()["env_key"] == "ALT_KEY"
    assert adapter.extra_env({"api_key": "private"}) == {"ALT_KEY": "private"}
    assert not (codex / "ark-agent-plan.config.toml").exists()
    (codex / "ark-agent-plan.config.toml").write_text(
        'model="glm-5.4"\nmodel_provider="volc"\nmodel_reasoning_effort="medium"')
    config = ark / "config.yaml"
    config.write_text("profiles:\n  plan:\n    type: coding-plan\n"
                      "    resources: {text: {default: doubao-seed-evolving}}\n")
    assert read_arkcli_default() == "doubao-seed-evolving"
    status = asyncio.run(adapter.detect(tmp_path))
    assert status.available and status.version == "ark-agent-plan · 1.0"
    proc = Mock(returncode=0)
    proc.communicate = AsyncMock(return_value=(json.dumps({
        "current_default": "live-model", "items": [
            {"id": "live-model"}, {"id": "new-model"}, {"id": "new-model"},
            {"id": "glm-5.3", "invocable": False}]}).encode(), None))
    with monkeypatch.context() as patch:
        patch.setattr("shutil.which", lambda *a, **kw: "arkcli.exe")
        spawn = AsyncMock(return_value=proc)
        patch.setattr(asyncio, "create_subprocess_exec", spawn)
        result = asyncio.run(adapter.list_models(tmp_path))
        assert spawn.call_args.args == ("arkcli.exe", "resources", "list", "--modality", "text", "--format", "json")
        assert spawn.call_args.kwargs["env"]["ARKCLI_NO_UPDATE_NOTIFIER"] == "1"
    ids = [m["id"] for m in result["models"]]
    assert ids == ["live-model", "new-model"]
    agent = dict(session_id=None, model="", effort="medium")
    args, _ = ArkSub().command("codex.cmd", agent, "hi", tmp_path)
    assert args[args.index("-m") + 1] == "live-model"
    monkeypatch.setattr("shutil.which", lambda *a, **kw: None)
    result = asyncio.run(adapter.list_models(tmp_path))
    assert result["models"][0]["label"] == "doubao-seed-evolving · 套餐默认"
    assert [m["id"] for m in result["models"]] == PLAN_MODELS
    for permission in ("chat", "read", "edit", "dev"):
        for sid in (None, "sid"):
            for model in ("", "kimi-k3.1-pro"):
                args, stdin = adapter.command("codex.cmd", agent | dict(session_id=sid, model=model),
                                              'a & "b"', tmp_path, permission)
                assert args[:4] == ["codex.cmd", "exec", "-p", "ark-agent-plan"]
                assert args[args.index("-m") + 1] == (model or "doubao-seed-evolving")
                assert ("approval_policy=never" in args) == (permission != "chat")
                assert '"' not in "".join(args) and stdin == 'a & "b"'
                if sid:
                    assert args[4] == "resume" and args[-2] == sid and "-s" not in args
                else:
                    sandbox = "workspace-write" if permission in ("edit", "dev") else "read-only"
                    assert args[args.index("-s") + 1] == sandbox
    monkeypatch.delenv("ARK_AGENT_PLAN_API_KEY")
    status = asyncio.run(adapter.detect(tmp_path))
    assert status.available and "在成员中填 Key" in status.version
    with pytest.raises(RuntimeError, match="ARK_AGENT_PLAN_API_KEY"):
        adapter.command("codex.cmd", agent, "hi", tmp_path)


def test_ark_web_crud(tmp_path, monkeypatch):
    for adapter in (Codex, Agy, Claude):
        monkeypatch.setattr(adapter, "detect", AsyncMock(return_value=BinaryStatus(available=False)))
        monkeypatch.setattr(adapter, "list_models", AsyncMock(return_value={"models": []}))
    resources = AsyncMock(side_effect=[{}, {"items": [], "current_default": "fresh"}])
    monkeypatch.setattr("backend.adapters.ark_cli._resources", resources)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("ARKCLI_HOME", str(tmp_path))
    with TestClient(create_app(tmp_path / "ark.db")) as client:
        path = "/api/groups/1/agents"
        member = dict(display_name="方案评审", handle="ark", adapter_type="ark",
                      model="doubao-seed-evolving", permission="dev")
        secret = "private-test-key-6789"
        created = client.post(path, json=member | {"api_key": f" {secret} ", "api_base_url": "ignored"})
        assert created.is_success
        item = f"{path}/{created.json()['id']}"
        assert member.items() <= client.get(item).json().items()
        for response in (created, client.get(item), client.patch(item, json={"api_key": "  "})):
            body = response.json()
            assert body["has_api_key"] and body["api_key_hint"] == "****6789"
            assert "api_key" not in body and secret not in response.text
            assert body["api_base_url"] == "" and body["permission"] == "dev"
        assert secret not in client.get(path).text
        assert client.patch(item, json={"api_key": "env:1-invalid"}).status_code == 422
        updated = client.patch(item, json={"api_key": " env:CUSTOM_ARK_KEY "}).json()
        assert updated["api_key_hint"] == "env:CUSTOM_ARK_KEY"
        assert not client.patch(item, json={"clear_api_key": True}).json()["has_api_key"]
        assert client.get(item).json()["api_key_hint"] == ""
        assert client.patch(item, json=API_MEMBER).json()["has_api_key"]
        assert not client.patch(item, json=member | {"api_key": ""}).json()["has_api_key"]
        assert "ark" in client.get("/api/diagnostics").json()
        for _ in range(2):
            assert client.get("/api/models").json()["ark"]["default_model"] == PLAN_MODELS[0]
        assert client.get("/api/models?refresh=1").json()["ark"]["default_model"] == "fresh"
        assert resources.await_count == 2
        assert client.patch(item, json={"model": ""}).json()["model"] == ""
        assert client.delete(item).is_success


def test_models_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr("backend.adapters.ark_cli._resources", AsyncMock(return_value={}))
    cache = tmp_path / "models_cache.json"
    cache.write_text(json.dumps({"models": [
        {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "visibility": "list",
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}]},
        {"slug": "hidden-model", "display_name": "Hidden", "visibility": "hide",
         "supported_reasoning_levels": [{"effort": "low"}]},
    ]}), "utf8")
    (tmp_path / "ark-agent-plan.config.toml").write_text(
        'model = "deepseek-v4.1-flash"\nmodel_provider = "volcengine-agent-plan"\nmodel_reasoning_effort = "medium"\n',
        "utf8",
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    parsed = Agy.parse_models_output("Fetching available models...\ngemini-4-neon-high\tGemini Neon (High)\nclaude-opus-5-5-medium\tClaude Opus 5.5 (Medium)\n")
    assert [m["id"] for m in parsed] == ["gemini-4-neon-high", "claude-opus-5-5-medium"]
    assert parsed[0]["label"] == "Gemini Neon (High)"
    codex_res = asyncio.run(Codex().list_models(tmp_path))
    assert [m["id"] for m in codex_res["models"]] == ["gpt-6.3-astra"]
    assert codex_res["models"][0]["efforts"] == ["low", "medium"]
    assert codex_res["profiles"][0]["id"] == "ark-agent-plan"
    assert codex_res["profiles"][0]["model"] == "deepseek-v4.1-flash"

    c = Codex()
    a1, _ = c.command("codex.cmd", {"session_id": None, "profile": "ark-agent-plan", "model": "", "effort": ""}, "hi", tmp_path)
    assert a1[:4] == ["codex.cmd", "exec", "-p", "ark-agent-plan"]
    a2, _ = c.command("codex.cmd", {"session_id": "sid", "profile": "ark-agent-plan", "model": "", "effort": ""}, "hi", tmp_path)
    assert a2[:5] == ["codex.cmd", "exec", "-p", "ark-agent-plan", "resume"]

    monkeypatch.setattr(Agy, "list_models", AsyncMock(return_value={"models": parsed, "efforts": Agy.default_efforts}))
    with TestClient(create_app(tmp_path / "models.db")) as client:
        res = client.get("/api/models")
        assert res.status_code == 200
        body = res.json()
        assert body["codex"]["models"][0]["id"] == "gpt-6.3-astra"
        assert body["codex"]["profiles"][0]["id"] == "ark-agent-plan"
        assert body["agy"]["models"][0]["id"] == "gemini-4-neon-high"
        assert body["mock"]["models"] == []
        assert len(body["api"]["presets"]) == 7
        assert body["api"]["efforts"] == ["low", "medium", "high"]


def test_legacy_receipts(tmp_path):
    async def run():
        db, _, gid = await setup(tmp_path)
        await db.message(1, "human", "我", "foreign")
        first = await db.message(gid, "human", "我", "first")
        second = await db.message(gid, "human", "我", "second")
        await db.query("ALTER TABLE messages DROP COLUMN reply_to_id")
        await db.query("DROP TABLE agent_seen")
        await db.query("UPDATE agents SET session_id='sid',last_seen_msg_id=? WHERE group_id=?",
                       first["id"], gid)
        await db.init()
        a, b, _ = await db.members(gid)
        assert await db.unseen_messages(gid, a) == [second]
        await db.mark_seen(a["id"], [second["id"], second["id"]])
        await db.mark_seen(a["id"], [first["id"]])
        await db.init()
        assert (await db.members(gid))[0]["last_seen_msg_id"] == second["id"]
        assert not await db.unseen_messages(gid, a)
        assert await db.unseen_messages(gid, dict(a, session_id=None)) == [first, second]
        await db.reset(gid, a["id"])
        assert not await db.query("SELECT * FROM agent_seen WHERE agent_id=?", a["id"])
        assert await db.unseen_messages(gid, b) == [second]
        await db.reset(gid, clear=True)
        assert not await db.query("SELECT * FROM agent_seen")
    asyncio.run(run())


def test_parallel_out_of_order(tmp_path, monkeypatch):
    barrier = asyncio.Barrier(2)
    first_live = asyncio.Event()
    finish_a = asyncio.Event()
    prompts = {"a": [], "b": []}

    class Race:
        async def turn(self, agent, prompt, cwd, emit):
            h = agent["handle"]
            prompts[h].append(prompt)
            if len(prompts[h]) > 1:
                return TurnResult("[PASS]", h)
            await barrier.wait()
            if h == "a":
                await emit(AdapterEvent("a-live"))
                first_live.set()
                await finish_a.wait()
                return TurnResult("a-late", h)
            await first_live.wait()
            return TurnResult("b-early", h)

    monkeypatch.setitem(ADAPTERS, "mock", Race)

    async def run():
        db, chat, gid = await setup(tmp_path, "auto", 1, "ab")
        state = chat.states[gid]
        events = asyncio.Queue()
        state.listeners.add(events)
        await chat.send(gid, "@b start")
        while (await events.get())["type"] != "message_updated":
            pass
        rows = await db.history(gid)
        assert [m["status"] for m in rows] == ["completed", "streaming", "completed"]
        finish_a.set()
        await state.worker
        assert len(prompts["b"]) == 2
        assert "a-late" in prompts["b"][1] and "b-early" not in prompts["b"][1]
        assert "b-early" in prompts["a"][1] and "a-late" not in prompts["a"][1]
        assert state.followup_hops == 0
        for agent in await db.members(gid):
            assert not await db.unseen_messages(gid, agent)
    asyncio.run(asyncio.wait_for(run(), 4))


def test_fragmented_headers_and_refund(tmp_path, monkeypatch):
    calls = []
    times = []

    class Headers:
        async def turn(self, agent, prompt, cwd, emit):
            calls.append(agent["handle"])
            if len(calls) == 1:
                target = agent["history"][0]["id"]
                text = f" [REPLY:#{target}][DELAY:0.2]\n@c @b hi"
            else:
                text = "[PASS]" if agent["handle"] == "c" else "[DELAY:3]  "
            for i in range(1, len(text)+1):
                if text[i-1] == "@":
                    times.append(asyncio.get_running_loop().time())
                await emit(AdapterEvent(text[:i]))
                if text[i-1] == "@":
                    times.append(asyncio.get_running_loop().time())
            return TurnResult(text, "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Headers)

    async def run():
        db, chat, gid = await setup(tmp_path, "mention", 1)
        state = chat.states[gid]
        events = asyncio.Queue()
        state.listeners.add(events)
        first = await chat.send(gid, "@a go")
        await state.worker
        assert calls == ["a", "c", "b"]
        assert times[1] - times[0] >= .18
        rows = await db.history(gid)
        assert len(rows) == 2 and rows[1]["content"] == "@c @b hi"
        assert rows[1]["reply_to_id"] == first["id"] and state.followup_hops == 0
        while not events.empty():
            event = events.get_nowait()
            if event["type"] in ("message_created", "message_delta"):
                assert "[" not in str(event["data"])
    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("hops", [0, 1, 5])
def test_parallel_budget(tmp_path, monkeypatch, hops):
    calls = []
    barrier = asyncio.Barrier(6)
    running = peak = 0

    class Flood:
        async def turn(self, agent, prompt, cwd, emit):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            calls.append(agent["handle"])
            if len(calls) <= 6:
                await barrier.wait()
            await asyncio.sleep(.01)
            running -= 1
            return TurnResult("@all again", "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Flood)

    async def run():
        db, chat, gid = await setup(tmp_path, "auto", hops, "abcdefgh")
        await chat.send(gid, "@a go")
        state = chat.states[gid]
        await state.worker
        rows = await db.history(gid)
        assert len(calls) == 8 + hops and peak == 6 and state.followup_hops == hops
        assert sum(m["sender_type"] == "agent" for m in rows) == len(calls)
        assert sum("上限" in m["content"] for m in rows) == 1
        assert not state.dirty_agents and not state.active_tasks
    asyncio.run(asyncio.wait_for(run(), 5))


def test_parallel_stop_and_live_rest(tmp_path, monkeypatch):
    stopped = set()

    class Live:
        async def turn(self, agent, prompt, cwd, emit):
            try:
                await emit(AdapterEvent("start"))
                await emit(AdapterEvent("live-" + agent["handle"]))
                await asyncio.Event().wait()
            finally:
                stopped.add(agent["handle"])

    monkeypatch.setitem(ADAPTERS, "mock", Live)
    app = create_app(tmp_path / "stop.db")
    with TestClient(app) as client:
        gid = client.post("/api/groups", json={"name":"test", "mode":"auto"}).json()["id"]
        path = f"/api/groups/{gid}"
        for h in "ab":
            client.post(path+"/agents", json={"display_name":h,"handle":h,"adapter_type":"mock"})
        with client.websocket_connect(f"/ws/groups/{gid}") as ws:
            first = client.post(path+"/messages", json={"content":"go"}).json()
            live = set()
            while len(live) < 2:
                event = ws.receive_json()
                if event["type"] == "message_delta" and event["data"]["content"].startswith("live"):
                    live.add(event["data"]["id"])
            assert {m["content"] for m in client.get(path+"/messages").json() if m["id"] in live} == {
                "live-a", "live-b"}
            assert client.post(path+"/clear").status_code == 409
            second = client.post(path+"/messages", json={"content":"again","reply_to_id":first["id"]})
            assert second.is_success and second.json()["reply_to_id"] == first["id"]
            assert client.post(path+"/stop").is_success
            rows = client.get(path+"/messages").json()
            assert [m["status"] for m in rows if m["id"] in live] == ["aborted"]*2
            state = app.state.chat.states[gid]
            assert stopped == {"a","b"} and not state.busy and not state.streaming
            assert not state.active_tasks and not state.active_adapters and not state.dirty_agents
            assert set(state.status.values()) == {"idle"}


def test_chime_in_during_followup(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class Chime:
        async def turn(self, agent, prompt, cwd, emit):
            calls.append((agent["handle"], prompt))
            if len(calls) == 1:
                return TurnResult("first response", "sid")
            if len(calls) == 3:
                entered.set()
                await release.wait()
            return TurnResult("[PASS]", "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Chime)

    async def run():
        db, chat, gid = await setup(tmp_path, "auto", 1, "ab")
        await chat.send(gid, "old question")
        state = chat.states[gid]
        await entered.wait()
        assert state.followup_hops == 1
        busy = calls[-1][0]
        await chat.send(gid, "new question")
        assert state.followup_hops == 0 and state.generation == 2 and state.dirty_agents
        release.set()
        await state.worker
        assert len(calls) == 5 and state.followup_hops == 0
        last = [p for h, p in calls if h == busy][-1]
        assert "new question" in last and "old question" not in last
    asyncio.run(asyncio.wait_for(run(), 4))


def test_error_retry(tmp_path, monkeypatch):
    prompts = []

    class Retry:
        async def turn(self, agent, prompt, cwd, emit):
            prompts.append(prompt)
            if len(prompts) == 2:
                raise RuntimeError("CLI failed")
            return TurnResult("ok", "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Retry)

    async def run():
        db, chat, gid = await setup(tmp_path, "auto", 0, "a")
        for text in ("initial", "missed", "retry"):
            await chat.send(gid, text)
            await chat.states[gid].worker
        assert "missed" in prompts[-1] and "initial" not in prompts[-1]
        assert (await db.history(gid))[3]["status"] == "error"
    asyncio.run(run())


def test_stop_during_delay(tmp_path, monkeypatch):
    entered = asyncio.Event()

    class Delayed:
        async def turn(self, agent, prompt, cwd, emit):
            entered.set()
            await emit(AdapterEvent("[DELAY:10]hidden"))
            return TurnResult("[DELAY:10]hidden", "sid")

    monkeypatch.setitem(ADAPTERS, "mock", Delayed)

    async def run():
        db, chat, gid = await setup(tmp_path, "auto", 1, "a")
        await chat.send(gid, "go")
        await entered.wait()
        state = chat.states[gid]
        assert not state.streaming and list(state.status.values()) == ["thinking"]
        await chat.stop_group(gid)
        assert [m["sender_type"] for m in await db.history(gid)] == ["human", "system"]
        assert not await db.query("SELECT * FROM agent_seen")
    asyncio.run(asyncio.wait_for(run(), 2))


def test_stop_awaits_both_cli_trees(tmp_path, monkeypatch):
    processes, killed = [], []
    ready = asyncio.Event()
    both_killing = asyncio.Barrier(2)

    async def spawn(*args, **kwargs):
        proc = Mock(returncode=None, stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        proc.stdin.drain = AsyncMock()
        proc.stderr.feed_eof()
        processes.append(proc)
        if len(processes) == 2:
            ready.set()
        return proc

    async def kill(proc):
        await both_killing.wait()
        proc.returncode = -1
        killed.append(proc)

    monkeypatch.setitem(ADAPTERS, "mock", Codex)
    monkeypatch.setattr(Codex, "resolve", lambda self, custom: "cli.exe")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr("backend.adapters.base.kill_tree", kill)

    async def run():
        _, chat, gid = await setup(tmp_path, "auto", 1, "ab")
        await chat.send(gid, "go")
        await ready.wait()
        await chat.stop_group(gid)
        assert len(killed) == 2 and set(killed) == set(processes)
        assert not chat.states[gid].busy
    asyncio.run(asyncio.wait_for(run(), 4))


def test_phase2_migration(tmp_path):
    async def run():
        db, _, gid = await setup(tmp_path)
        msg = await db.message(gid, "human", "我", "历史记录")
        await db.query("ALTER TABLE groups DROP COLUMN workspace_path")
        await db.query("ALTER TABLE agents DROP COLUMN permission")
        for column in ("api_key", "api_base_url"):
            await db.query(f"ALTER TABLE agents DROP COLUMN {column}")
        for _ in range(2):
            await db.init()
            assert (await db.group(gid))["workspace_path"] == ""
            assert [a["permission"] for a in await db.members(gid)] == ["chat"] * 3
            assert all(a["api_key"] == a["api_base_url"] == "" for a in await db.members(gid))
            assert await db.history(gid) == [msg]
    asyncio.run(run())


def test_workspace_api(tmp_path):
    repo = tmp_path / "项目 space"
    repo.mkdir()
    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    tracked = repo / "代码.txt"
    tracked.write_text("old\n", "utf8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "-m", "base")
    assert validate_workspace("  ") == ""
    assert validate_workspace(f" {repo} ") == str(repo.resolve())
    with pytest.raises(ValueError):
        validate_workspace(str(tracked))
    with TestClient(create_app(tmp_path / "api.db")) as client:
        path = "/api/groups/1"
        ws = path + "/workspace"
        assert not client.get(ws).json()["bound"]
        assert client.get("/api/fs/dirs").json()["dirs"]
        listing = client.get("/api/fs/dirs", params={"path": str(tmp_path)}).json()
        assert {"name": repo.name, "path": str(repo)} in listing["dirs"]
        assert client.patch(path, json={"workspace_path": str(repo/"missing")}).status_code == 422
        assert client.post("/api/groups", json={"name":"x","workspace_path":str(tracked)}).status_code == 422
        assert client.patch(path, json={"workspace_path": str(repo)}).is_success
        assert client.get(ws).json()["dirty_count"] == 0
        tracked.write_text("new\n", "utf8")
        (repo/"new file").write_text("<script>" + "x"*34000, "utf8")
        info = client.get(ws).json()
        assert info["branch"] == "main" and info["dirty_count"] == 2
        assert {c["path"]:c["status"] for c in info["changes"]} == {"代码.txt":"M","new file":"??"}
        def diff(name):
            return client.get(ws+"/diff", params={"file":name})
        assert "+new" in diff(tracked.name).json()["diff"]
        assert "-old" in client.get(ws+"/diff").json()["diff"]
        preview = diff("new file").json()
        assert preview["diff"].startswith("<script>") and preview["truncated"]
        for bad in ("../api.db", "-p", str(tmp_path/"api.db")):
            assert diff(bad).status_code == 422
        git("add", tracked.name)
        assert "+new" in diff(tracked.name).json()["diff"]
        tracked.write_text("z"*40000, "utf8")
        result = diff(tracked.name).json()
        assert result["truncated"] and len(result["diff"].encode()) <= 32768


@pytest.mark.parametrize("permission", ["chat","read","edit","dev"])
def test_cli_permissions(tmp_path, permission):
    agent = dict(effective_permission=permission, session_id=None, model="", effort="")
    write = permission in ("edit", "dev")
    args, _ = Claude().command("claude.exe", agent, "hi", tmp_path)
    tools = "" if permission=="chat" else "Read,Glob,Grep,LS"
    assert args[args.index("--tools")+1] == tools + (",Edit,Write" if write else "") + (",Bash" if permission=="dev" else "")
    assert ("acceptEdits" in args) == write
    args, _ = Agy().command("agy.exe", agent, "hi", tmp_path)
    settings = Path(args[args.index("--settings")+1])
    assert settings.name == ("agy-settings.json" if permission=="chat" else f"agy-settings-{permission}.json")
    rules = json.loads(settings.read_text())["permissions"]
    capabilities = ["read_file(*)","write_file(*)","command(*)","mcp(*)"]
    count = ["chat","read","edit","dev"].index(permission)
    assert rules.get("allow",[]) == capabilities[:count]
    assert set(rules["deny"]) == set(capabilities[count:])
    assert ("--sandbox" in args) == (permission!="chat")
    assert ("accept-edits" in args) == (permission=="edit")
    assert ("--dangerously-skip-permissions" in args) == (permission=="dev")
    for sid in (None, "sid"):
        agent["session_id"] = sid
        args, stdin = Codex().command("codex.cmd", agent, 'a & "b"', tmp_path)
        assert stdin == 'a & "b"' and not any(re.search(r'[%!&|<>^"\r\n]', a) for a in args)
        assert ("approval_policy=never" in args) == (permission!="chat")
        if sid:
            assert "resume" in args and "-C" not in args and "-s" not in args
        else:
            assert args[args.index("-C")+1] == str(tmp_path)
            assert args[args.index("-s")+1] == ("workspace-write" if write else "read-only")


def test_activity_parsing():
    result = TurnResult()
    cli = Codex()
    item = dict(type="command_execution", id="test", command="pytest")
    cli.parse(dict(type="item.started", item=item), result)
    cli.parse(dict(type="item.completed", item=dict(item, exit_code=0)), result)
    cli.parse(dict(type="item.completed", item=dict(type="file_change",
              changes=[dict(path="app.py", kind="update")])), result)
    assert len(result.activities)==2 and result.activities[0]["exit_code"] == 0
    assert result.activities[1]["paths"] == ["app.py"]
    for _ in range(2):
        Agy().parse(dict(event="step_update", step_update=dict(
            step_type="tool", tool_name="read_file", step_index=2,
            tool_info=dict(parameters=dict(Path="D:\\proj\\hello.txt")))), result)
    Claude().parse(dict(type="assistant", message=dict(content=[dict(type="tool_use",name="Write")])), result)
    assert [a["summary"] for a in result.activities] == ["运行 pytest","修改 app.py","read_file hello.txt","Write"]


def test_writers_and_reader(tmp_path, monkeypatch):
    active = set()
    overlap = asyncio.Event()
    calls = []

    class Probe:
        async def turn(self, agent, prompt, cwd, emit):
            perm = agent["effective_permission"]
            assert cwd == tmp_path and str(tmp_path) in prompt and "@a [开发执行]" in prompt
            assert not (perm in ("dev","edit") and active & {"dev","edit"})
            active.add(perm)
            calls.append(perm)
            if {"dev","read"} <= active:
                overlap.set()
            await overlap.wait()
            await emit(AdapterEvent(activity="查看 app.py"))
            active.remove(perm)
            return TurnResult("ok","sid",activities=[dict(kind="tool",summary="查看 app.py")])

    monkeypatch.setitem(ADAPTERS,"mock",Probe)
    async def run():
        db, chat, gid = await setup(tmp_path,"auto",0)
        await db.query("UPDATE groups SET workspace_path=? WHERE id=?",str(tmp_path),gid)
        for a, perm in zip(await db.members(gid), ("dev","edit","read")):
            await db.query("UPDATE agents SET permission=? WHERE id=?",perm,a["id"])
        state = chat.states[gid]
        events = asyncio.Queue()
        state.listeners.add(events)
        await chat.send(gid,"go")
        await state.worker
        assert calls == ["dev","read","edit"]
        log = [events.get_nowait() for _ in range(events.qsize())]
        assert sum(e["type"]=="workspace_updated" and e["data"]["group_id"]==gid for e in log)==2
        assert {"排队等写锁","正在操作代码","查看 app.py"} <= {e["data"].get("note") for e in log}
        rows = [m for m in await db.history(gid) if m["sender_type"]=="agent"]
        assert {m["meta"]["permission"] for m in rows} == set(calls)
        assert all(m["meta"]["activities"] for m in rows)
    asyncio.run(asyncio.wait_for(run(),5))


def test_unbound_degrades_to_chat(tmp_path, monkeypatch):
    seen = []
    class Probe:
        async def turn(self, agent, prompt, cwd, emit):
            seen.append((agent["effective_permission"],cwd,agent["session_id"]))
            return TurnResult("ok","chat-session")
    monkeypatch.setitem(ADAPTERS,"mock",Probe)
    async def run():
        db, chat, gid = await setup(tmp_path,handles="a")
        await db.query("UPDATE agents SET permission='dev',session_id='old' WHERE group_id=?",gid)
        await chat.send(gid,"go")
        await chat.states[gid].worker
        assert seen == [("chat",db.sandbox,None)]
        assert (await db.members(gid))[0]["session_id"] is None
    asyncio.run(run())


def test_stop_queued_writer(tmp_path, monkeypatch):
    entered = []
    class Waiting:
        async def turn(self, agent, prompt, cwd, emit):
            entered.append(agent["handle"])
            await asyncio.Event().wait()

    monkeypatch.setitem(ADAPTERS, "mock", Waiting)
    async def run():
        db, chat, gid = await setup(tmp_path, "auto", 0, "ab")
        await db.query("UPDATE groups SET workspace_path=? WHERE id=?", str(tmp_path), gid)
        await db.query("UPDATE agents SET permission='dev' WHERE group_id=?", gid)
        state = chat.states[gid]
        events = asyncio.Queue()
        state.listeners.add(events)
        await chat.send(gid, "go")
        while (await events.get())["data"].get("note") != "排队等写锁":
            pass
        await chat.stop_group(gid)
        assert entered == ["a"]
        assert not state.write_lock.locked() and not state.writers and not state.active_tasks
    asyncio.run(asyncio.wait_for(run(), 4))


def test_workspace_socket_and_sessions(tmp_path, monkeypatch):
    class Probe:
        async def turn(self, agent, prompt, cwd, emit):
            await emit(AdapterEvent(activity="运行 pytest"))
            return TurnResult("ok", agent["handle"], activities=[dict(kind="command", summary="运行 pytest")])

    monkeypatch.setitem(ADAPTERS, "mock", Probe)
    with TestClient(create_app(tmp_path/"sessions.db")) as client:
        gid = client.post("/api/groups", json=dict(name="项目",workspace_path=str(tmp_path))).json()["id"]
        base = f"/api/groups/{gid}"
        agents = base+"/agents"
        for h in "ab":
            assert client.post(agents, json=dict(handle=h, display_name=h, adapter_type="mock",
                                                 permission="dev")).is_success
        with client.websocket_connect(f"/ws/groups/{gid}") as ws:
            assert ws.receive_json()["type"]=="group_status"
            assert client.post(base+"/messages",json={"content":"go"}).is_success
            events = []
            while True:
                event = ws.receive_json()
                events.append(event)
                if event["type"]=="group_status" and not event["data"]["busy"]:
                    break
            assert [e["data"] for e in events if e["type"]=="workspace_updated"] == [{"group_id":gid}]*2
            assert any(e["data"].get("note")=="运行 pytest" for e in events)
        a,b = client.get(agents).json()
        assert [a["session_id"],b["session_id"]] == ["a","b"]
        assert client.patch(agents+"/"+str(a["id"]), json=dict(permission="read",handle="a")).is_success
        assert [a["session_id"] for a in client.get(agents).json()] == [None,"b"]
        assert client.patch(base,json={"workspace_path":""}).is_success
        assert [a["session_id"] for a in client.get(agents).json()] == [None,None]
        assert len(client.get(base+"/messages").json()) == 3
