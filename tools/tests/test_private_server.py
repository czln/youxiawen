"""Check that a foreign llama-server health response cannot satisfy readiness."""
import sys
import threading
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_daemon import LocalLlamaServer


class PrivateServerTests(unittest.TestCase):
    def test_only_matching_authenticated_server(self):
        class FakeServer(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/health":
                    code = 200
                elif self.server.public:
                    code = 200
                else:
                    code = 200 if self.headers.get("Authorization") == "Bearer test-own-key" else 401
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), FakeServer) as http:
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                server = LocalLlamaServer(Path("fixture.gguf"), port=http.server_port, api_key="test-own-key")
                http.public = True
                self.assertTrue(server.is_healthy())
                self.assertFalse(server._authenticated_peer(), "public foreign service must be rejected")
                http.public = False
                self.assertTrue(server._authenticated_peer())
                server.api_key = "different-key"
                self.assertFalse(server._authenticated_peer(), "wrong private key must be rejected")
            finally:
                http.shutdown()
                thread.join(timeout=5)
