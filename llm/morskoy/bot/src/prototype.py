"""One-owner Telegram pilot. Local PDF, reviewed cards, optional one-question handoff."""
import http.client
import json
import os
import re
import ssl
import sys
import time
from contextlib import contextmanager

# Permit only the sibling import needed when launched with python -I.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from manual_cards import NO_CARD
    from full_manual import OFFICIAL, open_service
    from question_relay import PIN_FILE, ROOT, Relay
    from marine_guest import open_guest
    from private_pdf import PrivatePDF, telegram_fetch, EXIT
finally:
    sys.path.pop(0)
CARDS = open_service()

BOT = "morskoy_ai_bot"
WELCOME = ("Помощник по оборудованию · пробный режим\n\n"
           "Готовые справки по OMRON E5@C, без поиска по всему PDF.\n"
           "Спросите, например: «E5CC: что означают PV и SP?»")
EMPTY = NO_CARD.message
PHOTO = "Фото пока не распознаю. Если на табличке видна модель, напишите её текстом."
# Keep the six reply buttons in their original positions. Both keyboards sent
# before this update and the decorated labels resolve to the same section.
MENU = (
    ("Задать вопрос", "Оборудование"),
    ("Найти неисправность",),
    ("Определить по фотографии",),
    ("Библиотека инструкций",),
    ("История вопросов",),
)
ICONS = {
    "Задать вопрос": "❓", "Оборудование": "⚙️", "Найти неисправность": "🔧",
    "Определить по фотографии": "📷", "Библиотека инструкций": "📚", "История вопросов": "🕘",
}
LABELS = {name: f"{icon} {name}" for name, icon in ICONS.items()}
ALIASES = {label.replace("\ufe0f", ""): name for name, label in LABELS.items()}
ANSWERS = {
    "Задать вопрос": (
        "Напишите модель и вопрос одним сообщением. Например: «Где посмотреть версию E5CC?»\n\n"
        "В готовой справке укажу документ и страницу. Полный поиск по PDF не подключён."),
    "Оборудование": (
        "Справочник оборудования OMRON E5@C: E5CC, E5CC-U, E5CC-B, E5EC, E5EC-B, E5AC, E5DC, E5DC-B и E5GC.\n\n"
        "Уточните марку и модель с суффиксом. Пример: «Где маркировка E5CC-B?»"),
    "Найти неисправность": (
        "Пришлите модель и код ошибки. Пример: «E5CC: что означает E111?»\n\n"
        "В справочнике есть названия трёх сообщений: S.ERR, E333 и E111. Это не диагностика. "
        "По ремонту обратитесь к ответственному специалисту."),
    "Определить по фотографии": (
        "Фото пока не распознаю. Напишите марку и модель с таблички на корпусе.\n\n"
        "Когда появится распознавание, по чёткому снимку таблички можно будет определить модель."),
    "Библиотека инструкций": (
        "Подготовлены справки по одной инструкции: OMRON E5@C, H174-E1-18. В ответе указаны страницы PDF и печатные номера.\n\n"
        "Поиск по общей книге недоступен. Личный PDF можно прислать отдельно, до 20 МБ и 500 страниц."),
    "История вопросов": (
        "Пока я не сохраняю вопросы и ответы. Чтобы найти прошлый ответ, откройте поиск по этому чату.\n\n"
        "Если хотите задать вопрос заново, пришлите его вместе с моделью."),
}
PDF_WELCOME = ("Помощник по оборудованию · пробный режим\n\n"
               "Подключено руководство OMRON E5@C, 442 страницы. Поиск по тексту и готовые справки.\n\n"
               "Например: «Где написано про вибростойкость?» или «Найди Product nameplate».")
PDF_ANSWERS = {
    **ANSWERS,
    "Задать вопрос": (
        "Напишите модель и вопрос. Например: «E5CC: что означают PV и SP?»\n\n"
        "Для поиска по тексту пришлите английский термин: «Найди Vibration Resistance». "
        "Упоминание в книге не заменяет проверку применимости."),
    "Библиотека инструкций": (
        "OMRON E5@C · H174-E1-18 · 442 страницы. Доступны поиск по тексту и готовые справки. "
        "Можно прислать свой PDF.\n\n"
        "Личный PDF: до 20 МБ и 500 страниц. Пришлите его отдельным сообщением, "
        "затем задайте вопрос. Завершить: /pdf_done."),
}
BACK = "В меню"
HOME_CALLBACK = "morskoy:menu"


def allowed(msg, author, owner):
    chat = msg.get("chat") or {}
    return (type(owner) is int and owner > 0 and chat.get("type") == "private"
            and type(chat.get("id")) is int and chat["id"] == owner
            and type(author.get("id")) is int and author["id"] == owner
            and author.get("is_bot") is False
            and not any(k in msg for k in ("via_bot", "sender_chat", "business_connection_id",
                                          "forward_origin", "is_automatic_forward")))


def menu_reply(owner, text=None):
    if text is None:
        text = PDF_WELCOME if CARDS.active else WELCOME
    result = {"chat_id": owner, "text": text,
            "reply_markup": {"keyboard": [[{"text": LABELS[s]} for s in row] for row in MENU],
                             "resize_keyboard": True, "input_field_placeholder": "Модель и вопрос"}}
    if OFFICIAL in text:
        result["link_preview_options"] = {"is_disabled": True}
    return result


def back_query(update, owner, bot_id=None):
    """Only acknowledge the Back button on this bot's own private message."""
    query = update.get("callback_query") or {}
    msg = query.get("message") or {}
    sender = msg.get("from") or {}
    query_id = query.get("id")
    if (query.get("data") != HOME_CALLBACK or not isinstance(query_id, str) or not query_id
            or not allowed(msg, query.get("from") or {}, owner)
            or bot_id is not None and (type(sender.get("id")) is not int or sender["id"] != bot_id)
            or sender.get("is_bot") is not True or str(sender.get("username", "")).lower() != BOT):
        return None
    rows = (msg.get("reply_markup") or {}).get("inline_keyboard") or []
    if any(b.get("callback_data") == HOME_CALLBACK for row in rows for b in row):
        return query_id
    return None


def reply(update, owner, callbacks=True):
    """Only Telegram's private, directly authored message from the single owner."""
    msg = update.get("message") or {}
    if not allowed(msg, msg.get("from") or {}, owner):
        return None

    text = (msg.get("text") or "").strip()
    if "photo" in msg:
        return menu_reply(owner, PHOTO)
    if any(k in msg for k in ("document", "voice", "audio", "video", "video_note", "animation")):
        return menu_reply(owner, "Вложения пока не обрабатываю. Напишите модель и вопрос текстом.")
    if not text:
        return None
    if (text.split()[0].lower() in ("/start", "/start@" + BOT, "/menu", "/menu@" + BOT)
            or text in (BACK, "Назад", "Главное меню")):
        return menu_reply(owner)
    if text.startswith("/"):
        return menu_reply(owner, "Для открытия меню отправьте /start.")
    name = ALIASES.get(text.replace("\ufe0f", ""), text)
    if name not in ANSWERS:
        if text.partition(" ")[-1] in ANSWERS:  # Wrong icon on a menu label.
            return menu_reply(owner, EMPTY)
        return menu_reply(owner, CARDS.search(text).render())
    # A reply keyboard and inline buttons cannot share one Telegram message.
    # The original menu remains under the input field; this shortcut sits on the card.
    markup = ({"inline_keyboard": [[{"text": BACK, "callback_data": HOME_CALLBACK}]]}
              if callbacks else {"keyboard": [[{"text": BACK}]], "resize_keyboard": True})
    sections = PDF_ANSWERS if CARDS.active else ANSWERS
    return {"chat_id": owner, "text": f"{LABELS[name]}\n\n{sections[name]}", "reply_markup": markup}


class Stop(Exception):
    """Only fixed operator messages, never text or URLs from a server."""


class Temporary(Exception):
    """Ambiguous network error. Only read operations can safely be retried."""


class SlowDown(Exception):
    """Telegram explicitly rejected a request due to rate limiting."""


def settings(env):
    raw = env.get("MORSKOY_OWNER_ID", "")
    token = env.get("MORSKOY_BOT_TOKEN", "")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", raw) or int(raw) >= 2**52:
        raise Stop("Нужен MORSKOY_OWNER_ID: один числовой Telegram ID пользователя.")
    if not re.fullmatch(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{20,128}", token):
        raise Stop("Проверьте MORSKOY_BOT_TOKEN в окружении процесса.")
    return int(raw), token


def api_client(token):
    # Fixed HTTPS host, no redirects, proxy discovery, access logs or SSLKEYLOGFILE.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_default_certs()

    def call(method, **params):
        if method not in {"getMe", "getWebhookInfo", "getUpdates", "sendMessage", "answerCallbackQuery"}:
            raise Stop("Метод не разрешён.")
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=40, context=tls)
        try:
            conn.request("POST", f"/bot{token}/{method}", json.dumps(params).encode(),
                         {"Content-Type": "application/json"})
            response = conn.getresponse()
            status = response.status
            if status >= 500:
                raise Temporary()
            if 300 <= status < 400:
                raise Stop("Telegram вернул перенаправление. Переход запрещён.")
            if status == 409:
                raise Stop("Конфликт получателей Telegram. Проверьте другой процесс и webhook.")
            data = json.loads(response.read())
        except (OSError, http.client.HTTPException, ValueError):
            raise Temporary() from None
        finally:
            conn.close()
        if not isinstance(data, dict):
            raise Temporary()
        if status == 200 and data.get("ok") is True and "result" in data:
            return data["result"]
        code = data.get("error_code", status)
        if method == "answerCallbackQuery" and code == 400:
            return False  # Expired query, not a reason to stop the bot.
        if code == 409:
            raise Stop("Конфликт получателей Telegram. Проверьте другой процесс и webhook.")
        if status == 429 and data.get("error_code") == 429 and data.get("ok") is False:
            wait = (data.get("parameters") or {}).get("retry_after")
            raise SlowDown(wait if type(wait) is int and wait > 0 else 5)
        if code in (401, 403, 404):
            raise Stop("Telegram отклонил доступ. Проверьте токен и доступ к чату.")
        raise Stop("Telegram отклонил запрос. Подробности ответа скрыты.")
    return call


def check(call, identity=None):
    me = call("getMe")
    if (not isinstance(me, dict) or me.get("is_bot") is not True
            or str(me.get("username", "")).lower() != BOT):
        raise Stop("Это не @morskoy_ai_bot. Опрос не запущен.")
    hook = call("getWebhookInfo")
    if not isinstance(hook, dict) or hook.get("url") != "":
        raise Stop("Не подтверждено отсутствие webhook. Настройки не изменены.")
    allowed_updates = hook.get("allowed_updates") or []
    if allowed_updates and "message" not in allowed_updates:
        raise Stop("Текущая подписка исключает сообщения. Настройки не изменены.")
    if identity is not None:
        identity.update(me)
    return not allowed_updates or "callback_query" in allowed_updates


@contextmanager
def single_instance():
    # An OS lock on this file, not a PID file. Released even on process exit.
    with open(__file__, "rb", buffering=0) as source:
        fd = source.fileno()
        try:
            if os.name == "nt":
                import msvcrt
                # Lock a byte well past EOF, keeping the script itself readable.
                source.seek(1 << 28)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("Запуск заблокирован. Проверьте, не работает ли другой экземпляр.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def poll(call, owner, callbacks=True, relay=None, documents=None, guest=None):
    offset, delay = 0, 1
    while True:
        if documents is not None:
            documents.sweep()
        if relay is not None:
            relay.flush(call, SlowDown)
        try:
            updates = call("getUpdates", offset=offset, timeout=5 if relay is not None else 25, limit=20)
        except Temporary:
            print("Нет ответа на опрос. Повторю запрос.", file=sys.stderr)
            time.sleep(delay)
            delay = min(30, 2 * delay)
            continue
        except SlowDown as exc:
            time.sleep(exc.args[0])
            continue

        delay = 1
        if not isinstance(updates, list):
            raise Stop("Неожиданный формат обновлений.")
        for update in updates:
            uid = update.get("update_id") if isinstance(update, dict) else None
            if type(uid) is not int or uid < 0:
                raise Stop("Некорректный номер обновления.")
            if uid < offset:
                continue
            if guest is not None and guest.handle(update, call):
                offset = uid + 1
                continue
            private_handled = False
            if "callback_query" in update:
                query_id = back_query(update, owner, relay.bot_id if relay is not None else None) if callbacks else None
                answer = None
                if query_id:
                    if documents is not None:
                        documents.drop(owner)
                    if relay is not None:
                        relay.cancel()
                    try:
                        if call("answerCallbackQuery", callback_query_id=query_id) is True:
                            answer = menu_reply(owner)
                    except SlowDown as exc:
                        time.sleep(exc.args[0])
                    except Temporary:
                        print("Не удалось подтвердить кнопку. Доступна команда /menu.", file=sys.stderr)
            elif documents is not None and (private := documents.route(update, owner)) is not None:
                # The forwarded document exception is confined to this local route.
                # {} is a consumed message, not a reason to call the relay.
                private_handled = True
                answer = private
                if answer and relay is not None:
                    relay.cancel()
                if answer and answer.get("text") == EXIT:
                    answer = menu_reply(owner, EXIT)
            elif relay is not None:
                answer = relay.route(update, callbacks, reply, menu_reply)
            else:
                answer = reply(update, owner, callbacks)
            attempts = 0
            while answer:
                attempts += 1
                try:
                    sent = call("sendMessage", **answer)
                    if relay is not None and not private_handled:
                        relay.confirm_prompt(update, answer, sent)
                    break
                except SlowDown as exc:
                    if relay is not None and (attempts >= 3 or exc.args[0] > 60):
                        break
                    time.sleep(exc.args[0])
                except Temporary:
                    print("Доставка не подтверждена. В этом сеансе не повторяю.", file=sys.stderr)
                    break
            offset = uid + 1


def demo():
    for text in ["/start", *LABELS.values(), BACK, "E5CC: что означают PV и SP?", "Что означает код ошибки?"]:
        message = {"chat": {"id": 1, "type": "private"}, "from": {"id": 1, "is_bot": False},
                   "text": text}
        print(text, "→", reply({"message": message}, 1)["text"])


def main(args):
    if args == ["--demo"]:
        demo()
        return 0
    if args not in (["--check"], ["--run"]):
        print("Режим: --demo | --check | --run. Не указывайте токен в команде.", file=sys.stderr)
        return 2
    try:
        owner, token = settings(os.environ)
        call = api_client(token)
        if args == ["--check"]:
            check(call)
            print("@morskoy_ai_bot: имя подтверждено, webhook не установлен. Опрос не запущен.")
        else:
            with single_instance():
                identity = {}
                callbacks = check(call, identity)
                relay = None
                if (ROOT / PIN_FILE).exists():
                    relay = Relay(owner, identity, CARDS, LABELS, root=ROOT)
                    print("Режим вопросов Dot: отдельная очередь активна.", flush=True)
                print("@morskoy_ai_bot: запускаю опрос. Для остановки нажмите Ctrl+C.", flush=True)
                documents = PrivatePDF(telegram_fetch(token), allowed)
                guest = open_guest(owner, identity, callbacks, root=ROOT)
                poll(call, owner, callbacks, relay, documents, guest)
        return 0
    except KeyboardInterrupt:
        return 130 if args == ["--check"] else 0
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except (Temporary, SlowDown):
        print("Telegram временно недоступен. Повторите проверку позже.", file=sys.stderr)
    except Exception:
        # Never render an exception, request path, response body or traceback.
        print("Запуск остановлен. Диагностические данные скрыты.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
