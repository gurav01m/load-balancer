"""A tiny demo backend:  python demo/backend.py --port 8001 --name backend-1

GET /health  -> 200 "ok"          (used by the load balancer's health checker)
anything else -> 200 JSON saying which backend answered
"""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_handler(name: str, delay: float):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self._send(b"ok\n", "text/plain")
                return
            time.sleep(delay)  # pretend to do some work
            body = json.dumps({
                "backend": name,
                "path": self.path,
                "forwarded_for": self.headers.get("X-Forwarded-For"),
            }).encode() + b"\n"
            self._send(body, "application/json")

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            data = self.rfile.read(length)
            body = json.dumps({"backend": name, "received_bytes": len(data)}).encode() + b"\n"
            self._send(body, "application/json")

        def _send(self, body: bytes, content_type: str):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Backend", name)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass  # keep the terminal quiet

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 inside Docker")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--delay", type=float, default=0.0, help="seconds to sleep per request")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.name, args.delay))
    print(f"{args.name} listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
