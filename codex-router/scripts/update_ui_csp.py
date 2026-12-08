"""Recompute or verify inline <style> / <script> SHA-256 CSP hashes in ui/configurator.html."""

from __future__ import annotations

import argparse
import base64
import hashlib
from pathlib import Path
import re
import sys

DEFAULT_HTML = Path(__file__).resolve().parent.parent / "ui" / "configurator.html"
_STYLE_RE = re.compile(r"<style>(.*?)</style>", re.S)
_SCRIPT_RE = re.compile(r"<script>(.*?)</script>", re.S)
_CSP_RE = re.compile(r'(<meta\s+http-equiv="Content-Security-Policy"\s+content=")([^"]+)(")', re.I)


def _sha256_b64(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def compute_csp_content(html: str) -> str:
    style_m = _STYLE_RE.search(html)
    script_m = _SCRIPT_RE.search(html)
    if not style_m or not script_m:
        raise ValueError("Missing inline <style> or <script> block in configurator.html")
    style_hash = _sha256_b64(style_m.group(1))
    script_hash = _sha256_b64(script_m.group(1))
    return (
        f"default-src 'none'; img-src data:; script-src 'sha256-{script_hash}'; "
        f"style-src 'sha256-{style_hash}'; base-uri 'none'; form-action 'none'"
    )


def update_or_check(path: Path, check_only: bool = False) -> bool:
    html = path.read_text(encoding="utf-8")
    m = _CSP_RE.search(html)
    if not m:
        raise ValueError("Missing Content-Security-Policy <meta> tag")
    expected = compute_csp_content(html)
    current = m.group(2)
    if current == expected:
        return True
    if check_only:
        return False
    updated = html[:m.start(2)] + expected + html[m.end(2):]
    path.write_text(updated, encoding="utf-8")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, default=DEFAULT_HTML)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    ok = update_or_check(args.path, check_only=args.check)
    if not ok:
        print("CSP hash mismatch in", args.path, file=sys.stderr)
        return 1
    print("CSP OK:" if args.check else "CSP updated:", args.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
