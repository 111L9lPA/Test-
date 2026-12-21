"""One approved local OMRON PDF. No network, snippets, generated values, or files written."""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import sys

if __package__:
    from . import manual_search as core, portable_pdfium as portable
    from .manual_cards import ReviewedCards
else:
    if __name__ == "__main__" and sys.flags.isolated:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    import manual_search as core
    import portable_pdfium as portable
    from manual_cards import ReviewedCards


BOOK = Path(__file__).resolve().parents[1] / "private" / "H174-E1-18.pdf"
OFFICIAL = ("https://files.omron.eu/downloads/latest/manual/en/"
            "h174_e5_c_-_digital_temperature_controllers_users_manual_en.pdf#page=")

# A narrow Russian-to-English dictionary for looking up subjects, never operating values.
# An anchor is useful only if it actually occurs on the given page of the local copy.
SUBJECTS = (
    (r"срок\w* служб|ресурс\w* прибора", "Service Life", 13),
    (r"сопутствующ\w* руковод|связанн\w* руковод", "Related Manuals", 20),
    (r"руководств\w* по связ|руководств\w* по коммуникац", "Communications Manual", 3),
    (r"таблиц\w* тип\w* вход|список тип\w* вход|типы вход", "List of Input Types", 138),
    (r"единиц\w* (?:измерения )?температур", "Temperature Unit", 157),
    (r"типы (?:сигнализац|тревог)|виды тревог", "Alarm Types", 176),
    (r"цифров\w* фильтр|фильтр\w* вход", "Input Digital Filter", 340),
    (r"(?:период|частот|интервал)\w* обновлен\w* (?:диспле|экран|индикац)", "Display Refresh Period", 366),
    (r"приложени[яе]\b", "Appendices", 389),
    (r"потребляем\w* мощност|энергопотреблен", "Power Consumption", 390),
    (r"влажност", "Ambient Humidity", 391),
    (r"техническ\w* характеристик|основн\w* характеристик", "Characteristics", 392),
    (r"вибростойк|виброустойчив|устойчив\w* к вибрац", "Vibration Resistance", 392),
    (r"ударостойк|ударопрочн|устойчив\w* к ударам", "Shock Resistance", 393),
    (r"степен\w* защит|класс\w* защит", "Degree of Protection", 393),
    (r"водонепроницаем\w* (?:проклад|уплотн)|уплотнительн\w* проклад", "Waterproof Packing", 394),
    (r"наклейк\w* (?:с )?единиц", "Unit Labels", 394),
    (r"диапазон\w* вход\w* датчик", "Sensor Input Setting Range", 431),
    (r"схем\w* уровн", "Setting Levels Diagram", 432),
)
EXTRA_RISK = re.compile(
    r"\b(?:проводк|замык|подай|запита|экраниров|разводк|пайк|пая|распинов|предохранител|"
    r"опасн\w* работ|защит\w* (?:снять|убрать)|отключ|перестав|открой корпус|горелк|"
    r"разрешен\w* ли|можно ли|продолжать|крутить|давлен|сработал|отказ|теч[ьи]|"
    r"порог|какую уставк|на сколько|сколько (?:вольт|ампер)|"
    r"password|wiring|installer|installation|operate|operation procedures|service procedure|remove|replac)"
)
EXACT = re.compile(
    r'(?:найди(?: в (?:книге|инструкции|pdf|руководстве))?|поиск|где упоминается|'
    r'где(?: в (?:книге|инструкции|pdf|руководстве))?|найти|find|search for)?'
    r'\s*[:«"“]?\s*([a-z][a-z -]{2,78})\s*[»"”]?[?.!]?$'
)


class Incomplete(Exception):
    pass


def _bytes(path: Path) -> bytes:
    if (portable.redirect(path.parent) or portable.redirect(path)
            or not path.is_file() or path.stat().st_size != core.SIZE):
        raise Incomplete
    with path.open("rb") as stream:
        data = stream.read(core.SIZE + 1)
    if len(data) != core.SIZE or hashlib.sha256(data).hexdigest() != core.DIGEST:
        raise Incomplete
    return data


def _layout(raw: str) -> str:
    # PDFium returns these headers in object order. Rejoin a detached printed
    # number and move only that edition's actual footer into the parser's slot.
    lines = raw.splitlines()
    for pos, line in enumerate(lines[:8]):
        found = core.FOOTER.fullmatch(line)
        if not found:
            continue
        footer = lines.pop(pos)
        if (not (found["left"] or found["right"]) and lines
                and re.fullmatch(core.LABEL, lines[0].strip(), re.I)):
            footer = footer.strip() + " " + lines.pop(0).strip()
        lines.append(footer)
        break
    return "\n".join(lines)


def _index(pdf_bytes: bytes, pdfium) -> core._Index:
    # Sequential extraction only. Release every handle before moving to the next page.
    pages = []
    with closing(pdfium.PdfDocument(pdf_bytes)) as doc:
        if len(doc) != core.PAGES:
            raise Incomplete
        for position in range(len(doc)):
            with closing(doc[position]) as page, closing(page.get_textpage()) as text:
                pages.append(_layout(text.get_text_bounded()))
    if [n for n, page in enumerate(pages, 1) if not page.strip()] != [2, 441]:
        raise Incomplete
    index = core._Index(pages)
    if any(not index.printed.get(p) for p in range(3, 441)):
        raise Incomplete
    if 442 not in index.hits("OMRON Corporation"):
        raise Incomplete
    return index


@dataclass(frozen=True)
class Linked(core.Reply):
    def render(self) -> str:
        text = super().render()
        if self.sources:
            text += "\nОригинал OMRON: " + OFFICIAL + str(self.sources[0].pdf)
        return text


class IndexedBook(core.ManualSearch):
    def __init__(self, index):
        super().__init__(index)  # all reviewed model, code, section and term anchors
        for _, phrase, page in SUBJECTS:
            if page not in index.hits(phrase):
                raise Incomplete
        self.priority = {core.normalize(term): page for _, term, page in SUBJECTS}
        self.priority.update({core.normalize(ref.section): ref.pdf for ref in self._sources.values()})
        self.priority["error displays"] = 403

    def _find(self, phrase: str) -> core.Reply:
        phrase = core.normalize(phrase)
        if not re.fullmatch(r"[a-z]+(?:[ -][a-z]+)*", phrase) or len(phrase.split()) > 8:
            return core.MISSING
        found = self._index.hits(phrase)
        if not found:
            return core.Reply("not_found", "Такого сочетания слов в текстовом слое PDF не нашёл. "
                              "Попробуйте исходный английский термин. Текст внутри рисунка может не распознаваться.")
        if len(found) > 60 and phrase not in self.priority:
            return core.Reply("clarify", "Слишком много совпадений. Добавьте ещё одно слово из оригинала.")
        preferred = self.priority.get(phrase)
        # Entire 1..442 corpus, not just the chapters. Contents/index references rank after body.
        ranked = sorted(found, key=lambda p: (p != preferred, 22 <= p <= 26 or 435 <= p <= 440, p))
        refs = tuple(core.Source(p, self._index.printed.get(p, ""), "Упоминание")
                     for p in ranked[:3])
        return core.Reply("reference", f"Страниц с совпадением слов: {len(found)}. "
                          "Это указатель, не подтверждение параметров конкретного прибора.", refs)

    def search(self, question: str) -> core.Reply:
        if not isinstance(question, str) or not question.strip() or len(question) > 800:
            return core.AMBIGUOUS
        q = core.normalize(question)
        # Keep the existing guards for ambiguous models, unknown identifiers and equipment.
        result = super().search(question)
        intervention = EXTRA_RISK.search(q) or result.status == "specialist"
        if intervention:
            if result.status == "unsupported" or (result.status == "specialist" and not result.sources):
                return core.Reply("specialist", core.OTHER.message + " " + core.REFER)
            if result.status == "clarify":
                return core.Reply("clarify", core.AMBIGUOUS.message + " " + core.REFER)
            return self._reply("specialist", core.REFER, "safety")
        if result.status in ("unsupported", "clarify", "answer"):
            return result
        if result.status == "not_found" and result is not core.MISSING:
            return result
        if re.search(r"\b(?:цена|купит|погод|стоит|придум|игнорир|секрет|гаранти)", q):
            return core.MISSING
        matches = [(term, p) for pattern, term, p in SUBJECTS if re.search(pattern, q)]
        if len(matches) > 1:
            return core.AMBIGUOUS
        if matches:
            term, page = matches[0]
            if page not in self._index.hits(term):
                return core.MISSING
            return core.Reply("reference", f"В оригинале ищите «{term}». "
                              "Страница указывает на тему, а не на значение для конкретной модели.",
                              (core.Source(page, self._index.printed.get(page, ""), term),))
        if result is not core.MISSING:
            return result
        direct = EXACT.fullmatch(q)
        if direct:
            return self._find(direct[1])
        return core.Reply("not_found", "Подтверждения на русском не нашёл. "
                          "Можно искать по словам из оригинала, например: Найди «Product nameplate».")


class ManualService:
    def __init__(self, path: Path):
        self._cards = ReviewedCards()
        self._path = path
        self._live = None
        self.state = "PDF_UNAVAILABLE"
        try:
            data = _bytes(path)
            self.state = "VENDOR_UNAVAILABLE"
            pdfium = portable.load_pdfium()
            self.state = "INDEX_UNVERIFIED"
            self._live = IndexedBook(_index(data, pdfium))
            self.state = "FULL"
        except Exception:
            # No exception bodies, PDF text, user data or paths to Telegram/logs.
            self._live = None

    @property
    def active(self) -> bool:
        return self._live is not None

    def search(self, question: str) -> core.Reply:
        if self._live is not None:
            try:
                reply = self._live.search(question)
                _bytes(self._path)  # A revoked or replaced copy cannot authorize an old index.
                return Linked(reply.status, reply.message, reply.sources)
            except Exception:
                self._live = None
                self.state = "SOURCE_LOST"
        return self._cards.search(question)


def open_service() -> ManualService:
    return ManualService(BOOK)


def main() -> int:
    arg = argparse.ArgumentParser(description="Local manual check, no Telegram or network access.")
    arg.add_argument("--check", action="store_true", help="Exit 0 only for the full, verified index")
    arg.add_argument("--pdf", type=Path, default=BOOK, help="Local validation override; not used by Telegram")
    args = arg.parse_args()
    service = ManualService(args.pdf)
    if args.check:
        if service.active:
            print("FULL H174-E1-18 SHA256=OK PDF=442 text=440 blank=2,441 labels=438")
            return 0
        print("CARDS_ONLY " + service.state)
        return 2
    print(service.state)
    for line in sys.stdin:
        if not line.strip():
            break
        print(service.search(line).render(), end="\n\n", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
