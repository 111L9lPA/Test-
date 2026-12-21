"""Install/check a pinned, self-contained PDFium wheel in this app, never globally."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import io
from pathlib import Path
import sys
import sysconfig
from tempfile import TemporaryDirectory
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = "5.15.2"
VENDOR = ROOT / "vendor" / ("pdfium-" + VERSION)
# SHA256 of compressed official wheel, and of its deterministic extracted file tree.
PINS = {
    "win_amd64": (
        "https://files.pythonhosted.org/packages/fe/7f/8aa446529fa14523e5c18f89e823afc95526689f76a75efe68a82a10d850/pypdfium2-5.15.2-py3-none-win_amd64.whl",
        "74d1bace34fb01c660d0b64344d5a4b7d276942b7c6623c88ab59ea21c5acfbd",
        "d3c5e27fdad405e8a4e34a06f6bfad7a47460fd2a022ceda2386611565f44230",
    ),
    "linux_x86_64": (
        "https://files.pythonhosted.org/packages/c8/e5/2e668bc1bc6fe22f9006694b5571a2dd2c9b874d6a21d16ee839c8f7f6ea/pypdfium2-5.15.2-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "dc31aea5b0fb9fefc9b537a65f4113980b2c40798445736a7e6565bc85161e37",
        "3305651cce97bdfef5a3809a09c3aca5c87b85a9257df491517a9f5a12cdf3fc",
    ),
}
MAX_WHEEL = 5_000_000


class VendorError(Exception):
    pass


def pinned():
    platform = sysconfig.get_platform().lower().replace("-", "_")
    if platform not in PINS:
        raise VendorError("Unsupported architecture: need Windows x64 or Linux x86_64.")
    return PINS[platform]


def redirect(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def verify_tree(root: Path, expected: str) -> None:
    if redirect(root.parent) or redirect(root) or not root.is_dir():
        raise VendorError("Local vendor missing or redirected.")
    entries = {}
    for item in root.rglob("*"):
        if redirect(item):
            raise VendorError("Unexpected link in vendor.")
        if item.is_dir():
            continue
        if not item.is_file() or item.stat().st_size > 20_000_000:
            raise VendorError("Unexpected file in vendor.")
        entries[item.relative_to(root).as_posix()] = item
    digest = hashlib.sha256()
    for name in sorted(entries):
        digest.update(name.encode() + b"\0" + hashlib.sha256(entries[name].read_bytes()).digest())
    if digest.hexdigest() != expected:
        raise VendorError("Vendor files changed. No modules loaded.")


def install(wheel: bytes) -> None:
    _, expected, tree = pinned()
    if len(wheel) > MAX_WHEEL or hashlib.sha256(wheel).hexdigest() != expected:
        raise VendorError("Wheel SHA-256 mismatch. No files installed.")
    if VENDOR.exists():
        verify_tree(VENDOR, tree)
        return
    if redirect(VENDOR.parent) or redirect(VENDOR):
        raise VendorError("Redirected vendor path.")
    VENDOR.parent.mkdir(exist_ok=True, mode=0o700)
    # This wheel contains only its packages and dist-info, no data relocations or scripts.
    with TemporaryDirectory(prefix=".prepare-", dir=VENDOR.parent) as temp:
        target = Path(temp) / "app"
        target.mkdir(mode=0o700)
        with zipfile.ZipFile(io.BytesIO(wheel)) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                dest = target / info.filename
                if dest.is_absolute() and not dest.resolve().is_relative_to(target.resolve()):
                    raise VendorError("Unexpected archive path.")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as writer:
                    writer.write(z.read(info))
        verify_tree(target, tree)
        if VENDOR.exists() or redirect(VENDOR):
            raise VendorError("Vendor target is not empty.")
        target.rename(VENDOR)


def load_pdfium():
    """Only import the verified local package and its bundled native library."""
    if not sys.flags.isolated:
        raise VendorError("Use python -I -B.")
    verify_tree(VENDOR, pinned()[2])
    for name, module in tuple(sys.modules.items()):
        if name.startswith("pypdfium2"):
            f = getattr(module, "__file__", None)
            if not f or not Path(f).resolve().is_relative_to(VENDOR):
                raise VendorError("A different PDFium is loaded.")
    saved, bytecode = sys.path[:], sys.dont_write_bytecode
    try:
        # Keep standard library paths, not site-packages, cwd, or source directories.
        stdlib = Path(sysconfig.get_path("stdlib")).resolve()
        base = Path(sys.base_prefix).resolve()
        allowed = {stdlib, stdlib / "lib-dynload", base / "DLLs"}
        paths = []
        for entry in saved:
            path = Path(entry).resolve()
            if path in allowed or (path.suffix == ".zip" and path.parent in (base, stdlib.parent)):
                paths.append(str(path))
        sys.path[:] = [str(VENDOR)] + paths
        sys.dont_write_bytecode = True
        pdfium = importlib.import_module("pypdfium2")
        if str(pdfium.PYPDFIUM_INFO) != VERSION:
            raise VendorError("Unexpected PDFium version.")
        for name, module in tuple(sys.modules.items()):
            if name.startswith("pypdfium2"):
                f = getattr(module, "__file__", None)
                if not f or not Path(f).resolve().is_relative_to(VENDOR):
                    raise VendorError("Unexpected PDFium location.")
        return pdfium
    finally:
        sys.path[:] = saved
        sys.dont_write_bytecode = bytecode


def download() -> bytes:
    # Setup only. The runtime never calls this function. Do not follow redirects.
    import urllib.request
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    with urllib.request.build_opener(NoRedirect).open(pinned()[0], timeout=30) as resp:
        return resp.read(MAX_WHEEL + 1)


def main() -> int:
    arg = argparse.ArgumentParser(description="App-local PDFium setup. Never reads a manual or bot credentials.")
    options = arg.add_mutually_exclusive_group(required=True)
    options.add_argument("--wheel", type=Path, help="Local wheel of the pinned version")
    options.add_argument("--download", action="store_true", help="Download only the pinned wheel from PyPI")
    options.add_argument("--check", action="store_true", help="Offline check, no installation")
    args = arg.parse_args()
    try:
        if not sys.flags.isolated:
            raise VendorError("Use python -I -B.")
        if args.wheel:
            if redirect(args.wheel) or not args.wheel.is_file() or args.wheel.stat().st_size > MAX_WHEEL:
                raise VendorError("Expected a regular local wheel.")
            with args.wheel.open("rb") as f:
                install(f.read(MAX_WHEEL + 1))
        elif args.download:
            install(download())
        load_pdfium()
        print("OK: local PDFium " + VERSION + ", verified tree, no global installation.")
        return 0
    except VendorError as exc:
        print(str(exc), file=sys.stderr)
    except Exception as exc:
        print("Local PDFium unavailable: " + type(exc).__name__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
