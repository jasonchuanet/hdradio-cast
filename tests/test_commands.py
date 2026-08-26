from pathlib import Path
from unittest import TestCase

from hdradio_cast.commands import (
    build_diversity_ffmpeg_command,
    build_ffmpeg_command,
    build_ffplay_command,
    build_nrsc5_command,
    build_nrsc5_diversity_command,
)
from hdradio_cast.models import DiversityConfig, ReceiveConfig


class CommandBuilderTests(TestCase):
    def test_default_nrsc5_command_emits_all_program_frames(self) -> None:
        self.assertEqual(
            build_nrsc5_command(ReceiveConfig(99.5)),
            [
                "nrsc5",
                "-d",
                "0",
                "--dump-audio-frames",
                "-",
                "99.5",
            ],
        )

    def test_live_nrsc5_command(self) -> None:
        config = ReceiveConfig(
            99.5,
            program=2,
            device_index=1,
            gain_db=36.4,
            ppm=-2,
            save_iq="rf.cu8",
            save_hdc="audio.hdc",
        )
        self.assertEqual(
            build_nrsc5_command(config),
            [
                "nrsc5",
                "-d",
                "1",
                "-g",
                "36.4",
                "-p",
                "-2",
                "-w",
                str(Path("rf.cu8").resolve()),
                "--dump-hdc",
                str(Path("audio.hdc").resolve()),
                "-o",
                "-",
                "-t",
                "wav",
                "99.5",
                "2",
            ],
        )

    def test_iq_nrsc5_command(self) -> None:
        config = ReceiveConfig(
            None, iq_input="capture.cs16", iq_format="cs16", program=1
        )
        self.assertEqual(
            build_nrsc5_command(config),
            [
                "nrsc5",
                "-r",
                str(Path("capture.cs16").resolve()),
                "--iq-input-format",
                "cs16",
                "-o",
                "-",
                "-t",
                "wav",
                "1",
            ],
        )

    def test_internal_hdc_pipe_overrides_sidecar_path(self) -> None:
        command = build_nrsc5_command(
            ReceiveConfig(99.5, program=0, save_hdc="capture.hdc"),
            hdc_output="/dev/fd/9",
        )
        index = command.index("--dump-hdc")
        self.assertEqual(command[index + 1], "/dev/fd/9")

    def test_ffmpeg_outputs_aac_mpegts(self) -> None:
        command = build_ffmpeg_command(
            ReceiveConfig(90.5, program=0, output="udp://127.0.0.1:5000")
        )
        self.assertIn("aac", command)
        self.assertIn("aac_low", command)
        self.assertIn("mpegts", command)
        self.assertEqual(
            command[-1], "udp://127.0.0.1:5000?pkt_size=1316"
        )

    def test_ffmpeg_maps_each_discovered_program(self) -> None:
        command = build_ffmpeg_command(
            ReceiveConfig(89.1),
            programs=(0, 1),
            input_sources=("pipe:3", "pipe:5"),
        )
        self.assertEqual(command.count("-map"), 2)
        self.assertIn("program_num=1:st=0", command)
        self.assertIn("program_num=2:st=1", command)
        self.assertIn("service_name=89.1 FM HD1", command)
        self.assertIn("service_name=89.1 FM HD2", command)

    def test_duration_is_supervised_not_media_time(self) -> None:
        command = build_ffmpeg_command(
            ReceiveConfig(90.5, program=0, output="capture.ts", duration=30)
        )
        self.assertNotIn("-t", command)

    def test_ffplay_is_audio_only(self) -> None:
        command = build_ffplay_command("capture.ts", volume=75)
        self.assertIn("-nodisp", command)
        self.assertEqual(command[-1], str(Path("capture.ts").resolve()))

    def test_diversity_decoder_uses_dedicated_protocol(self) -> None:
        command = build_nrsc5_diversity_command(
            DiversityConfig(
                89.1,
                output="monitor.ts",
                gain_db=37.2,
                ppm=1,
                save_iq="monitor.cu8",
            )
        )
        self.assertEqual(
            command,
            [
                "nrsc5",
                "-d",
                "0",
                "-g",
                "37.2",
                "-p",
                "1",
                "-w",
                str(Path("monitor.cu8").resolve()),
                "--dump-diversity-frames",
                "-",
                "89.1",
            ],
        )

    def test_diversity_transport_has_two_fixed_pids_in_one_program(self) -> None:
        command = build_diversity_ffmpeg_command(
            DiversityConfig(89.1, output="monitor.ts"),
            analog_input="analog.raw",
            hd1_input="hd1.raw",
        )
        self.assertEqual(command.count("-map"), 2)
        self.assertIn("program_num=1:st=0:st=1", command)
        self.assertIn("0:0x100", command)
        self.assertIn("1:0x101", command)
        self.assertIn("service_name=89.1 FM Diversity Monitor", command)
