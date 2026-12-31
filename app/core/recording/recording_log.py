import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from threading import RLock
from weakref import WeakKeyDictionary

from ...models.recording.recording_status_model import RecordingStatus


@dataclass(frozen=True, eq=False)
class LogEntry:
    time: datetime
    platform: str
    name: str
    event: str
    reason: str
    detail: str
    seconds: int | None
    additional: tuple[tuple[str, str], ...] = ()

    def description(self, language):
        lines = []
        for key, value in ((self.reason, self.detail), *self.additional):
            line = language.get(key, language["LIVE_STATUS_CHECK_ERROR"]).format(detail=value)
            if lines and not key.startswith("chrome_"):
                line = language["check_retry_detail"].format(detail=line)
            lines.append(line)
        return "\n".join(lines)

    @property
    def is_error(self):
        return self.event in ("error", "check_error")


@dataclass
class Broadcast:
    live: bool = False
    seconds: float = 0
    started: bool = False
    last: tuple = ()


def ffmpeg_diagnostics(stderr: bytes) -> str:
    lines = []
    for line in stderr.decode(errors="replace").splitlines():
        line = re.sub(r"(?i)\b(?:https?|rtmps?|socks5h?|tcp|tls)://\S+", "<url>", line)
        line = re.sub(
            r"(?i)(?:\b(?:[\w-]*cookie|[\w-]*authorization|[\w-]*token|[\w-]*secret|password|signature|"
            r"api[_-]?key|auth[_-]?key|sign|proxy|headers?)\b[\"']?\s*[:=]|\?[^\s]*=).*",
            "<redacted>", line,
        )
        line = re.sub(r"[A-Za-z0-9_+/=-]{48,}", "<redacted>", line).strip()
        if line and line not in lines:
            lines.append(line[:400])
    if len(lines) > 12:
        lines = [*lines[:6], "...", *lines[-6:]]
    return "\n".join(lines)


def failure_reason(error, fallback):
    # Only pass known categories and numeric codes to the UI. Raw errors can contain signed URLs.
    if fallback == "check_failed":
        if "进房失败" in str(error):
            return "room_entry_failed", ""
        if "正在直播，但未返回可用直播流" in str(error):
            return "stream_unavailable", ""
        # Streamget wraps httpx errors with "raise ... from None".
        if isinstance(error, RuntimeError):
            error = error.__cause__ or error.__context__ or error
        status = getattr(getattr(error, "response", None), "status_code", None)
        if isinstance(status, int) and 400 <= status < 600:
            return "http", str(status)
    message = str(error).lower()
    if getattr(error, "winerror", None) in (3, 15, 21, 53, 67):
        return "directory", ""
    if isinstance(error, PermissionError) or "permission denied" in message:
        return "permission", ""
    if "no space left" in message or getattr(error, "errno", None) == 28:
        return "disk", ""
    if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower() or "timed out" in message:
        return "timeout", ""
    if match := re.search(r"(?:http(?: error)?|server returned)\s+([45]\d\d)\b", message):
        return "http", match[1]
    if (
        "connection reset" in message
        or "connection refused" in message
        or isinstance(error, ConnectionError)
        or type(error).__name__ in ("ConnectError", "ReadError", "RemoteProtocolError")
    ):
        return "connection", ""
    if "invalid data found" in message:
        return "invalid_stream", ""
    if isinstance(error, Exception):
        return fallback, type(error).__name__
    return fallback, ""


class RecordingLog:
    def __init__(self):
        self._entries = deque(maxlen=1000)
        self._broadcasts = WeakKeyDictionary()
        self._lock = RLock()
        self.revision = 0
        self.storage_error = None

    def snapshot(self, errors_only):
        with self._lock:
            return self.revision, [entry for entry in self._entries if not errors_only or entry.is_error]

    def reset(self, rec):
        with self._lock:
            self._broadcasts.pop(rec, None)
            rec.last_failure = None

    def add(self, rec, event, reason="", detail="", additional=(), *, elapsed=0):
        with self._lock:
            state = self._broadcasts.setdefault(rec, Broadcast())
            state.seconds += max(0, elapsed)
            if event == "live":
                if state.live:
                    return
                state.live = True
                state.seconds = rec.cumulative_duration.total_seconds()
                state.started = state.seconds > 0
            elif event == "offline":
                if not state.live:
                    state.last = ()
                    return
            elif event == "started":
                if state.started:
                    event = "resumed"
                state.started = True

            signature = event, reason, detail, additional
            seconds = int(state.seconds) if state.started and event not in ("live", "started") else None
            entry = LogEntry(
                datetime.now(), rec.platform or rec.platform_key or "", rec.streamer_name or "",
                event, reason, detail, seconds, additional,
            )
            if entry.is_error and reason not in ("conversion_failed", "merge_failed"):
                rec.last_failure = entry
            if state.last == signature:
                return
            state.last = signature
            self._entries.appendleft(entry)
            self.revision += 1
            if event == "offline":
                self._broadcasts.pop(rec)

    def checked(self, rec, failure=None):
        status = rec.status_info
        if status == RecordingStatus.NOT_RECORDING_SPACE and self.storage_error:
            self.add(rec, "error", self.storage_error)
        elif status == RecordingStatus.RECORDING_ERROR and failure:
            self.add(rec, *failure)
        elif status in (RecordingStatus.STRATEGY_PAUSED, RecordingStatus.STRATEGY_COMPLETE):
            self.add(rec, "paused" if status == RecordingStatus.STRATEGY_PAUSED else "complete", status)
        elif status in (
            RecordingStatus.KUAISHOU_LOGIN_REQUIRED,
            RecordingStatus.KUAISHOU_CDP_LOGIN,
            RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED,
            RecordingStatus.KUAISHOU_TIMEOUT,
            RecordingStatus.KUAISHOU_RATE_LIMITED,
            RecordingStatus.KUAISHOU_LIVE_WAIT,
            RecordingStatus.LIVE_STATUS_CHECK_ERROR,
        ):
            if status == RecordingStatus.KUAISHOU_LIVE_WAIT:
                self.add(rec, "live")
            if failure:
                self.add(rec, *failure)
            else:
                self.add(rec, "check_error", status)
        elif status in (RecordingStatus.LIVE_BROADCASTING, RecordingStatus.PREPARING_RECORDING):
            with self._lock:
                state = self._broadcasts.get(rec)
                if state and state.last and state.last[0] == "check_error":
                    state.last = ()
