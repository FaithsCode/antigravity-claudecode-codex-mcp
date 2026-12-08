"""Sub2API GPT-Image client helper (zero external deps, secret-safe)."""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import urllib.error
from urllib.parse import urlsplit
import urllib.request

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from codex_discovery import _NoRedirect, configured_secrets, redact_secrets  # noqa: E402

DEFAULT_BASE_URL = "https://api.psydo.top"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".codex" / "sub2api_image.json"

TIER_MODEL_CHAINS: dict[str, list[str]] = {
    "quality": [
        "gpt-image-2.6-sunburst",
        "gpt-image-2.5-sunburst",
        "gpt-image-2.6-sunburst-firefly",
    ],
    "fast": [
        "gpt-image-2.6-flare",
        "gpt-image-2.5-flare",
        "gpt-image-2.6-flare-firefly",
    ],
    "balanced": [
        "gpt-image-2.6",
        "gpt-image-2.5",
        "gpt-image-2",
    ],
}


def sanitize_error(text: str, api_key: str = "") -> str:
    """Redact API keys and known secret patterns (including URL-encoded forms) from error strings."""
    key = str(api_key or "").strip()
    secrets = set(configured_secrets())
    if key:
        secrets.add(key)
    cleaned = redact_secrets(str(text or ""), secrets=secrets)
    if key:
        cleaned = cleaned.replace(key, "***")
    return cleaned


def load_image_credentials(
    credentials_path: Path | None = None,
) -> tuple[str, str]:
    """Load (base_url, api_key) preferring env vars, falling back to ~/.codex/sub2api_image.json."""
    env_url = os.environ.get("SUB2API_IMAGE_BASE_URL", "").strip()
    env_key = os.environ.get("SUB2API_IMAGE_API_KEY", "").strip()

    file_url = ""
    file_key = ""
    cfg_path = credentials_path or DEFAULT_CREDENTIALS_PATH
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                file_url = str(raw.get("base_url") or "").strip()
                file_key = str(raw.get("api_key") or "").strip()
        except Exception:
            pass

    base_url = (env_url or file_url or DEFAULT_BASE_URL).rstrip("/")
    parsed = urlsplit(base_url)
    api_key = env_key or file_key
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Invalid Sub2API image base_url: {sanitize_error(base_url, api_key)!r}")
    return base_url, api_key


def resolve_model_chain(tier: str = "quality", model: str | None = None) -> list[str]:
    """Resolve ordered model fallback chain for the given tier or explicit model."""
    if model and str(model).strip():
        return [str(model).strip()]
    key = str(tier or "quality").strip().lower()
    if key not in TIER_MODEL_CHAINS:
        raise ValueError(f"Unsupported tier {tier!r}; expected one of {sorted(TIER_MODEL_CHAINS)}")
    return list(TIER_MODEL_CHAINS[key])


def _build_headers(api_key: str) -> dict[str, str]:
    if not api_key:
        raise RuntimeError(
            "Sub2API image API key not configured. Set SUB2API_IMAGE_API_KEY or ~/.codex/sub2api_image.json."
        )
    return {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "codex-router/2.0",
    }


def _request_json(
    url: str,
    headers: dict[str, str],
    api_key: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 30,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers)
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        exc.close()
        return int(exc.code), {"error": sanitize_error(raw, api_key)[:400]}
    except Exception as exc:
        return 0, {"error": sanitize_error(str(exc), api_key)}


def _download_bytes(url: str, timeout: int = 60) -> bytes:
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Unsupported image URL scheme: {parsed.scheme!r}")
    req = urllib.request.Request(url, headers={"User-Agent": "codex-router/2.0"}, method="GET")
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def _extract_image_bytes(resp: dict[str, Any], timeout: int = 60) -> bytes | None:
    items = resp.get("data")
    if isinstance(items, list) and items:
        first = items[0] if isinstance(items[0], dict) else {}
        if first.get("b64_json"):
            return base64.b64decode(first["b64_json"])
        if first.get("url"):
            return _download_bytes(str(first["url"]), timeout=timeout)
    return None


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(data)
            tmp.flush()
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def list_models(credentials_path: Path | None = None, timeout: int = 30) -> list[str]:
    """Query GET /v1/models and return discovered model IDs."""
    base_url, api_key = load_image_credentials(credentials_path)
    headers = _build_headers(api_key)
    status, resp = _request_json(f"{base_url}/v1/models", headers, api_key, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"GET /v1/models failed (HTTP {status}): {sanitize_error(json.dumps(resp, ensure_ascii=False), api_key)}")
    raw_list = resp.get("data")
    if not isinstance(raw_list, list):
        return []
    return [
        str(item.get("id")).strip()
        for item in raw_list
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]


def generate_image(
    prompt: str,
    out_path: Path | str,
    *,
    tier: str = "quality",
    model: str | None = None,
    size: str = "1536x1024",
    background: str = "auto",
    n: int = 1,
    timeout: int = 120,
    credentials_path: Path | None = None,
) -> dict[str, Any]:
    """Generate an image via Sub2API /v1/images/generations with automatic tier fallback."""
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise ValueError("prompt must not be empty")
    target = Path(out_path)
    base_url, api_key = load_image_credentials(credentials_path)
    headers = _build_headers(api_key)
    models = resolve_model_chain(tier=tier, model=model)

    errors: list[str] = []
    for candidate in models:
        payload: dict[str, Any] = {
            "model": candidate,
            "prompt": clean_prompt,
            "size": size,
            "n": int(n),
        }
        if background in ("transparent", "opaque"):
            payload["background"] = background

        status, resp = _request_json(
            f"{base_url}/v1/images/generations",
            headers,
            api_key,
            method="POST",
            body=payload,
            timeout=timeout,
        )
        if status == 200:
            try:
                img_bytes = _extract_image_bytes(resp, timeout=min(timeout, 60))
            except Exception as exc:
                errors.append(f"{candidate}: extract failed ({sanitize_error(str(exc), api_key)})")
                continue
            if img_bytes:
                _atomic_write_bytes(target, img_bytes)
                return {
                    "ok": True,
                    "model": candidate,
                    "output": str(target),
                    "bytes": len(img_bytes),
                }
            errors.append(f"{candidate}: HTTP 200 but no image payload returned")
            continue

        err_msg = sanitize_error(json.dumps(resp, ensure_ascii=False)[:240], api_key)
        errors.append(f"{candidate}: HTTP {status} {err_msg}")

    raise RuntimeError("All Sub2API image models failed: " + " | ".join(errors))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sub2API GPT-Image generator CLI")
    parser.add_argument("--list-models", action="store_true", help="List available image models")
    parser.add_argument("--prompt", default="", help="Image generation prompt")
    parser.add_argument("--prompt-file", default="", help="Path to UTF-8 text file containing prompt")
    parser.add_argument("--out", default="", help="Output image path (.png/.jpg)")
    parser.add_argument("--tier", choices=sorted(TIER_MODEL_CHAINS), default="quality")
    parser.add_argument("--model", default="", help="Explicit model override")
    parser.add_argument("--size", default="1536x1024", help="Output size, e.g. 1536x1024 or 1024x1024")
    parser.add_argument("--background", choices=["auto", "transparent", "opaque"], default="auto")
    parser.add_argument("--n", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=120)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.list_models:
            models = list_models()
            print(json.dumps({"ok": True, "models": models}, ensure_ascii=False))
            return 0
        prompt = args.prompt
        if not prompt and args.prompt_file:
            prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        if not prompt.strip():
            raise ValueError("Provide --prompt or --prompt-file")
        if not args.out.strip():
            raise ValueError("Provide --out path")
        result = generate_image(
            prompt=prompt,
            out_path=Path(args.out),
            tier=args.tier,
            model=args.model or None,
            size=args.size,
            background=args.background,
            n=args.n,
            timeout=args.timeout,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        api_key = os.environ.get("SUB2API_IMAGE_API_KEY", "").strip()
        if not api_key and DEFAULT_CREDENTIALS_PATH.is_file():
            try:
                raw_cfg = json.loads(DEFAULT_CREDENTIALS_PATH.read_text(encoding="utf-8"))
                if isinstance(raw_cfg, dict):
                    api_key = str(raw_cfg.get("api_key") or "").strip()
            except Exception:
                pass
        print(json.dumps({"ok": False, "error": sanitize_error(str(exc), api_key)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
