"""Timestamped analog-FM/HD1 PCM framing emitted by the patched decoder."""

from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO, Iterator

MAGIC = b"HDD1"
HEADER_SIZE = 16
RECORD_AUDIO = 1
RECORD_SERVICE = 2
TRACK_ANALOG = 0
TRACK_HD1 = 1
SAMPLE_RATE = 44_100


class DiversityStreamError(ValueError):
    """The decoder's diversity-monitor stream is malformed or unsupported."""


@dataclass(frozen=True, slots=True)
class DiversityAudioFrame:
    track: int
    start_sample: int
    pcm: bytes

    @property
    def frame_count(self) -> int:
        return len(self.pcm) // 4

    @property
    def end_sample(self) -> int:
        return self.start_sample + self.frame_count


@dataclass(frozen=True, slots=True)
class DiversityService:
    blend_control: int
    digital_gain_db: int
    latency_frames: int
    common_delay_samples: int


DiversityRecord = DiversityAudioFrame | DiversityService


def _read_exact(
    source: BinaryIO, size: int, *, clean_eof: bool = False
) -> bytes | None:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = source.read(size - received)
        if not chunk:
            if clean_eof and received == 0:
                return None
            raise DiversityStreamError(
                f"truncated HDD1 record: expected {size} bytes, received {received}"
            )
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def iter_diversity_records(source: BinaryIO) -> Iterator[DiversityRecord]:
    """Yield strictly validated records while preserving their shared timeline."""
    track_ends: dict[int, int] = {}
    while True:
        header = _read_exact(source, HEADER_SIZE, clean_eof=True)
        if header is None:
            return
        if header[:4] != MAGIC:
            raise DiversityStreamError(
                "nrsc5 does not provide the HDD1 diversity protocol; install "
                "the current hdradio-cast nrsc5 patch"
            )

        record_type = header[4]
        value = header[5]
        timeline_value = int.from_bytes(header[8:16], "big")
        if record_type == RECORD_AUDIO:
            if value not in {TRACK_ANALOG, TRACK_HD1}:
                raise DiversityStreamError(f"invalid HDD1 audio track {value}")
            frame_count = int.from_bytes(header[6:8], "big")
            if frame_count == 0:
                raise DiversityStreamError("HDD1 audio record cannot be empty")
            previous_end = track_ends.get(value)
            if previous_end is not None and timeline_value < previous_end:
                raise DiversityStreamError(
                    f"HDD1 track {value} overlaps or moves backward at sample "
                    f"{timeline_value} (previous end {previous_end})"
                )
            payload = _read_exact(source, frame_count * 4)
            assert payload is not None
            frame = DiversityAudioFrame(value, timeline_value, payload)
            track_ends[value] = frame.end_sample
            yield frame
        elif record_type == RECORD_SERVICE:
            if value > 3:
                raise DiversityStreamError(f"invalid HDD1 blend-control value {value}")
            gain = int.from_bytes(header[6:7], "big", signed=True)
            latency = header[7]
            if timeline_value % 2048:
                raise DiversityStreamError(
                    "HDD1 common delay is not an integral audio-frame period"
                )
            yield DiversityService(value, gain, latency, timeline_value)
        else:
            raise DiversityStreamError(f"unknown HDD1 record type {record_type}")


__all__ = [
    "DiversityAudioFrame",
    "DiversityRecord",
    "DiversityService",
    "DiversityStreamError",
    "HEADER_SIZE",
    "MAGIC",
    "SAMPLE_RATE",
    "TRACK_ANALOG",
    "TRACK_HD1",
    "iter_diversity_records",
]
