"""A tiny demo backend:  python demo/backend.py --port 8001 --name backend-1

GET /health  -> 200 "ok"          (used by the load balancer's health checker)
anything else -> 200 JSON saying which backend answered
                 (or 500, for a fraction --error-rate of requests)
"""

import argparse
import json
import random
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make_handler(name: str, delay: float, error_rate: float):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep connections open between requests

        def do_GET(self):
            if self.path == "/health":
                self._send(b"ok\n", "text/plain")
                return
            time.sleep(delay)  # pretend to do some work
            if random.random() < error_rate:
                # Broken in a way the health check can't see: /health still says ok.
                self._send(b'{"error": "database unavailable"}\n', "application/json", status=500)
                return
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

        def _send(self, body: bytes, content_type: str, status: int = 200):
            self.send_response(status)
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
    parser.add_argument("--error-rate", type=float, default=0.0, help="fraction of requests answered with 500")
    args = parser.parse_args()

    handler = make_handler(args.name, args.delay, args.error_rate)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True  # don't wait for idle keep-alive connections on shutdown
    print(f"{args.name} listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
