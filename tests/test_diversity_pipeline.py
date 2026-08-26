from __future__ import annotations

import io
import json
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from hdradio_cast.diversity_pipeline import run_diversity
from hdradio_cast.models import DiversityConfig


def _fake_diversity_decoder(
    path: Path,
    *,
    blend_control: int = 2,
    emit_service: bool = True,
    analog_gap: bool = False,
) -> None:
    script = textwrap.dedent(f"""\
        #!{sys.executable}
        import math
        import struct
        import sys

        if "--hdradio-cast-diversity-protocol" in sys.argv:
            print("HDD1")
            raise SystemExit

        rate = 44100
        length = rate * 7
        delay = 2
        state = 1
        smooth = 0.0
        source = []
        for index in range(length):
            state = (1103515245 * state + 12345) & 0x7fffffff
            excitation = (state / 0x7fffffff) * 2.0 - 1.0
            smooth = 0.94 * smooth + 0.06 * excitation
            value = smooth + 0.04 * math.sin(2 * math.pi * 971 * index / rate)
            source.append(max(-20000, min(20000, round(value * 28000))))
        analog = [0] * delay + source[:-delay]
        output = sys.stdout.buffer
        if {emit_service!r}:
            output.write(
                b"HDD1"
                + bytes((2, {blend_control}, 0, 8))
                + (0).to_bytes(8, "big")
            )
        for start in range(0, length, 2048):
            count = min(2048, length - start)
            for track, samples in ((0, analog), (1, source)):
                if {analog_gap!r} and track == 0 and start == 2048:
                    continue
                output.write(
                    b"HDD1"
                    + bytes((1, track))
                    + count.to_bytes(2, "big")
                    + start.to_bytes(8, "big")
                )
                payload = bytearray()
                for value in samples[start : start + count]:
                    payload.extend(struct.pack("<hh", value, value))
                output.write(payload)
        output.flush()
        print(
            "12:00:00 Audio service 0: public, type: Other, codec: 0, "
            "blend: 2, gain: 0 dB, delay: 0, latency: 8",
            file=sys.stderr,
        )
        """)
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class DiversityPipelineTests(TestCase):
    def test_builds_two_track_transport_and_pass_report(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "fake-nrsc5"
            transport = directory / "diversity.ts"
            report = directory / "diversity.json"
            events = directory / "diversity.events.jsonl"
            _fake_diversity_decoder(decoder)
            result = run_diversity(
                DiversityConfig(
                    89.1,
                    output=str(transport),
                    report=str(report),
                    metadata_jsonl=str(events),
                    duration=20,
                    max_offset_seconds=0.25,
                    nrsc5_binary=str(decoder),
                    ffmpeg_binary=shutil.which("ffmpeg") or "ffmpeg",
                    show_events=False,
                ),
                stderr=io.StringIO(),
            )
            self.assertEqual(result, 0)
            self.assertTrue(events.is_file())
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["measurement"]["status"], "pass")
            self.assertAlmostEqual(
                payload["measurement"]["corrected_delay_samples"],
                2,
                delta=0.6,
            )

            probe = subprocess.run(
                [
                    shutil.which("ffprobe") or "ffprobe",
                    "-v",
                    "error",
                    "-show_programs",
                    "-of",
                    "json",
                    str(transport),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            programs = json.loads(probe.stdout)["programs"]
            self.assertEqual(len(programs), 1)
            self.assertEqual(programs[0]["nb_streams"], 2)
            self.assertEqual(
                [stream["id"] for stream in programs[0]["streams"]],
                ["0x100", "0x101"],
            )
            self.assertEqual(
                programs[0]["tags"]["service_name"],
                "89.1 FM Diversity Monitor",
            )

    def test_disabled_blending_is_inconclusive_but_retains_evidence(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "fake-nrsc5"
            transport = directory / "diversity.ts"
            report = directory / "diversity.json"
            _fake_diversity_decoder(decoder, blend_control=0)

            result = run_diversity(
                DiversityConfig(
                    89.1,
                    output=str(transport),
                    report=str(report),
                    duration=20,
                    max_offset_seconds=0.25,
                    nrsc5_binary=str(decoder),
                    ffmpeg_binary=shutil.which("ffmpeg") or "ffmpeg",
                    show_events=False,
                ),
                stderr=io.StringIO(),
            )

            self.assertEqual(result, 3)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["measurement"]["status"], "inconclusive")
            self.assertEqual(payload["signaled_hd1"]["blend_control_name"], "disabled")
            self.assertTrue(payload["transport"]["created"])
            self.assertTrue(transport.is_file())

    def test_missing_service_is_inconclusive_without_transport(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "fake-nrsc5"
            transport = directory / "diversity.ts"
            report = directory / "diversity.json"
            _fake_diversity_decoder(decoder, emit_service=False)

            result = run_diversity(
                DiversityConfig(
                    89.1,
                    output=str(transport),
                    report=str(report),
                    duration=20,
                    nrsc5_binary=str(decoder),
                    ffmpeg_binary=shutil.which("ffmpeg") or "ffmpeg",
                    show_events=False,
                ),
                stderr=io.StringIO(),
            )

            self.assertEqual(result, 3)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["measurement"]["status"], "inconclusive")
            self.assertIn("audio-service metadata", payload["measurement"]["reason"])
            self.assertFalse(payload["transport"]["created"])
            self.assertFalse(transport.exists())

    def test_audio_timeline_gap_is_inconclusive(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "fake-nrsc5"
            transport = directory / "diversity.ts"
            report = directory / "diversity.json"
            _fake_diversity_decoder(decoder, analog_gap=True)

            result = run_diversity(
                DiversityConfig(
                    89.1,
                    output=str(transport),
                    report=str(report),
                    duration=20,
                    max_offset_seconds=0.25,
                    nrsc5_binary=str(decoder),
                    ffmpeg_binary=shutil.which("ffmpeg") or "ffmpeg",
                    show_events=False,
                ),
                stderr=io.StringIO(),
            )

            self.assertEqual(result, 3)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(payload["measurement"]["status"], "inconclusive")
            self.assertEqual(payload["capture"]["analog_discontinuities"], 1)
            self.assertEqual(payload["capture"]["analog_gap_samples"], 2048)
