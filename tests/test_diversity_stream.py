from __future__ import annotations

import io
import struct
from unittest import TestCase

from hdradio_cast.diversity_stream import (
    DiversityAudioFrame,
    DiversityService,
    DiversityStreamError,
    iter_diversity_records,
)


def _audio(track: int, start: int, samples: list[int]) -> bytes:
    assert len(samples) % 2 == 0
    frames = len(samples) // 2
    return (
        b"HDD1"
        + bytes((1, track))
        + frames.to_bytes(2, "big")
        + start.to_bytes(8, "big")
        + struct.pack(f"<{len(samples)}h", *samples)
    )


def _service(blend: int, gain: int, latency: int, delay: int) -> bytes:
    return b"HDD1" + bytes((2, blend, gain & 0xFF, latency)) + delay.to_bytes(8, "big")


class DiversityStreamTests(TestCase):
    def test_parses_service_and_timed_audio(self) -> None:
        records = list(
            iter_diversity_records(
                io.BytesIO(
                    _service(2, -3, 8, 196_608)
                    + _audio(0, 100, [1, 1, 2, 2])
                    + _audio(1, 196_708, [3, 3, 4, 4])
                )
            )
        )
        self.assertEqual(records[0], DiversityService(2, -3, 8, 196_608))
        self.assertEqual(
            records[1], DiversityAudioFrame(0, 100, b"\x01\0\x01\0\x02\0\x02\0")
        )
        self.assertEqual(records[2].start_sample, 196_708)

    def test_rejects_overlap_and_truncation(self) -> None:
        with self.assertRaisesRegex(DiversityStreamError, "overlaps"):
            list(
                iter_diversity_records(
                    io.BytesIO(_audio(0, 10, [1, 1, 2, 2]) + _audio(0, 11, [3, 3]))
                )
            )
        with self.assertRaisesRegex(DiversityStreamError, "truncated"):
            list(iter_diversity_records(io.BytesIO(_audio(0, 0, [1, 1])[:-1])))

    def test_rejects_wrong_protocol(self) -> None:
        with self.assertRaisesRegex(DiversityStreamError, "HDD1"):
            list(iter_diversity_records(io.BytesIO(b"HAP1" + b"\0" * 12)))
