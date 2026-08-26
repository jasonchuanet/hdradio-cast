"""Validated configuration models used by the command builders."""

from __future__ import annotations

import ntpath
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigurationError

IQ_FORMATS = frozenset({"cu8", "cs16"})


def is_network_output(value: str) -> bool:
    """Return whether *value* is a supported network destination."""
    return value.startswith("udp://")


def is_local_output(value: str) -> bool:
    """Return whether *value* is a filesystem destination."""
    return value not in {"-", "pipe:1"} and not is_network_output(value)


def _has_windows_drive(value: str) -> bool:
    """Recognize drive paths even when validation runs on a POSIX host."""
    drive, _ = ntpath.splitdrive(value)
    return bool(drive)


def expand_local_path(value: str) -> str:
    """Return an absolute path without treating supported URLs as files."""
    if value in {"-", "pipe:1"} or is_network_output(value):
        return value
    return str(Path(value).expanduser().resolve())


def _validate_udp_url(value: str) -> None:
    parts = urlsplit(value)
    try:
        port = parts.port
        username = parts.username
        password = parts.password
    except ValueError as exc:
        raise ConfigurationError(f"invalid UDP output: {exc}") from exc
    if parts.scheme != "udp" or not parts.hostname or port is None:
        raise ConfigurationError(
            "UDP output must include a host and port, for example "
            "udp://127.0.0.1:5000"
        )
    if not 1 <= port <= 65535:
        raise ConfigurationError("UDP port must be between 1 and 65535")
    if username is not None or password is not None:
        raise ConfigurationError("UDP URLs cannot contain user information")
    if parts.path or parts.fragment:
        raise ConfigurationError("UDP URLs cannot contain a path or fragment")


def _udp_endpoint(value: str) -> tuple[str, int]:
    """Return a comparison key for an already validated UDP URL."""
    parts = urlsplit(value)
    assert parts.hostname is not None and parts.port is not None
    return parts.hostname.casefold(), parts.port


def normalise_output(value: str) -> str:
    """Translate friendly destinations into ffmpeg destinations.

    Seven MPEG-TS packets fit in a 1316-byte UDP datagram, which avoids
    fragmenting on an ordinary 1500-byte Ethernet MTU.
    """
    if value in {"-", "pipe:1"}:
        return "pipe:1"
    parts = urlsplit(value)
    if (
        parts.scheme
        and not _has_windows_drive(value)
        and not value.startswith("udp://")
    ):
        raise ConfigurationError(
            "unsupported output URL; use a file, stdout, or udp://HOST:PORT"
        )
    if not value.startswith("udp://"):
        return expand_local_path(value)

    _validate_udp_url(value)
    if "pkt_size=" in parts.query:
        return value
    separator = "&" if parts.query else "?"
    return f"{value}{separator}pkt_size=1316"


def normalise_media_source(value: str) -> str:
    """Validate a supported player/probe source and make files unambiguous."""
    if value.startswith("udp://"):
        _validate_udp_url(value)
        return value
    if urlsplit(value).scheme and not _has_windows_drive(value):
        raise ConfigurationError(
            "unsupported input URL; use a file or udp://HOST:PORT"
        )
    return expand_local_path(value)


@dataclass(frozen=True, slots=True)
class ReceiveConfig:
    """One nrsc5-to-MPEG-TS receive pipeline."""

    frequency_mhz: float | None
    program: int | None = None
    output: str = "-"
    iq_input: str | None = None
    iq_format: str = "cu8"
    device_index: int = 0
    rtl_tcp: str | None = None
    gain_db: float | None = None
    ppm: int | None = None
    bias_tee: bool = False
    save_iq: str | None = None
    save_hdc: str | None = None
    analysis_output: str | None = None
    aas_dir: str | None = None
    metadata_jsonl: str | None = None
    audio_bitrate: str = "128k"
    service_name: str | None = None
    duration: float | None = None
    realtime: bool = False
    overwrite: bool = False
    show_events: bool = True
    nrsc5_binary: str = "nrsc5"
    ffmpeg_binary: str = "ffmpeg"

    def validate(self) -> None:
        """Raise :class:`ConfigurationError` for unsafe or invalid settings."""
        if not self.output:
            raise ConfigurationError("output cannot be empty")
        if self.iq_input is None and self.frequency_mhz is None:
            raise ConfigurationError(
                "a frequency is required unless --iq-input is used"
            )
        if self.iq_input is not None and self.frequency_mhz is not None:
            raise ConfigurationError(
                "frequency and --iq-input are mutually exclusive"
            )
        if self.frequency_mhz is not None and not 87.5 <= self.frequency_mhz <= 108.0:
            raise ConfigurationError(
                "FM frequency must be between 87.5 and 108.0 MHz"
            )
        if self.program is not None and not 0 <= self.program <= 7:
            raise ConfigurationError("HD program must be between 0 and 7")
        if self.program is None and (self.save_hdc or self.analysis_output):
            raise ConfigurationError(
                "--save-hdc and --analysis-output require --program because "
                "the HDC analysis format does not identify programs"
            )
        if self.iq_format not in IQ_FORMATS:
            raise ConfigurationError(
                f"IQ format must be one of: {', '.join(sorted(IQ_FORMATS))}"
            )
        if self.device_index < 0:
            raise ConfigurationError("device index cannot be negative")
        if self.rtl_tcp and self.iq_input:
            raise ConfigurationError("--rtl-tcp cannot be combined with --iq-input")
        if self.bias_tee and self.iq_input:
            raise ConfigurationError("--bias-tee cannot be combined with --iq-input")
        if self.gain_db is not None and self.iq_input:
            raise ConfigurationError("--gain cannot be combined with --iq-input")
        if self.ppm is not None and self.iq_input:
            raise ConfigurationError("--ppm cannot be combined with --iq-input")
        if self.gain_db is not None and (
            not isfinite(self.gain_db) or not 0 <= self.gain_db <= 100
        ):
            raise ConfigurationError("gain must be a finite value from 0 to 100 dB")
        if self.ppm is not None and not -1000 <= self.ppm <= 1000:
            raise ConfigurationError("PPM correction must be between -1000 and 1000")
        if self.duration is not None and (
            not isfinite(self.duration) or self.duration <= 0
        ):
            raise ConfigurationError("duration must be a finite value greater than zero")
        if not self.audio_bitrate.endswith(("k", "K")):
            raise ConfigurationError(
                "audio bitrate must use a value such as 96k or 128k"
            )
        try:
            bitrate = int(self.audio_bitrate[:-1])
        except ValueError as exc:
            raise ConfigurationError(
                "audio bitrate must use a value such as 96k or 128k"
            ) from exc
        if not 32 <= bitrate <= 320:
            raise ConfigurationError("audio bitrate must be between 32k and 320k")

        normalise_output(self.output)
        if self.analysis_output:
            if self.analysis_output in {"-", "pipe:1"}:
                raise ConfigurationError(
                    "--analysis-output cannot use stdout because audio MPEG-TS "
                    "already owns it"
                )
            if self.analysis_output.startswith("udp://"):
                _validate_udp_url(self.analysis_output)
                if urlsplit(self.analysis_output).query:
                    raise ConfigurationError(
                        "--analysis-output UDP URLs cannot contain query options"
                    )
            elif (
                urlsplit(self.analysis_output).scheme
                and not _has_windows_drive(self.analysis_output)
            ):
                raise ConfigurationError(
                    "--analysis-output must be a local file or udp://HOST:PORT"
                )
            if (
                is_network_output(self.output)
                and is_network_output(self.analysis_output)
                and _udp_endpoint(self.output)
                == _udp_endpoint(self.analysis_output)
            ):
                raise ConfigurationError(
                    "audio and HDC analysis transports must use different "
                    "UDP host/port endpoints"
                )
        for label, value in (
            ("--save-iq", self.save_iq),
            ("--save-hdc", self.save_hdc),
            ("--metadata-jsonl", self.metadata_jsonl),
        ):
            if value in {"-", "pipe:1"}:
                raise ConfigurationError(
                    f"{label} cannot use stdout because MPEG-TS already owns it"
                )
            if value and (
                is_network_output(value)
                or (
                    urlsplit(value).scheme
                    and not _has_windows_drive(value)
                )
            ):
                raise ConfigurationError(f"{label} must be a local file path")

        if self.aas_dir:
            aas_path = Path(self.aas_dir).expanduser()
            if aas_path.exists():
                raise ConfigurationError(
                    f"AAS destination must not already exist: {aas_path}"
                )

        path_entries: list[tuple[str, str]] = []
        if self.iq_input and self.iq_input != "-":
            path_entries.append(("IQ input", self.iq_input))
        for label, value in (
            ("output", self.output),
            ("IQ capture", self.save_iq),
            ("HDC capture", self.save_hdc),
            ("HDC analysis transport", self.analysis_output),
            ("metadata log", self.metadata_jsonl),
            ("AAS destination", self.aas_dir),
        ):
            if value and is_local_output(value):
                path_entries.append((label, value))

        seen_paths: dict[Path, str] = {}
        for label, value in path_entries:
            path = Path(value).expanduser().resolve()
            if path in seen_paths:
                raise ConfigurationError(
                    f"{label} and {seen_paths[path]} resolve to the same path: {path}"
                )
            for previous_path, previous_label in seen_paths.items():
                if (
                    path.exists()
                    and previous_path.exists()
                    and path.samefile(previous_path)
                ):
                    raise ConfigurationError(
                        f"{label} and {previous_label} refer to the same file: {path}"
                    )
            seen_paths[path] = label

        if self.aas_dir:
            aas_path = Path(self.aas_dir).expanduser().resolve()
            for path, label in seen_paths.items():
                if path == aas_path:
                    continue
                try:
                    path.relative_to(aas_path)
                except ValueError:
                    continue
                raise ConfigurationError(
                    f"{label} cannot be inside the AAS destination: {path}"
                )

        for label, value in (
            ("output", self.output),
            ("IQ capture", self.save_iq),
            ("HDC capture", self.save_hdc),
            ("HDC analysis transport", self.analysis_output),
            ("metadata log", self.metadata_jsonl),
        ):
            if value and is_local_output(value):
                path = Path(value).expanduser()
                if path.is_dir():
                    raise ConfigurationError(
                        f"{label} must be a file, not a directory: {path}"
                    )

        if not self.overwrite:
            for label, value in (
                ("output", self.output),
                ("IQ capture", self.save_iq),
                ("HDC capture", self.save_hdc),
                ("HDC analysis transport", self.analysis_output),
                ("metadata log", self.metadata_jsonl),
            ):
                if (
                    value
                    and is_local_output(value)
                    and Path(value).expanduser().exists()
                ):
                    raise ConfigurationError(
                        f"{label} already exists: {value}; pass --overwrite to replace it"
                    )

    @property
    def resolved_service_name(self) -> str:
        return self.service_name_for(self.program if self.program is not None else 0)

    def service_name_for(self, program: int) -> str:
        """Return the MPEG-TS service name for one zero-based HD program."""
        if self.service_name and self.program is not None:
            return self.service_name
        if self.service_name:
            return f"{self.service_name} HD{program + 1}"
        if self.frequency_mhz is None:
            if self.iq_input == "-":
                source = "IQ input"
            else:
                source = Path(self.iq_input or "IQ input").name
            return f"{source} HD{program + 1}"
        return f"{self.frequency_mhz:.1f} FM HD{program + 1}"


@dataclass(frozen=True, slots=True)
class DiversityConfig:
    """One sample-clocked analog-FM/HD1 diversity verification capture."""

    frequency_mhz: float | None
    output: str = "diversity.ts"
    report: str = "-"
    iq_input: str | None = None
    iq_format: str = "cu8"
    device_index: int = 0
    rtl_tcp: str | None = None
    gain_db: float | None = None
    ppm: int | None = None
    bias_tee: bool = False
    save_iq: str | None = None
    metadata_jsonl: str | None = None
    audio_bitrate: str = "128k"
    service_name: str | None = None
    duration: float = 30.0
    tolerance_samples: float = 3.0
    calibration_samples: float = 0.0
    max_offset_seconds: float = 12.0
    minimum_correlation: float = 0.20
    overwrite: bool = False
    show_events: bool = True
    nrsc5_binary: str = "nrsc5"
    ffmpeg_binary: str = "ffmpeg"

    def validate(self) -> None:
        if self.iq_input is None and self.frequency_mhz is None:
            raise ConfigurationError(
                "a frequency is required unless --iq-input is used"
            )
        if self.iq_input is not None and self.frequency_mhz is not None:
            raise ConfigurationError(
                "frequency and --iq-input are mutually exclusive"
            )
        if self.frequency_mhz is not None and not 87.5 <= self.frequency_mhz <= 108.0:
            raise ConfigurationError(
                "FM frequency must be between 87.5 and 108.0 MHz"
            )
        if self.iq_format not in IQ_FORMATS:
            raise ConfigurationError(
                f"IQ format must be one of: {', '.join(sorted(IQ_FORMATS))}"
            )
        if self.device_index < 0:
            raise ConfigurationError("device index cannot be negative")
        if self.rtl_tcp and self.iq_input:
            raise ConfigurationError("--rtl-tcp cannot be combined with --iq-input")
        if self.bias_tee and self.iq_input:
            raise ConfigurationError("--bias-tee cannot be combined with --iq-input")
        if self.gain_db is not None and self.iq_input:
            raise ConfigurationError("--gain cannot be combined with --iq-input")
        if self.ppm is not None and self.iq_input:
            raise ConfigurationError("--ppm cannot be combined with --iq-input")
        if self.gain_db is not None and (
            not isfinite(self.gain_db) or not 0 <= self.gain_db <= 100
        ):
            raise ConfigurationError("gain must be a finite value from 0 to 100 dB")
        if self.ppm is not None and not -1000 <= self.ppm <= 1000:
            raise ConfigurationError("PPM correction must be between -1000 and 1000")
        if not isfinite(self.duration) or self.duration <= 0:
            raise ConfigurationError("duration must be a finite value greater than zero")
        if not isfinite(self.tolerance_samples) or self.tolerance_samples < 0:
            raise ConfigurationError("tolerance samples must be finite and non-negative")
        if not isfinite(self.calibration_samples):
            raise ConfigurationError("calibration samples must be finite")
        if (
            not isfinite(self.max_offset_seconds)
            or not 0 < self.max_offset_seconds <= 15
        ):
            raise ConfigurationError(
                "maximum offset must be greater than zero and at most 15 seconds"
            )
        if (
            not isfinite(self.minimum_correlation)
            or not 0 < self.minimum_correlation <= 1
        ):
            raise ConfigurationError(
                "minimum correlation must be greater than zero and at most one"
            )
        if not self.audio_bitrate.endswith(("k", "K")):
            raise ConfigurationError(
                "audio bitrate must use a value such as 96k or 128k"
            )
        try:
            bitrate = int(self.audio_bitrate[:-1])
        except ValueError as exc:
            raise ConfigurationError(
                "audio bitrate must use a value such as 96k or 128k"
            ) from exc
        if not 32 <= bitrate <= 320:
            raise ConfigurationError("audio bitrate must be between 32k and 320k")

        if self.output in {"", "-", "pipe:1"} or is_network_output(self.output):
            raise ConfigurationError(
                "diversity transport output must be a local MPEG-TS file"
            )
        if urlsplit(self.output).scheme and not _has_windows_drive(self.output):
            raise ConfigurationError(
                "diversity transport output must be a local MPEG-TS file"
            )
        if not self.report:
            raise ConfigurationError("report output cannot be empty")
        if self.report != "-" and (
            is_network_output(self.report)
            or (urlsplit(self.report).scheme and not _has_windows_drive(self.report))
        ):
            raise ConfigurationError("report output must be '-' or a local JSON file")
        for label, value in (
            ("--save-iq", self.save_iq),
            ("--metadata-jsonl", self.metadata_jsonl),
        ):
            if value in {"-", "pipe:1"}:
                raise ConfigurationError(
                    f"{label} must be a local file and cannot use stdout"
                )
            if value and (
                is_network_output(value)
                or (urlsplit(value).scheme and not _has_windows_drive(value))
            ):
                raise ConfigurationError(f"{label} must be a local file path")

        path_entries: list[tuple[str, str]] = []
        if self.iq_input and self.iq_input != "-":
            path_entries.append(("IQ input", self.iq_input))
        for label, value in (
            ("transport output", self.output),
            ("report output", self.report if self.report != "-" else None),
            ("IQ capture", self.save_iq),
            ("metadata log", self.metadata_jsonl),
        ):
            if value:
                path_entries.append((label, value))

        seen: dict[Path, str] = {}
        for label, value in path_entries:
            path = Path(value).expanduser().resolve()
            if path in seen:
                raise ConfigurationError(
                    f"{label} and {seen[path]} resolve to the same path: {path}"
                )
            seen[path] = label
            if path.exists() and path.is_dir():
                raise ConfigurationError(f"{label} must be a file, not a directory")

        if not self.overwrite:
            for label, value in (
                ("transport output", self.output),
                ("report output", self.report if self.report != "-" else None),
                ("IQ capture", self.save_iq),
                ("metadata log", self.metadata_jsonl),
            ):
                if value and Path(value).expanduser().exists():
                    raise ConfigurationError(
                        f"{label} already exists: {value}; pass --overwrite to replace it"
                    )

    @property
    def resolved_service_name(self) -> str:
        if self.service_name:
            return self.service_name
        if self.frequency_mhz is not None:
            return f"{self.frequency_mhz:.1f} FM Diversity Monitor"
        if self.iq_input == "-":
            return "IQ input Diversity Monitor"
        return f"{Path(self.iq_input or 'IQ input').name} Diversity Monitor"
