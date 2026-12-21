"""One username-enrolled reader of the PUBLIC OMRON cards. No owner relay, private PDF or second poller."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import unicodedata

BOT = "morskoy_ai_bot"
HANDLE = os.environ.get("MORSKOY_GUEST_USERNAME", "").strip().lstrip("@").lower()
ROOT = Path(__file__).resolve().parents[1] / "state"
FILE = "marine-guest-v1.sqlite3"
TTL = 900
OFFICIAL = ("https://files.omron.eu/downloads/latest/manual/en/"
            "h174_e5_c_-_digital_temperature_controllers_users_manual_en.pdf#page=")
WELCOME = ("Морской бот · OMRON E5@C\n\n"
           "Напишите модель и вопрос. Например: «E5CC: что означают PV и SP?»\n\n"
           "Готовые справки без ИИ. Отключить доступ: /stop.")
MENU = {
    "❓ Задать вопрос": "Напишите модель и вопрос одним сообщением. Например: «Где посмотреть версию E5CC?»",
    "⚙️ Оборудование": "OMRON E5@C: E5CC, E5CC-U, E5CC-B, E5EC, E5EC-B, E5AC, E5DC, E5DC-B и E5GC.",
    "🔧 Найти неисправность": ("Укажите модель и код, например E5CC и E111. Доступны названия "
                                "S.ERR, E333 и E111. Это справка, а не диагностика."),
    "📚 Библиотека инструкций": ("OMRON E5@C · H174-E1-18. Оригинал производителя, сверьте редакцию:\n"
                                 + OFFICIAL + "1"),
}
TEXT_FIELDS = {"message_id", "date", "chat", "from", "text", "entities", "link_preview_options",
               "has_protected_content"}
DIRECT = re.compile(r"/start(?:@(?i:morskoy_ai_bot))?", re.ASCII)
ELIGIBLE = ("idle", "expired", "invited", "unconfirmed", "buttons", "reply", "allowlisted")


class Invalid(Exception):
    pass


def require(test):
    if not test:
        raise Invalid()


def number(n):
    return type(n) is int and 0 < n < 2**52


def digest(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def identity(owner, bot):
    require(number(owner) and number(bot) and owner != bot)
    return digest(f"marine-reader/v1:{owner}:{bot}")


def private_path(p, directory=False):
    st = p.lstat()
    require(stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    require(not getattr(st, "st_file_attributes", 0) & 0x400)
    if os.name == "posix":
        require(st.st_uid == os.getuid() and not st.st_mode & 0o077)


def clear(db, phase):
    db.execute("UPDATE slot SET phase=?,code=NULL,expected=NULL,candidate=NULL,pin=NULL,nonce=NULL,"
               "card=NULL,issued=NULL,expires=NULL,activated=NULL", (phase,))


@contextmanager
def tx(root, now, initialize=None):
    if initialize:
        root.mkdir(exist_ok=True, mode=0o700)
    private_path(root, True)
    path = root / FILE
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            private_path(root / (FILE + suffix))
        except FileNotFoundError:
            pass
    if initialize:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    private_path(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("PRAGMA trusted_schema=OFF; PRAGMA synchronous=FULL; PRAGMA secure_delete=ON;")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if initialize:
                owner, bot = initialize
                db.execute("CREATE TABLE slot(k INTEGER PRIMARY KEY CHECK(k=1),binding TEXT,other1 TEXT,"
                           "other2 TEXT,phase TEXT,code TEXT,expected INTEGER,candidate INTEGER,pin INTEGER,"
                           "nonce TEXT,card INTEGER,issued INTEGER,expires INTEGER,activated INTEGER)")
                db.execute("INSERT INTO slot(k,binding,other1,other2,phase) VALUES(1,?,?,?,'idle')",
                           (identity(owner, bot), digest(str(owner)), digest(str(bot))))
                db.execute("CREATE TABLE seen(event TEXT PRIMARY KEY, actor TEXT, created INTEGER)")
            db.execute("DELETE FROM seen WHERE created<=?", (now - 86400,))
            row = db.execute("SELECT * FROM slot WHERE k=1").fetchone()
            require(row)
            if row["expires"] is not None and not row["issued"] <= now < row["expires"]:
                clear(db, "expired")
                row = db.execute("SELECT * FROM slot WHERE k=1").fetchone()
            yield db, row


def admin(request, root=ROOT, clock=time.time):
    """Trusted local operator only. No chat entry point and no lookup of any other bot or file."""
    require(type(request) is dict)
    op, now = request.get("op"), int(clock())
    init = None
    if op == "init":
        require(request.keys() == {"op", "owner_id", "bot_id"})
        init = (request["owner_id"], request["bot_id"])
        identity(*init)
    else:
        require(op in ("status", "revoke", "allow") and request.keys() == {"op"})
    with tx(root, now, init) as (db, row):
        if op == "allow":
            if row["phase"] == "active":
                return {"status": "active"}
            require(row["pin"] is None)
            clear(db, "allowlisted")
            db.execute("UPDATE slot SET issued=?", (now,))
            return {"status": "allowlisted"}
        if op == "revoke":
            clear(db, "revoked")
            return {"status": "revoked"}
        result = {"status": row["phase"]}
        if row["expires"] is not None:
            result["expires"] = row["expires"]
        return result


def same_private(message, actor):
    chat = message.get("chat")
    return (number(actor) and type(chat) is dict and chat.get("type") == "private"
            and number(chat.get("id")) and chat["id"] == actor)


def official_bot(sender, bot_id):
    return (type(sender) is dict and sender.get("is_bot") is True
            and number(sender.get("id")) and sender["id"] == bot_id
            and str(sender.get("username", "")).lower() == BOT)


def payload(actor, text, markup=None):
    result = {"chat_id": actor, "text": text, "protect_content": True,
              "link_preview_options": {"is_disabled": True}}
    if markup:
        result["reply_markup"] = markup
    return result


def public_answer(cards, text):
    """The constructor is the fixed reviewed-card reader, never the owner's open_service()."""
    if text in ("/start", "/menu", "/start@" + BOT, "/menu@" + BOT, "В меню", "Назад"):
        return WELCOME
    if text.startswith("/"):
        return "Доступны только справки OMRON. Открыть меню: /menu. Отключить доступ: /stop."
    for label, body in MENU.items():
        if text.replace("\ufe0f", "") in (label.replace("\ufe0f", ""), label.partition(" ")[-1]):
            return body
    if text in ("История вопросов", "🕘 История вопросов"):
        return "Бот не хранит историю. Используйте поиск в этом чате."
    if text in ("Определить по фотографии", "📷 Определить по фотографии"):
        return "Доступен только текст. Укажите модель и обозначение с таблички."
    if len(text) > 800 or not text or any(
            c != "\n" and unicodedata.category(c) in {"Cf", "Cc", "Cs", "Zp", "Zl"} for c in text):
        return "Пришлите один вопрос текстом, до 800 знаков."
    answer = cards.search(text)
    rendered = answer.render()
    if answer.sources:
        n = answer.sources[0].pdf
        require(type(n) is int and 1 <= n <= 442)
        rendered += "\nОригинал OMRON: " + OFFICIAL + str(n)
    return rendered


def menu(actor, text=WELCOME):
    return payload(actor, text, {"keyboard": [[{"text": label}] for label in MENU],
                                 "resize_keyboard": True, "input_field_placeholder": "Модель и вопрос"})


def record(db, uid, mid, actor, now, limit):
    key = digest(f"guest:{actor}")
    if db.execute("SELECT count(*) FROM seen WHERE actor=? AND created>?", (key, now-60)).fetchone()[0] >= limit:
        return False
    if db.execute("SELECT count(*) FROM seen").fetchone()[0] >= 4096:
        return False
    event = digest(f"{actor}:{mid}") if mid else digest(f"callback:{uid}")
    return db.execute("INSERT OR IGNORE INTO seen VALUES(?,?,?)", (event, key, now)).rowcount == 1


class Guest:
    def __init__(self, owner, me, callbacks, root=ROOT, clock=time.time):
        from manual_cards import ReviewedCards
        self.owner, self.bot_id, self.callbacks = owner, me.get("id"), callbacks
        self.root, self.clock = root, clock
        self.binding = identity(owner, self.bot_id)
        require(official_bot(me, self.bot_id) and type(callbacks) is bool)
        with tx(root, int(clock())) as (_, row):
            require(row["binding"] == self.binding)
        self.cards = ReviewedCards()

    def handle(self, update, call):
        """Return False only for the existing owner's path. Never delegate a guest to it."""
        try:
            cb = update.get("callback_query")
            item = cb if cb is not None else update.get("message")
            if type(item) is not dict or type(item.get("from")) is not dict:
                return True
            author = item["from"]
            actor = author.get("id")
            if not number(actor) or author.get("is_bot") is not False:
                return True
            if actor == self.owner:
                return False
            msg = cb.get("message") if cb is not None else item
            uid = update.get("update_id")
            if (type(uid) is not int or not 0 <= uid < 2**52 or type(msg) is not dict
                    or not same_private(msg, actor) or not number(msg.get("message_id"))
                    or update.keys() != {"update_id", "callback_query" if cb is not None else "message"}):
                return True
            if cb is None:
                self._receive(call, uid, author, msg)
        except Exception:
            # One guest's malformed input, SQLite/transport failure or block never stops the owner poller.
            pass
        return True

    def _receive(self, call, uid, author, msg):
        actor, mid, now = author["id"], msg["message_id"], int(self.clock())
        text = msg.get("text")
        if (type(text) is not str or msg.keys() - TEXT_FIELDS or not number(msg.get("date"))
                or not now-TTL < msg["date"] <= now+30):
            return
        with tx(self.root, now) as (db, row):
            require(row["binding"] == self.binding)
            phase = row["phase"]
            if phase == "active":
                if actor != row["pin"] or msg["date"] < row["activated"]:
                    return
                if text in ("/stop", "/stop@" + BOT):
                    clear(db, "stopped")
                    answer = payload(actor, "Гостевой доступ отключён.", {"remove_keyboard": True})
                elif record(db, uid, mid, actor, now, 24):
                    answer = menu(actor, public_answer(self.cards, text.strip()))
                else:
                    return
            else:
                name = author.get("username")
                if (phase not in ELIGIBLE or row["pin"] is not None or not DIRECT.fullmatch(text)
                        or type(name) is not str or not name.isascii() or name.lower() != HANDLE
                        or actor == self.bot_id or row["expected"] not in (None, actor)
                        or row["issued"] is not None and msg["date"] < row["issued"]
                        or not record(db, uid, mid, actor, now, 24)):
                    return
                # One IMMEDIATE transaction: a later holder of the username cannot replace this pin.
                clear(db, "active")
                db.execute("UPDATE slot SET pin=?,activated=? WHERE k=1", (actor, msg["date"]))
                answer = menu(actor)
        call("sendMessage", **answer)


def open_guest(owner, me, callbacks, root=ROOT):
    try:
        if not HANDLE or not (root / FILE).exists():
            return None
        return Guest(owner, me, callbacks, root)
    except Exception:
        print("Гостевая справка отключена: проверьте привязку и состояние.", file=sys.stderr)
        return None


def command():
    try:
        require(sys.flags.isolated and sys.dont_write_bytecode and sys.argv[1:] == ["--stdin"])
        raw = sys.stdin.buffer.read(257)
        require(len(raw) <= 256)
        def unique(pairs):
            obj = dict(pairs)
            require(len(pairs) == len(obj))
            return obj
        result = admin(json.loads(raw.decode("utf-8"), object_pairs_hook=unique))
        rc = 0
    except Exception:
        result, rc = {"error": "guest_unavailable"}, 2
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
    return rc


if __name__ == "__main__":
    raise SystemExit(command())
