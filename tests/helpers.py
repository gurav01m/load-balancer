"""A fake backend for tests: a tiny asyncio HTTP server we can start and stop."""

import asyncio


class FakeBackend:
    def __init__(self, name: str, health_status: int = 200):
        self.name = name
        self.health_status = health_status
        self.port = 0  # 0 = let the OS pick a free port the first time
        self.requests: list[bytes] = []  # raw requests received, for assertions
        self._server = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]  # remember it, so restart reuses it

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        body = await reader.readexactly(length)
        self.requests.append(head + body)

        if head.startswith(b"GET /health "):
            status, payload = self.health_status, b"ok"
        else:
            status, payload = 200, f"{self.name}|{len(body)}".encode()
        writer.write(
            f"HTTP/1.1 {status} X\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload
        )
        await writer.drain()
        writer.close()


async def http_request(port: int, method: str = "GET", path: str = "/", body: bytes = b"") -> tuple[int, bytes]:
    """Send one raw HTTP request to the load balancer, return (status, body)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"{method} {path} HTTP/1.1\r\nHost: test\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
    )
    await writer.drain()
    response = await reader.read()  # the LB closes the socket when done
    writer.close()
    head, _, payload = response.partition(b"\r\n\r\n")
    status = int(head.split()[1])
    return status, payload
