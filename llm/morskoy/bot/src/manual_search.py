"""Read-only, offline pilot for one approved OMRON manual. No bot credentials."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import unicodedata


EDITION = "H174-E1-18"
DIGEST = "3493de5896053c920c321a61d7bd4c8e1297f92cd5314461d109c1db9c7640c4"
SIZE = 15_053_965
PAGES = 442
SCOPE = "OMRON E5@C · " + EDITION
REFER = "По вопросам эксплуатации и вмешательства обратитесь к ответственному специалисту."
DASHES = str.maketrans("‐‑‒–—−", "------")
WORD = re.compile(r"[a-z0-9]+(?:[.@-][a-z0-9]+)*")
LABEL = r"(?:[ai1-7]\s*-\s*\d+|\d+)"
FOOTER = re.compile(
    rf"^\s*(?P<left>{LABEL})?\s*E5@C Digital Temperature Controllers User.s Manual "
    rf"\(H174\)\s*(?P<right>{LABEL})?\s*$", re.I,
)


def normalize(s: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", s).translate(DASHES)
                    .casefold().replace("ё", "е").split())


class ManualUnavailable(Exception):
    """Fixed messages only. Do not copy parser output, raw pages or paths into chat."""


@dataclass(frozen=True)
class Source:
    pdf: int
    printed: str
    section: str

    def render(self) -> str:
        page = f"PDF, с. {self.pdf}"
        if self.printed:
            page += f" (в книге {self.printed})"
        return f"{self.section} · {page}"


@dataclass(frozen=True)
class Reply:
    status: str
    message: str
    sources: tuple[Source, ...] = ()

    def render(self) -> str:
        if not self.sources:
            return self.message
        return "\n".join((self.message, SCOPE, *(s.render() for s in self.sources)))


class _Index:
    """In-memory positional index. Page breaks, including empty ones, are significant."""

    def __init__(self, pages: list[str]):
        self.postings = {}
        self.printed = {}
        for page, raw in enumerate(pages, 1):
            lines = raw.splitlines()
            for i in range(len(lines) - 1, -1, -1):
                if not lines[i].strip():
                    continue
                m = FOOTER.fullmatch(lines[i])
                if m:
                    label = m["left"] or m["right"] or ""
                    self.printed[page] = re.sub(r"\s+", "", label).upper()
                    lines.pop(i)  # Don't let the repeated title swamp real results.
                break
            for pos, term in enumerate(WORD.findall(normalize(" ".join(lines)))):
                self.postings.setdefault(term, set()).add((page, pos))

    def hits(self, phrase: str) -> set[int]:
        words = WORD.findall(normalize(phrase))
        if not words:
            return set()
        first, *rest = (self.postings.get(w, ()) for w in words)
        return {page for page, pos in first
                if all((page, pos + j) in term for j, term in enumerate(rest, 1))}


# Anchors are cross-checks, not an alternative to reading the supplied PDF.
# A changed page, edition or missing anchor blocks initialization.
SECTIONS = {
    "cover": (1, "", EDITION),
    "safety": (6, "4", "Safety Precautions"),
    "version": (16, "14", "Versions"),
    "revision": (17, "15", "Revision History"),
    "family": (19, "17", "Model Notation"),
    "abbr": (19, "17", "Meanings of Abbreviations"),
    "symbols": (20, "18", "How to Read Display Symbols"),
    "sections": (21, "19", "Sections in this Manual"),
    "contents": (22, "20", "Contents"),
    "parameters": (273, "6-1", "Parameters"),
    "errors": (403, "A-15", "A-4 Error Displays"),
    "s.err": (403, "A-15", "s.err Input Error"),
    "e333": (404, "A-16", "e333 AD Converter Error"),
    "e111": (405, "A-17", "e111 Memory Error"),
    "trouble": (407, "A-19", "A-5 Troubleshooting"),
    "index": (435, "I-1", "Index"),
}
# Model, printed heading (some headings are shared), model legend, front panel.
MODELS = {
    "e5cc":   ("E5CC",    32, 128),
    "e5cc-u": ("E5CC-U",  33, 128),
    "e5cc-b": ("E5CC-B",  34, 128),
    "e5ec":   ("E5EC/AC", 35, 128),
    "e5ec-b": ("E5EC-B",  36, 128),
    "e5ac":   ("E5EC/AC", 35, 129),
    "e5dc":   ("E5DC",    37, 129),
    "e5dc-b": ("E5DC-B",  38, 129),
    "e5gc":   ("E5GC",    39, 130),
}
TERMS = {
    "pv": ("Process value", "текущее значение процесса"),
    "sp": ("Set point", "уставка"),
    "sv": ("Set value", "заданное значение"),
    "rsp": ("Remote SP", "дистанционная уставка"),
    "lsp": ("Local SP", "локальная уставка"),
    "at": ("Auto-tuning", "автонастройка"),
    "st": ("Self-tuning", "самонастройка"),
    "eu": ("Engineering unit", "инженерная единица измерения"),
    "lba": ("Loop burnout alarm", "сигнализация обрыва контура"),
    "hb": ("Heater burnout", "перегорание нагревателя"),
    "hs": ("Heater short", "короткое замыкание нагревателя"),
}
ERRORS = {"s.err": "ошибка входа", "e333": "ошибка АЦП", "e111": "ошибка памяти"}
SUSPECT = re.compile(
    r"\b(?:подключ|подсоедин|отключ|перемыч|замкн|замкну|замык|обход|обой|обман|"
    r"убра|убер|сними|снять|сбро|сбрас|скину|перезапу|запу|перезагру|"
    r"питан|ток\b|напряж|вольт|нагре|провод|клемм|монтаж|демонт|калибр|"
    r"эксплуат|запуск|включ|выключ|остан|разобр|разбир|ремонт|замен|чинить|"
    r"делать|делай|действ|шаг|устран|исправ|выстав|постав|настро|нажим|нажа|"
    r"выбрат|зада[тй]|помен|менят|измен(?!ений)|отрегулир|регулир|корректир|управл|парол|"
    r"перемк|зашунт|установ|заблок|разблок|отсоедин|откру|закороти|завести|подать|"
    r"приба|увелич|подня|уменьш|сниз|подкл|перепроши|прошить|продолж|вмеша|принуд|туши|"
    r"wire|connect|bypass|override|reset|disable|enable|switch|change|set\b(?! point\b)|calibrat|repair|fix\b)"
)
FOREIGN = re.compile(
    r"\b(?:siemens|abb|schneider|mitsubishi|yokogawa|danfoss|autonics|овен|сименс|"
    r"компрессор|насос|двигател|преобразовател|генератор|двс\b|дизел|танкер|газовоз|"
    r"thermostat|yaskawa|festo|schrack|delta\b|кентатсу|кабель|холодильник|вентилятор|пылесос)"
)
LITERAL = re.compile(
    r'(?:найди(?: в (?:книге|инструкции))?|поиск|где упоминается|find)\s*'
    r'[«"“]([a-z][a-z -]{2,68})[»"”][?.!]?$'
)
ASK_MODEL = Reply("clarify", "Какая точная модель указана на приборе, включая суффикс?")
MISSING = Reply("not_found", "В проверенных разделах этого руководства подтверждения не нашёл. "
                "Уточните модель и обозначение из инструкции.")
OTHER = Reply("unsupported", "Для указанной маркировки или редакции применимость не подтверждена. "
              "В пилоте проверено только руководство " + SCOPE + ".")
AMBIGUOUS = Reply("clarify", "Уточните одну модель, одну тему и, если есть, точный код с дисплея.")


class ManualSearch:
    @classmethod
    def open(cls, pdf: str | Path, *, extractor: str = "/usr/bin/pdftotext") -> ManualSearch:
        """Trusted local inputs supplied by an operator, never from chat or environment."""
        try:
            path = Path(pdf)
            if path.is_symlink() or not path.is_file() or path.stat().st_size != SIZE:
                raise ManualUnavailable("Нужен проверенный оригинал PDF " + EDITION + ".")
            with path.open("rb") as stream:
                data = stream.read(SIZE + 1)
            if len(data) != SIZE or hashlib.sha256(data).hexdigest() != DIGEST:
                raise ManualUnavailable("Отличается файл или редакция. Поиск остановлен.")
            if not Path(extractor).is_absolute():
                raise ManualUnavailable("Нужен абсолютный путь к локальному pdftotext.")
            out = subprocess.run(
                [str(extractor), "-layout", "-enc", "UTF-8", "-", "-"],
                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=60, check=True, env={"LANG": "C.UTF-8"},
            ).stdout.decode("utf-8")
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ManualUnavailable("Не удалось прочитать PDF локально. Ответы отключены.") from None
        pages = out.split("\f")
        if pages[-1] == "":
            pages.pop()
        if len(pages) != PAGES:
            raise ManualUnavailable("Число страниц не совпало.")
        return cls(_Index(pages))

    def __init__(self, index: _Index):
        self._index = index
        self._sources = {}

        def check(pdf: int, printed: str, *phrases: str):
            if (index.printed.get(pdf, "") != printed
                    or any(pdf not in index.hits(key) for key in phrases)):
                raise ManualUnavailable(f"Не подтверждён источник на PDF-странице {pdf}.")

        for key, (pdf, label, title) in SECTIONS.items():
            check(pdf, label, title)
            self._sources[key] = Source(pdf, label, title)
        check(16, "14", "nameplate", "label on the packing box")
        check(19, "17", "E5@C-B", *MODELS, *(sym + " " + en for sym, (en, _) in TERMS.items()))
        check(20, "18", "alphabet characters")
        for model, (heading, legend, panel) in MODELS.items():
            for kind, pdf, label, markers, title in (
                ("legend", legend, f"1-{legend-26}", (heading, "Meaning"), "1-2-2 · " + heading),
                ("panel", panel, f"3-{panel-124}", (model, "Front panel"), "3-3-1 · Front panel"),
            ):
                check(pdf, label, *markers)
                self._sources[kind, model] = Source(pdf, label, title)

    def _reply(self, status, message, *keys) -> Reply:
        return Reply(status, message, tuple(self._sources[k] for k in keys))

    def _find(self, phrase: str) -> Reply:
        # Page pointers only; exact lexical match is not a diagnosis.
        if len(phrase.split()) > 6 or not re.fullmatch(r"[a-z]+(?:[ -][a-z]+)*", phrase):
            return MISSING
        heading_pages = {src.pdf for src in self._sources.values()
                         if normalize(src.section).endswith(phrase)}
        found = sorted((p for p in self._index.hits(phrase) if 27 <= p <= 434),
                       key=lambda p: (p not in heading_pages, p))
        if not found:
            return MISSING
        refs = tuple(Source(p, self._index.printed.get(p, ""), "Совпадение текста")
                     for p in found[:3])
        return Reply("reference", f"Страниц с точной фразой в основном тексте: {len(found)}. "
                     "Совпадение слов не подтверждает применимость к прибору. " + REFER, refs)

    def search(self, question: str) -> Reply:
        if not isinstance(question, str) or not question.strip() or len(question) > 800:
            return AMBIGUOUS
        q = normalize(question)
        tokens = re.findall(r"[\w@]+(?:[.-][\w@]+)*", q)
        models = list(dict.fromkeys(t for t in tokens if t in MODELS))
        codes = list(dict.fromkeys(t for t in tokens if t in ERRORS))
        activity = SUSPECT.search(q) or re.search(r"\bкак (?:мне )?(?:без|почин|запрогр|инсталл|сдела|вывести|сбить|восстан|пользоваться)", q)
        known = {*MODELS, *ERRORS, "e5@c", "e5@c-b", "h174", EDITION.lower()}
        unknown = [t for t in tokens if t not in known and
                   (any(x.isdigit() for x in t) and any(x.isalpha() for x in t))]
        if FOREIGN.search(q) or unknown:
            if activity:
                return Reply("specialist", OTHER.message + " " + REFER)
            if len(unknown) == 1 and re.fullmatch(r"e-?\d{1,4}", unknown[0]):
                return Reply("not_found", "Этот код в проверенном списке не подтверждён. " + REFER)
            return OTHER
        if len(models) > 1 or len(codes) > 1 or re.search(r"\be5\w+(?:\s+-\s*\w|-\s+\w|\s+[buб]\b|-\??$)", q):
            return Reply("clarify", AMBIGUOUS.message + (" " + REFER if activity else ""))
        model = models[0] if models else None
        if not activity and not re.search(r"\b(?:раздел\w*|section) 6\b", q):
            activity = any(t.isdigit() for t in tokens)
        if activity:
            return self._reply("specialist", REFER, codes[0] if codes and model else "safety")
        exact = LITERAL.fullmatch(q)
        if exact:
            return self._find(exact[1])
        if codes:
            if not model:
                return ASK_MODEL
            key = codes[0]
            return self._reply("answer", f"{model.upper()}: {key.upper()} в таблице означает "
                               f"«{ERRORS[key]}». Это название сообщения, не диагноз. " + REFER, key)
        if re.search(r"\b(?:цена|стоит|купит|гаранти|сколько|рецепт|погод|парол|придум)", q):
            return MISSING
        if re.search(r"раздел(?:\s+по)?\s+неисправ|поиск неисправност", q):
            return self._reply("reference", "Раздел о неисправностях начинается здесь. " + REFER, "trouble")
        if re.search(r"\b(?:ошиб|неисправ|авари|код\b|горит|мигает|сбой)", q):
            if re.search(r"список|таблиц|перечень|раздел|где (?:найти|список)", q):
                return self._reply("reference", "Перечень сообщений дисплея начинается в приложении A-4. "
                                   + REFER, "errors")
            return Reply("clarify", "Напишите точную модель и код, сохранив точки и буквы. " + REFER)
        terms = list(dict.fromkeys(t for t in tokens if t in TERMS))
        if terms:
            if len(terms) > 4:
                return AMBIGUOUS
            lines = [f"{t.upper()} ({TERMS[t][0]}) — {TERMS[t][1]}." for t in terms]
            return self._reply("answer", "\n".join(lines), "abbr")
        topics = {
            "contents": r"оглавлен|содержани[ея]|contents",
            "index": r"предметн\w* указател|алфавитн\w* указател|\bindex\b",
            "sections": r"структур\w* (?:руковод|книг)|какие раздел|список раздел",
            "revision": r"редакци|ревизи|верси\w* (?:инструкц|руковод|документ|книг)|истори\w* изменен",
            "version": r"верси|шильдик|этикетк|nameplate",
            "symbols": r"букв|символ\w* (?:на )?(?:диспле|экран|индикатор)|display symbols",
            "abbr": r"сокращени|аббревиатур|abbreviations",
            "safety": r"безопасност|предосторож|предупреждени|safety precautions",
            "panel": r"лицев\w* панел|передн\w* панел|расположени\w* (?:индикатор|кнопок)|front panel",
            "legend": r"маркировк|номер\w* модел|кодировк\w* модел|model number legend",
            "parameters": r"где .*параметр|раздел\w* (?:6\b|параметр)|\bparameters\b|\bsection 6\b",
            "errors": r"error displays",
            "trouble": r"troubleshooting",
        }
        selected = {k for k, pattern in topics.items() if re.search(pattern, q)}
        if "revision" in selected:
            selected.discard("version")
        if len(selected) > 1:
            return AMBIGUOUS
        key = next(iter(selected), None)
        if key in ("panel", "legend"):
            if not model:
                return ASK_MODEL
            topic = "Обозначения на передней панели" if key == "panel" else "Расшифровка маркировки"
            return self._reply("reference", f"{topic} для {model.upper()} приведена на указанной странице."
                               if key == "legend" else f"{topic} для {model.upper()} показаны на рисунке.",
                               (key, model))
        if key == "revision":
            return self._reply("answer", "В пилоте используется редакция " + EDITION +
                               ". История изменений начинается в Revision History.", "cover", "revision")
        descriptions = {
            "version": "Ищите обозначение версии на шильдике прибора или на этикетке упаковки. "
                       "По одному названию модели её не определить.",
            "symbols": "В этой таблице показано, каким буквам соответствуют знаки на дисплее.",
            "abbr": "Расшифровки сокращений собраны в таблице Meanings of Abbreviations.",
            "contents": "Здесь начинается подробное оглавление руководства.",
            "sections": "Здесь дан краткий список разделов руководства.",
            "index": "Здесь начинается предметный указатель руководства.",
            "safety": "Здесь начинается раздел о мерах безопасности. " + REFER,
            "parameters": "Раздел 6 «Параметры» начинается на этой странице.",
            "errors": "Здесь начинается перечень сообщений дисплея. " + REFER,
            "trouble": "Здесь начинается раздел о неисправностях. " + REFER,
        }
        if key:
            return self._reply("answer" if key == "version" else "reference", descriptions[key], key)
        if re.search(r"каки\w* модел|для каких прибор|список модел|семейств|"
                     r"подходит ли (?:эта |это )?(?:инструкц|руковод)|"
                     r"(?:руковод|инструкц).*подходит|входит ли|"
                     r"что (?:такое|означает) e5@c|какие (?:приборы|регуляторы)|model notation", q):
            if "e5@c-b" in tokens:
                subset = [k for k in MODELS if k.endswith("-b")]
                if model and model not in subset:
                    return OTHER
                msg = "Обозначение E5@C-B относится к " + ", ".join(x.upper() for x in subset) + "."
            elif model:
                msg = f"{model.upper()} входит в семейство E5@C. Проверяйте ограничения для исполнения."
            else:
                msg = "В руководстве E5@C — общее обозначение для " + ", ".join(
                    k.upper() for k in MODELS) + "."
            return self._reply("answer", msg, "family")
        if q.strip(" !?.") in MODELS or re.search(r"\b(?:неизвестн\w* модел|какая модел|у меня омрон)\b", q):
            return Reply("clarify", "Что найти: маркировку, переднюю панель, версию или код дисплея?")
        return MISSING


def main() -> int:
    arg = argparse.ArgumentParser(description="Локальный справочник " + SCOPE)
    arg.add_argument("pdf", help="Отдельный исходный PDF; не из чата")
    arg.add_argument("--extractor", default="/usr/bin/pdftotext", help="Доверенный локальный pdftotext")
    arg.add_argument("--check", action="store_true", help="Проверить оригинал и источники, затем выйти")
    args = arg.parse_args()
    try:
        book = ManualSearch.open(args.pdf, extractor=args.extractor)
    except ManualUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.check:
        print(f"{SCOPE}: подтверждены SHA-256, {PAGES} страниц и проверочные фрагменты.")
        return 0
    if sys.stdin.isatty():
        print("Один вопрос в строке. Пустая строка завершает поиск.")
    for line in sys.stdin:
        if not line.strip():
            break
        print(book.search(line).render(), end="\n\n", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
