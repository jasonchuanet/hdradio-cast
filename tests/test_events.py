import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from hdradio_cast.events import EventSink, parse_nrsc5_line


class EventParserTests(TestCase):
    def test_mer(self) -> None:
        event = parse_nrsc5_line(
            "12:00:01 MER: 12.3 dB (lower), 10.8 dB (upper)"
        )
        self.assertEqual(event["event"], "mer")
        self.assertEqual(event["lower_db"], 12.3)
        self.assertEqual(event["upper_db"], 10.8)

    def test_ber(self) -> None:
        event = parse_nrsc5_line(
            "12:00:01 BER: 0.002000, avg: 0.003000, min: 0.001000, max: 0.010000"
        )
        self.assertEqual(event["event"], "ber")
        self.assertEqual(event["current"], 0.002)

    def test_title(self) -> None:
        event = parse_nrsc5_line("12:00:01 Title: Test Transmission")
        self.assertEqual(event["event"], "title")
        self.assertEqual(event["value"], "Test Transmission")

    def test_frequency_offset_keeps_unit_in_field_name(self) -> None:
        event = parse_nrsc5_line("12:00:01 Frequency offset: 99 Hz")
        self.assertEqual(event["event"], "frequency_offset")
        self.assertEqual(event["hz"], 99.0)
        self.assertNotIn("hz_hz", event)

    def test_empty_text_field_is_structured(self) -> None:
        event = parse_nrsc5_line("12:00:01 Artist:")
        self.assertEqual(event["event"], "artist")
        self.assertEqual(event["value"], "")

    def test_unknown_line_is_preserved(self) -> None:
        event = parse_nrsc5_line("12:00:01 A future upstream event")
        self.assertEqual(event["event"], "log")
        self.assertEqual(event["message"], "A future upstream event")


class _FailingHandle:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def write(self, _value: str) -> None:
        self.started.set()
        self.release.wait(timeout=2)
        raise OSError("simulated full disk")

    def close(self) -> None:
        return None


class EventSinkTests(TestCase):
    def test_concurrent_write_failure_disables_sink_without_race(self) -> None:
        sink = EventSink(None)
        handle = _FailingHandle()
        sink._handle = handle
        failures: list[BaseException] = []

        def write() -> None:
            try:
                sink.write_event({"event": "test"})
            except BaseException as exc:
                failures.append(exc)

        first = threading.Thread(target=write)
        second = threading.Thread(target=write)
        first.start()
        self.assertTrue(handle.started.wait(timeout=2))
        second.start()
        handle.release.set()
        first.join(timeout=2)
        second.join(timeout=2)

        self.assertFalse(failures)
        self.assertIsInstance(sink.error, OSError)

    def test_written_events_have_ordered_sequence_and_timestamps(self) -> None:
        with TemporaryDirectory() as directory_name:
            path = Path(directory_name, "events.jsonl")
            with (
                patch(
                    "hdradio_cast.events._utc_now",
                    side_effect=[
                        "2026-07-27T00:00:01.000Z",
                        "2026-07-27T00:00:00.000Z",
                    ],
                ),
                EventSink(str(path)) as sink,
            ):
                sink.write_event({"event": "first"})
                sink.write_event({"event": "second"})

            records = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([record["sequence"] for record in records], [0, 1])
            self.assertEqual(
                [record["timestamp"] for record in records],
                [
                    "2026-07-27T00:00:01.000Z",
                    "2026-07-27T00:00:01.000Z",
                ],
            )
