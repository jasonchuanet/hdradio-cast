from __future__ import annotations

import json
import math
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from hdradio_cast.analysis_transport import extract_hdc_from_mpegts
from hdradio_cast.errors import PipelineError
from hdradio_cast.models import ReceiveConfig
from hdradio_cast.pipeline import run_receive


def _fake_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import math
        import struct
        import sys
        import wave

        if "--dump-hdc" in sys.argv:
            payload = b"synthetic opaque HDC"
            frame_length = 7 + len(payload)
            header = bytearray(b"\\xFF\\xF9\\x50\\x80\\x00\\x1F\\xFC")
            header[3] = (header[3] & 0xFC) | ((frame_length >> 11) & 0x03)
            header[4] = (frame_length >> 3) & 0xFF
            header[5] = (header[5] & 0x1F) | ((frame_length & 0x07) << 5)
            with open(sys.argv[sys.argv.index("--dump-hdc") + 1], "wb") as hdc:
                hdc.write(header + payload)

        sample_rate = 44100
        frames = bytearray()
        for index in range(sample_rate):
            value = int(9000 * math.sin(2 * math.pi * 440 * index / sample_rate))
            frames.extend(struct.pack("<hh", value, value))

        print("12:00:00 Synchronized", file=sys.stderr, flush=True)
        print("12:00:00 Station name: TEST", file=sys.stderr, flush=True)
        print("12:00:00 Title: Synthetic tone", file=sys.stderr, flush=True)
        with wave.open(sys.stdout.buffer, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            output.writeframes(frames)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_multi_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import math
        import struct
        import sys

        if "--hdradio-cast-pcm-protocol" in sys.argv:
            print("HAP1")
            raise SystemExit

        sample_rate = 44100
        samples_per_frame = 2048
        output = sys.stdout.buffer
        output.write(b"HAP1" + bytes((2, 0b00000011, 0, 0)))
        for offset in range(0, sample_rate, samples_per_frame):
            frame_samples = min(samples_per_frame, sample_rate - offset)
            for program, frequency in ((0, 440), (1, 880)):
                pcm = bytearray()
                for index in range(offset, offset + frame_samples):
                    value = int(
                        9000
                        * math.sin(2 * math.pi * frequency * index / sample_rate)
                    )
                    pcm.extend(struct.pack("<hh", value, value))
                sample_count = frame_samples * 2
                output.write(
                    b"HAP1"
                    + bytes((1, program))
                    + sample_count.to_bytes(2, "big")
                    + pcm
                )
        output.flush()
        print("12:00:00 Synchronized", file=sys.stderr, flush=True)
        print("12:00:00 Station name: TEST", file=sys.stderr, flush=True)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_failing_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import struct
        import sys
        import wave

        with wave.open(sys.stdout.buffer, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(44100)
            output.writeframes(struct.pack("<hh", 0, 0) * 4410)
        print("decoder failed after valid audio", file=sys.stderr, flush=True)
        raise SystemExit(7)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_empty_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import sys
        import wave

        with wave.open(sys.stdout.buffer, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(44100)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_streaming_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import struct
        import sys
        import time

        header = (
            b"RIFF"
            + struct.pack("<I", 0xFFFFFFFF)
            + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 176400, 4, 16)
            + b"data"
            + struct.pack("<I", 0xFFFFFFFF)
        )
        output = sys.stdout.buffer
        output.write(header)
        output.flush()
        frame = struct.pack("<hh", 0, 0)
        while True:
            output.write(frame * 441)
            output.flush()
            time.sleep(0.01)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_cleanup_nrsc5(path: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import os
        import struct
        import sys
        import time
        import wave

        with wave.open(sys.stdout.buffer, "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(44100)
            output.writeframes(struct.pack("<hh", 0, 0) * 4410)
        sys.stdout.flush()
        os.close(sys.stdout.fileno())
        time.sleep(0.2)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_silent_nrsc5(path: Path, pid_file: Path) -> None:
    script = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import os
        import pathlib
        import time

        pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
        time.sleep(30)
        """
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_service_children(
    decoder_path: Path,
    muxer_path: Path,
    decoder_pid_file: Path,
    muxer_pid_file: Path,
) -> None:
    decoder = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import os
        import pathlib
        import struct
        import sys
        import time

        pathlib.Path({str(decoder_pid_file)!r}).write_text(str(os.getpid()))
        output = sys.stdout.buffer
        output.write(
            b"RIFF"
            + struct.pack("<I", 0xFFFFFFFF)
            + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 176400, 4, 16)
            + b"data"
            + struct.pack("<I", 0xFFFFFFFF)
        )
        output.flush()
        frame = struct.pack("<hh", 0, 0)
        while True:
            output.write(frame * 441)
            output.flush()
            time.sleep(0.01)
        """
    )
    muxer = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import os
        import pathlib
        import sys

        pathlib.Path({str(muxer_pid_file)!r}).write_text(str(os.getpid()))
        while sys.stdin.buffer.read(8192):
            pass
        """
    )
    decoder_path.write_text(decoder, encoding="utf-8")
    muxer_path.write_text(muxer, encoding="utf-8")
    decoder_path.chmod(decoder_path.stat().st_mode | stat.S_IXUSR)
    muxer_path.chmod(muxer_path.stat().st_mode | stat.S_IXUSR)


@skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe"),
    "ffmpeg and ffprobe are required for the media integration test",
)
class MediaPipelineTests(TestCase):
    def test_fast_replay_drains_large_discovery_backlog_before_eof(self) -> None:
        # Without a manifest, all 320 frames arrive during discovery. This
        # exceeds both the 256-frame live queue and the in-memory spool limit.
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "nrsc5"
            output = directory / "capture.ts"
            decoder.write_text(
                textwrap.dedent(f"""\
                    #!{sys.executable}
                    import sys

                    if "--hdradio-cast-pcm-protocol" in sys.argv:
                        print("HAP1")
                        raise SystemExit

                    frame = b"HAP1" + bytes((1, 0, 8, 0)) + bytes(4096)
                    for _ in range(320):
                        sys.stdout.buffer.write(frame)
                    """),
                encoding="utf-8",
            )
            decoder.chmod(decoder.stat().st_mode | stat.S_IXUSR)
            subprocess.run(
                [
                    sys.executable, "-m", "hdradio_cast", "receive",
                    "--iq-input", "-", "--iq-format", "cu8",
                    "--nrsc5-binary", str(decoder), "--output", str(output),
                ],
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=20,
            )
            # Decoded sample count must include the entire backlog. AAC adds
            # encoder priming and possibly a final padded frame.
            pcm = subprocess.check_output(
                ["ffmpeg", "-v", "error", "-i", str(output), "-f", "s16le", "-"],
                timeout=10,
            )
            self.assertGreaterEqual(len(pcm), 320 * 4096)
            self.assertLessEqual(len(pcm), 322 * 4096)

    def test_metadata_open_failure_does_not_launch_decoder(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            config = ReceiveConfig(
                89.1,
                nrsc5_binary=sys.executable,
                output=str(directory / "capture.ts"),
                metadata_jsonl=str(directory / "events.jsonl"),
            )
            with (
                patch("hdradio_cast.pipeline._require_all_program_support"),
                patch("hdradio_cast.pipeline.EventSink.__enter__", side_effect=OSError),
                patch("hdradio_cast.pipeline.subprocess.Popen") as launch,
                self.assertRaises(OSError),
            ):
                run_receive(config)
            launch.assert_not_called()

    def test_default_publishes_every_discovered_program(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            output = directory / "capture.ts"
            _fake_multi_nrsc5(fake_decoder)

            result = run_receive(
                ReceiveConfig(
                    89.1,
                    output=str(output),
                    nrsc5_binary=str(fake_decoder),
                    show_events=False,
                )
            )
            self.assertEqual(result, 0)

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_programs",
                    "-of",
                    "json",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            programs = json.loads(probe.stdout)["programs"]
            self.assertEqual(
                [program["program_id"] for program in programs], [1, 2]
            )
            self.assertEqual(
                [program["tags"]["service_name"] for program in programs],
                ["89.1 FM HD1", "89.1 FM HD2"],
            )
            self.assertTrue(
                all(program["streams"][0]["channels"] == 2 for program in programs)
            )

    def test_fake_decoder_to_playable_transport_stream(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            output = directory / "capture.ts"
            events = directory / "events.jsonl"
            _fake_nrsc5(fake_decoder)

            result = run_receive(
                ReceiveConfig(
                    99.5,
                    program=0,
                    output=str(output),
                    metadata_jsonl=str(events),
                    nrsc5_binary=str(fake_decoder),
                    show_events=False,
                )
            )
            self.assertEqual(result, 0)
            payload = output.read_bytes()
            self.assertGreater(len(payload), 188)
            self.assertEqual(len(payload) % 188, 0)
            self.assertTrue(all(payload[index] == 0x47 for index in range(0, len(payload), 188)))

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-of",
                    "json",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            streams = json.loads(probe.stdout)["streams"]
            self.assertEqual(streams[0]["codec_name"], "aac")
            self.assertEqual(streams[0]["profile"], "LC")
            self.assertEqual(streams[0]["sample_rate"], "44100")
            self.assertEqual(streams[0]["channels"], 2)

            event_records = [
                json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("sync", {record["event"] for record in event_records})
            self.assertIn("station_name", {record["event"] for record in event_records})
            self.assertIn("title", {record["event"] for record in event_records})

    def test_udp_datagrams_preserve_ts_packet_boundaries_and_mtu_cap(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            _fake_nrsc5(fake_decoder)
            receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                receiver.bind(("127.0.0.1", 0))
            except OSError as exc:
                receiver.close()
                self.skipTest(f"loopback UDP is unavailable: {exc}")
            receiver.settimeout(0.1)
            port = receiver.getsockname()[1]
            datagrams: list[bytes] = []
            done = threading.Event()

            def collect() -> None:
                while not done.is_set():
                    try:
                        datagrams.append(receiver.recv(2048))
                    except TimeoutError:
                        continue

            collector = threading.Thread(target=collect)
            collector.start()
            try:
                result = run_receive(
                    ReceiveConfig(
                        99.5,
                        program=0,
                        output=f"udp://127.0.0.1:{port}",
                        nrsc5_binary=str(fake_decoder),
                        show_events=False,
                    )
                )
            finally:
                time.sleep(0.1)
                done.set()
                collector.join(timeout=2)
                receiver.close()

            self.assertEqual(result, 0)
            self.assertTrue(datagrams)
            self.assertTrue(all(len(packet) <= 1316 for packet in datagrams))
            self.assertTrue(all(len(packet) % 188 == 0 for packet in datagrams))

    def test_hdc_is_published_as_private_mpegts_and_tee_sidecar(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            audio_output = directory / "audio.ts"
            analysis_output = directory / "analysis.ts"
            hdc_sidecar = directory / "program.hdc"
            _fake_nrsc5(fake_decoder)

            result = run_receive(
                ReceiveConfig(
                    99.5,
                    program=0,
                    output=str(audio_output),
                    analysis_output=str(analysis_output),
                    save_hdc=str(hdc_sidecar),
                    nrsc5_binary=str(fake_decoder),
                    show_events=False,
                )
            )

            self.assertEqual(result, 0)
            hdc = hdc_sidecar.read_bytes()
            transport = analysis_output.read_bytes()
            self.assertGreater(len(hdc), 7)
            self.assertEqual(len(transport) % 188, 0)
            self.assertIn(hdc, transport)
            pids = {
                ((transport[offset + 1] & 0x1F) << 8)
                | transport[offset + 2]
                for offset in range(0, len(transport), 188)
            }
            self.assertIn(0x0101, pids)

            extracted = directory / "extracted.hdc"
            with analysis_output.open("rb") as source:
                count = extract_hdc_from_mpegts(source, extracted)
            self.assertEqual(count, 1)
            self.assertEqual(extracted.read_bytes(), hdc)

    def test_duration_is_a_wall_clock_limit(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            output = directory / "capture.ts"
            _fake_streaming_nrsc5(fake_decoder)

            started = time.monotonic()
            result = run_receive(
                ReceiveConfig(
                    99.5,
                    program=0,
                    output=str(output),
                    duration=0.4,
                    nrsc5_binary=str(fake_decoder),
                    show_events=False,
                )
            )
            elapsed = time.monotonic() - started

            self.assertEqual(result, 0)
            self.assertGreaterEqual(elapsed, 0.3)
            self.assertLess(elapsed, 5)
            self.assertGreater(output.stat().st_size, 188)

    def test_early_decoder_failure_is_not_hidden_by_duration(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            _fake_failing_nrsc5(fake_decoder)

            with self.assertRaisesRegex(PipelineError, "status 7"):
                run_receive(
                    ReceiveConfig(
                        99.5,
                        program=0,
                        output=str(directory / "capture.ts"),
                        duration=5,
                        nrsc5_binary=str(fake_decoder),
                        show_events=False,
                    )
                )

    def test_empty_decoder_output_is_a_failure(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            _fake_empty_nrsc5(fake_decoder)

            with self.assertRaisesRegex(PipelineError, "ffmpeg exited"):
                run_receive(
                    ReceiveConfig(
                        99.5,
                        program=0,
                        output=str(directory / "capture.ts"),
                        nrsc5_binary=str(fake_decoder),
                        show_events=False,
                    )
                )

    def test_decoder_may_finish_cleanup_after_closing_audio(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            _fake_cleanup_nrsc5(fake_decoder)

            result = run_receive(
                ReceiveConfig(
                    99.5,
                    program=0,
                    output=str(directory / "capture.ts"),
                    nrsc5_binary=str(fake_decoder),
                    show_events=False,
                )
            )
            self.assertEqual(result, 0)

    def test_duration_stops_a_decoder_that_never_emits_audio(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            fake_decoder = directory / "nrsc5"
            pid_file = directory / "decoder.pid"
            _fake_silent_nrsc5(fake_decoder, pid_file)

            started = time.monotonic()
            with self.assertRaisesRegex(PipelineError, "ffmpeg exited"):
                run_receive(
                    ReceiveConfig(
                        99.5,
                        program=0,
                        output=str(directory / "capture.ts"),
                        duration=0.25,
                        nrsc5_binary=str(fake_decoder),
                        show_events=False,
                    )
                )
            self.assertLess(time.monotonic() - started, 5)
            decoder_pid = int(pid_file.read_text(encoding="utf-8"))
            with self.assertRaises(ProcessLookupError):
                os.kill(decoder_pid, 0)

    @skipUnless(os.name != "nt", "POSIX signal lifecycle test")
    def test_sigterm_stops_both_children(self) -> None:
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            decoder = directory / "nrsc5"
            muxer = directory / "ffmpeg"
            decoder_pid_file = directory / "decoder.pid"
            muxer_pid_file = directory / "muxer.pid"
            _fake_service_children(
                decoder, muxer, decoder_pid_file, muxer_pid_file
            )
            environment = os.environ.copy()
            source_root = str(Path(__file__).resolve().parents[1] / "src")
            existing_pythonpath = environment.get("PYTHONPATH")
            environment["PYTHONPATH"] = (
                f"{source_root}{os.pathsep}{existing_pythonpath}"
                if existing_pythonpath
                else source_root
            )
            wrapper = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "hdradio_cast",
                    "receive",
                    "99.5",
                    "--program",
                    "0",
                    "--output",
                    str(directory / "capture.ts"),
                    "--nrsc5-binary",
                    str(decoder),
                    "--ffmpeg-binary",
                    str(muxer),
                    "--quiet-events",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=environment,
                text=True,
            )
            deadline = time.monotonic() + 5
            while (
                not decoder_pid_file.exists() or not muxer_pid_file.exists()
            ) and time.monotonic() < deadline:
                time.sleep(0.02)
            if not decoder_pid_file.exists() or not muxer_pid_file.exists():
                wrapper.terminate()
                diagnostics = wrapper.communicate(timeout=5)[1]
                self.fail(f"children did not start: {diagnostics}")

            wrapper.send_signal(signal.SIGTERM)
            _stdout, diagnostics = wrapper.communicate(timeout=10)
            self.assertEqual(wrapper.returncode, 143, diagnostics)
            for pid_file in (decoder_pid_file, muxer_pid_file):
                child_pid = int(pid_file.read_text(encoding="utf-8"))
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
