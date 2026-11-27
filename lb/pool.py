"""Connection pool: reuse TCP connections to a backend instead of opening one per request.

Opening a TCP connection costs a round trip (the 3-way handshake) plus work
in the kernel on both sides. With keep-alive the backend leaves the socket
open after answering, and we park it here until the next request needs it.
"""

import asyncio


class ConnectionPool:
    def __init__(self, host: str, port: int, max_idle: int, connect_timeout: float):
        self.host = host
        self.port = port
        self.max_idle = max_idle  # 0 disables pooling
        self.connect_timeout = connect_timeout
        self.idle: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        self.opened = 0  # connections opened so far, for stats and tests
        self.reused = 0  # requests that went over a pooled connection

    async def acquire(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bool]:
        """Return (reader, writer, reused). Raises OSError or TimeoutError if it can't connect."""
        while self.idle:
            reader, writer = self.idle.pop()  # newest first: least likely to have timed out
            if not reader.at_eof() and not writer.is_closing():
                self.reused += 1
                return reader, writer, True
            writer.close()  # the backend closed it while it was parked
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.connect_timeout
        )
        self.opened += 1
        return reader, writer, False

    def release(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, reusable: bool) -> None:
        """Give a connection back after a complete response."""
        if reusable and len(self.idle) < self.max_idle and not reader.at_eof():
            self.idle.append((reader, writer))
        else:
            writer.close()

    def clear(self) -> None:
        """Drop all idle connections, e.g. after finding out the backend restarted."""
        for _, writer in self.idle:
            writer.close()
        self.idle.clear()
