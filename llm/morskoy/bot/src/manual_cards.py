"""Reviewed OMRON page directory. Explicitly NOT a PDF reader or full-text search."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys

if __package__:
    from . import manual_search as core
else:
    if __name__ == "__main__" and sys.flags.isolated:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    import manual_search as core


# This reviewed snapshot was checked against the exact edition in core.DIGEST.
# The pin detects accidental mixing of builds; it is not a security signature.
REVIEWED_ENGINE = "8edea840b7aa91afd2badae0b7e883867e63305cdcd9089050bbb0f9fbff1877"
NOTE = "Готовая справка, без поиска по файлу."
NO_CARD = core.Reply("not_found", "В готовом справочнике нет подтверждённого ответа. "
                     "Уточните модель и обозначение. " + core.REFER)


def _check_engine() -> None:
    try:
        engine = Path(__file__).resolve().with_name("manual_search.py")
        if Path(core.__file__).resolve() == engine and not engine.is_symlink():
            blob = engine.read_bytes().replace(b"\r\n", b"\n")
            if hashlib.sha256(blob).hexdigest() == REVIEWED_ENGINE:
                return
    except OSError:
        pass
    raise core.ManualUnavailable("Нужна согласованная сборка справочника.")


def _check_copy(pdf: str | Path) -> None:
    """Optional offline SHA-256 comparison, without parsing or caching any pages."""
    try:
        path = Path(pdf)
        if path.is_file() and not path.is_symlink() and path.stat().st_size == core.SIZE:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            if digest.hexdigest() == core.DIGEST:
                return
    except OSError:
        pass
    raise core.ManualUnavailable("Эта копия не совпадает с проверенным PDF. Справочник отключён.")


class ReviewedCards:
    """Prepared facts and page references; no automatic fallback when the live PDF fails."""

    def __init__(self, *, verify_pdf: str | Path | None = None):
        _check_engine()
        if verify_pdf is not None:
            _check_copy(verify_pdf)
        self._sources = {
            key: core.Source(page, label, title)
            for key, (page, label, title) in core.SECTIONS.items()
        }
        for code, (heading, legend, panel) in core.MODELS.items():
            self._sources["legend", code] = core.Source(
                legend, f"1-{legend-26}", "1-2-2 · " + heading)
            self._sources["panel", code] = core.Source(
                panel, f"3-{panel-124}", "3-3-1 · Front panel")

    def _reply(self, status: str, message: str, *keys) -> core.Reply:
        return core.Reply(status, message + "\n" + NOTE, tuple(self._sources[k] for k in keys))

    @staticmethod
    def _find(phrase: str) -> core.Reply:
        return core.Reply("not_found", "Сейчас доступны только проверенные справки. "
                          "Поиск произвольной фразы по PDF не подключён.")

    def search(self, question: str) -> core.Reply:
        # Share the reviewed routing, translations and refusal rules, not the live index.
        result = core.ManualSearch.search(self, question)
        if result is core.MISSING:
            return NO_CARD
        return result


def main() -> int:
    arg = argparse.ArgumentParser(description="Справочник без обработки PDF: " + core.SCOPE)
    arg.add_argument("--verify-pdf", help="Необязательно: проверить только SHA-256 имеющейся копии")
    arg.add_argument("--check", action="store_true", help="Сверить сборку и выйти")
    args = arg.parse_args()
    try:
        book = ReviewedCards(verify_pdf=args.verify_pdf)
    except core.ManualUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.check:
        print(core.SCOPE + ": проверена сборка справочника. " +
              ("Хеш PDF совпал." if args.verify_pdf else "PDF не открывался."))
        return 0
    if sys.stdin.isatty():
        print("Готовые справки. Один вопрос в строке, пустая строка завершает работу.")
    for line in sys.stdin:
        if not line.strip():
            break
        print(book.search(line).render(), end="\n\n", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
