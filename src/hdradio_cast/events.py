"""Parse nrsc5's diagnostic stream into stable JSON Lines events."""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

_CLOCK_PREFIX = re.compile(r"^\d{2}:\d{2}:\d{2}\s+")
_MER = re.compile(
    r"^MER: (?P<lower>-?[\d.]+) dB \(lower\), "
    r"(?P<upper>-?[\d.]+) dB \(upper\)$"
)
_BER = re.compile(
    r"^BER: (?P<current>[\d.]+), avg: (?P<average>[\d.]+), "
    r"min: (?P<minimum>[\d.]+), max: (?P<maximum>[\d.]+)$"
)
_FREQUENCY_OFFSET = re.compile(r"^Frequency offset: (?P<hz>-?[\d.]+) Hz$")
_AUDIO_RATE = re.compile(r"^Audio bit rate: (?P<kbps>[\d.]+) kbps$")
_CRC = re.compile(r"^Audio packet CRC mismatches: (?P<count>\d+)$")
_LOCATION = re.compile(
    r"^Station location: (?P<latitude>-?[\d.]+), "
    r"(?P<longitude>-?[\d.]+), (?P<altitude>-?\d+)m$"
)
_SIG_SERVICE = re.compile(
    r"^SIG Service: type=(?P<service_type>\w+) "
    r"number=(?P<number>\d+) name=(?P<name>.*)$"
)

_TEXT_FIELDS = {
    "Station name": "station_name",
    "Slogan": "station_slogan",
    "Message": "station_message",
    "Title": "title",
    "Artist": "artist",
    "Album": "album",
    "Genre": "genre",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def parse_nrsc5_line(line: str) -> dict[str, Any]:
    """Turn one upstream log line into a versioned event dictionary."""
    message = _CLOCK_PREFIX.sub("", line.strip())
    event: dict[str, Any] = {
        "schema": "org.hdradio-cast.event.v1",
        "timestamp": _utc_now(),
        "source": "nrsc5",
        "event": "log",
        "message": message,
    }

    if message == "Synchronized":
        event["event"] = "sync"
        return event
    if message == "Lost synchronization":
        event["event"] = "lost_sync"
        return event

    for pattern, name, converters in (
        (_MER, "mer", {"lower": float, "upper": float}),
        (
            _BER,
            "ber",
            {
                "current": float,
                "average": float,
                "minimum": float,
                "maximum": float,
            },
        ),
        (_FREQUENCY_OFFSET, "frequency_offset", {"hz": float}),
        (_AUDIO_RATE, "audio_bitrate", {"kbps": float}),
        (_CRC, "audio_crc_errors", {"count": int}),
        (
            _LOCATION,
            "station_location",
            {"latitude": float, "longitude": float, "altitude": int},
        ),
        (
            _SIG_SERVICE,
            "sig_service",
            {"service_type": str, "number": int, "name": str},
        ),
    ):
        match = pattern.match(message)
        if match:
            event["event"] = name
            for field, converter in converters.items():
                value = converter(match.group(field))
                suffix = {
                    ("mer", "lower"): "_db",
                    ("mer", "upper"): "_db",
                    ("station_location", "altitude"): "_m",
                }.get((name, field), "")
                event[f"{field}{suffix}"] = value
            return event

    for prefix, name in _TEXT_FIELDS.items():
        marker = f"{prefix}:"
        if message == marker or message.startswith(f"{marker} "):
            event["event"] = name
            event["value"] = message[len(marker) :].lstrip()
            return event

    if message.startswith("LOT file: "):
        event["event"] = "lot_file"
    elif message.startswith("Alert: "):
        event["event"] = "emergency_alert"
    elif message == "Alert ended":
        event["event"] = "emergency_alert_ended"
    elif message.startswith("Audio program "):
        event["event"] = "audio_program"
    elif message.startswith("Audio service "):
        event["event"] = "audio_service"
    elif message.startswith("Country: "):
        event["event"] = "station_id"
    return event


class EventSink:
    """Thread-safe JSONL writer for decoder and pipeline diagnostics."""

    def __init__(self, path: str | None, *, overwrite: bool = False):
        self.path = Path(path).expanduser() if path else None
        self.overwrite = overwrite
        self._handle: IO[str] | None = None
        self._lock = threading.Lock()
        self.error: OSError | None = None
        self._error_reported = False
        self._last_timestamp = ""
        self._sequence = 0

    def __enter__(self) -> "EventSink":
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open(
                "w" if self.overwrite else "x", encoding="utf-8"
            )
        return self

    def write_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            if self._handle is None:
                return
            record = dict(event)
            timestamp = _utc_now()
            if timestamp < self._last_timestamp:
                timestamp = self._last_timestamp
            self._last_timestamp = timestamp
            record["timestamp"] = timestamp
            record["sequence"] = self._sequence
            self._sequence += 1
            try:
                json.dump(record, self._handle, ensure_ascii=False, sort_keys=True)
                self._handle.write("\n")
                self._handle.flush()
            except OSError as exc:
                self.error = exc
                try:
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None

    def take_error_notice(self) -> OSError | None:
        """Return a new write failure once, for a non-deadlocking warning."""
        with self._lock:
            if self.error is None or self._error_reported:
                return None
            self._error_reported = True
            return self.error

    def write_tool_line(self, source: str, line: str) -> None:
        if source == "nrsc5":
            event = parse_nrsc5_line(line)
        else:
            event = {
                "schema": "org.hdradio-cast.event.v1",
                "timestamp": _utc_now(),
                "source": source,
                "event": "log",
                "message": line.strip(),
            }
        self.write_event(event)

    def __exit__(self, *_: object) -> None:
        with self._lock:
            if self._handle is None:
                return
            try:
                self._handle.close()
            except OSError as exc:
                self.error = exc
            self._handle = None
