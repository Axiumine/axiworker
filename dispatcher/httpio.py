"""Small HTTP/1.1 layer on asyncio streams (standard library only): server side connection, upstream client.

Server side (`Conn`): strict request parsing with size and time limits, Content-Length and chunked request bodies,
Expect: 100-continue, keep-alive, response writing (fixed length or chunked), and a watcher that notices when the
caller hangs up while a request waits in the queue or runs upstream.

Client side (`UpstreamClient`, `UpstreamResponse`): one connection per request (`Connection: close`), Content-Length,
chunked and close-delimited response bodies, body pieces handed on as they arrive (SSE streaming).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import parse_qs

TOKEN_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
BAD_VALUE_RE = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
BAD_TARGET_RE = re.compile(rb"[^\x21-\x7e]|[#\\]")       # anything but visible ASCII (so no space, TAB, control or high byte), and "#" and "\"
SINGLE_HEADERS = {"authorization", "content-length", "transfer-encoding", "host", "x-client-id", "x-priority", "x-deadline-s", "expect",
                  "x-request-id", "content-type"}
MAX_LEADING_CRLF = 16
METHODS = {"GET", "POST", "HEAD", "PUT", "DELETE", "OPTIONS", "PATCH"}

REASONS = {
    100: "Continue", 200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
    408: "Request Timeout", 409: "Conflict", 411: "Length Required", 413: "Payload Too Large", 414: "URI Too Long", 415: "Unsupported Media Type", 429: "Too Many Requests",
    431: "Request Header Fields Too Large", 499: "Client Closed Request", 500: "Internal Server Error", 501: "Not Implemented", 502: "Bad Gateway",
    503: "Service Unavailable", 504: "Gateway Timeout", 505: "HTTP Version Not Supported",
}


class HttpError(Exception):
    """A request problem that is answered with an error response (and, by default, ends the connection)."""

    def __init__(self, status, message, headers=None, close=False, etype=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}
        self.close = close
        self.etype = etype


class ClientGone(Exception):
    """Writing to the caller failed or timed out (it hung up or stopped reading)."""


class UpstreamError(Exception):
    """The upstream model server could not be reached or sent something invalid."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


@dataclass
class Limits:
    max_header_bytes: int = 16384
    max_headers: int = 100
    max_body_bytes: int = 1024 * 1024
    header_timeout_s: float = 10.0          # a complete request head must arrive this long after its first byte (absolute); also the wait for the first byte of a new connection
    body_timeout_s: float = 30.0
    write_timeout_s: float = 30.0
    keepalive_timeout_s: float = 60.0       # a connection that finished a request may stay idle this long (absolute, not extended by blank lines)
    max_pipelined_bytes: int = 1024 * 1024


@dataclass
class Request:
    method: str
    target: str
    path: str
    query: dict
    version: str
    headers: dict
    body: bytes
    keep_alive: bool
    pre: object = None          # what the precheck returned (the caller's key group)


def _json_bytes(obj):
    import json
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("ascii")      # ASCII: text echoed from a caller may hold a lone surrogate


def error_body(status, message, etype=None):
    return _json_bytes({"error": {"message": message, "type": etype or REASONS.get(status, "error").lower().replace(" ", "_"), "code": status}})


class Conn:
    """One accepted client connection."""

    def __init__(self, reader, writer, limits):
        self.reader = reader
        self.writer = writer
        self.limits = limits
        peer = writer.get_extra_info("peername")
        self.peer_ip = peer[0] if peer else "unknown"
        self.buf = bytearray()
        self.eof = asyncio.Event()            # set when the caller hung up (seen by the watcher or by a read)
        self.watcher = None
        self.close_after = False              # the connection must not be reused
        self.http10 = False
        self.sent_head = False
        self.request_id = None                # sent as X-Request-Id with every answer to the current request
        self.busy = False                     # an authenticated request is being read or handled (not an idle connection: never evicted)
        self.slot = None                      # key file whose in-flight allowance this request is counted in (see Dispatcher._charge)
        self.requests = 0                     # request heads read on this connection
        self.last_active = asyncio.get_running_loop().time()      # accept time, then the end of the last request (idle connections are evicted oldest first)
        self.status_hook = None               # called with every status code sent (metrics)

    # ------------------------------------------------------------------ reading
    async def _read_more(self, timeout):
        data = await asyncio.wait_for(self.reader.read(65536), timeout)
        return data

    async def read_request(self, precheck=None):
        """Next request, or None when the connection ended or sat idle.

        `precheck(method, path, headers)` runs after the headers and before the body is read (authentication: a caller without a
        key never makes the server read a body); it may raise HttpError and its result is kept in `Request.pre`. A result of None means
        "no key needed" (/health): such a request takes no body and never makes the connection busy (it stays evictable). A body is
        accepted on POST only (a GET or DELETE with a body gets 400 at once)."""
        loop = asyncio.get_running_loop()
        lim = self.limits
        idle_until = loop.time() + (lim.keepalive_timeout_s if self.requests else lim.header_timeout_s)   # absolute: blank lines do not extend it
        first = None                      # when the first real byte of this request arrived: the head must be complete header_timeout_s later
        skipped = 0
        while True:
            while self.buf[:2] == b"\r\n":
                del self.buf[:2]
                skipped += 1
                if skipped > MAX_LEADING_CRLF:
                    raise HttpError(400, "too many blank lines before the request", close=True)
            if self.buf and first is None:
                first = loop.time()
            idx = self.buf.find(b"\r\n\r\n")
            if idx >= 0:
                break
            if len(self.buf) > lim.max_header_bytes:
                raise HttpError(431, "request headers too large", close=True)
            if first is not None:
                timeout = lim.header_timeout_s - (loop.time() - first)
                if timeout <= 0:
                    raise HttpError(408, "request headers too slow", close=True)
            else:
                timeout = idle_until - loop.time()
                if timeout <= 0:
                    return None
            try:
                data = await self._read_more(timeout)
            except asyncio.TimeoutError:
                if first is None:
                    return None
                raise HttpError(408, "request headers too slow", close=True)
            except (ConnectionError, OSError):
                data = b""
            if not data:
                self.eof.set()
                if self.buf:
                    raise ConnectionError("connection closed inside the request headers")
                return None
            self.buf += data
        if idx > lim.max_header_bytes:
            raise HttpError(431, "request headers too large", close=True)
        head = bytes(self.buf[:idx])
        del self.buf[: idx + 4]
        method, target, version, headers = self._parse_head(head)
        self.requests += 1
        self.http10 = version == "1.0"
        te = headers.get("transfer-encoding")
        cl = headers.get("content-length")
        if te is not None and cl is not None:
            raise HttpError(400, "both Transfer-Encoding and Content-Length", close=True)
        length = 0
        chunked = False
        if te is not None:
            if te.strip().lower() != "chunked":
                raise HttpError(501, "unsupported Transfer-Encoding", close=True)
            chunked = True
        elif cl is not None:
            if not re.fullmatch(r"[0-9]{1,12}", cl.strip()):
                raise HttpError(400, "bad Content-Length", close=True)
            length = int(cl)
            if length > lim.max_body_bytes:
                raise HttpError(413, f"request body larger than {lim.max_body_bytes} bytes", close=True)
        path, _, query = target.partition("?")                  # no urlsplit: the path is matched exactly as sent
        pre = precheck(method, path, headers) if precheck is not None else None
        anonymous = precheck is not None and pre is None         # a path that needs no key
        if (chunked or length) and (anonymous or method != "POST"):
            raise HttpError(400, f"{method} {path[:100]} takes no request body", close=True)      # nothing to wait for: no slot held, no timer
        self.busy = not anonymous                                # an authenticated caller is sending its request: not an idle connection to evict
        if (chunked or length) and headers.get("expect", "").lower() == "100-continue" and not self.http10:
            self.writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await self._drain()
        body = b""
        if chunked or length:
            try:
                async with asyncio.timeout(lim.body_timeout_s):
                    body = await (self._read_chunked() if chunked else self._read_exact(length))
            except TimeoutError:
                raise HttpError(408, "request body too slow", close=True)
        conn_hdr = headers.get("connection", "").lower()
        keep = ("keep-alive" in conn_hdr) if self.http10 else ("close" not in conn_hdr)
        return Request(method, target, path, parse_qs(query), version, headers, body, keep, pre)

    def _parse_head(self, head):
        lines = head.split(b"\r\n")
        parts = lines[0].split(b" ")
        if len(parts) != 3:
            raise HttpError(400, "bad request line", close=True)
        m, t, v = parts
        if not TOKEN_RE.match(m):
            raise HttpError(400, "bad method", close=True)
        method = m.decode("ascii")
        if method not in METHODS:
            raise HttpError(405, "method not allowed", {"Allow": "GET, POST"}, close=True)
        if v not in (b"HTTP/1.1", b"HTTP/1.0"):
            raise HttpError(505, "unsupported HTTP version", close=True)
        if len(t) > 4096:
            raise HttpError(414, "request target too long", close=True)
        path = t.partition(b"?")[0]
        if not t.startswith(b"/") or BAD_TARGET_RE.search(t) or b"//" in path:
            raise HttpError(400, "bad request target", close=True)
        if len(lines) - 1 > self.limits.max_headers:
            raise HttpError(431, "too many request headers", close=True)
        headers = {}
        for line in lines[1:]:
            if not line or line[:1] in (b" ", b"\t"):
                raise HttpError(400, "bad header line", close=True)
            name, sep, value = line.partition(b":")
            if not sep or not TOKEN_RE.match(name):
                raise HttpError(400, "bad header line", close=True)
            value = value.strip(b" \t")
            if BAD_VALUE_RE.search(value):
                raise HttpError(400, "bad header value", close=True)
            key = name.decode("ascii").lower()
            val = value.decode("latin-1")
            if key in headers:
                if key in SINGLE_HEADERS:
                    raise HttpError(400, f"duplicate {key} header", close=True)
                headers[key] += ", " + val
            else:
                headers[key] = val
        return method, t.decode("ascii"), v[5:].decode("ascii"), headers

    async def _need(self, n):
        while len(self.buf) < n:
            data = await self.reader.read(65536)
            if not data:
                self.eof.set()
                raise ConnectionError("connection closed inside the request body")
            self.buf += data

    async def _read_exact(self, n):
        await self._need(n)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def _read_line(self, limit=1024):
        while True:
            i = self.buf.find(b"\r\n")
            if i >= 0:
                line = bytes(self.buf[:i])
                del self.buf[: i + 2]
                return line
            if len(self.buf) > limit:
                raise HttpError(400, "bad chunked body", close=True)
            await self._need(len(self.buf) + 1)

    async def _read_chunked(self):
        out = bytearray()
        while True:
            line = await self._read_line()
            size_s = line.split(b";", 1)[0].strip()
            if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size_s):
                raise HttpError(400, "bad chunk size", close=True)
            size = int(size_s, 16)
            if size == 0:
                trailer = 0
                while True:                                  # trailers are read and ignored
                    t = await self._read_line()
                    if not t:
                        return bytes(out)
                    trailer += len(t)
                    if trailer > 8192:
                        raise HttpError(431, "chunk trailers too large", close=True)
            if len(out) + size > self.limits.max_body_bytes:
                raise HttpError(413, f"request body larger than {self.limits.max_body_bytes} bytes", close=True)
            out += await self._read_exact(size)
            if await self._read_exact(2) != b"\r\n":
                raise HttpError(400, "bad chunk framing", close=True)

    # ------------------------------------------------------------------ hang-up watcher
    def start_watch(self):
        """Notice a caller that hangs up while its request waits or runs (bytes sent meanwhile are kept for the next request)."""
        if self.watcher is None and not self.eof.is_set():
            self.watcher = asyncio.ensure_future(self._watch())

    async def _watch(self):
        try:
            while True:
                data = await self.reader.read(65536)
                if not data:
                    break
                self.buf += data
                if len(self.buf) > self.limits.max_pipelined_bytes:
                    break
        except (ConnectionError, OSError):
            pass
        self.eof.set()

    async def stop_watch(self):
        w, self.watcher = self.watcher, None
        if w is not None and not w.done():
            w.cancel()
            try:
                await w
            except (asyncio.CancelledError, Exception):
                pass

    # ------------------------------------------------------------------ writing
    async def _drain(self):
        try:
            await asyncio.wait_for(self.writer.drain(), self.limits.write_timeout_s)
        except (ConnectionError, OSError, asyncio.TimeoutError) as e:
            self.abort()                                   # drop what is still buffered: the caller is gone or too slow
            raise ClientGone(str(e) or type(e).__name__) from None

    def _head_bytes(self, status, headers):
        lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}"]
        lines += [f"{k}: {v}" for k, v in headers]
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    async def send(self, status, body, content_type="application/json", headers=None, keep_alive=True):
        """A complete response with Content-Length."""
        if self.writer.is_closing():
            raise ClientGone("connection closed")
        keep = keep_alive and not self.http10 and not self.close_after
        hdrs = [("Content-Type", content_type), ("Content-Length", str(len(body))), ("Connection", "keep-alive" if keep else "close")]
        for k, v in (headers or {}).items():
            hdrs.append((k, str(v)))
        if self.request_id:
            hdrs.append(("X-Request-Id", self.request_id))
        self.writer.write(self._head_bytes(status, hdrs) + body)
        self.sent_head = True
        if self.status_hook:
            self.status_hook(status)
        if not keep:
            self.close_after = True
        await self._drain()

    async def send_error(self, status, message, headers=None, etype=None, keep_alive=True):
        await self.send(status, error_body(status, message, etype), headers=headers, keep_alive=keep_alive)

    async def start_stream(self, status, content_type, headers=None):
        """Head of a streamed response: chunked for HTTP/1.1, close-delimited for HTTP/1.0."""
        if self.writer.is_closing():
            raise ClientGone("connection closed")
        hdrs = [("Content-Type", content_type), ("Cache-Control", "no-cache")]
        if self.http10:
            hdrs.append(("Connection", "close"))
            self.close_after = True
        else:
            hdrs += [("Transfer-Encoding", "chunked"), ("Connection", "keep-alive" if not self.close_after else "close")]
        for k, v in (headers or {}).items():
            hdrs.append((k, str(v)))
        if self.request_id:
            hdrs.append(("X-Request-Id", self.request_id))
        self.writer.write(self._head_bytes(status, hdrs))
        self.sent_head = True
        if self.status_hook:
            self.status_hook(status)
        await self._drain()

    async def write_stream(self, data):
        if not data:
            return
        if self.writer.is_closing():
            raise ClientGone("connection closed")
        self.writer.write(data if self.http10 else b"%x\r\n" % len(data) + data + b"\r\n")
        await self._drain()

    async def end_stream(self):
        if not self.http10:
            if self.writer.is_closing():
                raise ClientGone("connection closed")
            self.writer.write(b"0\r\n\r\n")
            await self._drain()

    def abort(self):
        """Drop the connection without finishing the response (so the caller sees an error, not a short answer)."""
        self.close_after = True
        try:
            self.writer.transport.abort()
        except Exception:
            pass

    async def close(self):
        await self.stop_watch()
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), 2)
        except Exception:
            pass


# ---------------------------------------------------------------------- upstream client
class UpstreamResponse:
    def __init__(self, reader, writer, status, headers, method):
        self.reader = reader
        self.writer = writer
        self.status = status
        self.headers = headers
        self.method = method

    @property
    def content_type(self):
        return self.headers.get("content-type", "")

    @property
    def is_event_stream(self):
        return self.content_type.lower().startswith("text/event-stream")

    async def iter_body(self, piece=65536):
        """Body pieces as they arrive (chunked and Content-Length are decoded; no trailing framing is returned)."""
        r = self.reader
        h = self.headers
        try:
            if self.method == "HEAD" or self.status in (204, 304) or 100 <= self.status < 200:
                return
            if "chunked" in h.get("transfer-encoding", "").lower():
                while True:
                    line = await r.readline()
                    if not line.endswith(b"\n"):
                        raise UpstreamError("bad_response", "upstream closed inside a chunk header")
                    try:
                        size = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError:
                        raise UpstreamError("bad_response", "upstream sent a bad chunk size") from None
                    if size == 0:
                        while (await r.readline()).strip():      # trailers
                            pass
                        return
                    left = size
                    while left:
                        data = await r.read(min(left, piece))
                        if not data:
                            raise UpstreamError("bad_response", "upstream closed inside a chunk")
                        left -= len(data)
                        yield data
                    if await r.readexactly(2) != b"\r\n":
                        raise UpstreamError("bad_response", "upstream sent bad chunk framing")
            elif "content-length" in h:
                try:
                    left = int(h["content-length"])
                except ValueError:
                    raise UpstreamError("bad_response", "upstream sent a bad Content-Length") from None
                while left > 0:
                    data = await r.read(min(left, piece))
                    if not data:
                        raise UpstreamError("bad_response", "upstream closed before the full body")
                    left -= len(data)
                    yield data
            else:
                while True:
                    data = await r.read(piece)
                    if not data:
                        return
                    yield data
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, ConnectionError, OSError) as e:
            raise UpstreamError("bad_response", f"upstream read failed: {type(e).__name__}") from None

    async def read_all(self, limit):
        out = bytearray()
        async for piece in self.iter_body():
            out += piece
            if len(out) > limit:
                raise UpstreamError("bad_response", "upstream response too large")
        return bytes(out)

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass


class UpstreamClient:
    """Talks to one llama-server (HTTP on a loopback port, one connection per request)."""

    def __init__(self, host, port, key="", connect_timeout_s=3.0):
        self.host = host
        self.port = port
        self.key = key
        self.connect_timeout_s = connect_timeout_s

    async def request(self, method, path, body=None, content_type="application/json"):
        """Send the request, read the response head. The caller reads the body and closes the response."""
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port, limit=1 << 17), self.connect_timeout_s)
        except (OSError, asyncio.TimeoutError) as e:
            raise UpstreamError("connect", f"cannot connect to the upstream ({type(e).__name__})") from None
        try:
            hdrs = [f"{method} {path} HTTP/1.1", f"Host: {self.host}:{self.port}", "Accept: */*", "Connection: close",
                    "User-Agent: llm-dispatcher/1"]
            if self.key:
                hdrs.append("Authorization: Bearer " + self.key)
            if body is not None:
                hdrs += [f"Content-Type: {content_type}", f"Content-Length: {len(body)}"]
            writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("latin-1") + (body or b""))
            try:
                await writer.drain()
            except (ConnectionError, OSError) as e:
                raise UpstreamError("bad_response", f"upstream closed while receiving the request ({type(e).__name__})") from None
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, OSError) as e:
                    raise UpstreamError("bad_response", f"upstream closed before a response ({type(e).__name__})") from None
                lines = head[:-4].split(b"\r\n")
                m = re.match(rb"HTTP/1\.[01] (\d{3})", lines[0])
                if not m:
                    raise UpstreamError("bad_response", "upstream sent a bad status line")
                status = int(m.group(1))
                headers = {}
                for line in lines[1:]:
                    name, sep, value = line.partition(b":")
                    if sep:
                        headers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()
                if 100 <= status < 200 and status != 101:
                    continue                                  # interim response
                return UpstreamResponse(reader, writer, status, headers, method)
        except BaseException:
            writer.close()
            raise
