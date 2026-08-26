import io
import struct
from unittest import TestCase

from hdradio_cast.program_stream import (
    AudioFrame,
    ProgramManifest,
    ProgramStreamError,
    iter_program_records,
)


def _header(record_type: int, value: int, count: int = 0) -> bytes:
    return b"HAP1" + bytes((record_type, value)) + count.to_bytes(2, "big")


class ProgramStreamTests(TestCase):
    def test_audio_and_manifest_records_are_parsed(self) -> None:
        pcm = struct.pack("<hhhh", 1, -1, 2, -2)
        source = io.BytesIO(
            _header(2, 0b00000101)
            + _header(1, 0, 4)
            + pcm
            + _header(1, 2, 4)
            + pcm
        )
        self.assertEqual(
            list(iter_program_records(source)),
            [
                ProgramManifest((0, 2)),
                AudioFrame(0, pcm),
                AudioFrame(2, pcm),
            ],
        )

    def test_short_reads_are_reassembled(self) -> None:
        payload = _header(1, 1, 2) + struct.pack("<hh", 10, 20)

        class ShortReader(io.BytesIO):
            def read(self, size: int = -1) -> bytes:
                return super().read(min(size, 1))

        self.assertEqual(
            list(iter_program_records(ShortReader(payload))),
            [AudioFrame(1, struct.pack("<hh", 10, 20))],
        )

    def test_wrong_magic_and_truncation_are_rejected(self) -> None:
        with self.assertRaisesRegex(ProgramStreamError, "HAP1"):
            list(iter_program_records(io.BytesIO(b"RIFFxxxx")))
        with self.assertRaisesRegex(ProgramStreamError, "truncated"):
            list(iter_program_records(io.BytesIO(_header(1, 0, 2) + b"x")))
