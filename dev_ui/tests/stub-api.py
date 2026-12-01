# Minimal device API stub for dev_ui acceptance runs: every GET answers 200 with empty-ish JSON,
# SSE-capable callers get a plain JSON 200 too, so apiState flips to "up" and controls unlock.
# Usage: python3 tests/stub-api.py 8123
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8123

BODIES = {
    "/api/system/info": {"device_id": "aabbccdd", "device_alias": "stub-1"},
    "/api/robot/status": {
        "overall": "ready",
        "needs_home": False,
        "needs_home_axes": [],
        "current_command": None,
        "safety": {"active_sources": [], "e_stop": False},
    },
    "/api/sizer/status": {"enabled": True},
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        body = BODIES.get(path, {})
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        self.do_GET()

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
