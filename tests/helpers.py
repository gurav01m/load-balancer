"""Test helpers: a fake backend we can start, stop and break, and tiny HTTP clients."""

import asyncio


class FakeBackend:
    """A small asyncio HTTP/1.1 server that supports keep-alive.

    GET /health   -> health_status (200 by default)
    GET /chunked  -> a chunked response with three pieces
    anything else -> `status` with body "<name>|<body length>"
    """

    def __init__(self, name: str, health_status: int = 200, status: int = 200):
        self.name = name
        self.health_status = health_status
        self.status = status
        self.port = 0  # 0 = let the OS pick a free port the first time
        self.requests: list[bytes] = []  # raw requests received (health checks excluded)
        self.connections = 0  # TCP connections accepted (health checks excluded)
        self._server = None
        self._writers: set = set()  # open connections, so stop() can cut them
        # Simulates the keep-alive race: the backend closes an idle connection
        # at the same moment the LB sends a new request on it.
        self.drop_second_request = False

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]  # remember it, so restart reuses it

    async def stop(self) -> None:
        """Like a crash: stop listening AND cut every open keep-alive connection."""
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()

    def is_running(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def _handle(self, reader, writer):
        counted = False
        served = 0
        self._writers.add(writer)
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionError):
                    return
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                body = await reader.readexactly(length)
                close = b"connection: close" in head.lower()

                if head.startswith(b"GET /health "):
                    payload = b"ok"
                    writer.write(self._head(self.health_status, len(payload), close) + payload)
                else:
                    if not counted:
                        self.connections += 1
                        counted = True
                    served += 1
                    if self.drop_second_request and served == 2:
                        return  # close without answering
                    self.requests.append(head + body)
                    if head.startswith(b"GET /chunked "):
                        writer.write(
                            f"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                            f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n".encode()
                            + b"5\r\nhello\r\n1\r\n \r\n5\r\nworld\r\n0\r\n\r\n"
                        )
                    else:
                        payload = f"{self.name}|{len(body)}".encode()
                        writer.write(self._head(self.status, len(payload), close) + payload)
                await writer.drain()
                if close:
                    return
        finally:
            self._writers.discard(writer)
            writer.close()

    @staticmethod
    def _head(status: int, length: int, close: bool) -> bytes:
        return (f"HTTP/1.1 {status} X\r\nContent-Length: {length}\r\n"
                f"Connection: {'close' if close else 'keep-alive'}\r\n\r\n").encode()


async def http_request(port: int, method: str = "GET", path: str = "/", body: bytes = b"",
                       headers: dict | None = None) -> tuple[int, bytes]:
    """One request on a new connection (Connection: close). Returns (status, body)."""
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"{method} {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {len(body)}\r\n{extra}"
        f"Connection: close\r\n\r\n".encode() + body
    )
    await writer.drain()
    response = await reader.read()  # the LB closes the socket when done
    writer.close()
    head, _, payload = response.partition(b"\r\n\r\n")
    return int(head.split()[1]), payload


class KeepAliveClient:
    """Sends several requests over ONE connection, reading each response by Content-Length."""

    def __init__(self, port: int):
        self.port = port

    async def __aenter__(self):
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        return self

    async def __aexit__(self, *exc):
        self.writer.close()

    async def get(self, path: str = "/", headers: dict | None = None) -> tuple[int, dict, bytes]:
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        self.writer.write(f"GET {path} HTTP/1.1\r\nHost: test\r\n{extra}\r\n".encode())
        await self.writer.drain()
        head = (await self.reader.readuntil(b"\r\n\r\n")).decode()
        lines = head.split("\r\n")
        status = int(lines[0].split()[1])
        response_headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                response_headers[key.strip().lower()] = value.strip()
        if response_headers.get("transfer-encoding") == "chunked":
            body = await self.reader.readuntil(b"0\r\n\r\n")
        else:
            body = await self.reader.readexactly(int(response_headers.get("content-length", 0)))
        return status, response_headers, body
