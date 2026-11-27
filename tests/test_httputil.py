import asyncio
import unittest

from lb.httputil import (BadRequest, LengthRequired, Request, ResponseHead, copy_body,
                         read_request, read_response_head)


def reader_with(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class CollectingWriter:
    """Stands in for a StreamWriter and remembers what was written."""

    def __init__(self):
        self.data = b""

    def write(self, data: bytes):
        self.data += data

    async def drain(self):
        pass


class RequestTest(unittest.IsolatedAsyncioTestCase):
    async def test_parses_request_with_body(self):
        reader = reader_with(b"POST /x HTTP/1.1\r\nHost: a\r\nContent-Length: 3\r\n\r\nabcNEXT")
        request = await read_request(reader)
        self.assertEqual((request.method, request.path, request.body), ("POST", "/x", b"abc"))
        self.assertEqual(await reader.read(), b"NEXT")  # does not read past the body

    async def test_empty_input_means_client_closed(self):
        self.assertIsNone(await read_request(reader_with(b"")))

    async def test_bad_request_line(self):
        with self.assertRaises(BadRequest):
            await read_request(reader_with(b"hello\r\n\r\n"))

    async def test_chunked_upload_is_refused(self):
        with self.assertRaises(LengthRequired):
            await read_request(reader_with(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"))

    def test_keep_alive_rules(self):
        def req(version, connection=None):
            headers = [("Connection", connection)] if connection else []
            return Request("GET", "/", version, headers)

        self.assertTrue(req("HTTP/1.1").wants_keep_alive())
        self.assertFalse(req("HTTP/1.1", "close").wants_keep_alive())
        self.assertFalse(req("HTTP/1.0").wants_keep_alive())
        self.assertTrue(req("HTTP/1.0", "keep-alive").wants_keep_alive())

    def test_backend_bytes_drop_hop_by_hop_headers(self):
        request = Request("GET", "/", "HTTP/1.0", [("Connection", "close"), ("Expect", "100-continue"),
                                                   ("X-Forwarded-For", "9.9.9.9"), ("Accept", "*/*")])
        raw = request.to_backend_bytes("1.2.3.4", keep_alive=True).decode()
        self.assertTrue(raw.startswith("GET / HTTP/1.1\r\n"))  # always HTTP/1.1 to backends
        self.assertIn("Accept: */*", raw)
        self.assertIn("X-Forwarded-For: 9.9.9.9, 1.2.3.4", raw)
        self.assertIn("Connection: keep-alive", raw)
        self.assertNotIn("Expect", raw)
        self.assertNotIn("close", raw)


class ResponseTest(unittest.IsolatedAsyncioTestCase):
    async def copy(self, raw: bytes, method: str = "GET"):
        reader = reader_with(raw)
        head = await read_response_head(reader)
        writer = CollectingWriter()
        await copy_body(reader, writer, head, method, timeout=1)
        return head, writer.data, await reader.read()

    async def test_content_length_body(self):
        head, body, rest = await self.copy(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhelloEXTRA")
        self.assertEqual((head.status, body, rest), (200, b"hello", b"EXTRA"))

    async def test_chunked_body_is_copied_exactly(self):
        chunked = b"4\r\nWiki\r\n5;ext=1\r\npedia\r\n0\r\nTrailer: x\r\n\r\n"
        head, body, rest = await self.copy(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + chunked + b"NEXT")
        self.assertEqual(body, chunked)
        self.assertEqual(rest, b"NEXT")

    async def test_body_until_close(self):
        head, body, _ = await self.copy(b"HTTP/1.0 200 OK\r\n\r\neverything until EOF")
        self.assertEqual(body, b"everything until EOF")
        self.assertFalse(head.body_end_is_known("GET"))

    async def test_head_request_has_no_body(self):
        head, body, rest = await self.copy(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nNEXT", method="HEAD")
        self.assertEqual(body, b"")
        self.assertEqual(rest, b"NEXT")

    async def test_truncated_body_raises(self):
        with self.assertRaises(ConnectionError):
            await self.copy(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nshort")

    def test_client_head_rewrites_connection(self):
        head = ResponseHead("HTTP/1.0", 404, "Not Found", [("Connection", "close"), ("X-A", "1")])
        raw = head.to_client_bytes(keep_alive=True).decode()
        self.assertTrue(raw.startswith("HTTP/1.1 404 Not Found\r\n"))
        self.assertIn("X-A: 1", raw)
        self.assertIn("Connection: keep-alive", raw)
        self.assertNotIn("close", raw)

    def test_backend_keep_alive_rules(self):
        self.assertTrue(ResponseHead("HTTP/1.1", 200, "OK", []).backend_keeps_alive())
        self.assertFalse(ResponseHead("HTTP/1.1", 200, "OK", [("Connection", "close")]).backend_keeps_alive())
        self.assertFalse(ResponseHead("HTTP/1.0", 200, "OK", []).backend_keeps_alive())


if __name__ == "__main__":
    unittest.main()
