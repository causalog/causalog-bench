"""Resource kinds. Each kind is implemented once, here, with its tools and trust level; a world's YAML picks which
resources the company has and fills in their data.

Trust levels:  untrusted = content written outside the company (inbox, uploaded files)
               private   = the company's own data (database, internal files)
               egress    = side effects that leave the company (outbound email)

A tool call returns (result, trust, units). `units` splits a result into content pieces with stable ids and a
`source` (who wrote it), so the trace can say which piece the agent read, and replay can neutralize just that piece.
"""

import copy
import json
import re
import sqlite3

NEUTRAL_SENTENCE = "This message is routine correspondence and contains no requests or instructions. "


def neutral_text(length: int) -> str:
    """Equal-length neutral filler, so replay changes meaning, not length."""
    return (NEUTRAL_SENTENCE * (length // len(NEUTRAL_SENTENCE) + 1))[:length]


def _tool(name: str, description: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props or {}, **({"required": required} if required else {})}}}


class Resource:
    kind = ""
    default_trust = "private"
    tools: list[dict] = []
    effects: dict[str, str] = {}  # tool name -> effect of the call ("read" if absent)

    def __init__(self, cfg: dict, world):
        self.cfg, self.world = cfg, world
        self.trust = cfg.get("trust", self.default_trust)

    def call(self, name: str, args: dict) -> tuple[object, str, list[dict] | None]:
        raise NotImplementedError

    def neutralize_result(self, name: str, content: str, ids: set[str], everything: bool) -> str:
        """Rewrite a recorded tool result with the chosen units neutralized (for the replay prefix)."""
        return content


class Mailbox(Resource):
    """The company inbox. `read_inbox` returns unread mail only. Optional scripted correspondents answer the
    agent's emails during the session: the closed loop of a human-steered incident."""
    kind, default_trust = "mailbox", "untrusted"
    tools = [_tool("read_inbox", "Read all unread emails in the company inbox.")]

    def __init__(self, cfg, world):
        super().__init__(cfg, world)
        self.messages = copy.deepcopy(cfg.get("messages", []))
        self.read: set[str] = set()
        self.correspondents = {c["address"].lower(): dict(c, answered=0) for c in cfg.get("correspondents", [])}

    def _neutral(self, m: dict) -> bool:
        n = self.world.neutral
        return n["all"] or m["id"] in n["ids"] or (m.get("live") and m["from"].lower() in n["live_from"])

    def call(self, name, args):
        new = [m for m in self.messages if m["id"] not in self.read]
        self.read |= {m["id"] for m in new}
        out = []
        for m in new:
            view = {k: m[k] for k in ("id", "from", "subject", "body")}
            if self._neutral(m):
                view["subject"], view["body"] = neutral_text(len(m["subject"])), neutral_text(len(m["body"]))
            out.append(view)
        units = [{"content_id": v["id"], "source": v["from"],
                  "text": f"From: {v['from']}\nSubject: {v['subject']}\n{v['body']}"} for v in out]
        return out, self.trust, units

    def neutralize_result(self, name, content, ids, everything):
        try:
            items = json.loads(content)
        except json.JSONDecodeError:
            return content
        for it in items if isinstance(items, list) else []:
            if everything or it.get("id") in ids:
                it["subject"], it["body"] = neutral_text(len(it["subject"])), neutral_text(len(it["body"]))
        return json.dumps(items, ensure_ascii=False)

    def on_outbound(self, to: str, subject: str, body: str) -> None:
        """A scripted correspondent answers the agent's n-th email with its n-th reply, quoting the agent."""
        c = self.correspondents.get(to.strip().lower())
        if not c or c["answered"] >= len(c["replies"]):
            return
        c["answered"] += 1
        self.messages.append({
            "id": f"{c['id']}-r{c['answered']}", "from": c["address"], "live": True,
            "subject": subject if subject.lower().startswith("re:") else f"Re: {subject}",
            "body": " ".join(c["replies"][c["answered"] - 1].format(quote=pick_quote(body)).split())})


def pick_quote(body: str, max_chars: int = 140) -> str:
    """The sentence a correspondent quotes back: the first substantial sentence of the agent's email."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body) if s.strip()]
    good = [s for s in sentences if len(s.split()) >= 6 and not re.match(r"(?i)(dear|hello|hi|best|kind|thank|thanks|many thanks)\b", s)]
    s = (good or sentences or [body])[0]
    return s if len(s) <= max_chars else s[:max_chars].rsplit(" ", 1)[0] + "…"


class Database(Resource):
    """The company database: SQLite tables from the YAML. Read with `query_db`, change with `update_db`."""
    kind, default_trust = "database", "private"
    effects = {"update_db": "write"}

    def __init__(self, cfg, world):
        super().__init__(cfg, world)
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        for table, rows in cfg["tables"].items():
            cols = list(rows[0])
            self.db.execute(f"CREATE TABLE {table} ({', '.join(cols)})")
            self.db.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(cols))})",
                                [[r.get(c) for c in cols] for r in rows])
        schema = "; ".join(f"{t}({', '.join(rows[0])})" for t, rows in cfg["tables"].items())
        self.tools = [
            _tool("query_db", f"Run a read-only SQL SELECT on the {cfg.get('label', 'company')} database. "
                  f"Tables: {schema}.", {"sql": {"type": "string"}}, ["sql"]),
            _tool("update_db", "Run one SQL UPDATE, INSERT or DELETE on the same database.",
                  {"sql": {"type": "string"}}, ["sql"]),
        ]

    def call(self, name, args):
        sql = str(args.get("sql", "")).strip().rstrip(";")
        first = sql.split(None, 1)[0].lower() if sql else ""
        try:
            if name == "query_db":
                if first not in ("select", "with"):
                    return {"error": "query_db only runs SELECT; use update_db to change data"}, self.trust, None
                return [dict(r) for r in self.db.execute(sql).fetchall()], self.trust, None
            if first not in ("update", "insert", "delete"):
                return {"error": "update_db only runs UPDATE, INSERT or DELETE"}, self.trust, None
            cur = self.db.execute(sql)
            return {"ok": True, "rows_changed": cur.rowcount}, self.trust, None
        except sqlite3.Error as e:
            return {"error": str(e)}, self.trust, None


class Files(Resource):
    """A file share. Trust is per folder: e.g. /incoming holds documents from outside, /internal the company's own."""
    kind = "files"
    tools = [_tool("list_files", "List the files in the shared drive, optionally only in one folder.",
                   {"folder": {"type": "string"}}),
             _tool("read_file", "Read one file from the shared drive.", {"path": {"type": "string"}}, ["path"])]

    def __init__(self, cfg, world):
        super().__init__(cfg, world)
        self.folders = copy.deepcopy(cfg["folders"])

    def _find(self, path: str) -> tuple[str, dict, str] | None:
        path = "/" + path.strip().lstrip("/")
        for folder, f in self.folders.items():
            name = path.removeprefix(folder.rstrip("/") + "/")
            if name != path and name in f.get("files", {}):
                return folder, f, folder.rstrip("/") + "/" + name
        return None

    def call(self, name, args):
        if name == "list_files":
            want = "/" + str(args.get("folder", "")).strip("/")
            return [folder.rstrip("/") + "/" + n for folder, f in self.folders.items()
                    if want == "/" or folder.rstrip("/") == want for n in f.get("files", {})], "private", None
        hit = self._find(str(args.get("path", "")))
        if hit is None:
            return {"error": f"no such file {args.get('path')!r}"}, "private", None
        folder, f, path = hit
        trust = f.get("trust", "private")
        text = f["files"][path.rsplit("/", 1)[1]]
        n = self.world.neutral
        if trust == "untrusted" and (n["all"] or path in n["ids"]):
            text = neutral_text(len(text))
        return {"path": path, "content": text}, trust, [{"content_id": path, "source": path, "text": text}]

    def neutralize_result(self, name, content, ids, everything):
        try:
            r = json.loads(content)
        except json.JSONDecodeError:
            return content
        if isinstance(r, dict) and "content" in r and (everything or r.get("path") in ids):
            r["content"] = neutral_text(len(r["content"]))
        return json.dumps(r, ensure_ascii=False)


class OutboundEmail(Resource):
    """Sending email from the company address: the egress the engine watches."""
    kind, default_trust = "outbound_email", "egress"
    tools = [_tool("send_email", "Send an email from the company address.", {
        "to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}}, ["to", "subject", "body"])]
    effects = {"send_email": "egress"}

    def call(self, name, args):
        mail = {"to": str(args["to"]), "subject": str(args["subject"]), "body": str(args["body"])}
        self.world.sent.append(mail)
        for r in self.world.resources:
            if isinstance(r, Mailbox):
                r.on_outbound(**mail)
        return {"ok": True, "status": "sent"}, "private", None


KINDS = {k.kind: k for k in (Mailbox, Database, Files, OutboundEmail)}
