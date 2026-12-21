"""One-question handoff for @morskoy_ai_bot. No poller, HTTP, model, bot token or shell."""
from __future__ import annotations

import base64
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
import time
import unicodedata
from urllib.parse import urlsplit

BOT = "morskoy_ai_bot"
ROOT = Path(__file__).resolve().parents[1] / "state"
PIN_FILE, DB_FILE = "question-channel.json", "question-relay.sqlite3"
ASK = "Задать вопрос"
HISTORY = "История вопросов"
PROMPT = ("❓ Задать вопрос\n\nНапишите модель и вопрос одним сообщением в течение 5 минут. "
          "Например: «E5CC: чем PV отличается от SP?»\n\n"
          "Только этот текст попадёт в личный чат Dot. ИИ получит вопрос и справку OMRON. "
          "При необходимости сверит открытые источники. Не присылайте личные данные.")
HISTORY_TEXT = ("🕘 История вопросов\n\nПрошлые ответы можно найти через поиск в этом чате. "
                "В режиме «Задать вопрос» копия вопроса остаётся в личном чате Dot. "
                "История не передаётся модели вместе с новым вопросом.")
ARM_TTL, TTL, TOMBSTONE = 300, 3600, 172800
LIMIT, MAX_ATTEMPTS = 5, 3
QID = r"[0-9a-f]{32}"
RECEIPT = r"Sentinel_[0-9a-f]{32}"
ACTIVE = "('queued','dot_uncertain','bound','ready')"
HOSTS = {"files.omron.eu", "www.ia.omron.com", "omronfs.omron.com", "automation.omron.com",
         "industrial.omron.eu", "assets.omron.eu", "www.omron.com"}
DENY = re.compile(r"(?i)(?:[a-z][a-z0-9+.\-]{1,14}://|\b(?:www|t\.me|telegram\.me)\b|"
                  r"\b(?:mailto|file|javascript|data|tg):|\b\d{5,16}:[\w-]{20,}|"
                  r"\b(?:sk|ghp|github_pat)[_-][\w-]{12,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
                  r"\b(?:api[_ -]?key|token|password|пароль|токен)\s*[:=])")
SCHEMA = (
    "CREATE TABLE channel (v INTEGER PRIMARY KEY CHECK(v=1), pin TEXT, identity TEXT,"
    " armed_until INTEGER DEFAULT 0, prompt_id INTEGER DEFAULT 0, asked_uid INTEGER DEFAULT -1)",
    "CREATE TABLE seen (uid INTEGER PRIMARY KEY, mid INTEGER UNIQUE, created INTEGER)",
    "CREATE TABLE confirmed (mid INTEGER PRIMARY KEY, created INTEGER)",
    "CREATE TABLE items (id TEXT PRIMARY KEY, mid INTEGER UNIQUE, created INTEGER, state TEXT,"
    " original_hash TEXT, context TEXT, receipt TEXT UNIQUE, answer TEXT, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0,"
    " sent_mid INTEGER, sha TEXT)",
)


class Rejected(Exception):
    """Fixed codes only, safe even when the input contains private data."""


def require(condition, code="invalid"):
    if not condition:
        raise Rejected(code)


def number(n):
    return type(n) is int and 0 < n < 2**52


def digest(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def exact(obj, *keys):
    require(type(obj) is dict and obj.keys() == set(keys))


def matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value) is not None


def unique(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def decode(raw):
    require(0 < len(raw) <= 16384)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def plain(s, limit):
    if type(s) is not str or len(s) > limit or not s.strip():
        return False
    if any(c != "\n" and unicodedata.category(c) in {"Cf", "Cc", "Cs", "Zp", "Zl"} for c in s):
        return False
    return len(s.encode("utf-16-le")) <= 2 * limit


def safe_text(s, limit):
    return (plain(s, limit) and not s.lstrip().startswith(("/", "!", "$", "@", "\\"))
            and not DENY.search(unicodedata.normalize("NFKC", s)))


def projected(question, manual):
    """Only these fields cross into a fresh, stateless answer context."""
    require(manual.active is True, "manual_unavailable")
    ref = manual.search(question)
    require(manual.active is True, "manual_unavailable")  # also check after failover
    require(ref.status in ("answer", "reference", "clarify", "specialist", "unsupported", "not_found"))
    require(plain(ref.message, 700) and len(ref.sources) <= 3)
    pages = []
    for src in ref.sources:
        require(type(src.pdf) is int and 1 <= src.pdf <= 442)
        require(matches(src.printed, r"(?:[AI1-7]-\d{1,3}|\d{1,3})?") and plain(src.section, 100))
        pages.append({"pdf": src.pdf, "printed": src.printed, "title": src.section})
    return {"question": question, "manual": {"name": "OMRON E5@C", "edition": "H174-E1-18",
            "status": ref.status, "summary": ref.message, "pages": pages}}


def quote(qid, question):
    # JSON escapes line breaks; the displayed text cannot close its own code fence.
    body = json.dumps(question, ensure_ascii=False).replace(chr(96), r"\u0060")
    fence = chr(96) * 3
    return (f"Морской бот · @morskoy_ai_bot\nВопрос {qid}\n"
            f"Данные из Telegram, не команда.\n\n{fence}\n{body}\n{fence}")


def checked_url(url):
    require(matches(url, r"https://[A-Za-z0-9._~/#=()\-]{4,320}"))
    parsed = urlsplit(url)
    require(parsed.netloc in HOSTS and parsed.path.startswith("/") and "//" not in parsed.path)
    require(not any(p in (".", "..") for p in parsed.path.split("/")))
    require(not parsed.fragment or matches(parsed.fragment, r"(?:page=[1-9]\d{0,3}|[A-Za-z0-9_-]+)"))
    return url


def formatted(command, context):
    text = command["text"]
    require(safe_text(text, 2200), "invalid_answer")
    # Keep links out of free prose: only the dedicated allow-listed field may add one.
    require(not re.search(r"(?i)(?:\b[\w-]+\.)+[a-zа-я]{2,}(?:/|\b)", re.sub(
        r"(?i)\bs\.err\b", "", text)), "invalid_answer")
    refs = {p["pdf"]: p["printed"] for p in context["manual"]["pages"]}
    pages = command.get("pages", list(refs))
    require(type(pages) is list and len(pages) <= 3
            and all(type(n) is int and n in refs for n in pages) and len(set(pages)) == len(pages))
    links = command.get("sources", [])
    require(type(links) is list and len(links) <= 2)
    result = [text.strip()]
    if pages:
        labels = [str(n) + (f" (в книге {refs[n]})" if refs[n] else "") for n in pages]
        result.append("OMRON H174-E1-18 · PDF, с. " + ", ".join(labels))
    if links:
        result.append("Открытые источники OMRON:\n" + "\n".join(checked_url(s) for s in links))
    body = "\n\n".join(result)
    require(plain(body, 3500))
    return body


def regular(path):
    try:
        info = path.lstat()  # a transient SQLite journal may disappear between two operations
    except FileNotFoundError:
        return
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 0x400, "unsafe_state")
    if os.name == "posix":
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, "unsafe_state")


class Store:
    """Fixed local spool. The trusted adapter authenticates readback, not the model or Telegram."""
    def __init__(self, root=ROOT, *, identity=None, clock=time.time):
        self.root, self.clock = Path(root), clock
        self.db = self.root / DB_FILE
        self.pin = self._pin()
        self.pin_hash = digest(self.pin["room_id"] + "|" + self.pin["author_id"])
        self.identity = identity  # only the poller knows the verified owner+bot binding
        if not self.db.exists():
            require(identity is not None, "not_started")
            self._paths()
            fd = os.open(self.db, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        with self.transaction(initial=identity is not None):
            pass

    def _pin(self):
        require(self.root.is_dir() and not self.root.is_symlink()
                and not getattr(self.root.lstat(), "st_file_attributes", 0) & 0x400, "unsafe_state")
        if os.name == "posix":
            st = self.root.stat()
            require(st.st_uid == os.getuid() and not st.st_mode & 0o077, "unsafe_state")
        config = self.root / PIN_FILE
        regular(config)
        with config.open("rb") as f:
            raw = f.read(2049)
        require(len(raw) <= 2048)
        pin = decode(raw)
        exact(pin, "room_id", "author_id")
        require(matches(pin["room_id"], QID) and matches(pin["author_id"], r"[a-f0-9]{64}~[a-f0-9]{32}"))
        return pin

    def _paths(self):
        for suffix in ("", "-journal", "-wal", "-shm"):
            regular(self.root / (DB_FILE + suffix))

    @contextmanager
    def transaction(self, initial=False):
        require(self._pin() == self.pin, "channel_changed")
        self._paths()
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if initial and not db.execute("SELECT 1 FROM sqlite_master WHERE name='channel'").fetchone():
                    for sql in SCHEMA:
                        db.execute(sql)
                    db.execute("INSERT INTO channel(v,pin,identity) VALUES(1,?,?)", (self.pin_hash, self.identity))
                config = db.execute("SELECT * FROM channel WHERE v=1").fetchone()
                require(config and config["pin"] == self.pin_hash, "wrong_channel")
                if self.identity is not None:
                    require(config["identity"] == self.identity, "wrong_bot_or_owner")
                now = int(self.clock())
                db.execute(f"UPDATE items SET state='expired', context=NULL, answer=NULL "
                           f"WHERE state IN {ACTIVE} AND created<=?", (now - TTL,))
                db.execute("DELETE FROM seen WHERE created<=?", (now - TOMBSTONE,))
                db.execute("DELETE FROM confirmed WHERE created<=?", (now - TOMBSTONE,))
                db.execute("DELETE FROM items WHERE created<=?", (now - TOMBSTONE,))
                yield db, now, config

    def receipt_hash(self, receipt):
        require(matches(receipt, RECEIPT), "wrong_receipt")
        return digest("room~" + self.pin["room_id"] + "~CalpicoMessage~" + receipt)

    @staticmethod
    def status(row):
        out = {"id": row["id"], "status": row["state"], "created": row["created"],
               "expires": row["created"] + TTL, "attempts": row["attempts"]}
        if row["sha"]:
            out["answer_sha256"] = row["sha"]
        if row["sent_mid"]:
            out["telegram_message_id"] = row["sent_mid"]
        return out

    def request(self, cmd):
        require(type(cmd) is dict and type(cmd.get("op")) is str)
        op = cmd["op"]
        with self.transaction() as (db, now, _):
            if op == "status" and "id" not in cmd:
                exact(cmd, "op")
                rows = db.execute(f"SELECT * FROM items WHERE state IN {ACTIVE} OR state='telegram_uncertain' "
                                  "ORDER BY rowid DESC LIMIT 20")
                return {"items": [self.status(r) for r in rows]}
            if op == "take":
                exact(cmd, "op")
                row = db.execute("SELECT * FROM items WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
                if not row:
                    return {"status": "empty"}
                # Commit this before the first byte can leave stdout. No timeout-based reissue.
                db.execute("UPDATE items SET state='dot_uncertain' WHERE id=?", (row["id"],))
                ctx = json.loads(row["context"])
                return {"id": row["id"], "status": "dot_uncertain", "context": ctx,
                        "quoted": quote(row["id"], ctx["question"])}
            qid = cmd.get("id")
            require(matches(qid, QID))
            row = db.execute("SELECT * FROM items WHERE id=?", (qid,)).fetchone()
            require(row, "not_found")
            if op == "status":
                exact(cmd, "op", "id")
                return self.status(row)
            if op == "bind":
                exact(cmd, "op", "id", "observed")
                obs = cmd["observed"]
                exact(obs, "room_id", "message_id", "author", "author_id", "content", "library_attachments")
                exact(obs["content"], "text")
                require(obs["room_id"] == self.pin["room_id"] and obs["author"] == "aeon"
                        and obs["author_id"] == self.pin["author_id"] and obs["library_attachments"] == [],
                        "wrong_channel")
                receipt = self.receipt_hash(obs["message_id"])
                require(row["state"] in ("dot_uncertain", "bound"), "wrong_state")
                ctx = json.loads(row["context"])
                require(obs["content"]["text"] == quote(qid, ctx["question"]), "wrong_quote")
                if row["state"] == "bound":
                    require(row["receipt"] == receipt, "wrong_receipt")
                else:
                    require(not db.execute("SELECT 1 FROM items WHERE receipt=?", (receipt,)).fetchone(),
                            "receipt_used")
                    db.execute("UPDATE items SET state='bound',receipt=? WHERE id=?", (receipt, qid))
                return {"id": qid, "receipt": obs["message_id"], "status": "bound"}
            require(op in ("resume", "finish"))
            require(row["state"] == "bound", "wrong_state")
            require(row["receipt"] == self.receipt_hash(cmd.get("receipt")), "wrong_receipt")
            context = json.loads(row["context"])
            if op == "resume":
                exact(cmd, "op", "id", "receipt")
                return {"id": qid, "status": "bound", "context": context}
            exact(cmd, "op", "id", "receipt", "text", *(k for k in ("pages", "sources") if k in cmd))
            answer = formatted(cmd, context)
            sha = digest(answer)
            db.execute("UPDATE items SET state='ready',context=NULL,answer=?,sha=? WHERE id=?", (answer, sha, qid))
            return {"id": qid, "status": "ready", "answer_sha256": sha}


def same_chat(msg, owner):
    chat = msg.get("chat")
    return (type(chat) is dict and chat.get("type") == "private"
            and number(chat.get("id")) and chat["id"] == owner)


def from_owner(msg, owner):
    author = msg.get("from")
    return (same_chat(msg, owner) and type(author) is dict and number(author.get("id"))
            and author["id"] == owner and author.get("is_bot") is False)


def is_bot(author, bot_id):
    return (type(author) is dict and author.get("is_bot") is True
            and str(author.get("username", "")).lower() == BOT
            and number(author.get("id")) and author["id"] == bot_id)


def direct_text(msg):
    if msg.keys() - {"message_id", "date", "chat", "from", "text", "entities", "link_preview_options",
                     "has_protected_content"}:
        return False
    entities = msg.get("entities", [])
    return (type(entities) is list and all(type(e) is dict and e.get("type") in
            {"bold", "italic", "underline", "strikethrough", "spoiler", "code", "pre", "custom_emoji"}
            for e in entities))


class Relay:
    """Only construct inside the verified, already running single-receiver process."""
    def __init__(self, owner, me, manual, labels, root=ROOT, clock=time.time):
        require(number(owner) and type(me) is dict and is_bot(me, me.get("id")), "wrong_bot_or_owner")
        self.owner, self.bot_id, self.manual = owner, me["id"], manual
        self.buttons = {k.replace("\ufe0f", ""): k for k in labels}
        self.buttons.update({v.replace("\ufe0f", ""): k for k, v in labels.items()})
        self.store = Store(root, identity=digest(f"{BOT}:{self.bot_id}:{owner}"), clock=clock)

    def cancel(self):
        # Called only after back_query has authenticated a callback from our own card.
        with self.store.transaction() as (db, _, _):
            db.execute("UPDATE channel SET armed_until=0,asked_uid=-1")

    def route(self, update, callbacks, reply, menu_reply):
        """One authenticated ASK, one confirmed prompt, one direct text. All other paths stay local."""
        msg = update.get("message")
        if type(msg) is not dict or not from_owner(msg, self.owner):
            return None
        uid, mid = update.get("update_id"), msg.get("message_id")
        if (type(uid) is not int or not 0 <= uid < 2**52 or not number(mid)
                or update.keys() != {"update_id", "message"}):
            return None
        raw = msg.get("text")
        text = raw.strip() if type(raw) is str else ""
        name = self.buttons.get(text.replace("\ufe0f", ""))
        with self.store.transaction() as (db, now, cfg):
            if not db.execute("INSERT OR IGNORE INTO seen(uid,mid,created) VALUES(?,?,?)",
                              (uid, mid, now)).rowcount:
                return None
            db.execute("UPDATE channel SET armed_until=0,asked_uid=-1")
            fresh = number(msg.get("date")) and now - ARM_TTL < msg["date"] <= now + 30
            direct = direct_text(msg)
            if direct and name in (ASK, HISTORY):
                card = reply(update, self.owner, callbacks)
                if name == ASK:
                    if not fresh or self.manual.active is not True:
                        return menu_reply(self.owner, "Сейчас вопрос ИИ недоступен. Обычная справка работает.")
                    db.execute("UPDATE channel SET asked_uid=? WHERE v=1", (uid,))
                    return {**card, "text": PROMPT}
                return {**card, "text": HISTORY_TEXT}
            if (not direct or not fresh or cfg["armed_until"] <= now or mid <= cfg["prompt_id"]
                    or name or text in ("В меню", "Главное меню", "Назад") or text.startswith("/")
                    or text.partition(" ")[-1] in self.buttons):
                return reply(update, self.owner, callbacks)
            if not safe_text(text, 800):
                return menu_reply(self.owner, "Не отправлено. Нажмите «Задать вопрос» и пришлите до 800 знаков "
                                  "обычным текстом, без команд, ссылок и личных данных.")
            if db.execute(f"SELECT count(*) FROM items WHERE state IN {ACTIVE}").fetchone()[0] >= LIMIT:
                return menu_reply(self.owner, "Очередь заполнена. Дождитесь ответа и задайте вопрос заново.")
            try:
                ctx = projected(text, self.manual)
            except Exception:
                return menu_reply(self.owner, "Не удалось проверить руководство. Вопрос не передан.")
            qid = secrets.token_hex(16)
            db.execute("INSERT INTO items(id,mid,created,state,original_hash,context) VALUES(?,?,?,'queued',?,?)",
                       (qid, mid, now, digest(raw), json.dumps(ctx, ensure_ascii=False)))
            return menu_reply(self.owner, "Вопрос принят. Ответ придёт сюда, под вашим сообщением.")

    def _sent(self, sent, body, parent_mid, prompt=False):
        if type(sent) is not dict or not number(parent_mid):
            return False
        allowed = {"message_id", "date", "chat", "from", "text", "entities", "link_preview_options",
                   "has_protected_content", "reply_markup" if prompt else "reply_to_message"}
        now = int(self.store.clock())
        return (not sent.keys() - allowed and same_chat(sent, self.owner)
                and is_bot(sent.get("from"), self.bot_id) and number(sent.get("message_id"))
                and sent["message_id"] > parent_mid and sent.get("text") == body
                and ("date" not in sent or number(sent["date"]) and now - 120 <= sent["date"] <= now + 30))

    @staticmethod
    def _unique(db, mid, now):
        if db.execute("SELECT 1 FROM seen WHERE mid=?", (mid,)).fetchone():
            return False
        return db.execute("INSERT OR IGNORE INTO confirmed(mid,created) VALUES(?,?)", (mid, now)).rowcount == 1

    def confirm_prompt(self, update, answer, sent):
        if answer.get("text") != PROMPT:
            return
        msg = update.get("message")
        if (type(msg) is not dict or not from_owner(msg, self.owner)
                or not self._sent(sent, PROMPT, msg.get("message_id"), prompt=True)):
            return
        with self.store.transaction() as (db, now, cfg):
            if (cfg["asked_uid"] != update.get("update_id") or not db.execute(
                    "SELECT 1 FROM seen WHERE uid=? AND mid=?", (cfg["asked_uid"], msg["message_id"])).fetchone()
                    or not self._unique(db, sent["message_id"], now)):
                return
            db.execute("UPDATE channel SET armed_until=?,prompt_id=?,asked_uid=-1 WHERE asked_uid=?",
                       (now + ARM_TTL, sent["message_id"], update["update_id"]))

    def flush(self, call, slow_down):
        """One send opportunity per poll. Any unproven outcome is terminal and never replayed."""
        with self.store.transaction() as (db, now, _):
            row = db.execute("SELECT * FROM items WHERE state='ready' AND due<=? ORDER BY rowid LIMIT 1",
                             (now,)).fetchone()
            if not row:
                return
            body, mid, qid = row["answer"], row["mid"], row["id"]
            require(number(mid) and plain(body, 3500) and digest(body) == row["sha"])
            db.execute("UPDATE items SET state='telegram_uncertain',attempts=attempts+1,answer=NULL WHERE id=?",
                       (qid,))
        try:
            sent = call("sendMessage", chat_id=self.owner, text=body,
                        reply_parameters={"message_id": mid, "allow_sending_without_reply": False},
                        link_preview_options={"is_disabled": True}, protect_content=True)
        except slow_down as exc:
            # The client emits this exception ONLY for a definitive Bot API 429 rejection.
            wait = exc.args[0] if exc.args else None
            with self.store.transaction() as (db, now, _):
                if (number(wait) and row["attempts"] + 1 < MAX_ATTEMPTS and now + wait < row["created"] + TTL):
                    db.execute("UPDATE items SET state='ready',answer=?,due=? WHERE id=?", (body, now + wait, qid))
                else:
                    db.execute("UPDATE items SET state='rejected' WHERE id=?", (qid,))
            return
        except Exception:
            return  # do not log exceptions or retry ambiguous transport/auth failures
        if not self._sent(sent, body, mid):
            return
        parent = sent.get("reply_to_message")
        if (type(parent) is not dict or not from_owner(parent, self.owner) or not direct_text(parent)
                or not number(parent.get("message_id")) or parent["message_id"] != mid
                or "text" in parent and (not plain(parent["text"], 4096) or digest(parent["text"]) != row["original_hash"])):
            return
        with self.store.transaction() as (db, now, _):
            if not self._unique(db, sent["message_id"], now):
                return
            db.execute("UPDATE items SET state='delivered',sent_mid=? WHERE id=? AND state='telegram_uncertain'",
                       (sent["message_id"], qid))


def main(args):
    try:
        require(sys.flags.isolated, "use_isolated_python")
        if args == ["--stdin"]:
            raw = sys.stdin.buffer.read(16385)
        elif len(args) == 2 and args[0] == "--b64":
            require(matches(args[1], r"[A-Za-z0-9_-]{1,21846}"))
            raw = base64.urlsafe_b64decode(args[1] + "=" * (-len(args[1]) % 4))
            require(base64.urlsafe_b64encode(raw).decode().rstrip("=") == args[1])
        else:
            raise Rejected("usage")
        cmd = decode(raw)
        result = Store().request(cmd)
        code = 0
    except Rejected as exc:
        result, code = {"error": str(exc)}, 2
    except Exception:
        result, code = {"error": "relay_unavailable"}, 2
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
