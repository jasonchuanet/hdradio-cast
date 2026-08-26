import contextlib
import io
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hdradio_cast.analysis_transport import HdcMpegTsWriter
from hdradio_cast.cli import main


def _analysis_fixture(frame: bytes) -> bytes:
    output = io.BytesIO()
    with HdcMpegTsWriter(output) as writer:
        writer.write_frame(frame)
    return output.getvalue()


def _hdc_fixture(payload: bytes) -> bytes:
    frame_length = 7 + len(payload)
    header = bytearray(b"\xFF\xF1\x5C\x80\x00\x1F\xFC")
    header[3] = (header[3] & 0xFC) | ((frame_length >> 11) & 0x03)
    header[4] = (frame_length >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_length & 0x07) << 5)
    return bytes(header) + payload


class CLITests(TestCase):
    def test_dry_run_does_not_require_external_tools(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(
                [
                    "receive",
                    "99.5",
                    "--output",
                    "udp://127.0.0.1:5000",
                    "--dry-run",
                ]
            )
        self.assertEqual(result, 0)
        self.assertIn("nrsc5:", output.getvalue())
        self.assertIn("--dump-audio-frames", output.getvalue())
        self.assertIn("built after HD program discovery", output.getvalue())

    def test_invalid_frequency_is_user_facing(self) -> None:
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            result = main(["receive", "200.0", "--dry-run"])
        self.assertEqual(result, 2)
        self.assertIn("between 87.5 and 108.0", errors.getvalue())

    def test_diversity_dry_run_is_self_describing(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(
                [
                    "verify-diversity",
                    "89.1",
                    "--output",
                    "monitor.ts",
                    "--dry-run",
                ]
            )
        self.assertEqual(result, 0)
        self.assertIn("--dump-diversity-frames", output.getvalue())
        self.assertIn("timestamped analog/HD1", output.getvalue())

    def test_extract_hdc_file_and_overwrite_policy(self) -> None:
        frame = _hdc_fixture(b"original opaque bytes")
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            transport = directory / "analysis.ts"
            output = directory / "capture.hdc"
            transport.write_bytes(_analysis_fixture(frame))

            self.assertEqual(
                main(["extract-hdc", str(transport), str(output)]),
                0,
            )
            self.assertEqual(output.read_bytes(), frame)

            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                result = main(["extract-hdc", str(transport), str(output)])
            self.assertEqual(result, 2)
            self.assertIn("File exists", errors.getvalue())

            self.assertEqual(
                main(
                    [
                        "extract-hdc",
                        str(transport),
                        str(output),
                        "--overwrite",
                    ]
                ),
                0,
            )
            self.assertEqual(output.read_bytes(), frame)

    def test_extract_hdc_supports_binary_stdin_and_stdout(self) -> None:
        frame = _hdc_fixture(bytes(range(100)))
        transport = _analysis_fixture(frame)
        stdin_bytes = io.BytesIO(transport)
        stdout_bytes = io.BytesIO()
        fake_stdin = io.TextIOWrapper(stdin_bytes)
        fake_stdout = io.TextIOWrapper(stdout_bytes)
        try:
            with patch.object(sys, "stdin", fake_stdin), patch.object(
                sys,
                "stdout",
                fake_stdout,
            ):
                self.assertEqual(main(["extract-hdc", "-", "-"]), 0)
            fake_stdout.flush()
            self.assertEqual(stdout_bytes.getvalue(), frame)
        finally:
            fake_stdin.detach()
            fake_stdout.detach()

    def test_extract_hdc_rejects_network_urls(self) -> None:
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            result = main(
                [
                    "extract-hdc",
                    "udp://127.0.0.1:5001",
                    "capture.hdc",
                ]
            )
        self.assertEqual(result, 2)
        self.assertIn("local file", errors.getvalue())
