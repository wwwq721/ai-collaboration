"""Versioned local bridge client: bounded envelopes and receipt-safe errors."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from urllib.parse import urlsplit
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dsh_transport
from workbuddy import BridgeError


class Handler(BaseHTTPRequestHandler):
    token = "secret"
    routes = {}
    received = []

    def _reply(self, status, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve(self):
        if self.headers.get("X-Collab-Token") != self.token:
            self._reply(401, {"ok": False, "error": "unauthorized"})
            return
        path = urlsplit(self.path).path
        if self.command == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            self.received.append(json.loads(self.rfile.read(length).decode("utf-8")))
        status, value = self.routes.get(path, (404, {"ok": False, "error": "missing"}))
        self._reply(status, value)

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    def log_message(self, *args):
        pass


class TransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.routes = {
            "/collab/dsh/v1/health": (200, {"ok": True, "protocol": 1, "bridge": "test"}),
            "/collab/dsh/v1/sessions": (200, {"ok": True, "complete": True, "chats": [
                {"sessionId": "session-a", "title": "甲", "running": False},
                {"sessionId": "session-b", "title": "乙", "running": True},
            ]}),
            "/collab/dsh/v1/sessions/session-a": (200, {
                "ok": True, "sessionId": "session-a", "exists": True, "title": "甲",
                "origin": None, "running": False, "queue": 0}),
            "/collab/dsh/v1/messages": (200, {"ok": True, "state": "accepted", "nativeId": "m1"}),
        }
        Handler.received = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state = Path(self.directory.name) / "dsh-bridge.json"
        self.token = Path(self.directory.name) / "dsh-bridge.token"
        self.token.write_text("secret\n", encoding="utf-8")

    def transport(self, base=None, token="secret", state=True):
        base = base or f"http://127.0.0.1:{self.port}"
        if state:
            self.state.write_text(json.dumps({"protocol": 1, "base_url": base}), encoding="utf-8")
        else:
            self.state.unlink(missing_ok=True)
        if token is None:
            token_path = Path(self.directory.name) / "missing-token"
        else:
            self.token.write_text(token + "\n", encoding="utf-8")
            token_path = self.token
        return dsh_transport.DshTransport(state_file=self.state, token_file=token_path)

    def test_health_requires_matching_protocol(self):
        self.assertEqual(self.transport().health()["protocol"], 1)
        Handler.routes["/collab/dsh/v1/health"] = (200, {"ok": True, "protocol": 2})
        with self.assertRaises(BridgeError):
            self.transport().health()

    def test_sessions_maps_titles_and_completion(self):
        result = self.transport().sessions("")
        self.assertTrue(result["complete"])
        self.assertEqual([item["sessionId"] for item in result["chats"]], ["session-a", "session-b"])

    def test_single_session(self):
        info = self.transport().session("session-a")
        self.assertTrue(info["exists"])
        self.assertFalse(info["running"])

    def test_send_carries_identity_and_mode(self):
        value = self.transport().send("m1", "session-a", "正文", "codex", "queue")
        self.assertEqual(value["state"], "accepted")
        self.assertEqual(Handler.received[-1],
                         {"messageId": "m1", "sessionId": "session-a", "text": "正文",
                          "source": "codex", "mode": "queue"})

    def test_queued_receipt_is_preserved(self):
        Handler.routes["/collab/dsh/v1/messages"] = (200, {"ok": True, "state": "queued", "nativeId": "m2"})
        self.assertEqual(self.transport().send("m2", "session-a", "x", "codex")["state"], "queued")

    def test_http_404_is_not_sent(self):
        with self.assertRaises(BridgeError) as raised:
            self.transport().session("missing")
        self.assertEqual(raised.exception.state, "not_sent")

    def test_http_401_is_not_sent(self):
        with self.assertRaises(BridgeError) as raised:
            self.transport(token="wrong").health()
        self.assertEqual(raised.exception.state, "not_sent")

    def test_http_409_names_a_subagent_only_when_the_host_says_so(self):
        path = "/collab/dsh/v1/sessions/session-a"
        for reason, expected in (("subagent-session", "子代理会话"), ("session request rejected", "当前不可接纳")):
            with self.subTest(reason=reason):
                Handler.routes[path] = (409, {"ok": False, "state": "not_sent", "error": reason})
                with self.assertRaisesRegex(BridgeError, expected) as raised:
                    self.transport().session("session-a")
                self.assertEqual(raised.exception.state, "not_sent")

    def test_http_500_after_post_is_uncertain(self):
        Handler.routes["/collab/dsh/v1/messages"] = (500, {"ok": False})
        with self.assertRaises(BridgeError) as raised:
            self.transport().send("m3", "session-a", "x", "codex")
        self.assertEqual(raised.exception.state, "uncertain")

    def test_published_state_is_the_only_address_source(self):
        self.assertEqual(self.transport().health()["protocol"], 1)
        with self.assertRaises(BridgeError):
            self.transport(state=False).health()

    def test_missing_token_fails_closed(self):
        with self.assertRaises(BridgeError):
            self.transport(token=None).health()

    def test_base_url_must_be_loopback_root(self):
        for value in ("http://example.com", "http://127.0.0.1:1/path", "https://user:pass@127.0.0.1",
                      "http://127.0.0.1:1/?q=1"):
            with self.assertRaises(BridgeError):
                dsh_transport.DshTransport._validated_base(value)

    def test_connection_refused_before_post_is_not_sent(self):
        import socket
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]
        base = f"http://127.0.0.1:{closed_port}"
        with self.assertRaises(BridgeError) as raised:
            self.transport(base).health()
        self.assertEqual(raised.exception.state, "not_sent")
        with self.assertRaises(BridgeError) as raised:
            self.transport(base).send("m4", "session-a", "x", "codex")
        self.assertEqual(raised.exception.state, "uncertain")


if __name__ == "__main__":
    unittest.main()
