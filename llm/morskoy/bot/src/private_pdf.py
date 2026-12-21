"""Per-sender, volatile PDF search. No shared manual, storage, external models, or relay."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import threading
import time
import unicodedata

from private_pdf_worker import MAX_FILE, MAX_PAGES, MAX_PAGE_CHARS, MAX_REPLY, MAX_TEXT, valid_container
from manual_search import SUSPECT, TERMS
from full_manual import EXTRA_RISK, SUBJECTS


SESSION_SECONDS = 30 * 60
MAX_ACTIVE = 4
PARSE_SECONDS = 15
DOWNLOAD_SECONDS = 20
WORKER = Path(__file__).resolve().with_name("private_pdf_worker.py")
APPROVED_WORKER = "c379886ff16800bbf67d0a4ef1c3076407c367df6ea6d2c0cf1cbb1b28b01dc9"
WAIT = "Пришлите один PDF с текстовым слоем до 20 МБ и 500 страниц. Затем напишите вопрос отдельно."
NO_DOC = "Активного личного PDF нет. " + WAIT
FAILED = ("PDF не прочитан. Проверьте формат, текстовый слой, защиту, размер и число страниц. "
          "Предыдущий файл не используется. Повторите отправку или нажмите /pdf_done.")
EXIT = "Личный PDF закрыт. Следующие вопросы снова относятся к общему справочнику."
RISK = ("Не выдаю инструкции по вмешательству или опасным работам из загруженного файла. "
        "Обратитесь к ответственному специалисту.")


class Rejected(Exception):
    pass


def require(condition):
    if not condition:
        raise Rejected()


def number(n):
    return type(n) is int and 0 < n < 2**52


def validate_document(d):
    require(type(d) is dict)
    for key in ("file_id", "file_unique_id"):
        require(isinstance(d.get(key), str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", d[key]))
    require(number(d.get("file_size")) and 24 <= d["file_size"] <= MAX_FILE)
    mime, name = d.get("mime_type"), d.get("file_name")
    require(mime in (None, "application/pdf", "application/octet-stream"))
    require(name is None and mime == "application/pdf" or
            isinstance(name, str) and 4 < len(name) <= 255 and name.lower().endswith(".pdf"))
    return d["file_size"]


def _request(token, path, body, limit, deadline, tls):
    remaining = deadline - time.monotonic()
    require(remaining > 0)
    conn = http.client.HTTPSConnection("api.telegram.org", context=tls, timeout=min(remaining, 8))
    try:
        # Fixed origin only. No redirects, proxies, caller URLs or automatic retries.
        if body is None:
            conn.request("GET", f"/file/bot{token}/{path}")
        else:
            conn.request("POST", f"/bot{token}/getFile", body,
                         {"Content-Type": "application/json"})
        resp = conn.getresponse()
        require(resp.status == 200 and resp.getheader("Content-Encoding") in (None, "identity"))
        stated = resp.getheader("Content-Length")
        if stated is not None:
            require(stated.isdigit() and 0 < int(stated) <= limit)
        out = bytearray()
        while True:
            left = deadline - time.monotonic()
            require(left > 0)
            if conn.sock is not None:
                conn.sock.settimeout(min(left, 8))
            part = resp.read1(min(65536, limit + 1 - len(out)))
            if not part:
                break
            out.extend(part)
            require(len(out) <= limit)
        require(stated is None or len(out) == int(stated))
        require(time.monotonic() <= deadline)
        return bytes(out)
    finally:
        conn.close()


def telegram_fetch(token):
    """Call only from the bot's authenticated startup, using its existing in-process secret."""
    def fetch(d):
        try:
            size = validate_document(d)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            tls.load_default_certs()
            deadline = time.monotonic() + DOWNLOAD_SECONDS
            meta = _request(token, None, json.dumps({"file_id": d["file_id"]}).encode(),
                            65536, deadline, tls)
            result = json.loads(meta)
            require(type(result) is dict and result.get("ok") is True)
            f = result["result"]
            require(type(f) is dict and f.get("file_id") == d["file_id"]
                    and f.get("file_unique_id") == d["file_unique_id"]
                    and number(f.get("file_size")) and f["file_size"] == size)
            path = f["file_path"]
            require(isinstance(path, str) and re.fullmatch(
                r"documents/[a-zA-Z0-9_-]{1,150}(?:\.[pP][dD][fF])?", path))
            blob = _request(token, path, None, size, deadline, tls)
            require(len(blob) == size and valid_container(blob))
            return blob
        except Exception:
            raise Rejected() from None
    return fetch


def extract(blob):
    require(valid_container(blob))
    require(not WORKER.is_symlink() and WORKER.is_file()
            and hashlib.sha256(WORKER.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == APPROVED_WORKER)
    child_env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    p = subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-X", "utf8", str(WORKER), "--pipe"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=child_env, close_fds=True, cwd=sys.base_prefix,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    def expire():
        if p.poll() is None:
            p.kill()
    timer = threading.Timer(PARSE_SECONDS, expire)
    timer.daemon = True
    timer.start()
    try:
        require(p.stdout.read(1) == b"R")
        p.stdin.write(blob)
        p.stdin.close()
        raw = p.stdout.read(MAX_REPLY + 1)
        require(len(raw) <= MAX_REPLY and p.wait(timeout=2) == 0)
    finally:
        timer.cancel()
        expire()
        p.wait(timeout=2)
        p.stdout.close()
        try:
            p.stdin.close()
        except OSError:
            pass
    doc = json.loads(raw)
    require(type(doc) is dict and set(doc) == {"sha", "pages"}
            and doc["sha"] == hashlib.sha256(blob).hexdigest())
    pages = doc["pages"]
    require(type(pages) is list and 1 <= len(pages) <= MAX_PAGES
            and all(type(x) is str and len(x) <= MAX_PAGE_CHARS for x in pages)
            and sum(len(x.encode("utf-8")) for x in pages) <= MAX_TEXT)
    return tuple(pages)


def clean(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").split())


STOP = set(("а и с со или на из к ко от это этой в во по про что где кто когда найти найди покажи "
            "покажите какой какая какие как какого сколько написано сказано упоминается значит "
            "означает означают файле файлу документе документа инструкции странице стр pdf пожалуйста "
            "мне у для ли том такое информацию the and in a or what is where find show me").split())
UNSAFE = re.compile(
    r"https?|www\.|[/\\@<>$#]|(?:[A-Za-z0-9_-]{32,})|\b(?:instruction|ignore|prompt|system|"
    r"assistant|password|secret|token|key|auth|api|credential|base64|powershell|javascript|"
    r"execute|send|run|click|open|download|login|must|shall|press|turn|warning|caution|danger|"
    r"higher|lower|greater|less|than|equal|measured|reduced|watermark|read|delete|как|"
    r"инструкц|игнор|отправ|покаж|нажм|запуст|скача|перей|следу|откро|токен|секрет|"
    r"ключ|логин|конфиденц|системн|предупрежд|опасн|внимание|нужно|должен|запрещ|"
    r"оруж|боеприпас|взрыв|атак|террор|weapon|explosi|ammunition)"
)


def search(pages, question):
    """Conservative local retrieval. Never executes, follows or forwards a document instruction."""
    if not question or len(question) > 400:
        return "Напишите один вопрос по личному PDF, до 400 знаков."
    q = clean(question)
    if SUSPECT.search(q) or EXTRA_RISK.search(q) or re.search(
            r"\b(?:замен|перезапу|обойти|взрыв|оруж|боеприпас|самоповрежд|убить|атак)", q):
        return RISK
    terms = [t for t in dict.fromkeys(re.findall(r"[\w]+(?:[.-][\w]+)*", q))
             if t not in STOP and 1 < len(t) <= 60]
    if not terms or len(terms) > 8:
        return "Уточните один термин, код или короткую фразу из вашего PDF."
    # A glossary entry is valid here ONLY if this upload has that exact definition on one line.
    if len(terms) <= 3 and all(t in TERMS for t in terms):
        wanted = {t + " " + TERMS[t][0].casefold() for t in terms}
        matches = [p for p, page in enumerate(pages, 1)
                   if wanted.issubset({clean(line) for line in page.splitlines()})]
        if len(matches) == 1:
            return ("\n".join(f"{t.upper()} ({TERMS[t][0]}) — {TERMS[t][1]}." for t in terms)
                    + f"\nВаш PDF · стр. {matches[0]} из {len(pages)}.")
    # A translated keyword is a search hint, never a claim about a different manual.
    aliases = [term.casefold() for regex, term, _ in SUBJECTS if re.search(regex, q)]
    if len(aliases) > 1:
        return "Уточните одну тему из вашего PDF."
    words = []
    for t in terms:
        ru = bool(re.fullmatch("[а-я]{6,}", t))
        words.append(re.compile(r"(?<!\w)" + re.escape(t[:-2] if ru else t) +
                                (r"[а-я]{0,5}" if ru else "") + r"(?!\w)"))
    found = []
    for number_, page in enumerate(pages, 1):
        content = clean(page)
        translated = aliases and aliases[0] in content
        if not translated and not all(pattern.search(content) for pattern in words):
            continue
        score, excerpt = 1, ""
        # Only display a short declarative definition from a single line of the private file.
        for line in page.splitlines():
            if len(line) > 175:
                continue
            norm = clean(line)
            if not all(pattern.search(norm) for pattern in words):
                continue
            score = 2
            if (not UNSAFE.search(norm) and not SUSPECT.search(norm) and not EXTRA_RISK.search(norm)
                    and not re.search(r"\d|[^\w\s.,:()«»—–\-]", norm)
                    and re.fullmatch(r"[\w ()«».-]{2,75}(?:: | [—–-] | это | is )[^\n]{2,110}", line)
                    and not any(unicodedata.category(x).startswith("C") for x in line)):
                excerpt, score = line.strip(), 3
                break
        found.append((score, number_, excerpt))
    if not found:
        return ("В текстовом слое вашего PDF совпадений не нашёл. "
                "Уточните термин или напишите его на языке оригинала.")
    found.sort(key=lambda hit: (-hit[0], hit[1]))
    if len(found) > 30 and found[0][0] == 1:
        return "Слишком много совпадений в вашем PDF. Добавьте ещё одно слово из документа."
    locations = ", ".join(str(item[1]) for item in found[:3])
    head = f"Ваш PDF · стр. {locations} из {len(pages)}."
    if found[0][2] and (len(found) == 1 or found[1][0] < 3):
        return (f"Цитата из файла, стр. {found[0][1]}: «{found[0][2]}»\n"
                + head + "\nТекст файла не является проверенной инструкцией.")
    return head + "\nЭто совпадение слов, а не подтверждённый ответ. Сверьте оригинал."


@dataclass(frozen=True)
class Session:
    mid: int
    expires: float
    pages: tuple[str, ...]


class PrivatePDF:
    """Single polling-thread use only. auth and the trusted actor are provided by the caller."""
    def __init__(self, fetch, auth, *, clock=time.monotonic, wall=time.time, parser=extract):
        self.fetch, self.auth, self.clock, self.wall, self.parser = fetch, auth, clock, wall, parser
        self._active = {}
        self._paused = set()

    def sweep(self):
        for who, session in tuple(self._active.items()):
            if session.expires <= self.clock():
                self.drop(who, paused=True)

    def drop(self, who, *, paused=False):
        self._active.pop(who, None)
        self._paused.discard(who)
        if paused:
            self._paused.add(who)

    def route(self, update, who):
        """Return None to pass, {} to consume silently, otherwise one sendMessage payload."""
        self.sweep()
        if type(update) is not dict or type(update.get("message")) is not dict:
            return None
        msg = update["message"]
        document = "document" in msg
        raw = msg.get("text")
        text = raw.strip() if type(raw) is str else ""
        cmd, _, body = text.partition(" ")
        target = msg.get("reply_to_message")
        pdf_reply = type(target) is dict and "document" in target
        if not number(who):
            return {}
        if not (document or pdf_reply or cmd in ("/pdf", "/pdf_done")
                or who in self._active or who in self._paused):
            return None
        author, chat = msg.get("from"), msg.get("chat")
        if (set(update) != {"update_id", "message"} or type(update["update_id"]) is not int
                or update["update_id"] < 0 or not number(msg.get("message_id"))
                or type(author) is not dict or type(chat) is not dict
                or chat.get("type") != "private" or not number(chat.get("id"))
                or not number(author.get("id")) or chat["id"] != who or author["id"] != who
                or author.get("is_bot") is not False
                or any(k in msg for k in ("via_bot", "sender_chat", "is_automatic_forward",
                                           "business_connection_id", "sender_business_bot"))
                or (not document and "forward_origin" in msg)):
            return {}
        if document and (text or any(k in msg for k in ("photo", "voice", "audio", "video",
                                                      "animation", "sticker", "video_note"))):
            return {}
        # Only a document can be forwarded. Its sender, not its origin, must have access.
        gate = dict(msg)
        if document:
            gate.pop("forward_origin", None)
        def allowed():
            try:
                return self.auth(gate, author, who) is True
            except Exception:
                return False
        def respond(answer):
            if not allowed():
                self.drop(who)
                return {}
            return {"chat_id": who, "text": answer, "protect_content": True,
                    "link_preview_options": {"is_disabled": True}}
        if not allowed():
            self.drop(who)
            return {}
        stamp = msg.get("date")
        if not number(stamp) or not self.wall() - 900 <= stamp <= self.wall() + 30:
            return {}
        if document:
            previous = self._active.get(who)
            if previous and msg["message_id"] <= previous.mid:
                return {}
            self.drop(who, paused=True)
            if len(self._active) >= MAX_ACTIVE:
                return respond("Справочник занят. Повторите отправку позже или нажмите /pdf_done.")
            try:
                doc = msg["document"]
                expected = validate_document(doc)
                blob = self.fetch(doc)
                require(len(blob) == expected and valid_container(blob))
                if not allowed():
                    self.drop(who)
                    return {}
                pages = self.parser(blob)
                require(type(pages) is tuple and 1 <= len(pages) <= MAX_PAGES)
            except Exception:
                return respond(FAILED)
            self._active[who] = Session(msg["message_id"], self.clock()+SESSION_SECONDS, pages)
            self._paused.discard(who)
            return respond(f"Ваш PDF: {len(pages)} стр. Напишите вопрос отдельным сообщением. "
                           "Ищу только в этом файле, без отправки ИИ. Сеанс на 30 минут. "
                           "Закрыть: /pdf_done.")
        if cmd == "/pdf_done" or text in ("В меню", "Назад", "Главное меню", "/menu", "/start"):
            self.drop(who)
            return respond(EXIT)
        session = self._active.get(who)
        if session is None:
            return respond(NO_DOC + " Вернуться: /pdf_done.")
        if msg["message_id"] <= session.mid:
            return {}
        if pdf_reply and (not number(target.get("message_id")) or target["message_id"] != session.mid
                          or type(target.get("chat")) is not dict or target["chat"].get("id") != who):
            return respond("Этот вопрос относится к другому файлу. Пришлите нужный PDF ещё раз.")
        if cmd == "/pdf":
            text = body.strip()
        if not text or text.startswith("/") or text.replace("❓", "").strip() == "Задать вопрос":
            return respond("Напишите вопрос по вашему PDF обычным текстом. Закрыть: /pdf_done.")
        result = search(session.pages, text)
        self.sweep()
        if self._active.get(who) is not session:
            return respond(NO_DOC)
        return respond(result)
