from __future__ import annotations

import math
import random
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from hdradio_cast.diversity import measure_aligned_pcm


def _fixture(length: int, delay: int, *, inverted: bool = False) -> tuple[bytes, bytes]:
    rng = random.Random(20260803)
    source: list[int] = []
    state = 0.0
    for index in range(length):
        excitation = rng.uniform(-1.0, 1.0)
        state = 0.94 * state + 0.06 * excitation
        value = (
            state
            + 0.04 * math.sin(2 * math.pi * 733 * index / 44_100)
            + 0.03 * math.sin(2 * math.pi * 1_237 * index / 44_100)
        )
        source.append(max(-20_000, min(20_000, round(value * 30_000))))
    hd1 = source
    if delay >= 0:
        analog = [0] * delay + source[: length - delay]
    else:
        advance = -delay
        analog = source[advance:] + [0] * advance
    if inverted:
        analog = [-value for value in analog]

    def stereo(values: list[int]) -> bytes:
        return b"".join(struct.pack("<hh", value, value) for value in values)

    return stereo(analog), stereo(hd1)


class DiversityMeasurementTests(TestCase):
    def test_measures_sample_delay_and_polarity(self) -> None:
        analog, hd1 = _fixture(44_100 * 7, 17, inverted=True)
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            analog_path = directory / "analog.raw"
            hd1_path = directory / "hd1.raw"
            analog_path.write_bytes(analog)
            hd1_path.write_bytes(hd1)
            result = measure_aligned_pcm(
                analog_path,
                hd1_path,
                max_offset_seconds=0.25,
                tolerance_samples=3,
            )
        self.assertEqual(result.status, "fail")
        self.assertAlmostEqual(result.raw_delay_samples or 0, 17, delta=0.6)
        self.assertTrue(result.polarity_inverted)
        self.assertGreater(result.peak_correlation or 0, 0.9)

    def test_pass_boundary_and_calibration(self) -> None:
        analog, hd1 = _fixture(44_100 * 7, 8)
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            analog_path = directory / "analog.raw"
            hd1_path = directory / "hd1.raw"
            analog_path.write_bytes(analog)
            hd1_path.write_bytes(hd1)
            result = measure_aligned_pcm(
                analog_path,
                hd1_path,
                max_offset_seconds=0.25,
                tolerance_samples=3,
                calibration_samples=6,
            )
        self.assertEqual(result.status, "pass")
        self.assertAlmostEqual(result.corrected_delay_samples or 0, 2, delta=0.6)

    def test_silence_is_inconclusive(self) -> None:
        silence = b"\0" * (44_100 * 4 * 4)
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            analog_path = directory / "analog.raw"
            hd1_path = directory / "hd1.raw"
            analog_path.write_bytes(silence)
            hd1_path.write_bytes(silence)
            result = measure_aligned_pcm(
                analog_path,
                hd1_path,
                max_offset_seconds=0.25,
            )
        self.assertEqual(result.status, "inconclusive")
