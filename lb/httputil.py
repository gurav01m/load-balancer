"""Just enough HTTP/1.1 to proxy requests and responses over keep-alive connections.

HTTP is plain text:

    GET /hello HTTP/1.1          <- request line (a response has a status line)
    Host: localhost:8080         <- headers, one per line
    Content-Length: 5
                                 <- empty line ends the headers
    hello                        <- body

With keep-alive, many requests share one TCP connection, so the proxy must
know exactly where each body ends. HTTP has three ways to say that:

    Content-Length: N           the body is exactly N bytes
    Transfer-Encoding: chunked  the body comes in pieces, each prefixed by its
                                size in hex; a piece of size 0 ends it
    neither                     the body ends when the sender closes the socket
"""

import asyncio
import json
from dataclasses import dataclass

CHUNK_SIZE = 64 * 1024
MAX_HEADER_LINES = 100

# Headers that describe one hop (client->LB or LB->backend), so they are not
# copied to the next hop. Expect is dropped because the LB has already read
# the whole request body, so the backend has no reason to send "100 Continue".
REQUEST_HEADERS_TO_DROP = {"connection", "keep-alive", "proxy-connection", "x-forwarded-for", "expect"}
RESPONSE_HEADERS_TO_DROP = {"connection", "keep-alive"}


class BadRequest(Exception):
    status, reason = 400, "Bad Request"


class LengthRequired(BadRequest):
    status, reason = 411, "Length Required"


class BadResponse(Exception):
    pass


def find_header(headers: list[tuple[str, str]], name: str) -> str | None:
    for key, value in headers:
        if key.lower() == name.lower():
            return value
    return None


async def read_head(reader: asyncio.StreamReader, error) -> tuple[str, list[tuple[str, str]]] | None:
    """Read the first line and the headers. Returns None if the peer sent nothing."""
    first_line = await reader.readline()
    if not first_line.strip():
        return None
    headers = []
    while True:
        line = await reader.readline()
        if line in (b"\r\n", b"\n"):
            break
        if line == b"":
            raise error("connection closed in the middle of the headers")
        if len(headers) >= MAX_HEADER_LINES:
            raise error("too many headers")
        name, sep, value = line.decode("latin-1").partition(":")
        if not sep:
            raise error(f"bad header line: {line!r}")
        headers.append((name.strip(), value.strip()))
    return first_line.decode("latin-1").strip(), headers


# ---- requests (client -> LB) -------------------------------------------

@dataclass
class Request:
    method: str
    path: str
    version: str
    headers: list[tuple[str, str]]
    body: bytes = b""

    def header(self, name: str) -> str | None:
        return find_header(self.headers, name)

    def wants_keep_alive(self) -> bool:
        """HTTP/1.1 keeps the connection open unless told to close; HTTP/1.0 is the opposite."""
        connection = (self.header("Connection") or "").lower()
        if self.version == "HTTP/1.0":
            return "keep-alive" in connection
        return "close" not in connection

    def to_backend_bytes(self, client_ip: str, keep_alive: bool) -> bytes:
        """Rebuild the request for a backend, always as HTTP/1.1.

        Adds X-Forwarded-For so the backend knows the real client IP, and a
        Connection header saying whether we want to reuse this connection.
        """
        lines = [f"{self.method} {self.path} HTTP/1.1"]
        for key, value in self.headers:
            if key.lower() not in REQUEST_HEADERS_TO_DROP:
                lines.append(f"{key}: {value}")
        forwarded = self.header("X-Forwarded-For")
        lines.append(f"X-Forwarded-For: {forwarded + ', ' if forwarded else ''}{client_ip}")
        lines.append("Connection: keep-alive" if keep_alive else "Connection: close")
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode("latin-1") + self.body


async def read_request(reader: asyncio.StreamReader) -> Request | None:
    """Read one HTTP request. Returns None if the client closed the connection."""
    head = await read_head(reader, BadRequest)
    if head is None:
        return None
    first_line, headers = head
    parts = first_line.split()
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        raise BadRequest(f"bad request line: {first_line!r}")
    request = Request(parts[0], parts[1], parts[2], headers)

    if request.header("Transfer-Encoding"):
        # Chunked uploads are rare; supporting them would mean re-encoding the
        # body. Refusing is what the HTTP spec allows (411 Length Required).
        raise LengthRequired("chunked request bodies are not supported, send Content-Length")
    length = request.header("Content-Length")
    if length:
        if not length.isdigit():
            raise BadRequest("bad Content-Length")
        request.body = await reader.readexactly(int(length))
    return request


# ---- responses (backend -> LB -> client) -------------------------------

@dataclass
class ResponseHead:
    version: str
    status: int
    reason: str
    headers: list[tuple[str, str]]

    def header(self, name: str) -> str | None:
        return find_header(self.headers, name)

    def has_body(self, request_method: str) -> bool:
        return not (request_method == "HEAD" or self.status in (204, 304) or 100 <= self.status < 200)

    def is_chunked(self) -> bool:
        return "chunked" in (self.header("Transfer-Encoding") or "").lower()

    def body_end_is_known(self, request_method: str) -> bool:
        """False when the body only ends when the backend closes the socket."""
        return (not self.has_body(request_method) or self.is_chunked()
                or self.header("Content-Length") is not None)

    def backend_keeps_alive(self) -> bool:
        connection = (self.header("Connection") or "").lower()
        if self.version == "HTTP/1.0":
            return "keep-alive" in connection
        return "close" not in connection

    def to_client_bytes(self, keep_alive: bool) -> bytes:
        lines = [f"HTTP/1.1 {self.status} {self.reason}"]
        for key, value in self.headers:
            if key.lower() not in RESPONSE_HEADERS_TO_DROP:
                lines.append(f"{key}: {value}")
        lines.append("Connection: keep-alive" if keep_alive else "Connection: close")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def read_response_head(reader: asyncio.StreamReader) -> ResponseHead | None:
    """Read a response's status line and headers. None if the backend closed without a byte."""
    head = await read_head(reader, BadResponse)
    if head is None:
        return None
    first_line, headers = head
    parts = first_line.split(" ", 2)  # "HTTP/1.1 200 OK" -> version, status, reason
    if len(parts) < 2 or not parts[1].isdigit():
        raise BadResponse(f"bad status line: {first_line!r}")
    return ResponseHead(parts[0], int(parts[1]), parts[2] if len(parts) > 2 else "", headers)


async def copy_body(reader, writer, head: ResponseHead, request_method: str, timeout: float) -> None:
    """Copy one response body from the backend to the client, chunk by chunk."""
    if not head.has_body(request_method):
        return
    if head.is_chunked():
        await _copy_chunked(reader, writer, timeout)
    elif head.header("Content-Length") is not None:
        await _copy_exact(reader, writer, int(head.header("Content-Length")), timeout)
    else:
        while chunk := await asyncio.wait_for(reader.read(CHUNK_SIZE), timeout):
            writer.write(chunk)
            await writer.drain()


async def _copy_exact(reader, writer, remaining: int, timeout: float) -> None:
    while remaining > 0:
        chunk = await asyncio.wait_for(reader.read(min(CHUNK_SIZE, remaining)), timeout)
        if not chunk:
            raise ConnectionError("backend closed before the body was complete")
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


async def _copy_chunked(reader, writer, timeout: float) -> None:
    """Forward a chunked body unchanged; we only parse it to find where it ends.

    Format:  <size in hex>\\r\\n<data>\\r\\n ... 0\\r\\n<optional trailers>\\r\\n
    """
    while True:
        size_line = await asyncio.wait_for(reader.readline(), timeout)
        if not size_line:
            raise ConnectionError("backend closed in the middle of a chunked body")
        writer.write(size_line)
        size = int(size_line.split(b";")[0].strip(), 16)  # ";" starts optional extensions
        if size == 0:
            break
        await _copy_exact(reader, writer, size + 2, timeout)  # +2 for the \r\n after the data
    while True:  # trailers, ending with an empty line
        line = await asyncio.wait_for(reader.readline(), timeout)
        if not line:
            raise ConnectionError("backend closed in the middle of a chunked body")
        writer.write(line)
        if line in (b"\r\n", b"\n"):
            break
    await writer.drain()


# ---- responses the LB writes itself ------------------------------------

def build_response(status: int, reason: str, body: bytes, content_type: str = "text/plain",
                   keep_alive: bool = False, extra_headers: dict | None = None) -> bytes:
    lines = [
        f"HTTP/1.1 {status} {reason}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: keep-alive" if keep_alive else "Connection: close",
    ]
    lines += [f"{key}: {value}" for key, value in (extra_headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def json_response(data: dict, keep_alive: bool = False) -> bytes:
    body = json.dumps(data, indent=2).encode()
    return build_response(200, "OK", body, "application/json", keep_alive)
