from pathlib import Path
from math import nan
from tempfile import TemporaryDirectory
from unittest import TestCase

from hdradio_cast.errors import ConfigurationError
from hdradio_cast.models import DiversityConfig, ReceiveConfig, normalise_output


class ReceiveConfigTests(TestCase):
    def test_live_frequency_is_valid(self) -> None:
        ReceiveConfig(99.5).validate()

    def test_iq_file_replaces_frequency(self) -> None:
        ReceiveConfig(None, iq_input="capture.cs16", iq_format="cs16").validate()

    def test_frequency_and_iq_are_mutually_exclusive(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "mutually exclusive"):
            ReceiveConfig(99.5, iq_input="capture.cu8").validate()

    def test_program_range(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "between 0 and 7"):
            ReceiveConfig(99.5, program=8).validate()

    def test_hdc_outputs_require_a_program_filter(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "require --program"):
            ReceiveConfig(99.5, save_hdc="capture.hdc").validate()

    def test_nonfinite_duration_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "finite"):
            ReceiveConfig(99.5, duration=nan).validate()

    def test_negative_gain_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "gain"):
            ReceiveConfig(99.5, gain_db=-1).validate()

    def test_existing_output_is_protected(self) -> None:
        with TemporaryDirectory() as directory:
            output = Path(directory, "capture.ts")
            output.touch()
            with self.assertRaisesRegex(ConfigurationError, "already exists"):
                ReceiveConfig(99.5, output=str(output)).validate()

    def test_overwrite_allows_existing_output(self) -> None:
        with TemporaryDirectory() as directory:
            output = Path(directory, "capture.ts")
            output.touch()
            ReceiveConfig(99.5, output=str(output), overwrite=True).validate()

    def test_stdout_cannot_be_shared_with_hdc(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "cannot use stdout"):
            ReceiveConfig(99.5, program=0, save_hdc="-").validate()

    def test_outputs_must_not_collide(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "same path"):
            ReceiveConfig(
                99.5,
                program=0,
                output="capture.bin",
                save_hdc="./capture.bin",
            ).validate()

    def test_iq_input_must_not_be_overwritten(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "same path"):
            ReceiveConfig(
                None,
                iq_input="capture.cu8",
                output="./capture.cu8",
                overwrite=True,
            ).validate()

    def test_udp_packet_size_is_added(self) -> None:
        self.assertEqual(
            normalise_output("udp://239.77.5.1:5000?ttl=1"),
            "udp://239.77.5.1:5000?ttl=1&pkt_size=1316",
        )

    def test_udp_packet_size_is_preserved(self) -> None:
        self.assertEqual(
            normalise_output("udp://127.0.0.1:5000?pkt_size=188"),
            "udp://127.0.0.1:5000?pkt_size=188",
        )

    def test_protocol_like_file_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "unsupported output"):
            ReceiveConfig(99.5, output="pipe:2").validate()

    def test_leading_dash_output_becomes_an_absolute_file(self) -> None:
        self.assertEqual(
            normalise_output("-capture.ts"),
            str(Path("-capture.ts").resolve()),
        )

    def test_udp_fragment_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "fragment"):
            normalise_output("udp://127.0.0.1:5000#unexpected")

    def test_udp_zero_port_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "between 1 and 65535"):
            normalise_output("udp://127.0.0.1:0")

    def test_sidecars_cannot_be_nested_in_aas_directory(self) -> None:
        with TemporaryDirectory() as directory_name:
            aas = Path(directory_name, "aas")
            with self.assertRaisesRegex(ConfigurationError, "inside the AAS"):
                ReceiveConfig(
                    99.5,
                    output=str(aas / "nested" / "capture.ts"),
                    aas_dir=str(aas),
                ).validate()

    def test_analysis_transport_must_not_collide_with_audio(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "same path"):
            ReceiveConfig(
                99.5,
                program=0,
                output="capture.ts",
                analysis_output="./capture.ts",
            ).validate()

    def test_analysis_transport_must_use_a_distinct_udp_endpoint(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "different UDP"):
            ReceiveConfig(
                99.5,
                program=0,
                output="udp://LOCALHOST:5000?ttl=1",
                analysis_output="udp://localhost:5000",
            ).validate()

    def test_windows_drive_path_is_not_treated_as_a_url(self) -> None:
        value = normalise_output(r"C:\captures\radio.ts")
        self.assertNotIn("unsupported", value)

    def test_windows_unc_path_is_not_treated_as_a_url(self) -> None:
        value = normalise_output(r"\\server\share\radio.ts")
        self.assertNotIn("unsupported", value)


class DiversityConfigTests(TestCase):
    def test_live_and_iq_sources_validate(self) -> None:
        DiversityConfig(99.5, output="monitor.ts").validate()
        DiversityConfig(
            None,
            iq_input="capture.cs16",
            iq_format="cs16",
            output="monitor.ts",
        ).validate()

    def test_transport_must_be_a_local_file(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "local MPEG-TS"):
            DiversityConfig(99.5, output="-").validate()
        with self.assertRaisesRegex(ConfigurationError, "local MPEG-TS"):
            DiversityConfig(99.5, output="udp://127.0.0.1:5000").validate()

    def test_sidecars_must_be_local_files(self) -> None:
        for values in (
            {"save_iq": "-"},
            {"metadata_jsonl": "udp://127.0.0.1:5000"},
        ):
            with self.subTest(values=values), self.assertRaises(ConfigurationError):
                DiversityConfig(99.5, **values).validate()

    def test_outputs_must_not_collide(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "same path"):
            DiversityConfig(
                99.5,
                output="monitor.ts",
                report="./monitor.ts",
            ).validate()

    def test_measurement_bounds_are_validated(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "tolerance"):
            DiversityConfig(99.5, tolerance_samples=-1).validate()
        with self.assertRaisesRegex(ConfigurationError, "maximum offset"):
            DiversityConfig(99.5, max_offset_seconds=20).validate()
        with self.assertRaisesRegex(ConfigurationError, "minimum correlation"):
            DiversityConfig(99.5, minimum_correlation=0).validate()

    def test_existing_evidence_is_protected(self) -> None:
        with TemporaryDirectory() as directory_name:
            output = Path(directory_name, "monitor.ts")
            output.touch()
            with self.assertRaisesRegex(ConfigurationError, "already exists"):
                DiversityConfig(99.5, output=str(output)).validate()
