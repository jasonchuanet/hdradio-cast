"""Framing for all-program PCM emitted by the hdradio-cast nrsc5 patch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO, Iterator

MAGIC = b"HAP1"
HEADER_SIZE = 8
RECORD_AUDIO = 1
RECORD_MANIFEST = 2
MAX_PROGRAMS = 8


class ProgramStreamError(ValueError):
    """The decoder's tagged PCM stream is malformed or unsupported."""


@dataclass(frozen=True, slots=True)
class AudioFrame:
    program: int
    pcm: bytes


@dataclass(frozen=True, slots=True)
class ProgramManifest:
    programs: tuple[int, ...]


ProgramRecord = AudioFrame | ProgramManifest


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
            raise ProgramStreamError(
                f"truncated all-program PCM record: expected {size} bytes, "
                f"received {received}"
            )
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


def iter_program_records(source: BinaryIO) -> Iterator[ProgramRecord]:
    """Yield validated audio frames and service manifests until clean EOF."""
    while True:
        header = _read_exact(source, HEADER_SIZE, clean_eof=True)
        if header is None:
            return
        if header[:4] != MAGIC:
            raise ProgramStreamError(
                "nrsc5 does not provide the HAP1 all-program PCM protocol; "
                "install the hdradio-cast nrsc5 patch or pass --program"
            )

        record_type = header[4]
        value = header[5]
        sample_count = int.from_bytes(header[6:8], "big")
        if record_type == RECORD_AUDIO:
            if value >= MAX_PROGRAMS:
                raise ProgramStreamError(
                    f"invalid HD program {value} in all-program PCM record"
                )
            if sample_count == 0 or sample_count % 2:
                raise ProgramStreamError(
                    "all-program PCM audio must contain complete stereo samples"
                )
            payload = _read_exact(source, sample_count * 2)
            assert payload is not None
            yield AudioFrame(value, payload)
        elif record_type == RECORD_MANIFEST:
            if sample_count != 0 or value == 0:
                raise ProgramStreamError("invalid all-program PCM manifest")
            yield ProgramManifest(
                tuple(
                    program
                    for program in range(MAX_PROGRAMS)
                    if value & (1 << program)
                )
            )
        else:
            raise ProgramStreamError(
                f"unknown all-program PCM record type {record_type}"
            )


__all__ = [
    "AudioFrame",
    "MAGIC",
    "ProgramManifest",
    "ProgramStreamError",
    "iter_program_records",
]
