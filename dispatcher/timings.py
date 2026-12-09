"""Speed numbers of one finished request, read from the end of the llama-server answer. Numbers only: never text.

llama-server reports, next to the answer, a `timings` object
    {cache_n, prompt_n, prompt_ms, prompt_per_second, predicted_n, predicted_ms, predicted_per_second, ...}
and a `usage` object {prompt_tokens, completion_tokens, prompt_tokens_details: {cached_tokens}}.
A non-streamed answer carries both at the top level (at its end); a streamed answer carries `timings` in the last chunk with a
`finish_reason` (and, with `stream_options.include_usage`, in a final chunk of its own that has `usage` as well).

The caller never sees any of this being read: the dispatcher keeps the last TAIL_BYTES of the answer while it passes it on and calls
`extract()` only after the answer has been delivered. Reading is bounded and never trusts the upstream:
  * at most TAIL_BYTES are searched and at most OBJECT_BYTES of each object are parsed (the answer itself is never parsed);
  * only ints and floats count (no bool, string, list); NaN, Infinity and values that overflow are dropped or clamped;
  * every number is clamped to a sane range, so a hostile or broken answer cannot put absurd values into a counter or a row.
"""

from __future__ import annotations

import json
import math
import re

TAIL_BYTES = 16 * 1024             # how much of the end of an answer is kept and searched
OBJECT_BYTES = 4096                # the largest `timings` / `usage` object that is parsed
MAX_CANDIDATES = 4                 # how many occurrences of the key (from the end) are tried
MAX_TOKENS = 100_000_000
MAX_MS = 1_000_000_000.0           # about 11 days
MAX_TPS = 1_000_000.0

FIELDS = ("prompt_tokens", "prompt_cached_tokens", "completion_tokens", "prefill_tps", "decode_tps", "prompt_ms", "predicted_ms")

_DECODER = json.JSONDecoder(parse_constant=lambda name: None)       # NaN, Infinity, -Infinity become None
_COLON_BRACE = re.compile(rb"\s{0,8}:\s{0,8}\{")


def _object_after(tail, key):
    """The JSON object that follows the last `key` in `tail` (a bytes object), or None. Earlier occurrences are tried when the last one
    is not followed by an object that parses. A quote inside a JSON string is always escaped, so the answer text cannot contain `key`."""
    end = len(tail)
    for _ in range(MAX_CANDIDATES):
        i = tail.rfind(key, 0, end)
        if i < 0:
            return None
        end = i
        m = _COLON_BRACE.match(tail, i + len(key))
        if m is None:
            continue
        start = m.end() - 1
        try:
            obj, _end = _DECODER.raw_decode(tail[start:start + OBJECT_BYTES].decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _number(v, hi):
    """A finite float in [0, hi], or None when `v` is not a number (a bool is not) or is NaN / infinite. Too large is clamped."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:                                  # an integer literal with hundreds of digits
        return hi
    if not math.isfinite(f):
        return None
    return min(max(f, 0.0), hi)


def _tokens(v):
    f = _number(v, MAX_TOKENS)
    return None if f is None else int(f)


def _ms(v):
    f = _number(v, MAX_MS)
    return None if f is None else round(f, 3)


def _rate(v, n):
    """Tokens per second: only a positive number, and only when tokens were counted (a fully cached prompt has no prefill speed)."""
    f = _number(v, MAX_TPS)
    if f is None or f <= 0 or (n is not None and n <= 0):
        return None
    return round(f, 3)


def extract(tail):
    """Numbers of a finished answer from its last bytes. Returns a dict with `source` ("timings", "usage" or None) and the FIELDS
    (None for what is unknown). `usage` is only a fallback: it has token counts but no speeds."""
    out = dict.fromkeys(FIELDS)
    out["source"] = None
    if not tail:
        return out
    t = _object_after(tail, b'"timings"')
    if t is not None:
        pn, cn, pr = _tokens(t.get("prompt_n")), _tokens(t.get("cache_n")), _tokens(t.get("predicted_n"))
        if pn is not None or pr is not None:
            out.update(source="timings", prompt_tokens=pn, prompt_cached_tokens=cn, completion_tokens=pr,
                       prefill_tps=_rate(t.get("prompt_per_second"), pn), decode_tps=_rate(t.get("predicted_per_second"), pr),
                       prompt_ms=_ms(t.get("prompt_ms")), predicted_ms=_ms(t.get("predicted_ms")))
            return out
    u = _object_after(tail, b'"usage"')
    if u is not None:
        pt, ct = _tokens(u.get("prompt_tokens")), _tokens(u.get("completion_tokens"))
        details = u.get("prompt_tokens_details")
        cached = _tokens(details.get("cached_tokens")) if isinstance(details, dict) else None
        if pt is not None and cached is not None:
            pt = max(0, pt - cached)                       # usage counts the cached part of the prompt too; timings.prompt_n does not
        if pt is not None or ct is not None:
            out.update(source="usage", prompt_tokens=pt, prompt_cached_tokens=cached, completion_tokens=ct)
    return out
