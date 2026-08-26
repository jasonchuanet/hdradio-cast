from __future__ import annotations

import subprocess
from unittest import TestCase
from unittest.mock import patch

from hdradio_cast.doctor import (
    Check,
    SUPPORTED_NRSC5_COMMIT,
    required_checks_pass,
    run_checks,
)


def _result(
    command: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def _tool_result(
    command: list[str], **_: object
) -> subprocess.CompletedProcess[str]:
    executable = command[0].rsplit("/", 1)[-1]
    if executable == "nrsc5":
        if command[-1] == "--hdradio-cast-pcm-protocol":
            return _result(command, stdout="HAP1\n")
        if command[-1] == "--hdradio-cast-diversity-protocol":
            return _result(command, stdout="HDD1\n")
        return _result(command, stdout="nrsc5 revision a5c0972\n")
    if executable == "ffmpeg" and command[-1] == "-encoders":
        return _result(
            command,
            stdout="Encoders:\n A....D aac  AAC (Advanced Audio Coding)\n",
        )
    if executable == "ffmpeg" and command[-1] == "-muxers":
        return _result(
            command,
            stdout="Muxers:\n E  mpegts  MPEG-TS transport stream\n",
        )
    if executable == "ffmpeg":
        return _result(command, stdout="ffmpeg version 6.1\n")
    if executable == "ffplay":
        return _result(command, stdout="ffplay version 6.1\n")
    if executable == "ffprobe":
        return _result(command, stdout="ffprobe version 6.1\n")
    if executable == "rtl_test":
        return _result(command, returncode=1, stderr="rtl_test utility\n")
    raise AssertionError(f"unexpected command: {command}")


def _checks_by_name() -> dict[str, Check]:
    with (
        patch(
            "hdradio_cast.doctor.shutil.which",
            side_effect=lambda name: f"/tools/{name}",
        ),
        patch(
            "hdradio_cast.doctor.subprocess.run",
            side_effect=_tool_result,
        ),
    ):
        return {check.name: check for check in run_checks()}


class DoctorTests(TestCase):
    def test_supported_revision_and_ffmpeg_capabilities_pass(self) -> None:
        checks = _checks_by_name()

        self.assertTrue(checks["nrsc5"].ok)
        self.assertTrue(checks["nrsc5_diversity"].ok)
        self.assertTrue(checks["ffmpeg"].ok)
        self.assertTrue(required_checks_pass(list(checks.values())))

    def test_full_supported_revision_is_accepted(self) -> None:
        def full_revision(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/nrsc5"):
                if command[-1] == "--hdradio-cast-pcm-protocol":
                    return _tool_result(command)
                return _result(
                    command,
                    stdout=f"nrsc5 revision {SUPPORTED_NRSC5_COMMIT}\n",
                )
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=full_revision,
            ),
        ):
            checks = {check.name: check for check in run_checks()}

        self.assertTrue(checks["nrsc5"].ok)

    def test_unsupported_nrsc5_revision_fails_required_checks(self) -> None:
        def wrong_revision(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/nrsc5"):
                return _result(command, stdout="nrsc5 revision deadbee\n")
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=wrong_revision,
            ),
        ):
            checks = {check.name: check for check in run_checks()}

        self.assertFalse(checks["nrsc5"].ok)
        self.assertIn("unsupported", checks["nrsc5"].detail or "")
        self.assertFalse(required_checks_pass(list(checks.values())))

    def test_unpatched_nrsc5_fails_required_checks(self) -> None:
        def no_all_program_support(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/nrsc5") and command[-1] == "--hdradio-cast-pcm-protocol":
                return _result(command, stderr="unrecognized option")
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=no_all_program_support,
            ),
        ):
            checks = {check.name: check for check in run_checks()}

        self.assertFalse(checks["nrsc5"].ok)
        self.assertIn("HAP1", checks["nrsc5"].detail or "")

    def test_ffmpeg_requires_native_aac_not_platform_encoder(self) -> None:
        def no_native_aac(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/ffmpeg") and command[-1] == "-encoders":
                return _result(
                    command,
                    stdout="Encoders:\n A..... aac_at  AudioToolbox AAC\n",
                )
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=no_native_aac,
            ),
        ):
            checks = {check.name: check for check in run_checks()}

        self.assertFalse(checks["ffmpeg"].ok)
        self.assertIn("native AAC", checks["ffmpeg"].detail or "")
        self.assertFalse(required_checks_pass(list(checks.values())))

    def test_ffmpeg_requires_mpegts_muxer(self) -> None:
        def no_mpegts(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/ffmpeg") and command[-1] == "-muxers":
                return _result(command, stdout="Muxers:\n E  mp4  MP4\n")
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=no_mpegts,
            ),
        ):
            checks = {check.name: check for check in run_checks()}

        self.assertFalse(checks["ffmpeg"].ok)
        self.assertIn("MPEG-TS", checks["ffmpeg"].detail or "")
        self.assertFalse(required_checks_pass(list(checks.values())))

    def test_requested_device_check_is_required(self) -> None:
        def no_device(
            command: list[str], **_: object
        ) -> subprocess.CompletedProcess[str]:
            if command[0].endswith("/rtl_test") and command[-1] == "-t":
                return _result(command, returncode=1, stderr="No supported devices")
            return _tool_result(command)

        with (
            patch(
                "hdradio_cast.doctor.shutil.which",
                side_effect=lambda name: f"/tools/{name}",
            ),
            patch(
                "hdradio_cast.doctor.subprocess.run",
                side_effect=no_device,
            ),
        ):
            checks = run_checks(device_test=True)

        device = next(check for check in checks if check.name == "rtl_sdr_device")
        self.assertTrue(device.required)
        self.assertFalse(device.ok)
        self.assertFalse(required_checks_pass(checks))
