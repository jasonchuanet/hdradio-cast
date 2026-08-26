"""Dependency and optional RTL-SDR diagnostics."""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass

SUPPORTED_NRSC5_COMMIT = "a5c09723b135327aeef157770caae9aebf597547"
_NRSC5_REVISION = re.compile(r"\bnrsc5 revision (?P<revision>[0-9a-f]+)\b", re.I)
_NRSC5_PCM_PROTOCOL = "HAP1"
_NRSC5_DIVERSITY_PROTOCOL = "HDD1"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    required: bool
    ok: bool
    path: str | None
    version: str | None
    detail: str | None = None


def _first_line(command: list[str]) -> tuple[bool, str | None, str | None]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, None, str(exc)
    combined = (result.stdout + "\n" + result.stderr).strip()
    first = combined.splitlines()[0] if combined else None
    # Some nrsc5 builds return an unusual status for -v; a version line is
    # still sufficient evidence that the executable launched.
    ok = result.returncode == 0 or bool(first and "revision" in first.lower())
    return ok, first, None if ok else combined[-500:]


def _validate_nrsc5_revision(version: str | None) -> tuple[bool, str | None]:
    if not version:
        return False, "nrsc5 did not report a revision"
    match = _NRSC5_REVISION.search(version)
    if match is None:
        return False, f"unrecognized nrsc5 version output: {version}"
    revision = match.group("revision").lower()
    # Upstream embeds `git log --format=%h`, normally a seven-character
    # abbreviation, while source/package builds may expose the full hash.
    if len(revision) < 7 or not SUPPORTED_NRSC5_COMMIT.startswith(revision):
        return (
            False,
            "unsupported nrsc5 revision "
            f"{revision}; expected v3.2.0 ({SUPPORTED_NRSC5_COMMIT})",
        )
    return True, None


def _validate_nrsc5_all_program_support(path: str) -> tuple[bool, str | None]:
    try:
        result = subprocess.run(
            [path, "--hdradio-cast-pcm-protocol"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not query all-program support: {exc}"
    if result.returncode == 0 and result.stdout.strip() == _NRSC5_PCM_PROTOCOL:
        return True, None
    return (
        False,
        "missing hdradio-cast HAP1 all-program patch; rebuild nrsc5 as "
        "described in docs/INSTALL.md or use --program",
    )


def _validate_nrsc5_diversity_support(path: str) -> tuple[bool, str | None]:
    try:
        result = subprocess.run(
            [path, "--hdradio-cast-diversity-protocol"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not query diversity support: {exc}"
    if result.returncode == 0 and result.stdout.strip() == _NRSC5_DIVERSITY_PROTOCOL:
        return True, None
    return (
        False,
        "missing hdradio-cast HDD1 diversity patch; rebuild nrsc5 as "
        "described in docs/INSTALL.md",
    )


def _ffmpeg_listing(
    path: str, option: str
) -> tuple[bool, str, str | None]:
    try:
        result = subprocess.run(
            [path, "-hide_banner", option],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", str(exc)
    combined = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode != 0:
        return False, combined, combined[-500:] or f"exit status {result.returncode}"
    return True, combined, None


def _has_ffmpeg_component(listing: str, *, name: str, flag: str) -> bool:
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == name and flag in fields[0]:
            return True
    return False


def _validate_ffmpeg_capabilities(path: str) -> tuple[bool, str | None]:
    failures: list[str] = []
    encoders_ok, encoders, encoders_detail = _ffmpeg_listing(path, "-encoders")
    if not encoders_ok:
        failures.append(f"could not list encoders: {encoders_detail}")
    elif not _has_ffmpeg_component(encoders, name="aac", flag="A"):
        failures.append("native AAC encoder is unavailable")

    muxers_ok, muxers, muxers_detail = _ffmpeg_listing(path, "-muxers")
    if not muxers_ok:
        failures.append(f"could not list muxers: {muxers_detail}")
    elif not _has_ffmpeg_component(muxers, name="mpegts", flag="E"):
        failures.append("MPEG-TS muxer is unavailable")

    if failures:
        return False, "; ".join(failures)
    return True, None


def run_checks(*, device_test: bool = False) -> list[Check]:
    """Return machine-readable checks without mutating the host."""
    checks = [
        Check(
            name="python",
            required=True,
            ok=sys.version_info >= (3, 10),
            path=sys.executable,
            version=platform.python_version(),
        )
    ]
    definitions = (
        ("nrsc5", True, ["nrsc5", "-v"]),
        ("ffmpeg", True, ["ffmpeg", "-version"]),
        ("ffplay", False, ["ffplay", "-version"]),
        ("ffprobe", False, ["ffprobe", "-version"]),
        ("rtl_test", False, ["rtl_test", "--help"]),
    )
    for name, required, command in definitions:
        path = shutil.which(name)
        if path is None:
            checks.append(Check(name, required, False, None, None, "not found"))
            continue
        ok, version, detail = _first_line([path, *command[1:]])
        if name == "nrsc5" and ok:
            ok, detail = _validate_nrsc5_revision(version)
            if ok:
                ok, detail = _validate_nrsc5_all_program_support(path)
        elif name == "ffmpeg" and ok:
            ok, detail = _validate_ffmpeg_capabilities(path)
        elif name == "rtl_test" and version:
            # rtl_test prints its banner/usage but exits nonzero for help on
            # several distro versions. Reaching the banner proves the tool is
            # runnable; --device-test performs the hardware-opening check.
            ok, detail = True, None
        checks.append(Check(name, required, ok, path, version, detail))

    nrsc5_path = shutil.which("nrsc5")
    if nrsc5_path is None:
        checks.append(
            Check("nrsc5_diversity", False, False, None, None, "nrsc5 not found")
        )
    else:
        ok, detail = _validate_nrsc5_diversity_support(nrsc5_path)
        checks.append(
            Check(
                "nrsc5_diversity",
                False,
                ok,
                nrsc5_path,
                _NRSC5_DIVERSITY_PROTOCOL if ok else None,
                detail,
            )
        )

    if device_test:
        path = shutil.which("rtl_test")
        if path is None:
            checks.append(
                Check(
                    "rtl_sdr_device",
                    True,
                    False,
                    None,
                    None,
                    "rtl_test is not installed",
                )
            )
        else:
            ok, version, detail = _first_line([path, "-t"])
            checks.append(
                Check("rtl_sdr_device", True, ok, path, version, detail)
            )
    return checks


def checks_as_dicts(checks: list[Check]) -> list[dict[str, object]]:
    return [asdict(check) for check in checks]


def required_checks_pass(checks: list[Check]) -> bool:
    return all(check.ok for check in checks if check.required)
