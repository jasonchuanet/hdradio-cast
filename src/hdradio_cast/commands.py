"""Pure command construction for the external radio and media tools."""

from __future__ import annotations

import shlex
from collections.abc import Sequence

from .models import (
    DiversityConfig,
    ReceiveConfig,
    expand_local_path,
    normalise_media_source,
    normalise_output,
)

_DEFAULT_HDC_OUTPUT = object()


def build_nrsc5_command(
    config: ReceiveConfig,
    *,
    hdc_output: str | None | object = _DEFAULT_HDC_OUTPUT,
) -> list[str]:
    """Build an argv list for the upstream nrsc5 command-line decoder."""
    config.validate()
    command = [config.nrsc5_binary]

    if config.iq_input is not None:
        command.extend(
            [
                "-r",
                expand_local_path(config.iq_input),
                "--iq-input-format",
                config.iq_format,
            ]
        )
    else:
        if config.rtl_tcp:
            command.extend(["-H", config.rtl_tcp])
        else:
            command.extend(["-d", str(config.device_index)])
        if config.gain_db is not None:
            command.extend(["-g", f"{config.gain_db:g}"])
        if config.ppm is not None:
            command.extend(["-p", str(config.ppm)])
        if config.bias_tee:
            command.append("-T")

    if config.save_iq:
        command.extend(["-w", expand_local_path(config.save_iq)])
    if hdc_output is _DEFAULT_HDC_OUTPUT:
        effective_hdc_output = (
            expand_local_path(config.save_hdc) if config.save_hdc else None
        )
    else:
        effective_hdc_output = hdc_output
    if effective_hdc_output:
        command.extend(["--dump-hdc", str(effective_hdc_output)])
    if config.aas_dir:
        command.extend(["--dump-aas-files", expand_local_path(config.aas_dir)])

    if config.program is None:
        # The hdradio-cast nrsc5 patch emits versioned, program-tagged PCM
        # records. The supervisor demultiplexes them into one FFmpeg input per
        # discovered program without decoding the RF signal repeatedly.
        command.extend(["--dump-audio-frames", "-"])
    else:
        # A streaming WAV gives ffmpeg self-describing signed PCM while nrsc5
        # keeps all HDC-specific decoding inside patched FAAD2.
        command.extend(["-o", "-", "-t", "wav"])
    if config.frequency_mhz is not None:
        command.append(f"{config.frequency_mhz:.6f}".rstrip("0").rstrip("."))
    if config.program is not None:
        command.append(str(config.program))
    return command


def build_nrsc5_diversity_command(config: DiversityConfig) -> list[str]:
    """Build the timestamped analog-FM/HD1 diagnostic decoder command."""
    config.validate()
    command = [config.nrsc5_binary]
    if config.iq_input is not None:
        command.extend(
            [
                "-r",
                expand_local_path(config.iq_input),
                "--iq-input-format",
                config.iq_format,
            ]
        )
    else:
        if config.rtl_tcp:
            command.extend(["-H", config.rtl_tcp])
        else:
            command.extend(["-d", str(config.device_index)])
        if config.gain_db is not None:
            command.extend(["-g", f"{config.gain_db:g}"])
        if config.ppm is not None:
            command.extend(["-p", str(config.ppm)])
        if config.bias_tee:
            command.append("-T")
    if config.save_iq:
        command.extend(["-w", expand_local_path(config.save_iq)])
    command.extend(["--dump-diversity-frames", "-"])
    if config.frequency_mhz is not None:
        command.append(f"{config.frequency_mhz:.6f}".rstrip("0").rstrip("."))
    return command


def build_ffmpeg_command(
    config: ReceiveConfig,
    *,
    programs: Sequence[int] | None = None,
    input_sources: Sequence[str] | None = None,
) -> list[str]:
    """Build an argv list that converts nrsc5 PCM to AAC in MPEG-TS."""
    config.validate()
    if programs is None:
        if config.program is None:
            raise ValueError("discovered programs are required in all-program mode")
        programs = (config.program,)
    else:
        programs = tuple(programs)
    if not programs or len(set(programs)) != len(programs):
        raise ValueError("programs must contain unique HD program numbers")
    if any(not 0 <= program <= 7 for program in programs):
        raise ValueError("HD program must be between 0 and 7")

    filtered = config.program is not None
    if filtered and tuple(programs) != (config.program,):
        raise ValueError("explicit --program cannot be combined with other programs")
    if input_sources is None:
        input_sources = ("pipe:0",) if filtered else ()
    else:
        input_sources = tuple(input_sources)
    if len(input_sources) != len(programs):
        raise ValueError("one FFmpeg input source is required per HD program")

    command = [
        config.ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-abort_on",
        "empty_output",
        "-y" if config.overwrite else "-n",
    ]
    for source in input_sources:
        if config.realtime:
            command.append("-re")
        if filtered:
            command.extend(["-f", "wav", "-i", source])
        else:
            command.extend(
                ["-f", "s16le", "-ar", "44100", "-ac", "2", "-i", source]
            )

    for input_index in range(len(programs)):
        command.extend(["-map", f"{input_index}:a:0"])
    command.extend(
        [
            "-vn",
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-b:a",
            config.audio_bitrate,
            "-ar",
            "44100",
            "-ac",
            "2",
            "-mpegts_service_type",
            "advanced_codec_digital_radio",
            "-mpegts_flags",
            "+resend_headers",
            "-muxdelay",
            "0",
            "-muxpreload",
            "0",
            "-flush_packets",
            "0",
        ]
    )
    if filtered:
        command.extend(
            [
                "-metadata",
                "service_provider=hdradio-cast",
                "-metadata",
                f"service_name={config.resolved_service_name}",
                "-mpegts_service_id",
                "1",
            ]
        )
    else:
        for output_index, program in enumerate(programs):
            command.extend(
                [
                    f"-metadata:p:{output_index}",
                    "service_provider=hdradio-cast",
                    f"-metadata:p:{output_index}",
                    f"service_name={config.service_name_for(program)}",
                    "-program",
                    f"program_num={program + 1}:st={output_index}",
                    "-streamid",
                    f"{output_index}:{0x100 + program}",
                ]
            )
    output = normalise_output(config.output)
    command.extend(["-f", "mpegts", expand_local_path(output)])
    return command


def build_diversity_ffmpeg_command(
    config: DiversityConfig,
    *,
    analog_input: str,
    hd1_input: str,
) -> list[str]:
    """Build one-program/two-track evidence MPEG-TS from aligned raw PCM."""
    config.validate()
    command = [
        config.ffmpeg_binary,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-y" if config.overwrite else "-n",
    ]
    for source in (analog_input, hd1_input):
        command.extend(
            [
                "-f",
                "s16le",
                "-ar",
                "44100",
                "-ac",
                "2",
                "-i",
                expand_local_path(source),
            ]
        )
    command.extend(
        [
            "-map",
            "0:a:0",
            "-map",
            "1:a:0",
            "-vn",
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-b:a",
            config.audio_bitrate,
            "-ar",
            "44100",
            "-ac",
            "2",
            "-metadata:p:0",
            "service_provider=hdradio-cast",
            "-metadata:p:0",
            f"service_name={config.resolved_service_name}",
            "-metadata:s:a:0",
            "title=FM Analog (L+R)",
            "-metadata:s:a:1",
            "title=HD1",
            "-program",
            "program_num=1:st=0:st=1",
            "-streamid",
            "0:0x100",
            "-streamid",
            "1:0x101",
            "-mpegts_service_type",
            "advanced_codec_digital_radio",
            "-mpegts_flags",
            "+resend_headers",
            "-muxdelay",
            "0",
            "-muxpreload",
            "0",
            "-flush_packets",
            "0",
            "-f",
            "mpegts",
            expand_local_path(config.output),
        ]
    )
    return command


def build_ffplay_command(
    source: str,
    *,
    ffplay_binary: str = "ffplay",
    volume: int = 100,
) -> list[str]:
    """Build a low-latency, audio-only ffplay command."""
    command = [
        ffplay_binary,
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nodisp",
        "-autoexit",
        "-volume",
        str(volume),
    ]
    if source.startswith("udp://"):
        command.extend(
            [
                "-fflags",
                "nobuffer",
                "-flags",
                "low_delay",
                "-probesize",
                "32768",
                "-analyzeduration",
                "0",
            ]
        )
    command.append(normalise_media_source(source))
    return command


def format_command(command: list[str]) -> str:
    """Render an argv list for diagnostics; the pipeline never invokes a shell."""
    return shlex.join(command)
