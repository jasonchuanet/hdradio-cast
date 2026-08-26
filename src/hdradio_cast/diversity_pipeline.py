"""Lifecycle, transport assembly, and reporting for diversity verification."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO, BinaryIO

from .commands import (
    build_diversity_ffmpeg_command,
    build_nrsc5_diversity_command,
)
from .diversity import DiversityMeasurement, measure_aligned_pcm
from .diversity_stream import (
    MAGIC,
    SAMPLE_RATE,
    TRACK_ANALOG,
    TRACK_HD1,
    DiversityAudioFrame,
    DiversityService,
    iter_diversity_records,
)
from .errors import DependencyError, PipelineError
from .events import EventSink
from .models import DiversityConfig, expand_local_path
from .pipeline import (
    _StopOutcome,
    _TextReader,
    _drain_lines,
    _terminate,
    require_binary,
)


class _TrackSpool:
    def __init__(self, path: Path):
        self.path = path
        self.handle = path.open("w+b")
        self.first_sample: int | None = None
        self.end_sample: int | None = None
        self.records = 0
        self.gaps: list[tuple[int, int]] = []

    def write(self, frame: DiversityAudioFrame) -> None:
        if self.first_sample is None:
            self.first_sample = frame.start_sample
        if self.end_sample is not None and frame.start_sample > self.end_sample:
            self.gaps.append((self.end_sample, frame.start_sample))
        self.handle.seek(frame.start_sample * 4)
        self.handle.write(frame.pcm)
        self.end_sample = frame.end_sample
        self.records += 1

    def close(self) -> None:
        self.handle.flush()
        self.handle.close()

    def gap_summary(self, start: int, end: int) -> tuple[int, int]:
        intervals = [
            (max(start, gap_start), min(end, gap_end))
            for gap_start, gap_end in self.gaps
            if gap_start < end and gap_end > start
        ]
        return len(intervals), sum(
            gap_end - gap_start for gap_start, gap_end in intervals
        )


class _DiversityCapture:
    def __init__(self, directory: Path):
        self.tracks = {
            TRACK_ANALOG: _TrackSpool(directory / "analog-absolute.s16le"),
            TRACK_HD1: _TrackSpool(directory / "hd1-absolute.s16le"),
        }
        self.services: list[DiversityService] = []
        self.error: BaseException | None = None

    def read(self, source: BinaryIO) -> None:
        try:
            for record in iter_diversity_records(source):
                if isinstance(record, DiversityAudioFrame):
                    self.tracks[record.track].write(record)
                else:
                    self.services.append(record)
        except BaseException as exc:
            self.error = exc
            try:
                while source.read(65536):
                    pass
            except BaseException:
                pass
        finally:
            source.close()
            for track in self.tracks.values():
                track.close()

    @property
    def stable_service(self) -> DiversityService | None:
        if not self.services:
            return None
        unique = set(self.services)
        if len(unique) != 1:
            raise PipelineError(
                "HD1 delay metadata changed during the capture; repeat after "
                "the station air chain stabilizes"
            )
        return self.services[-1]

    def align(self, directory: Path) -> tuple[Path, Path, int, int]:
        analog = self.tracks[TRACK_ANALOG]
        hd1 = self.tracks[TRACK_HD1]
        if analog.first_sample is None or analog.end_sample is None:
            raise PipelineError("nrsc5 produced no analog FM diagnostic audio")
        if hd1.first_sample is None or hd1.end_sample is None:
            raise PipelineError("nrsc5 produced no decoded HD1 diagnostic audio")
        start = max(analog.first_sample, hd1.first_sample)
        end = min(analog.end_sample, hd1.end_sample)
        if end <= start:
            raise PipelineError(
                "analog FM and delayed HD1 have no overlapping sample interval"
            )

        outputs: list[Path] = []
        byte_count = (end - start) * 4
        for name, source_path in (
            ("analog-aligned.s16le", analog.path),
            ("hd1-aligned.s16le", hd1.path),
        ):
            destination_path = directory / name
            with source_path.open("rb") as source, destination_path.open("wb") as dest:
                source.seek(start * 4)
                remaining = byte_count
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        chunk = b"\x00" * min(1024 * 1024, remaining)
                    dest.write(chunk)
                    remaining -= len(chunk)
            outputs.append(destination_path)
        return outputs[0], outputs[1], start, end

    def timeline_diagnostics(self, start: int, end: int) -> dict[str, int]:
        analog = self.tracks[TRACK_ANALOG]
        hd1 = self.tracks[TRACK_HD1]
        analog_count, analog_samples = analog.gap_summary(start, end)
        hd1_count, hd1_samples = hd1.gap_summary(start, end)
        return {
            "analog_records": analog.records,
            "hd1_records": hd1.records,
            "analog_discontinuities": analog_count,
            "hd1_discontinuities": hd1_count,
            "analog_gap_samples": analog_samples,
            "hd1_gap_samples": hd1_samples,
        }


def _require_diversity_support(path: str) -> None:
    try:
        result = subprocess.run(
            [path, "--hdradio-cast-diversity-protocol"],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DependencyError(
            f"could not query nrsc5 diversity support: {exc}"
        ) from exc
    if result.returncode != 0 or result.stdout.strip() != MAGIC:
        raise DependencyError(
            "nrsc5 lacks HDD1 diversity support; install the current "
            "hdradio-cast nrsc5 patch"
        )


def _prepare_paths(config: DiversityConfig) -> None:
    if config.iq_input not in {None, "-"}:
        iq_input = Path(expand_local_path(config.iq_input))
        if not iq_input.is_file():
            raise PipelineError(f"IQ input file not found: {iq_input}")
    for value in (
        config.output,
        config.report if config.report != "-" else None,
        config.save_iq,
        config.metadata_jsonl,
    ):
        if value:
            Path(value).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _write_report(config: DiversityConfig, report: dict[str, object]) -> None:
    if config.report == "-":
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return
    path = Path(config.report).expanduser()
    with path.open("w" if config.overwrite else "x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, sort_keys=True)
        output.write("\n")


def _report(
    config: DiversityConfig,
    measurement: DiversityMeasurement,
    service: DiversityService | None,
    *,
    start_sample: int | None,
    end_sample: int | None,
    transport_created: bool,
    timeline_diagnostics: dict[str, int] | None = None,
) -> dict[str, object]:
    overlap_seconds = (
        (end_sample - start_sample) / SAMPLE_RATE
        if start_sample is not None and end_sample is not None
        else None
    )
    blend_names = {0: "disabled", 1: "select", 2: "enabled", 3: "reserved"}
    capture: dict[str, object] = {
        "requested_duration_seconds": config.duration,
        "overlap_start_sample": start_sample,
        "overlap_end_sample": end_sample,
        "overlap_seconds": overlap_seconds,
    }
    if timeline_diagnostics:
        capture.update(timeline_diagnostics)

    result: dict[str, object] = {
        "schema": "org.hdradio-cast.diversity.v1",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "measurement_class": (
            "calibrated" if config.calibration_samples else "diagnostic_uncalibrated"
        ),
        "source": {
            "frequency_mhz": config.frequency_mhz,
            "iq_input": config.iq_input,
            "iq_format": config.iq_format,
        },
        "capture": capture,
        "signaled_hd1": {
            "blend_control": service.blend_control if service else None,
            "blend_control_name": (
                blend_names.get(service.blend_control) if service else None
            ),
            "digital_gain_db": service.digital_gain_db if service else None,
            "common_delay_samples": (service.common_delay_samples if service else None),
            "common_delay_seconds": (
                service.common_delay_samples / SAMPLE_RATE if service else None
            ),
            "codec_latency_frame_periods": (
                service.latency_frames if service else None
            ),
        },
        "measurement": measurement.as_dict(tolerance_samples=config.tolerance_samples),
        "transport": {
            "path": str(Path(config.output).expanduser().resolve()),
            "created": transport_created,
            "program_id": 1,
            "analog_pid": "0x0100",
            "hd1_pid": "0x0101",
            "analog_track": "FM Analog L+R (mono duplicated to stereo)",
            "hd1_track": "HD1",
        },
    }
    return result


def _write_inconclusive_capture_report(
    config: DiversityConfig,
    reason: str,
    *,
    service: DiversityService | None,
    stderr: IO[str],
) -> int:
    measurement = DiversityMeasurement.inconclusive(reason, config.calibration_samples)
    _write_report(
        config,
        _report(
            config,
            measurement,
            service,
            start_sample=None,
            end_sample=None,
            transport_created=False,
            timeline_diagnostics=None,
        ),
    )
    print(f"diversity verification inconclusive: {reason}", file=stderr)
    return 3


def run_diversity(
    config: DiversityConfig,
    *,
    stderr: IO[str] = sys.stderr,
) -> int:
    """Capture, align, correlate, mux, report, and return pass/fail status."""
    config.validate()
    require_binary(config.nrsc5_binary)
    require_binary(config.ffmpeg_binary)
    _require_diversity_support(config.nrsc5_binary)
    _prepare_paths(config)

    with TemporaryDirectory(prefix="hdradio-cast-diversity-") as directory_name:
        directory = Path(directory_name)
        capture = _DiversityCapture(directory)
        # Build before the decoder creates configured sidecars. Re-validating
        # overwrite protection after capture would mistake this run's own IQ or
        # metadata files for pre-existing user data.
        muxer_command = build_diversity_ffmpeg_command(
            config,
            analog_input=str(directory / "analog-aligned.s16le"),
            hd1_input=str(directory / "hd1-aligned.s16le"),
        )
        decoder_stdin: int | None = (
            None if config.iq_input == "-" else subprocess.DEVNULL
        )
        decoder = subprocess.Popen(
            build_nrsc5_diversity_command(config),
            stdin=decoder_stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
        assert decoder.stdout is not None and decoder.stderr is not None
        reader = threading.Thread(
            target=capture.read,
            args=(decoder.stdout,),
            name="hdradio-cast-diversity-reader",
            daemon=True,
        )
        decoder_tail: deque[str] = deque(maxlen=20)
        duration_stop = _StopOutcome.ALREADY_EXITED
        with EventSink(config.metadata_jsonl, overwrite=config.overwrite) as sink:
            stderr_thread = threading.Thread(
                target=_drain_lines,
                kwargs={
                    "stream": _TextReader(decoder.stderr),
                    "source": "nrsc5",
                    "sink": sink,
                    "tail": decoder_tail,
                    "relay": config.show_events,
                    "target": stderr,
                },
                daemon=True,
            )
            reader.start()
            stderr_thread.start()
            try:
                decoder.wait(timeout=config.duration)
            except subprocess.TimeoutExpired:
                duration_stop = _terminate(decoder)
            except KeyboardInterrupt:
                _terminate(decoder)
                reader.join()
                stderr_thread.join()
                return 130
            finally:
                if decoder.poll() is None:
                    _terminate(decoder)
            reader.join()
            stderr_thread.join()

        if sink.error is not None:
            raise PipelineError(f"metadata log failed: {sink.error}")
        if capture.error is not None:
            raise PipelineError(f"HDD1 diversity relay failed: {capture.error}")
        expected_duration_exit = duration_stop in {
            _StopOutcome.INTERRUPTED,
            _StopOutcome.KILLED,
        }
        if decoder.returncode not in {0, None} and not expected_duration_exit:
            detail = "\n".join(decoder_tail)
            raise PipelineError(
                f"nrsc5 exited with status {decoder.returncode}"
                + (f":\n{detail}" if detail else "")
            )

        try:
            service = capture.stable_service
        except PipelineError as exc:
            return _write_inconclusive_capture_report(
                config, str(exc), service=None, stderr=stderr
            )
        if service is None:
            return _write_inconclusive_capture_report(
                config,
                "nrsc5 did not receive HD1 audio-service metadata",
                service=None,
                stderr=stderr,
            )
        try:
            analog_path, hd1_path, start_sample, end_sample = capture.align(directory)
        except PipelineError as exc:
            return _write_inconclusive_capture_report(
                config, str(exc), service=service, stderr=stderr
            )
        measurement = measure_aligned_pcm(
            analog_path,
            hd1_path,
            tolerance_samples=config.tolerance_samples,
            calibration_samples=config.calibration_samples,
            max_offset_seconds=config.max_offset_seconds,
            minimum_correlation=config.minimum_correlation,
        )
        timeline_diagnostics = capture.timeline_diagnostics(start_sample, end_sample)
        discontinuities = (
            timeline_diagnostics["analog_discontinuities"]
            + timeline_diagnostics["hd1_discontinuities"]
        )
        if discontinuities:
            measurement = replace(
                measurement,
                status="inconclusive",
                reason=(
                    "the retained analog/HD1 timeline contains "
                    f"{discontinuities} audio "
                    + ("discontinuity" if discontinuities == 1 else "discontinuities")
                ),
            )
        if service.blend_control != 2:
            measurement = replace(
                measurement,
                status="inconclusive",
                reason=(
                    "HD1 does not signal diversity blending as enabled "
                    f"(blend control {service.blend_control})"
                ),
            )

        muxer = subprocess.run(
            muxer_command,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
        if muxer.returncode != 0:
            raise PipelineError(
                f"ffmpeg diversity mux failed with status {muxer.returncode}:\n"
                f"{muxer.stderr[-2000:]}"
            )

        report = _report(
            config,
            measurement,
            service,
            start_sample=start_sample,
            end_sample=end_sample,
            transport_created=True,
            timeline_diagnostics=timeline_diagnostics,
        )
        _write_report(config, report)
        print(
            "diversity verification "
            f"{measurement.status}: "
            + (
                measurement.reason
                if measurement.reason
                else f"residual {measurement.corrected_delay_samples:.3f} samples"
            ),
            file=stderr,
        )
        return {"pass": 0, "fail": 1, "inconclusive": 3}[measurement.status]


__all__ = ["run_diversity"]
