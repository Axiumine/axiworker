"""A mock llama-server for the dispatcher tests (asyncio, 127.0.0.1 only).

POST /v1/chat/completions and /v1/completions take the last message as "<tag> [opt=value] ...":
  [delay=0.5]  seconds to "generate" (default: the mock's delay)
  [mode=...]   spoof (an answer that quotes a timings object)
  [size=N]     answer of N bytes
  [status=N]   answer at once with this HTTP status and an error body
  [error=context]  answer at once with HTTP 400 and the error llama-server gives when the prompt does not fit the context of a slot
  [timings=M]  what the answer says about its own speed (like llama-server): full (a `timings` object, in the last chunk of a stream),
               usage_chunk (stream: timings + usage in a final chunk of its own, as with stream_options.include_usage), details (usage only,
               with prompt_tokens_details.cached_tokens), nousage (neither), nan / huge / types / negative (hostile values), none (default:
               `usage` only). `mock.timings` sets the default of every request.
It records the order of the requests, the maximum number of requests processed at the same time, and the tags of
requests whose caller hung up (aborted). GET /health, /v1/models, /props and /slots answer immediately.
"""

from __future__ import annotations

import asyncio
import json
import re
import time

OPT_RE = re.compile(r"\[(\w+)=([^\]]*)\]")

# What llama-server reports: the prompt has 14 tokens, 3 of them came from its cache.
TIMINGS = {"cache_n": 3, "prompt_n": 11, "prompt_ms": 10.5, "prompt_per_token_ms": 0.95, "prompt_per_second": 1047.6,
           "predicted_n": 8, "predicted_ms": 25.0, "predicted_per_token_ms": 3.125, "predicted_per_second": 320.0}
USAGE = {"prompt_tokens": 14, "completion_tokens": 8, "total_tokens": 22, "prompt_tokens_details": {"cached_tokens": 3}}
HOSTILE_TIMINGS = {
    "nan": {"cache_n": float("nan"), "prompt_n": 11, "prompt_ms": float("inf"), "prompt_per_second": float("nan"), "predicted_n": 8,
            "predicted_ms": float("-inf"), "predicted_per_second": float("inf")},
    "huge": {"cache_n": 1e30, "prompt_n": 10 ** 40, "prompt_ms": 1e300, "prompt_per_second": 1e300, "predicted_n": 5, "predicted_ms": 12.5,
             "predicted_per_second": 10 ** 400},
    "types": {"cache_n": True, "prompt_n": "11", "prompt_ms": {"a": 1}, "predicted_n": [8], "predicted_per_second": "fast"},
    "negative": {"cache_n": -4, "prompt_n": -5, "prompt_ms": -1.5, "prompt_per_second": -9.0, "predicted_n": 6, "predicted_ms": 20.0,
                 "predicted_per_second": 300.0},
}


def speed_fields(mode):
    """(usage, timings) a mock answer carries in this timings mode; None for what it leaves out."""
    if mode in (None, "none"):
        return {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}, None
    if mode == "nousage":
        return None, None
    if mode == "details":
        return dict(USAGE), None
    if mode in HOSTILE_TIMINGS:
        return dict(USAGE), HOSTILE_TIMINGS[mode]
    return dict(USAGE), dict(TIMINGS)                 # full, usage_chunk


class MockUpstream:
    def __init__(self, port, key, name="mock", delay=0.1):
        self.port = port
        self.key = key
        self.name = name
        self.delay = delay
        self.cur = 0
        self.max_conc = 0
        self.starts = []          # tags in the order the mock started them
        self.records = []         # dicts: tag, model, stream, t0, t1, aborted
        self.aborted = []
        self.bad_auth = 0
        self.health_status = 200
        self.timings = None       # default of [timings=...]
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._on_conn, "127.0.0.1", self.port)

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    # ------------------------------------------------------------------ http
    async def _on_conn(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head[:-4].decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ")
            headers = {}
            for ln in lines[1:]:
                k, _, v = ln.partition(":")
                headers[k.strip().lower()] = v.strip()
            body = b""
            n = int(headers.get("content-length", "0"))
            if n:
                body = await reader.readexactly(n)
            path = target.split("?")[0]
            if method == "GET":
                await self._get(writer, path)
            elif method == "POST" and path in ("/v1/chat/completions", "/v1/completions"):
                if headers.get("authorization") != "Bearer " + self.key:
                    self.bad_auth += 1
                    await self._reply(writer, 401, {"error": {"message": "invalid key", "code": 401}})
                else:
                    await self._completion(reader, writer, path, json.loads(body))
            else:
                await self._reply(writer, 404, {"error": "not found"})
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _reply(self, writer, status, obj):
        data = json.dumps(obj).encode()
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
        await writer.drain()

    async def _get(self, writer, path):
        if path == "/health":
            await self._reply(writer, self.health_status, {"status": "ok"} if self.health_status == 200 else {"error": {"message": "Loading model", "code": 503}})
        elif path == "/v1/models":
            await self._reply(writer, 200, {"object": "list", "data": [{"id": self.name, "object": "model"}]})
        elif path == "/props":
            await self._reply(writer, 200, {"default_generation_settings": {"n_ctx": 8192, "prompt": "SECRET-PROMPT-TEXT"}, "total_slots": 1,
                                            "model_alias": self.name, "system_prompt": "SECRET-SYSTEM-PROMPT"})
        elif path == "/slots":
            # like a llama-server that exposes the prompt in /slots: the dispatcher must not relay the text fields
            await self._reply(writer, 200, [{"id": 0, "n_ctx": 8192, "is_processing": self.cur > 0, "prompt": "SECRET-PROMPT-TEXT",
                                             "params": {"n_predict": 5, "temperature": 0.5, "stop": ["SECRET-STOP"], "grammar": "SECRET-GRAMMAR"},
                                             "next_token": {"n_remain": 3, "text": "SECRET-TOKEN-TEXT"}}])
        else:
            await self._reply(writer, 404, {"error": "not found"})

    # ------------------------------------------------------------------ completions
    async def _sleep_or_abort(self, seconds, watch):
        """True when the caller hung up before the time passed."""
        if watch.done():
            return True
        sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
        await asyncio.wait({sleeper, watch}, return_when=asyncio.FIRST_COMPLETED)
        if watch.done():
            sleeper.cancel()
            return True
        return False

    def _content(self, tag, mode, opts):
        if "size" in opts:
            return "x" * int(opts["size"])
        if mode == "spoof":                         # an answer that quotes a timings object: inside the JSON it is escaped text
            return 'the model said: "timings": {"prompt_n": 999999, "predicted_n": 888888, "prompt_per_second": 7777.0} and "usage": {"prompt_tokens": 555555}'
        return f"answer to {tag}"

    async def _completion(self, reader, writer, path, req):
        msgs = req.get("messages")
        text = msgs[-1]["content"] if msgs else str(req.get("prompt", ""))
        opts = dict(OPT_RE.findall(text))
        tag = OPT_RE.sub("", text).strip()
        delay = float(opts.get("delay", self.delay))
        mode = opts.get("mode")
        tmode = opts.get("timings", self.timings)
        usage, timings = speed_fields(tmode)
        stream = req.get("stream") is True
        if opts.get("error") == "context":
            self.starts.append(tag)
            await self._reply(writer, 400, {"error": {"code": 400, "type": "exceed_context_size_error", "n_prompt_tokens": 5000, "n_ctx": 4096,
                                                     "message": "the request exceeds the available context size. try increasing the context size or enable context shift"}})
            return
        if "status" in opts:
            self.starts.append(tag)
            await self._reply(writer, int(opts["status"]), {"error": {"message": "mock error", "code": int(opts["status"])}})
            return
        rec = {"tag": tag, "model": req.get("model"), "stream": stream, "t0": time.monotonic(), "t1": None, "aborted": False,
               "max_tokens": req.get("max_tokens"), "max_completion_tokens": req.get("max_completion_tokens"), "n_predict": req.get("n_predict"),
               "request": req}
        self.records.append(rec)
        self.starts.append(tag)
        self.cur += 1
        self.max_conc = max(self.max_conc, self.cur)
        watch = asyncio.ensure_future(reader.read(1))          # EOF here = the dispatcher closed the connection
        try:
            content = self._content(tag, mode, opts)
            if not stream:
                if await self._sleep_or_abort(delay, watch):
                    return self._abort(rec)
                body = {"id": "x", "object": "chat.completion", "model": req.get("model"),
                        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                        }
                if usage is not None:
                    body["usage"] = usage
                if timings is not None:
                    body["timings"] = timings
                if path == "/v1/completions":
                    body["choices"] = [{"index": 0, "text": content, "finish_reason": "stop"}]
                data = json.dumps(body).encode()
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
                rec["t1"] = time.monotonic()
                self.cur -= 1                       # before the bytes can reach the dispatcher
                rec["done"] = True
                await writer.drain()
                return
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            pieces = [content[len(content) * i // 3: len(content) * (i + 1) // 3] for i in range(3)]
            for piece in pieces:
                if await self._sleep_or_abort(delay / 3, watch):
                    return self._abort(rec)
                ev = ("data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": piece}}]}) + "\n\n").encode()
                writer.write(b"%x\r\n" % len(ev) + ev + b"\r\n")
                try:
                    await writer.drain()
                except ConnectionError:
                    return self._abort(rec)
            for chunk in self._final_chunks(tmode, usage, timings):
                ev = ("data: " + json.dumps(chunk) + "\n\n").encode()
                writer.write(b"%x\r\n" % len(ev) + ev + b"\r\n")
            end = b"data: [DONE]\n\n"
            writer.write(b"%x\r\n" % len(end) + end + b"\r\n0\r\n\r\n")
            rec["t1"] = time.monotonic()
            self.cur -= 1
            rec["done"] = True
            await writer.drain()
        except ConnectionError:
            self._abort(rec)
        finally:
            watch.cancel()
            if not rec.get("done") and not rec["aborted"]:
                self._abort(rec)

    @staticmethod
    def _final_chunks(tmode, usage, timings):
        """The chunks llama-server sends after the last token: one with the finish reason (and the timings), and with
        stream_options.include_usage one more with `choices: []`, the usage and the timings."""
        if tmode in (None, "none"):
            return []                                    # the old mock: no chunk after the last token
        finish = {"choices": [{"finish_reason": "stop", "index": 0, "delta": {}}], "object": "chat.completion.chunk"}
        if tmode == "usage_chunk":
            return [finish, {"choices": [], "object": "chat.completion.chunk", "usage": usage, "timings": timings}]
        if tmode in ("details", "nousage"):
            return [dict(finish, usage=usage) if usage else finish]
        return [dict(finish, timings=timings)]

    def _abort(self, rec):
        if not rec["aborted"] and not rec.get("done"):
            rec["aborted"] = True
            rec["t1"] = time.monotonic()
            self.aborted.append(rec["tag"])
            self.cur -= 1
