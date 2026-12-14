"""`jems.stream.v1`: the line protocol a request handler uses to stream a
reply through #hub, for a capability marked `"stream": true` in
`requests/manifest.json`.

The broker asks for a stream only when its caller passed an `on_event`
callback, by setting `JEMS_STREAM` to `jems.stream.v1` in the handler's
environment. The handler then writes one JSON object per line on stdout:

- `{"protocol": "jems.stream.v1", "request_id": ..., "event": "delta", "text": "..."}`
  for each chunk of text, as it arrives;
- `{"protocol": "jems.stream.v1", "request_id": ..., "event": "final", "response": {...}}`
  once, last, where `response` is the ordinary `jems.response.v1` object.

A handler that ignores `JEMS_STREAM` and prints only its usual response
still works: the broker takes a plain `jems.response.v1` line as the final
one. Without `JEMS_STREAM` a handler writes its usual single response, so a
caller without a callback sees nothing new.

A chunk is a preview. The final response is the reply: the caller's
allowlist, route, schema, timeout, and audit capture all apply to it as for
any request, and a caller shows the final text in place of the chunks.

`StreamWriter` is the handler side. Writing to a reader that went away (the
person pressed Stop, or the page closed) raises `StreamClosed`, so the
handler can stop its own work.
"""

from __future__ import annotations

import json
import os
import sys
from typing import IO, Optional

PROTOCOL = "jems.stream.v1"
STREAM_ENV = "JEMS_STREAM"
DELTA = "delta"
FINAL = "final"
MAX_DELTA_CHARS = 8000


class StreamClosed(Exception):
    """The reader of this stream has gone away."""


class StreamWriter:
    """Writes `jems.stream.v1` lines for one request."""

    def __init__(self, request_id: str, out: Optional[IO[str]] = None):
        self.request_id = request_id
        self.out = out if out is not None else sys.stdout

    @classmethod
    def from_env(cls, request_id: Optional[str], environ=None, out: Optional[IO[str]] = None) -> Optional["StreamWriter"]:
        """A writer when the broker asked for a stream, else None."""
        env = os.environ if environ is None else environ
        if env.get(STREAM_ENV) != PROTOCOL or not isinstance(request_id, str) or not request_id:
            return None
        return cls(request_id, out)

    def _write(self, value: dict) -> None:
        try:
            self.out.write(json.dumps(value, ensure_ascii=True, separators=(",", ":")) + "\n")
            self.out.flush()
        except (BrokenPipeError, ValueError, OSError) as error:
            raise StreamClosed(str(error)) from error

    def delta(self, text: str) -> None:
        """One chunk of text; long chunks are split to the protocol's bound."""
        if not isinstance(text, str) or not text:
            return
        for start in range(0, len(text), MAX_DELTA_CHARS):
            self._write({"protocol": PROTOCOL, "request_id": self.request_id, "event": DELTA,
                         "text": text[start:start + MAX_DELTA_CHARS]})

    def final(self, response: dict) -> None:
        self._write({"protocol": PROTOCOL, "request_id": self.request_id, "event": FINAL, "response": response})


def parse_line(line: str, request_id: str) -> Optional[dict]:
    """One line from a handler: `{"event": "delta", "text": ...}`,
    `{"event": "final", "response": {...}}` (also for a plain
    `jems.response.v1` line), or None when the line breaks the protocol."""
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("protocol") == "jems.response.v1":
        return {"event": FINAL, "response": value}
    if value.get("protocol") != PROTOCOL or value.get("request_id") != request_id:
        return None
    event = value.get("event")
    if event == DELTA and set(value) == {"protocol", "request_id", "event", "text"}:
        text = value["text"]
        if isinstance(text, str) and len(text) <= MAX_DELTA_CHARS:
            return {"event": DELTA, "text": text}
        return None
    if event == FINAL and set(value) == {"protocol", "request_id", "event", "response"}:
        if isinstance(value["response"], dict):
            return {"event": FINAL, "response": value["response"]}
    return None
