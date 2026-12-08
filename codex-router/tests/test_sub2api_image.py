"""Tests for Sub2API GPT-Image client and routing rules integration."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import router_mcp_server as rms  # noqa: E402
import sub2api_image as si  # noqa: E402


class _FakeResponse:
    def __init__(self, status: int, payload: dict):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class Sub2ApiImageTests(unittest.TestCase):
    def test_resolve_model_chain_tiers_and_override(self):
        self.assertEqual(
            si.resolve_model_chain("quality"),
            ["gpt-image-2.6-sunburst", "gpt-image-2.5-sunburst", "gpt-image-2.6-sunburst-firefly"],
        )
        self.assertEqual(
            si.resolve_model_chain("fast"),
            ["gpt-image-2.6-flare", "gpt-image-2.5-flare", "gpt-image-2.6-flare-firefly"],
        )
        self.assertEqual(
            si.resolve_model_chain("balanced"),
            ["gpt-image-2.6", "gpt-image-2.5", "gpt-image-2"],
        )
        self.assertEqual(si.resolve_model_chain("quality", model="gpt-image-2.5-sunburst"), ["gpt-image-2.5-sunburst"])
        with self.assertRaises(ValueError):
            si.resolve_model_chain("unknown-tier")

    def test_load_image_credentials_env_precedence_and_file_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "sub2api_image.json"
            cfg.write_text(
                json.dumps({"base_url": "https://file.example.com/", "api_key": "sk-file-dummy"}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SUB2API_IMAGE_BASE_URL", None)
                os.environ.pop("SUB2API_IMAGE_API_KEY", None)
                url, key = si.load_image_credentials(cfg)
                self.assertEqual(url, "https://file.example.com")
                self.assertEqual(key, "sk-file-dummy")

            with mock.patch.dict(
                os.environ,
                {"SUB2API_IMAGE_BASE_URL": "https://env.example.com/", "SUB2API_IMAGE_API_KEY": "sk-env-dummy"},
                clear=False,
            ):
                url, key = si.load_image_credentials(cfg)
                self.assertEqual(url, "https://env.example.com")
                self.assertEqual(key, "sk-env-dummy")

    def test_sanitize_error_redacts_api_key(self):
        secret = "sk-test-secret-abcdef123456"
        cleaned = si.sanitize_error(f"Bearer {secret} failed at {secret}", secret)
        self.assertNotIn(secret, cleaned)
        self.assertIn("[REDACTED]", cleaned)

        raw_token = "custom-token-987654"
        cleaned_raw = si.sanitize_error(f"Auth {raw_token} failed", raw_token)
        self.assertNotIn(raw_token, cleaned_raw)
        self.assertIn("[REDACTED]", cleaned_raw)

    def test_generate_image_fallback_on_http_error_saves_b64(self):
        png_bytes = b"\x89PNG\r\n\x1a\nfake-png-bytes"
        b64_data = base64.b64encode(png_bytes).decode("ascii")
        called_models: list[str] = []

        def fake_urlopen(req, timeout=120):
            body = json.loads(req.data.decode("utf-8"))
            called_models.append(body["model"])
            if len(called_models) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    404,
                    "Not Found",
                    hdrs=None,
                    fp=io.BytesIO(b'{"error":"model_not_found"}'),
                )
            return _FakeResponse(200, {"data": [{"b64_json": b64_data}]})

        class _FakeOpener:
            def open(self, req, timeout=120):
                return fake_urlopen(req, timeout=timeout)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "sub2api_image.json"
            cfg.write_text(json.dumps({"base_url": "https://api.example.com", "api_key": "sk-dummy"}), encoding="utf-8")
            out_img = Path(tmp) / "out.png"
            with mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
                res = si.generate_image(
                    "pixel warrior",
                    out_img,
                    tier="quality",
                    background="transparent",
                    credentials_path=cfg,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(called_models, ["gpt-image-2.6-sunburst", "gpt-image-2.5-sunburst"])
            self.assertEqual(res["model"], "gpt-image-2.5-sunburst")
            self.assertEqual(out_img.read_bytes(), png_bytes)

    def test_http_error_sanitizes_before_truncation_and_rejects_bad_base_url_without_leaking_key(self):
        secret = "custom-long-secret-token-999"
        long_err = ("x" * 395) + secret + "tail"

        class _ErrOpener:
            def open(self, req, timeout=30):
                raise urllib.error.HTTPError(
                    req.full_url,
                    500,
                    "Server Error",
                    hdrs=None,
                    fp=io.BytesIO(long_err.encode("utf-8")),
                )

        with mock.patch("urllib.request.build_opener", return_value=_ErrOpener()):
            status, resp = si._request_json("https://api.example.com/v1/models", {}, secret)
        self.assertEqual(status, 500)
        self.assertNotIn(secret, resp["error"])
        self.assertNotIn("custo", resp["error"])
        self.assertIn("[REDA", resp["error"])

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "sub2api_image.json"
            cfg.write_text(json.dumps({"base_url": f"ftp://bad.host/{secret}", "api_key": secret}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SUB2API_IMAGE_BASE_URL", None)
                os.environ.pop("SUB2API_IMAGE_API_KEY", None)
                with self.assertRaises(ValueError) as ctx:
                    si.load_image_credentials(cfg)
            self.assertNotIn(secret, str(ctx.exception))

    def test_render_agents_md_contains_sub2api_image_models(self):
        rendered = rms._render_agents_md(rms._load_policy())
        self.assertIn("gpt-image-2.6-sunburst", rendered)
        self.assertIn("gpt-image-2.6-flare", rendered)
        self.assertIn("scripts/sub2api_image.py", rendered)


if __name__ == "__main__":
    unittest.main()
