"""Pre-AAC waveform measurement for FM analog/HD1 diversity alignment."""

from __future__ import annotations

import math
import statistics
import sys
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .diversity_stream import SAMPLE_RATE

_SHORT_FILTER = 9
_LONG_FILTER = 147
_COARSE_BLOCK = 441  # 10 ms / 100 Hz feature rate
_MEDIUM_BLOCK = 21  # 2.1 kHz waveform rate
_FINE_WINDOW = SAMPLE_RATE * 2
_MAX_FINE_WINDOWS = 5


@dataclass(frozen=True, slots=True)
class DiversityMeasurement:
    status: str
    raw_delay_samples: float | None
    calibration_samples: float
    corrected_delay_samples: float | None
    peak_correlation: float | None
    confidence: float
    valid_windows: int
    total_windows: int
    minimum_delay_samples: int | None
    maximum_delay_samples: int | None
    polarity_inverted: bool | None
    coarse_peak_correlation: float | None
    coarse_peak_margin: float | None
    reason: str | None

    @classmethod
    def inconclusive(
        cls, reason: str, calibration_samples: float = 0.0
    ) -> "DiversityMeasurement":
        """Build a result that cannot safely be classified pass or fail."""
        return cls(
            "inconclusive",
            None,
            calibration_samples,
            None,
            None,
            0.0,
            0,
            0,
            None,
            None,
            None,
            None,
            None,
            reason,
        )

    def as_dict(self, *, tolerance_samples: float) -> dict[str, object]:
        corrected = self.corrected_delay_samples
        if corrected is None:
            direction = "unknown"
            delay_us = None
            recommendation = None
        else:
            if abs(corrected) < 0.05:
                direction = "aligned"
            elif corrected > 0:
                direction = "analog_lags_hd1"
            else:
                direction = "analog_leads_hd1"
            delay_us = corrected * 1_000_000 / SAMPLE_RATE
            recommendation = -corrected
        return {
            "status": self.status,
            "sample_rate_hz": SAMPLE_RATE,
            "tolerance_samples": tolerance_samples,
            "raw_delay_samples": self.raw_delay_samples,
            "calibration_samples": self.calibration_samples,
            "corrected_delay_samples": corrected,
            "corrected_delay_microseconds": delay_us,
            "direction": direction,
            "recommended_analog_delay_change_samples": recommendation,
            "peak_correlation": self.peak_correlation,
            "confidence": self.confidence,
            "valid_windows": self.valid_windows,
            "total_windows": self.total_windows,
            "minimum_delay_samples": self.minimum_delay_samples,
            "maximum_delay_samples": self.maximum_delay_samples,
            "polarity_inverted": self.polarity_inverted,
            "coarse_peak_correlation": self.coarse_peak_correlation,
            "coarse_peak_margin": self.coarse_peak_margin,
            "reason": self.reason,
        }


def _read_mono(path: str | Path) -> array:
    raw = array("h")
    with Path(path).open("rb") as source:
        raw.fromfile(source, Path(path).stat().st_size // raw.itemsize)
    if sys.byteorder != "little":
        raw.byteswap()
    if len(raw) % 2:
        raise ValueError(f"unaligned stereo PCM file: {path}")
    mono = array("f")
    mono.extend((raw[index] + raw[index + 1]) * 0.5 for index in range(0, len(raw), 2))
    return mono


def _band_limit(samples: Sequence[float]) -> array:
    """Apply identical speech-band conditioning without external libraries."""
    output = array("f")
    short_sum = 0.0
    long_sum = 0.0
    for index, value in enumerate(samples):
        short_sum += value
        long_sum += value
        if index >= _SHORT_FILTER:
            short_sum -= samples[index - _SHORT_FILTER]
        if index >= _LONG_FILTER:
            long_sum -= samples[index - _LONG_FILTER]
        short_count = min(index + 1, _SHORT_FILTER)
        long_count = min(index + 1, _LONG_FILTER)
        output.append(short_sum / short_count - long_sum / long_count)
    return output


def _block_features(samples: Sequence[float], size: int, *, energy: bool) -> array:
    output = array("f")
    for start in range(0, len(samples) - size + 1, size):
        block = samples[start : start + size]
        if energy:
            value = math.sqrt(sum(sample * sample for sample in block) / size)
        else:
            value = sum(block) / size
        output.append(value)
    if output:
        mean = sum(output) / len(output)
        for index in range(len(output)):
            output[index] -= mean
    return output


def _correlation(
    analog: Sequence[float],
    hd1: Sequence[float],
    delay: int,
    start: int = 0,
    end: int | None = None,
) -> float | None:
    """Return Pearson r; positive delay means analog content occurs later."""
    if end is None:
        end = min(len(analog), len(hd1))
    analog_start = max(start, delay)
    analog_end = min(end, len(analog), len(hd1) + delay)
    if delay < 0:
        analog_start = max(analog_start, 0)
        analog_end = min(analog_end, len(hd1) + delay)
    count = analog_end - analog_start
    if count < 32:
        return None

    sum_a = sum_b = sum_aa = sum_bb = product = 0.0
    for analog_index in range(analog_start, analog_end):
        hd_index = analog_index - delay
        a = analog[analog_index]
        b = hd1[hd_index]
        sum_a += a
        sum_b += b
        sum_aa += a * a
        sum_bb += b * b
        product += a * b
    covariance = product - sum_a * sum_b / count
    energy_a = sum_aa - sum_a * sum_a / count
    energy_b = sum_bb - sum_b * sum_b / count
    denominator = math.sqrt(max(0.0, energy_a) * max(0.0, energy_b))
    if denominator <= 1e-12:
        return None
    return covariance / denominator


def _best_delay(
    analog: Sequence[float],
    hd1: Sequence[float],
    delays: range,
    *,
    start: int = 0,
    end: int | None = None,
) -> tuple[int, float, list[tuple[int, float]]] | None:
    scores: list[tuple[int, float]] = []
    for delay in delays:
        score = _correlation(analog, hd1, delay, start, end)
        if score is not None:
            scores.append((delay, score))
    if not scores:
        return None
    delay, score = max(scores, key=lambda item: abs(item[1]))
    return delay, score, scores


def measure_aligned_pcm(
    analog_path: str | Path,
    hd1_path: str | Path,
    *,
    tolerance_samples: float = 3.0,
    calibration_samples: float = 0.0,
    max_offset_seconds: float = 12.0,
    minimum_correlation: float = 0.20,
) -> DiversityMeasurement:
    """Measure residual content offset between common-timeline stereo tracks."""
    analog = _band_limit(_read_mono(analog_path))
    hd1 = _band_limit(_read_mono(hd1_path))
    common_length = min(len(analog), len(hd1))
    if common_length < SAMPLE_RATE * 3:
        return DiversityMeasurement.inconclusive(
            "at least three seconds of overlapping analog and HD1 audio are required",
            calibration_samples,
        )
    del analog[common_length:]
    del hd1[common_length:]

    coarse_analog = _block_features(analog, _COARSE_BLOCK, energy=True)
    coarse_hd1 = _block_features(hd1, _COARSE_BLOCK, energy=True)
    coarse_limit = min(
        int(max_offset_seconds * SAMPLE_RATE / _COARSE_BLOCK),
        max(0, len(coarse_analog) - 32),
    )
    coarse = _best_delay(
        coarse_analog,
        coarse_hd1,
        range(-coarse_limit, coarse_limit + 1),
    )
    if coarse is None:
        return DiversityMeasurement.inconclusive(
            "audio is silent or lacks measurable activity", calibration_samples
        )
    coarse_delay, coarse_score, coarse_scores = coarse
    guard = max(2, int(0.25 * SAMPLE_RATE / _COARSE_BLOCK))
    alternatives = [
        abs(score)
        for delay, score in coarse_scores
        if abs(delay - coarse_delay) > guard
    ]
    runner_up = max(alternatives, default=0.0)
    coarse_margin = abs(coarse_score) - runner_up

    medium_analog = _block_features(analog, _MEDIUM_BLOCK, energy=False)
    medium_hd1 = _block_features(hd1, _MEDIUM_BLOCK, energy=False)
    medium_center = round(coarse_delay * _COARSE_BLOCK / _MEDIUM_BLOCK)
    medium = _best_delay(
        medium_analog,
        medium_hd1,
        range(medium_center - 16, medium_center + 17),
    )
    if medium is None:
        return DiversityMeasurement.inconclusive(
            "waveform refinement had no usable audio", calibration_samples
        )
    medium_delay, _, _ = medium
    fine_center = medium_delay * _MEDIUM_BLOCK

    window_candidates: list[tuple[float, int, int]] = []
    fine_guard = abs(fine_center) + 64
    usable_start = max(
        _LONG_FILTER * 2,
        fine_guard if fine_center > 0 else _LONG_FILTER * 2,
    )
    usable_end = common_length - (fine_guard if fine_center < 0 else 0)
    for start in range(usable_start, usable_end - _FINE_WINDOW + 1, _FINE_WINDOW):
        end = start + _FINE_WINDOW
        energy = sum(analog[index] * analog[index] for index in range(start, end))
        energy += sum(hd1[index] * hd1[index] for index in range(start, end))
        window_candidates.append((energy, start, end))
    selected = sorted(window_candidates, reverse=True)[:_MAX_FINE_WINDOWS]
    if not selected:
        return DiversityMeasurement.inconclusive(
            "no complete analysis windows remain", calibration_samples
        )

    window_results: list[tuple[int, float, int, int]] = []
    for _, start, end in selected:
        best = _best_delay(
            analog,
            hd1,
            range(fine_center - 32, fine_center + 33),
            start=start,
            end=end,
        )
        if best is not None and abs(best[1]) >= minimum_correlation:
            window_results.append((best[0], best[1], start, end))
    if len(window_results) < min(3, len(selected)):
        return DiversityMeasurement.inconclusive(
            "analog and HD1 content did not correlate confidently",
            calibration_samples,
        )

    integer_delays = [result[0] for result in window_results]
    integer_peak = round(statistics.median(integer_delays))
    combined_scores: dict[int, float] = {}
    for delay in (integer_peak - 1, integer_peak, integer_peak + 1):
        values = [
            _correlation(analog, hd1, delay, start, end)
            for _, _, start, end in window_results
        ]
        usable = [abs(value) for value in values if value is not None]
        combined_scores[delay] = statistics.median(usable) if usable else 0.0
    left = combined_scores[integer_peak - 1]
    center = combined_scores[integer_peak]
    right = combined_scores[integer_peak + 1]
    curvature = left - 2.0 * center + right
    fraction = 0.0
    if curvature < -1e-9:
        fraction = max(-1.0, min(1.0, 0.5 * (left - right) / curvature))
    raw_delay = integer_peak + fraction
    corrected = raw_delay - calibration_samples
    peak_correlation = statistics.median(abs(result[1]) for result in window_results)
    signed_correlation = statistics.median(result[1] for result in window_results)
    jitter = max(integer_delays) - min(integer_delays)
    confidence = min(
        1.0,
        peak_correlation * 0.75 + max(0.0, min(0.25, coarse_margin)),
    )
    status = "pass" if abs(corrected) <= tolerance_samples else "fail"
    reason = None
    if coarse_margin < 0.01 and peak_correlation < 0.5:
        status = "inconclusive"
        reason = "correlation peak is ambiguous or strongly periodic"
    elif jitter > 6:
        status = "inconclusive"
        reason = "measured delay is unstable across analysis windows"

    return DiversityMeasurement(
        status,
        raw_delay,
        calibration_samples,
        corrected,
        peak_correlation,
        confidence,
        len(window_results),
        len(selected),
        min(integer_delays),
        max(integer_delays),
        signed_correlation < 0,
        abs(coarse_score),
        coarse_margin,
        reason,
    )


__all__ = ["DiversityMeasurement", "measure_aligned_pcm"]
