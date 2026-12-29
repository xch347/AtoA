import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .models import AgentInput, GroupInput
from .paths import APP_ROOT as ROOT, DATA_DIR


class Database:
    def __init__(self, path: Path = DATA_DIR / "atoa.db"):
        self.path = path
        self.sandbox = path.parent / "chat_sandbox"

    def _transaction(self, operation):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            return operation(db)

    async def run(self, operation):
        return await asyncio.to_thread(self._transaction, operation)

    async def query(self, sql: str, *args) -> list[dict]:
        def execute(db):
            rows = [dict(r) for r in db.execute(sql, args)]
            for row in rows:
                if "meta" in row:
                    row["meta"] = json.loads(row["meta"])
                if "enabled" in row:
                    row["enabled"] = bool(row["enabled"])
            return rows
        return await self.run(execute)

    async def one(self, sql: str, *args) -> dict:
        rows = await self.query(sql, *args)
        if not rows:
            raise LookupError("群聊或成员不存在")
        return rows[0]

    async def init(self):
        self.sandbox.mkdir(parents=True, exist_ok=True)

        def setup(db):
            db.executescript("""
            CREATE TABLE IF NOT EXISTS groups(
             id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, topic TEXT, mode TEXT, max_hops INTEGER);
            CREATE TABLE IF NOT EXISTS agents(
             id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER REFERENCES groups ON DELETE CASCADE,
             display_name TEXT, handle TEXT COLLATE NOCASE, adapter_type TEXT, profile TEXT DEFAULT '',
             model TEXT, effort TEXT, role_prompt TEXT, cli_path TEXT, enabled INTEGER,
             session_id TEXT, last_seen_msg_id INTEGER DEFAULT 0, UNIQUE(group_id,handle));
            CREATE TABLE IF NOT EXISTS messages(
             id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER REFERENCES groups ON DELETE CASCADE,
             sender_type TEXT, sender_name TEXT, agent_id INTEGER, content TEXT, status TEXT, reply_to_id INTEGER,
             created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), meta TEXT DEFAULT '{}');
            CREATE INDEX IF NOT EXISTS history ON messages(group_id,id);
            CREATE TABLE IF NOT EXISTS agent_seen(
             agent_id INTEGER REFERENCES agents(id) ON DELETE CASCADE,
             message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,
             PRIMARY KEY(agent_id,message_id));
            CREATE INDEX IF NOT EXISTS seen_message ON agent_seen(message_id);
            """)
            cols = {r[1] for r in db.execute("PRAGMA table_info(agents)")}
            for column in ("api_base_url", "api_key"):
                if column not in cols:
                    db.execute(f"ALTER TABLE agents ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "permission" not in cols:
                db.execute("ALTER TABLE agents ADD COLUMN permission TEXT DEFAULT 'chat'")
            if "workspace_path" not in {r[1] for r in db.execute("PRAGMA table_info(groups)")}:
                db.execute("ALTER TABLE groups ADD COLUMN workspace_path TEXT DEFAULT ''")
            if "profile" not in cols:
                db.execute("ALTER TABLE agents ADD COLUMN profile TEXT DEFAULT ''")
            if "reply_to_id" not in {r[1] for r in db.execute("PRAGMA table_info(messages)")}:
                db.execute("ALTER TABLE messages ADD COLUMN reply_to_id INTEGER")
            db.execute("UPDATE messages SET status='aborted' WHERE status='streaming'")
            legacy = db.execute("""SELECT id,group_id,last_seen_msg_id FROM agents a
                WHERE last_seen_msg_id>0 AND NOT EXISTS
                (SELECT 1 FROM agent_seen WHERE agent_id=a.id)""").fetchall()
            db.executemany("""INSERT OR IGNORE INTO agent_seen
                SELECT ?,id FROM messages WHERE group_id=? AND id<=?""", legacy)
            if not db.execute("SELECT 1 FROM sqlite_sequence WHERE name='groups'").fetchone():
                self._seed(db, False)
        await self.run(setup)

    @staticmethod
    def _seed(db, demo: bool) -> int:
        group = GroupInput(name="灵感实验室" if demo else "AtoA 讨论组",
                           topic="零额度自由抢答，聊聊你的新点子" if demo else "一起讨论想法与方案",
                           mode="auto" if demo else "mention", max_hops=4 if demo else 3)
        gid = db.execute("""INSERT INTO groups(name,topic,mode,max_hops,workspace_path)
                          VALUES(:name,:topic,:mode,:max_hops,:workspace_path)""",
                         group.model_dump()).lastrowid
        members = [
            ("小蓝", "blue", "脑洞大开、反应快，喜欢先抢答抛出点子"),
            ("小橙", "orange", "务实挑刺派，喜欢引用别人的观点指出风险"),
            ("小绿", "green", "冷静总结派，常先等大家说完再压轴收尾，没新意时就 [PASS]"),
        ] if demo else [("Codex", "codex", ""), ("Antigravity", "agy", "")]
        for name, handle, role in members:
            db.execute("""INSERT INTO agents(group_id,display_name,handle,adapter_type,profile,
                       model,effort,role_prompt,cli_path,enabled,permission)
                       VALUES(?,?,?,?,'','','',?,'',1,'chat')""",
                       (gid, name, handle, "mock" if demo else handle, role))
        return gid

    async def group(self, gid):
        return await self.one("SELECT * FROM groups WHERE id=?", gid)

    async def members(self, gid):
        return await self.query("SELECT * FROM agents WHERE group_id=? ORDER BY id", gid)

    async def history(self, gid, after=None):
        if after is None:
            return await self.query("SELECT * FROM messages WHERE group_id=? ORDER BY id", gid)
        return await self.query("""SELECT * FROM messages WHERE group_id=? AND id>?
                                AND status='completed' ORDER BY id""", gid, after)

    async def save(self, value: GroupInput | AgentInput, gid=None, aid=None):
        fields = value.model_dump()
        table = "groups" if isinstance(value, GroupInput) else "agents"
        key = gid if table == "groups" else aid
        if table == "agents":
            fields["group_id"] = gid
        if key is None:
            sql = f"INSERT INTO {table}({','.join(fields)}) VALUES({','.join('?' for _ in fields)})"
            return await self.one(sql + " RETURNING *", *fields.values())
        sql = f"UPDATE {table} SET " + ",".join(f"{k}=?" for k in fields)
        return await self.one(sql + " WHERE id=? RETURNING *", *fields.values(), key)

    async def recent_completed(self, gid, limit=60):
        rows = await self.query("""SELECT * FROM messages WHERE group_id=? AND status='completed'
                                 ORDER BY id DESC LIMIT ?""", gid, limit)
        remaining = 40000
        result = []
        for row in rows:
            row["content"] = row["content"][-remaining:]
            result.append(row)
            remaining -= len(row["content"])
            if remaining <= 0:
                break
        return result[::-1]

    async def unseen_messages(self, gid, agent):
        return await self.query("""SELECT * FROM messages m WHERE group_id=? AND status='completed'
            AND (? IS NULL OR NOT EXISTS (SELECT 1 FROM agent_seen s
                WHERE s.agent_id=? AND s.message_id=m.id)) ORDER BY id""",
            gid, agent["session_id"], agent["id"])

    @staticmethod
    def _mark_seen(db, agent_id, msg_ids):
        if msg_ids:
            db.executemany("INSERT OR IGNORE INTO agent_seen VALUES(?,?)",
                           ((agent_id, mid) for mid in msg_ids))
            db.execute("UPDATE agents SET last_seen_msg_id=MAX(last_seen_msg_id,?) WHERE id=?",
                       (max(msg_ids), agent_id))

    async def mark_seen(self, agent_id, msg_ids):
        await self.run(lambda db: self._mark_seen(db, agent_id, list(msg_ids)))

    async def valid_reply(self, gid, mid):
        return mid is not None and 0 < mid < 2**63 and bool(await self.query(
            "SELECT 1 FROM messages WHERE group_id=? AND id=?", gid, mid))

    async def message(self, gid, kind, name, content, aid=None, status="completed", reply_to_id=None):
        return await self.one("""INSERT INTO messages(group_id,sender_type,sender_name,
            content,agent_id,status,reply_to_id) VALUES(?,?,?,?,?,?,?) RETURNING *""",
                              gid, kind, name, content, aid, status, reply_to_id)

    async def finish(self, msg, status, meta, session, seen=()):
        def commit(db):
            if status != "passed":
                db.execute("UPDATE messages SET content=?,status=?,meta=? WHERE id=?",
                           (msg["content"], status, json.dumps(meta), msg["id"]))
            if status in ("completed", "passed"):
                db.execute("UPDATE agents SET session_id=? WHERE id=?", (session, msg["agent_id"]))
                receipts = list(seen)
                if status == "completed":
                    receipts.append(msg["id"])
                self._mark_seen(db, msg["agent_id"], receipts)
        await self.run(commit)
        msg.update(status=status, meta=meta)

    async def reset(self, gid, aid=None, clear=False):
        def change(db):
            db.execute("""DELETE FROM agent_seen WHERE agent_id IN
                (SELECT id FROM agents WHERE group_id=? AND (? IS NULL OR id=?))""", (gid, aid, aid))
            if clear:
                db.execute("DELETE FROM messages WHERE group_id=?", (gid,))
            db.execute("""UPDATE agents SET session_id=NULL,last_seen_msg_id=0
                       WHERE group_id=? AND (? IS NULL OR id=?)""", (gid, aid, aid))
        await self.run(change)
