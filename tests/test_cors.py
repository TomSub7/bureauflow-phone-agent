#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

import json
import os
import sys
import types
import unittest
from pathlib import Path

# The voice pipeline is irrelevant to CORS. Stub it before importing the app
# so these tests do not load Pipecat.
if "bot" not in sys.modules:
    _bot = types.ModuleType("bot")

    async def _run_bot(*args, **kwargs):
        return None

    _bot.run_bot = _run_bot
    sys.modules["bot"] = _bot

ROOT = Path(__file__).resolve().parents[1]
TWIML_PATH = ROOT / "templates" / "streams.xml"
TWIML = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="wss://example.test/ws"></Stream>
  </Connect>
  <Pause length="40"/>
</Response>
"""


def _load_app(origins: str | None):
    if origins is None:
        os.environ.pop("CORS_ALLOWED_ORIGINS", None)
    else:
        os.environ["CORS_ALLOWED_ORIGINS"] = origins
    sys.modules.pop("server", None)
    import server

    return server


class CorsRestrictionTest(unittest.TestCase):
    def setUp(self):
        self._previous = os.environ.get("CORS_ALLOWED_ORIGINS")
        self._created_twiml = False
        if not TWIML_PATH.exists():
            TWIML_PATH.write_text(TWIML)
            self._created_twiml = True
        os.chdir(ROOT)

    def tearDown(self):
        if self._previous is None:
            os.environ.pop("CORS_ALLOWED_ORIGINS", None)
        else:
            os.environ["CORS_ALLOWED_ORIGINS"] = self._previous
        if self._created_twiml and TWIML_PATH.exists():
            TWIML_PATH.unlink()
        sys.modules.pop("server", None)

    def test_wildcard_is_rejected(self):
        for value in ("*", " * ", "https://ok.example, *", "https://*.example.com"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _load_app(value)

    def test_twilio_webhook_ignores_cors(self):
        from fastapi.testclient import TestClient

        server = _load_app(None)
        client = TestClient(server.app)

        response = client.post(
            "/",
            data={"CallSid": "CA123", "From": "+15550001111"},
            headers={"User-Agent": "TwilioProxy/1.1"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("xml", response.headers["content-type"])
        self.assertIn("<Response>", response.text)
        self.assertIn("<Stream", response.text)
        self.assertNotIn("access-control-allow-origin", response.headers)

        cross_site = client.post(
            "/",
            headers={"Origin": "https://evil.example", "User-Agent": "TwilioProxy/1.1"},
        )
        self.assertEqual(cross_site.status_code, 200)
        self.assertIn("<Response>", cross_site.text)
        self.assertNotIn("access-control-allow-origin", cross_site.headers)
        self.assertNotEqual(cross_site.headers.get("access-control-allow-origin"), "*")

    def test_disallowed_preflight_does_not_reflect_origin(self):
        from fastapi.testclient import TestClient

        server = _load_app("https://app.example.com")
        client = TestClient(server.app)
        response = client.options(
            "/",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )

        self.assertEqual(response.status_code, 400)
        # Untrusted origins must not be granted, and must never be reflected as *.
        self.assertNotIn("access-control-allow-origin", response.headers)
        self.assertNotEqual(response.headers.get("access-control-allow-origin"), "*")
        self.assertNotEqual(
            response.headers.get("access-control-allow-origin"), "https://evil.example"
        )

    def test_allowed_origin_is_echoed_without_wildcard(self):
        from fastapi.testclient import TestClient

        origin = "https://app.example.com"
        server = _load_app(f" {origin}/ , http://localhost:3000 ")
        client = TestClient(server.app)

        preflight = client.options(
            "/",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(preflight.headers["access-control-allow-origin"], origin)
        self.assertEqual(preflight.headers["access-control-allow-credentials"], "true")
        self.assertNotEqual(preflight.headers["access-control-allow-origin"], "*")

        posted = client.post("/", headers={"Origin": origin})
        self.assertEqual(posted.status_code, 200)
        self.assertIn("<Response>", posted.text)
        self.assertEqual(posted.headers["access-control-allow-origin"], origin)
        self.assertNotEqual(posted.headers["access-control-allow-origin"], "*")

    def test_media_stream_websocket_still_accepts(self):
        from fastapi.testclient import TestClient

        server = _load_app(None)
        server.app.state.testing = False
        client = TestClient(server.app)
        with client.websocket_connect("/ws") as websocket:
            websocket.send_text("connected")
            websocket.send_text(json.dumps({"start": {"streamSid": "MZ123"}}))


if __name__ == "__main__":
    unittest.main()
