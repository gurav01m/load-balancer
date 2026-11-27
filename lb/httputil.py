"""Just enough HTTP/1.1 to read a request and write a response.

HTTP is plain text:

    GET /hello HTTP/1.1          <- request line
    Host: localhost:8080         <- headers, one per line
    Content-Length: 5
                                 <- empty line ends the headers
    hello                        <- body (Content-Length bytes)
"""

import asyncio
import json
from dataclasses import dataclass

# Headers that only make sense for one hop (client->LB or LB->backend),
# so they are not copied to the next hop.
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "x-forwarded-for"}

MAX_HEADER_LINES = 100


class BadRequest(Exception):
    pass


@dataclass
class Request:
    method: str
    path: str
    version: str
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> str | None:
        for key, value in self.headers:
            if key.lower() == name.lower():
                return value
        return None

    def to_backend_bytes(self, client_ip: str) -> bytes:
        """Rebuild the request to send to a backend.

        Adds X-Forwarded-For so the backend knows the real client IP, and
        Connection: close so the backend closes the socket when it is done.
        That way "read until the socket closes" is the whole response.
        """
        lines = [f"{self.method} {self.path} {self.version}"]
        for key, value in self.headers:
            if key.lower() not in HOP_BY_HOP:
                lines.append(f"{key}: {value}")

        forwarded = self.header("X-Forwarded-For")
        lines.append(f"X-Forwarded-For: {forwarded + ', ' if forwarded else ''}{client_ip}")
        lines.append("Connection: close")
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode("latin-1") + self.body


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    """Read one HTTP request. Returns None if the client sent nothing."""
    request_line = await reader.readline()
    if not request_line.strip():
        return None

    parts = request_line.decode("latin-1").split()
    if len(parts) != 3:
        raise BadRequest(f"bad request line: {request_line!r}")
    method, path, version = parts

    headers = []
    while True:
        line = await reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        if len(headers) >= MAX_HEADER_LINES:
            raise BadRequest("too many headers")
        name, sep, value = line.decode("latin-1").partition(":")
        if not sep:
            raise BadRequest(f"bad header line: {line!r}")
        headers.append((name.strip(), value.strip()))

    request = Request(method, path, version, headers, b"")

    length = request.header("Content-Length")
    if length:
        if not length.isdigit():
            raise BadRequest("bad Content-Length")
        request.body = await reader.readexactly(int(length))
    return request


def build_response(status: int, reason: str, body: bytes, content_type: str = "text/plain") -> bytes:
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    )
    return head.encode("latin-1") + body


def json_response(data: dict) -> bytes:
    body = json.dumps(data, indent=2).encode()
    return build_response(200, "OK", body, "application/json")
