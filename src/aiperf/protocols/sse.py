"""Incremental, bounded decoder for Server-Sent Events byte streams."""

import codecs
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SSEEvent:
    event: str | None = None
    data: str = ""
    event_id: str | None = None
    retry_ms: int | None = None


class SSEDecoder:
    """Decode SSE fields incrementally without retaining the full stream.

    The decoder counts wire bytes in the current event, handles UTF-8 code
    points split between transport chunks, and accepts CRLF/LF/CR line endings.
    It intentionally does not impose model-specific event semantics.
    """

    def __init__(self, *, max_event_bytes: int = 1024 * 1024) -> None:
        if type(max_event_bytes) is not int or max_event_bytes < 1:
            raise ValueError("max_event_bytes must be a positive integer")
        self.max_event_bytes = max_event_bytes
        self._reset()

    def _reset(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
        self._line: list[str] = []
        self._line_bytes = 0
        self._event_bytes = 0
        self._data: list[str] = []
        self._event: str | None = None
        self._event_id: str | None = None
        self._last_event_id: str | None = None
        self._retry_ms: int | None = None
        self._pending_cr = False
        self._closed = False

    def _fail(self, message: str) -> None:
        self._reset()
        raise ValueError(message)

    def feed(self, chunk: bytes | bytearray | memoryview) -> tuple[SSEEvent, ...]:
        if self._closed:
            raise ValueError("SSE decoder is already finished")
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("SSE chunks must be bytes")
        if isinstance(chunk, memoryview):
            chunk = chunk.tobytes()
        try:
            text = self._decoder.decode(bytes(chunk), final=False)
        except UnicodeDecodeError:
            self._fail("SSE stream contains invalid UTF-8")
        return self._consume(text)

    def _consume(self, text: str) -> tuple[SSEEvent, ...]:
        events: list[SSEEvent] = []
        index = 0
        while index < len(text):
            char = text[index]
            if self._pending_cr:
                self._pending_cr = False
                self._dispatch_line(events)
                if char == "\n":
                    index += 1
                    continue
            if char == "\r":
                self._pending_cr = True
            elif char == "\n":
                self._dispatch_line(events)
            else:
                self._line.append(char)
                self._line_bytes += len(char.encode("utf-8"))
                self._event_bytes += len(char.encode("utf-8"))
                if self._event_bytes > self.max_event_bytes:
                    self._fail("SSE event exceeds configured size limit")
            index += 1
        return tuple(events)

    def _dispatch_line(self, events: list[SSEEvent]) -> None:
        line = "".join(self._line)
        self._line.clear()
        self._line_bytes = 0
        if not line:
            self._dispatch_event(events)
            self._event_bytes = 0
            return
        if line.startswith(":"):
            self._event_bytes = max(0, self._event_bytes - 1)
            return
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        elif field == "id" and "\x00" not in value:
            self._event_id = value
            self._last_event_id = value
        elif field == "retry" and value.isascii() and value.isdigit():
            self._retry_ms = int(value)

    def _dispatch_event(self, events: list[SSEEvent]) -> None:
        if self._data:
            events.append(
                SSEEvent(
                    event=self._event or None,
                    data="\n".join(self._data),
                    event_id=self._event_id
                    if self._event_id is not None
                    else self._last_event_id,
                    retry_ms=self._retry_ms,
                )
            )
        self._data.clear()
        self._event = None
        self._event_id = None
        self._retry_ms = None

    def finish(self) -> tuple[SSEEvent, ...]:
        if self._closed:
            return ()
        try:
            trailing = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            self._fail("SSE stream ends inside a UTF-8 character")
        events = list(self._consume(trailing))
        if self._pending_cr:
            self._pending_cr = False
            self._dispatch_line(events)
        elif self._line:
            self._dispatch_line(events)
        self._dispatch_event(events)
        self._closed = True
        return tuple(events)
