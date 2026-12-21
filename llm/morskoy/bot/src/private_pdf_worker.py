"""Short-lived, resource-limited text extractor. No user paths, commands or bot credentials."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import unicodedata


MAX_FILE = 20_000_000
MAX_PAGES = 500
MAX_PAGE_CHARS = 55_000
MAX_TEXT = 2_500_000
MAX_REPLY = 4_000_000
RAM = 384 * 1024 * 1024
CPU = 10
# The verified H174 contains a named JS action. No JS or form environment is initialized,
# even for that exact book; reject other action-bearing documents instead of interpreting them.
KNOWN_MANUAL = "3493de5896053c920c321a61d7bd4c8e1297f92cd5314461d109c1db9c7640c4"


class Reject(Exception):
    pass


def limits():
    if os.name == "posix":
        import resource
        for key, value in ((resource.RLIMIT_AS, RAM), (resource.RLIMIT_CPU, CPU),
                           (resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 0)):
            resource.setrlimit(key, (value, value))
        return
    if os.name != "nt":
        raise Reject
    # Apply limits to the current child, not the Telegram process. Failure aborts parsing.
    import ctypes as c
    from ctypes import wintypes as w

    class Basic(c.Structure):
        _fields_ = [("process_cpu", c.c_longlong), ("job_cpu", c.c_longlong),
                    ("flags", w.DWORD), ("min_ws", c.c_size_t), ("max_ws", c.c_size_t),
                    ("active", w.DWORD), ("affinity", c.c_size_t), ("priority", w.DWORD),
                    ("scheduling", w.DWORD)]

    class Extended(c.Structure):
        _fields_ = [("basic", Basic), ("io", c.c_ulonglong * 6), ("process_ram", c.c_size_t),
                    ("job_ram", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes, create.restype = [c.c_void_p, w.LPCWSTR], w.HANDLE
    configure = kernel.SetInformationJobObject
    configure.argtypes, configure.restype = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL
    current = kernel.GetCurrentProcess
    current.argtypes, current.restype = [], w.HANDLE
    assign = kernel.AssignProcessToJobObject
    assign.argtypes, assign.restype = [w.HANDLE, w.HANDLE], w.BOOL
    job, info = create(None, None), Extended()
    info.basic.flags = 0x02 | 0x08 | 0x100  # PROCESS_TIME | ACTIVE_PROCESS | PROCESS_MEMORY
    info.basic.active = 1
    info.basic.process_cpu = CPU * 10_000_000
    info.process_ram = RAM
    if not job or not configure(job, 9, c.byref(info), c.sizeof(info)) or not assign(job, current()):
        raise Reject
    # The child keeps its raw job handle until process exit.


def valid_container(blob):
    return (type(blob) is bytes and 24 <= len(blob) <= MAX_FILE
            and re.match(rb"%PDF-(?:1\.[0-7]|2\.0)(?:[\r\n \t])", blob)
            and blob.rstrip(b" \r\n\t\x00").endswith(b"%%EOF"))


def block_python_io(event, args):
    if event.startswith(("socket.", "subprocess.", "webbrowser.", "os.exec", "os.spawn",
                         "os.system", "os.startfile", "os.posix_spawn")):
        raise Reject


def text_pages(blob, pdfium, raw):
    if not valid_container(blob):
        raise Reject
    digest = hashlib.sha256(blob).hexdigest()
    if digest != KNOWN_MANUAL and re.search(
            rb"/(?:JavaScript|Launch|RichMedia|EmbeddedFile|XFA|SubmitForm|GoToR|ImportData)\b", blob):
        raise Reject
    pages, size = [], 0
    with closing(pdfium.PdfDocument(blob)) as doc:
        if not 1 <= len(doc) <= MAX_PAGES:
            raise Reject
        # Do not bypass extraction restrictions. Never open annotations, form objects or links.
        if (not raw.FPDF_GetDocPermissions(doc) & 0x10
                or raw.FPDFDoc_GetAttachmentCount(doc) != 0
                or raw.FPDF_GetFormType(doc) not in (0, 1)
                or digest != KNOWN_MANUAL and raw.FPDFDoc_GetJavaScriptActionCount(doc) != 0):
            raise Reject
        for n in range(len(doc)):
            with closing(doc[n]) as page, closing(page.get_textpage()) as txt:
                if not 0 <= txt.count_chars() <= MAX_PAGE_CHARS:
                    raise Reject
                text = txt.get_text_bounded()
            if len(text) > MAX_PAGE_CHARS:
                raise Reject
            text = "".join(" " if unicodedata.category(x).startswith("C") and x not in "\r\n"
                           else x for x in text)
            text = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
            size += len(text.encode("utf-8"))
            if size > MAX_TEXT:
                raise Reject
            pages.append(text)
    if not any(re.search(r"[^\W_]{2}", x) for x in pages):
        raise Reject
    return {"sha": digest, "pages": pages}


def main():
    if (sys.argv[1:] != ["--pipe"] or not sys.flags.isolated or not sys.flags.no_site
            or not sys.dont_write_bytecode):
        return 2
    try:
        limits()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from portable_pdfium import load_pdfium
        library = load_pdfium()
        import pypdfium2_raw as raw
        sys.addaudithook(block_python_io)
        # One byte confirms the limits and trusted extractor were set before reading input.
        sys.stdout.buffer.write(b"R")
        sys.stdout.buffer.flush()
        body = sys.stdin.buffer.read(MAX_FILE + 1)
        result = json.dumps(text_pages(body, library, raw), ensure_ascii=False,
                            separators=(",", ":")).encode("utf-8")
        if len(result) > MAX_REPLY:
            return 2
        sys.stdout.buffer.write(result)
        return 0
    except BaseException:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
