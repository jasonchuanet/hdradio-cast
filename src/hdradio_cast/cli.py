"""Console interface for hdradio-cast."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .analysis_transport import extract_hdc_from_mpegts
from .commands import (
    build_ffmpeg_command,
    build_ffplay_command,
    build_nrsc5_command,
    build_nrsc5_diversity_command,
    format_command,
)
from .diversity_pipeline import run_diversity
from .doctor import checks_as_dicts, required_checks_pass, run_checks
from .errors import HDCastError
from .models import DiversityConfig, IQ_FORMATS, ReceiveConfig, normalise_media_source
from .pipeline import run_receive


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hdradio-cast",
        description=(
            "Decode US FM HD Radio, publish AAC/MPEG-TS, or verify analog/HD1 "
            "diversity delay."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    receive = subparsers.add_parser(
        "receive",
        help="receive live RF or decode an IQ recording",
        description=(
            "Pipe decoded 44.1 kHz PCM from nrsc5 into an AAC/MPEG-TS "
            "transport stream. A frequency and --iq-input are mutually exclusive."
        ),
    )
    receive.add_argument(
        "frequency",
        nargs="?",
        type=float,
        help="FM center frequency in MHz, for example 99.5",
    )
    receive.add_argument(
        "-P",
        "--program",
        type=int,
        default=None,
        help="only include this HD program number, 0 through 7 (default: all)",
    )
    receive.add_argument(
        "-o",
        "--output",
        default="-",
        help="TS file, '-' for stdout, or udp://HOST:PORT (default: stdout)",
    )
    source = receive.add_argument_group("RF or IQ source")
    source.add_argument("--iq-input", help="raw IQ file, or '-' for stdin")
    source.add_argument(
        "--iq-format",
        choices=sorted(IQ_FORMATS),
        default="cu8",
        help=(
            "IQ sample format: cu8 at 1,488,375 SPS; cs16 at "
            "744,188 SPS (default: cu8)"
        ),
    )
    source.add_argument("--device-index", type=int, default=0)
    source.add_argument("--rtl-tcp", metavar="HOST[:PORT]")
    source.add_argument("--gain", type=float, dest="gain_db", metavar="DB")
    source.add_argument("--ppm", type=int, help="RTL-SDR oscillator correction")
    source.add_argument(
        "--bias-tee",
        action="store_true",
        help="enable SDR bias tee; only use with compatible powered hardware",
    )

    analysis = receive.add_argument_group("analysis sidecars")
    analysis.add_argument("--save-iq", metavar="PATH", help="retain raw CU8 RF IQ")
    analysis.add_argument(
        "--save-hdc",
        metavar="PATH",
        help="retain reconstructed HDC frames (not normal AAC)",
    )
    analysis.add_argument(
        "--analysis-output",
        metavar="PATH_OR_UDP",
        help=(
            "publish byte-preserved HDC records as private-data MPEG-TS "
            "to a file or udp://HOST:PORT"
        ),
    )
    analysis.add_argument(
        "--metadata-jsonl",
        metavar="PATH",
        help="write parsed station and signal events as versioned JSON Lines",
    )
    analysis.add_argument(
        "--aas-dir",
        metavar="DIR",
        help="extract Advanced Application Services files; see security warning",
    )

    transport = receive.add_argument_group("transport")
    transport.add_argument("--audio-bitrate", default="128k")
    transport.add_argument("--service-name")
    transport.add_argument(
        "--duration",
        type=float,
        metavar="SECONDS",
        help="stop the entire pipeline after a wall-clock limit",
    )
    transport.add_argument(
        "--realtime",
        action="store_true",
        help="pace file-IQ audio in real time (useful for UDP replay)",
    )
    transport.add_argument(
        "-y", "--overwrite", action="store_true", help="replace existing outputs"
    )
    transport.add_argument(
        "--quiet-events",
        action="store_true",
        help="do not mirror nrsc5/ffmpeg diagnostics to stderr",
    )
    transport.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and print commands without starting tools",
    )
    transport.add_argument("--nrsc5-binary", default="nrsc5", help=argparse.SUPPRESS)
    transport.add_argument("--ffmpeg-binary", default="ffmpeg", help=argparse.SUPPRESS)

    diversity = subparsers.add_parser(
        "verify-diversity",
        aliases=["verify-delay"],
        help="measure and verify analog-FM/HD1 diversity alignment",
        description=(
            "Capture analog FM and HD1 on one sample clock, apply the "
            "broadcast-signaled HD1 common delay, correlate their L+R audio, "
            "and write a two-track diagnostic MPEG-TS."
        ),
    )
    diversity.add_argument(
        "frequency",
        nargs="?",
        type=float,
        help="FM center frequency in MHz, for example 99.5",
    )
    diversity.add_argument(
        "-o",
        "--output",
        default="diversity.ts",
        help="local two-track diagnostic MPEG-TS (default: diversity.ts)",
    )
    diversity.add_argument(
        "--report",
        default="-",
        help="JSON report path, or '-' for stdout (default: stdout)",
    )
    diversity_source = diversity.add_argument_group("RF or IQ source")
    diversity_source.add_argument("--iq-input", help="raw IQ file, or '-' for stdin")
    diversity_source.add_argument(
        "--iq-format",
        choices=sorted(IQ_FORMATS),
        default="cu8",
        help=(
            "IQ sample format: cu8 at 1,488,375 SPS; cs16 at "
            "744,188 SPS (default: cu8)"
        ),
    )
    diversity_source.add_argument("--device-index", type=int, default=0)
    diversity_source.add_argument("--rtl-tcp", metavar="HOST[:PORT]")
    diversity_source.add_argument("--gain", type=float, dest="gain_db", metavar="DB")
    diversity_source.add_argument(
        "--ppm", type=int, help="RTL-SDR oscillator correction"
    )
    diversity_source.add_argument(
        "--bias-tee",
        action="store_true",
        help="enable SDR bias tee; only use with compatible powered hardware",
    )
    diversity_analysis = diversity.add_argument_group("evidence and diagnostics")
    diversity_analysis.add_argument("--save-iq", metavar="PATH")
    diversity_analysis.add_argument("--metadata-jsonl", metavar="PATH")
    diversity_analysis.add_argument("--audio-bitrate", default="128k")
    diversity_analysis.add_argument("--service-name")
    diversity_analysis.add_argument(
        "--duration", type=float, default=30.0, metavar="SECONDS"
    )
    diversity_analysis.add_argument(
        "--tolerance-samples",
        type=float,
        default=3.0,
        help="pass/fail residual tolerance at 44.1 kHz (default: 3)",
    )
    diversity_analysis.add_argument(
        "--calibration-samples",
        type=float,
        default=0.0,
        help="known receiver-path bias to subtract from the result",
    )
    diversity_analysis.add_argument(
        "--max-offset-seconds",
        type=float,
        default=12.0,
        help="maximum residual correlation search (default: 12)",
    )
    diversity_analysis.add_argument(
        "--minimum-correlation",
        type=float,
        default=0.20,
        help="minimum fine-window absolute correlation (default: 0.20)",
    )
    diversity_analysis.add_argument("-y", "--overwrite", action="store_true")
    diversity_analysis.add_argument("--quiet-events", action="store_true")
    diversity_analysis.add_argument("--dry-run", action="store_true")
    diversity_analysis.add_argument(
        "--nrsc5-binary", default="nrsc5", help=argparse.SUPPRESS
    )
    diversity_analysis.add_argument(
        "--ffmpeg-binary", default="ffmpeg", help=argparse.SUPPRESS
    )

    play = subparsers.add_parser(
        "play", help="play a file or live MPEG-TS UDP stream"
    )
    play.add_argument(
        "source",
        help=(
            "TS path or listener URI, for example "
            "'udp://127.0.0.1:5000?reuse=1&fifo_size=8192&overrun_nonfatal=1'"
        ),
    )
    play.add_argument("--volume", type=int, default=100)
    play.add_argument("--ffplay-binary", default="ffplay", help=argparse.SUPPRESS)
    play.add_argument("--dry-run", action="store_true")

    inspect = subparsers.add_parser(
        "inspect", help="show programs and streams in an MPEG-TS source"
    )
    inspect.add_argument("source")
    inspect.add_argument("--ffprobe-binary", default="ffprobe", help=argparse.SUPPRESS)

    extract_hdc = subparsers.add_parser(
        "extract-hdc",
        help="recover opaque HDC records from an analysis MPEG-TS",
        description=(
            "Strictly validate this project's private-data MPEG-TS and recover "
            "the original byte-preserved HDC records without FFmpeg."
        ),
    )
    extract_hdc.add_argument("input", help="analysis MPEG-TS path, or '-' for stdin")
    extract_hdc.add_argument("output", help="HDC output path, or '-' for stdout")
    extract_hdc.add_argument(
        "-y",
        "--overwrite",
        action="store_true",
        help="replace an existing output file",
    )

    doctor = subparsers.add_parser(
        "doctor", help="check decoder, media tools, and optionally an RTL-SDR"
    )
    doctor.add_argument("--json", action="store_true", dest="as_json")
    doctor.add_argument(
        "--device-test",
        action="store_true",
        help="ask rtl_test to open the first attached receiver",
    )
    return parser


def _receive_config(args: argparse.Namespace) -> ReceiveConfig:
    return ReceiveConfig(
        frequency_mhz=args.frequency,
        program=args.program,
        output=args.output,
        iq_input=args.iq_input,
        iq_format=args.iq_format,
        device_index=args.device_index,
        rtl_tcp=args.rtl_tcp,
        gain_db=args.gain_db,
        ppm=args.ppm,
        bias_tee=args.bias_tee,
        save_iq=args.save_iq,
        save_hdc=args.save_hdc,
        analysis_output=args.analysis_output,
        aas_dir=args.aas_dir,
        metadata_jsonl=args.metadata_jsonl,
        audio_bitrate=args.audio_bitrate,
        service_name=args.service_name,
        duration=args.duration,
        realtime=args.realtime,
        overwrite=args.overwrite,
        show_events=not args.quiet_events,
        nrsc5_binary=args.nrsc5_binary,
        ffmpeg_binary=args.ffmpeg_binary,
    )


def _diversity_config(args: argparse.Namespace) -> DiversityConfig:
    return DiversityConfig(
        frequency_mhz=args.frequency,
        output=args.output,
        report=args.report,
        iq_input=args.iq_input,
        iq_format=args.iq_format,
        device_index=args.device_index,
        rtl_tcp=args.rtl_tcp,
        gain_db=args.gain_db,
        ppm=args.ppm,
        bias_tee=args.bias_tee,
        save_iq=args.save_iq,
        metadata_jsonl=args.metadata_jsonl,
        audio_bitrate=args.audio_bitrate,
        service_name=args.service_name,
        duration=args.duration,
        tolerance_samples=args.tolerance_samples,
        calibration_samples=args.calibration_samples,
        max_offset_seconds=args.max_offset_seconds,
        minimum_correlation=args.minimum_correlation,
        overwrite=args.overwrite,
        show_events=not args.quiet_events,
        nrsc5_binary=args.nrsc5_binary,
        ffmpeg_binary=args.ffmpeg_binary,
    )


def _run_doctor(args: argparse.Namespace) -> int:
    checks = run_checks(device_test=args.device_test)
    if args.as_json:
        json.dump(checks_as_dicts(checks), sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for check in checks:
            if check.ok:
                state = "ok"
            elif check.path is None:
                state = "MISSING" if check.required else "optional"
            else:
                state = "FAIL"
            version = f" — {check.version}" if check.version else ""
            detail = f" ({check.detail})" if check.detail else ""
            print(f"{state:8} {check.name}{version}{detail}")
    return 0 if required_checks_pass(checks) else 1


def _run_play(args: argparse.Namespace) -> int:
    if not 0 <= args.volume <= 100:
        raise ValueError("--volume must be between 0 and 100")
    command = build_ffplay_command(
        args.source,
        ffplay_binary=args.ffplay_binary,
        volume=args.volume,
    )
    if args.dry_run:
        print(format_command(command))
        return 0
    if shutil.which(args.ffplay_binary) is None:
        raise FileNotFoundError(
            f"required executable not found: {args.ffplay_binary}"
        )
    return subprocess.run(command, check=False).returncode


def _run_inspect(args: argparse.Namespace) -> int:
    if shutil.which(args.ffprobe_binary) is None:
        raise FileNotFoundError(
            f"required executable not found: {args.ffprobe_binary}"
        )
    command = [
        args.ffprobe_binary,
        "-v",
        "error",
        "-show_programs",
        "-show_streams",
        "-of",
        "json",
        normalise_media_source(args.source),
    ]
    return subprocess.run(command, check=False).returncode


def _run_extract_hdc(args: argparse.Namespace) -> int:
    input_path: Path | None = None
    if args.input != "-":
        normalised_input = normalise_media_source(args.input)
        if normalised_input.startswith("udp://"):
            raise ValueError(
                "HDC extraction input must be a local file or '-' for stdin"
            )
        input_path = Path(normalised_input)

    output_path: Path | None = None
    if args.output != "-":
        normalised_output = normalise_media_source(args.output)
        if normalised_output.startswith("udp://"):
            raise ValueError(
                "HDC extraction output must be a local file or '-' for stdout"
            )
        output_path = Path(normalised_output)
    if input_path is not None and output_path is not None:
        if input_path == output_path:
            raise ValueError("input and output must be different files")
        if input_path.exists() and output_path.exists():
            try:
                if input_path.samefile(output_path):
                    raise ValueError("input and output refer to the same file")
            except OSError:
                # Opening the files below provides the more useful OS error.
                pass

    source_owned = input_path is not None
    if source_owned:
        assert input_path is not None
        source = input_path.open("rb")
    else:
        source = getattr(sys.stdin, "buffer", None)
        if source is None:
            raise ValueError("stdin does not provide a binary stream")
        if source.isatty():
            raise ValueError("refusing to read binary MPEG-TS from a terminal")

    if output_path is not None:
        destination = output_path
    else:
        destination = getattr(sys.stdout, "buffer", None)
        if destination is None:
            if source_owned:
                source.close()
            raise ValueError("stdout does not provide a binary stream")
        if destination.isatty():
            if source_owned:
                source.close()
            raise ValueError("refusing to write binary HDC to a terminal")

    try:
        extract_hdc_from_mpegts(
            source,
            destination,
            overwrite=args.overwrite,
        )
    finally:
        if source_owned:
            source.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            return _run_doctor(args)
        if args.command == "play":
            return _run_play(args)
        if args.command == "inspect":
            return _run_inspect(args)
        if args.command == "extract-hdc":
            return _run_extract_hdc(args)
        if args.command in {"verify-diversity", "verify-delay"}:
            config = _diversity_config(args)
            config.validate()
            if args.dry_run:
                print(
                    "nrsc5: "
                    f"{format_command(build_nrsc5_diversity_command(config))}"
                )
                print("ffmpeg: <built after timestamped analog/HD1 capture>")
                print(f"transport: {Path(config.output).expanduser().resolve()}")
                print(f"report: {config.report}")
                return 0
            return run_diversity(config)
        if args.command == "receive":
            config = _receive_config(args)
            config.validate()
            if args.dry_run:
                nrsc5_command = (
                    build_nrsc5_command(
                        config, hdc_output="<internal-hdc-fifo>"
                    )
                    if config.analysis_output
                    else build_nrsc5_command(config)
                )
                print(f"nrsc5: {format_command(nrsc5_command)}")
                if config.program is None:
                    print("ffmpeg: <built after HD program discovery>")
                else:
                    print(f"ffmpeg: {format_command(build_ffmpeg_command(config))}")
                if config.analysis_output:
                    print(
                        "analysis: private HDC MPEG-TS -> "
                        f"{config.analysis_output}"
                    )
                return 0
            if config.aas_dir:
                print(
                    "warning: AAS filenames originate in the broadcast; extract only "
                    "inside a disposable, non-served directory",
                    file=sys.stderr,
                )
            return run_receive(config)
    except (HDCastError, OSError, ValueError) as exc:
        print(f"hdradio-cast: error: {exc}", file=sys.stderr)
        return 2
    parser.error(f"unknown command: {args.command}")
    return 2
