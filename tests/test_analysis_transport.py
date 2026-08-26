from __future__ import annotations

import io
import socket
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from hdradio_cast.analysis_transport import (
    HDC_PID,
    PAT_PID,
    PMT_PID,
    TS_PACKET_SIZE,
    UDP_MAX_DATAGRAM,
    HdcMpegTsWriter,
    HdcTransportError,
    InvalidHdcFrameError,
    TruncatedHdcFrameError,
    extract_hdc_from_mpegts,
    iter_hdc_from_mpegts,
    iter_hdc_frames,
    mpeg2_crc32,
    mux_hdc_to_mpegts,
    validate_hdc_frame,
)


def _hdc_frame(payload: bytes) -> bytes:
    frame_length = 7 + len(payload)
    if frame_length > 0x1FFF:
        raise ValueError("test frame exceeds the ADTS length field")
    header = bytearray(b"\xFF\xF9\x50\x80\x00\x1F\xFC")
    header[3] = (header[3] & 0xFC) | ((frame_length >> 11) & 0x03)
    header[4] = (frame_length >> 3) & 0xFF
    header[5] = (header[5] & 0x1F) | ((frame_length & 0x07) << 5)
    return bytes(header) + payload


def _packets(stream: bytes) -> list[bytes]:
    if len(stream) % TS_PACKET_SIZE:
        raise AssertionError("transport stream is not packet aligned")
    packets = [
        stream[offset : offset + TS_PACKET_SIZE]
        for offset in range(0, len(stream), TS_PACKET_SIZE)
    ]
    if not all(packet[0] == 0x47 for packet in packets):
        raise AssertionError("transport stream lost sync")
    return packets


def _pid(packet: bytes) -> int:
    return ((packet[1] & 0x1F) << 8) | packet[2]


def _payload(packet: bytes) -> bytes:
    adaptation_control = (packet[3] >> 4) & 0x03
    if adaptation_control == 1:
        return packet[4:]
    if adaptation_control == 3:
        return packet[5 + packet[4] :]
    return b""


def _payload_offset(packet: bytes) -> int:
    adaptation_control = (packet[3] >> 4) & 0x03
    if adaptation_control == 1:
        return 4
    if adaptation_control == 3:
        return 5 + packet[4]
    raise AssertionError("packet has no payload")


def _section(packet: bytes) -> bytes:
    payload = _payload(packet)
    pointer = payload[0]
    start = 1 + pointer
    section_length = ((payload[start + 1] & 0x03) << 8) | payload[start + 2]
    return payload[start : start + 3 + section_length]


def _pes_payloads(packets: list[bytes]) -> list[bytes]:
    records: list[bytearray] = []
    for packet in packets:
        if _pid(packet) != HDC_PID:
            continue
        if packet[1] & 0x40:
            records.append(bytearray())
        if not records:
            raise AssertionError("PES continuation appeared before its start")
        records[-1].extend(_payload(packet))

    result: list[bytes] = []
    for record in records:
        packet_length = int.from_bytes(record[4:6], "big")
        pes = bytes(record[: 6 + packet_length])
        if pes[:4] != b"\x00\x00\x01\xBD":
            raise AssertionError("unexpected PES stream id")
        payload_start = 9 + pes[8]
        result.append(pes[payload_start:])
    return result


def _transport_stream(frames: list[bytes], *, psi_interval: int = 32) -> bytes:
    output = io.BytesIO()
    with HdcMpegTsWriter(output, psi_interval=psi_interval) as writer:
        for frame in frames:
            writer.write_frame(frame)
    return output.getvalue()


def _replace_psi_section(
    stream: bytes,
    packet_index: int,
    update: Callable[[bytearray], None],
) -> bytes:
    packets = [bytearray(packet) for packet in _packets(stream)]
    packet = packets[packet_index]
    section = bytearray(_section(bytes(packet)))
    update(section)
    section[-4:] = mpeg2_crc32(bytes(section[:-4])).to_bytes(4, "big")
    start = _payload_offset(packet) + 1 + packet[_payload_offset(packet)]
    packet[start : start + len(section)] = section
    return b"".join(bytes(item) for item in packets)


class _ShortReader(io.BytesIO):
    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = 2
        return super().read(min(size, 2))


class HdcFrameTests(TestCase):
    def test_short_reads_are_reassembled_and_clean_eof_is_allowed(self) -> None:
        frames = [_hdc_frame(b"one"), _hdc_frame(bytes(range(50)))]
        self.assertEqual(
            list(iter_hdc_frames(_ShortReader(b"".join(frames)))),
            frames,
        )
        self.assertEqual(list(iter_hdc_frames(io.BytesIO())), [])

    def test_truncated_header_and_payload_are_rejected(self) -> None:
        with self.assertRaisesRegex(TruncatedHdcFrameError, "header"):
            list(iter_hdc_frames(io.BytesIO(b"\xFF\xF9\x00")))

        frame = _hdc_frame(b"payload")
        with self.assertRaisesRegex(TruncatedHdcFrameError, "payload"):
            list(iter_hdc_frames(io.BytesIO(frame[:-1])))

    def test_invalid_envelope_is_rejected(self) -> None:
        bad_sync = bytearray(_hdc_frame(b"x"))
        bad_sync[0] = 0
        with self.assertRaisesRegex(InvalidHdcFrameError, "sync"):
            validate_hdc_frame(bytes(bad_sync))

        crc_header = bytearray(_hdc_frame(b"x"))
        crc_header[1] &= 0xFE
        with self.assertRaisesRegex(InvalidHdcFrameError, "seven-byte"):
            validate_hdc_frame(bytes(crc_header))

        mismatched = _hdc_frame(b"x") + b"extra"
        with self.assertRaisesRegex(InvalidHdcFrameError, "mismatch"):
            validate_hdc_frame(mismatched)


class HdcMpegTsTests(TestCase):
    def test_tables_crc_descriptor_continuity_and_exact_pes_round_trip(self) -> None:
        frames = [
            _hdc_frame(bytes(range(37))),
            _hdc_frame(bytes(index % 251 for index in range(1800))),
        ]
        output = io.BytesIO()
        sidecar = io.BytesIO()

        count = mux_hdc_to_mpegts(
            io.BytesIO(b"".join(frames)),
            output,
            sidecar=sidecar,
        )

        self.assertEqual(count, 2)
        self.assertEqual(sidecar.getvalue(), b"".join(frames))
        packets = _packets(output.getvalue())
        self.assertEqual(_pid(packets[0]), PAT_PID)
        self.assertEqual(_pid(packets[1]), PMT_PID)

        pat = _section(packets[0])
        pmt = _section(packets[1])
        self.assertEqual(pat[0], 0x00)
        self.assertEqual(pmt[0], 0x02)
        self.assertEqual(mpeg2_crc32(pat), 0)
        self.assertEqual(mpeg2_crc32(pmt), 0)

        pat_program_pid = ((pat[10] & 0x1F) << 8) | pat[11]
        self.assertEqual(pat_program_pid, PMT_PID)
        pmt_stream_offset = 12 + (((pmt[10] & 0x0F) << 8) | pmt[11])
        self.assertEqual(pmt[pmt_stream_offset], 0x06)
        elementary_pid = (
            ((pmt[pmt_stream_offset + 1] & 0x1F) << 8)
            | pmt[pmt_stream_offset + 2]
        )
        self.assertEqual(elementary_pid, HDC_PID)
        descriptor_length = (
            ((pmt[pmt_stream_offset + 3] & 0x0F) << 8)
            | pmt[pmt_stream_offset + 4]
        )
        self.assertEqual(
            pmt[
                pmt_stream_offset + 5 :
                pmt_stream_offset + 5 + descriptor_length
            ],
            b"\x05\x04HDRD",
        )

        self.assertEqual(_pes_payloads(packets), frames)
        expected_counter: dict[int, int] = {}
        for packet in packets:
            pid = _pid(packet)
            counter = packet[3] & 0x0F
            self.assertEqual(counter, expected_counter.get(pid, 0))
            expected_counter[pid] = (counter + 1) & 0x0F

    def test_program_tables_repeat_at_configured_frame_interval(self) -> None:
        frames = [_hdc_frame(bytes((index,))) for index in range(3)]
        output = io.BytesIO()
        with HdcMpegTsWriter(output, psi_interval=2) as writer:
            for frame in frames:
                writer.write_frame(frame)
            self.assertEqual(writer.frame_count, 3)
            self.assertEqual(writer.packet_count, 7)

        self.assertEqual(
            [_pid(packet) for packet in _packets(output.getvalue())],
            [PAT_PID, PMT_PID, HDC_PID, HDC_PID, PAT_PID, PMT_PID, HDC_PID],
        )

    def test_invalid_frame_does_not_reach_sidecar_or_private_pid(self) -> None:
        output = io.BytesIO()
        sidecar = io.BytesIO()
        writer = HdcMpegTsWriter(output, sidecar=sidecar)
        with self.assertRaises(InvalidHdcFrameError):
            writer.write_frame(b"not a frame")
        writer.close()

        self.assertEqual(sidecar.getvalue(), b"")
        self.assertEqual(
            [_pid(packet) for packet in _packets(output.getvalue())],
            [PAT_PID, PMT_PID],
        )

    def test_local_targets_refuse_overwrite_and_preserve_exact_sidecar(self) -> None:
        frame = _hdc_frame(b"opaque")
        with TemporaryDirectory() as directory_name:
            directory = Path(directory_name)
            output = directory / "analysis.ts"
            sidecar = directory / "capture.hdc"
            output.write_bytes(b"keep")

            with self.assertRaises(FileExistsError):
                mux_hdc_to_mpegts(
                    io.BytesIO(frame),
                    output,
                    sidecar=sidecar,
                )
            self.assertEqual(output.read_bytes(), b"keep")

            count = mux_hdc_to_mpegts(
                io.BytesIO(frame),
                output,
                overwrite=True,
                sidecar=sidecar,
            )
            self.assertEqual(count, 1)
            self.assertEqual(sidecar.read_bytes(), frame)
            self.assertEqual(_pes_payloads(_packets(output.read_bytes())), [frame])

    def test_destination_and_sidecar_must_be_distinct(self) -> None:
        shared = io.BytesIO()
        with self.assertRaisesRegex(HdcTransportError, "different"):
            HdcMpegTsWriter(shared, sidecar=shared)

        with TemporaryDirectory() as directory_name:
            target = Path(directory_name) / "same"
            with self.assertRaisesRegex(HdcTransportError, "different"):
                HdcMpegTsWriter(target, sidecar=target)

    def test_udp_batches_seven_packets_and_flushes_partial_batch(self) -> None:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver.bind(("127.0.0.1", 0))
        except PermissionError:
            receiver.close()
            self.skipTest("sandbox does not permit loopback UDP sockets")
        receiver.settimeout(2)
        port = receiver.getsockname()[1]
        frame = _hdc_frame(bytes(index % 251 for index in range(1993)))
        try:
            count = mux_hdc_to_mpegts(
                io.BytesIO(frame),
                f"udp://127.0.0.1:{port}",
            )
            datagrams = [receiver.recv(UDP_MAX_DATAGRAM) for _ in range(2)]
        finally:
            receiver.close()

        self.assertEqual(count, 1)
        self.assertEqual(
            [len(datagram) for datagram in datagrams],
            [UDP_MAX_DATAGRAM, 6 * TS_PACKET_SIZE],
        )
        self.assertTrue(
            all(
                datagram[offset] == 0x47
                for datagram in datagrams
                for offset in range(0, len(datagram), TS_PACKET_SIZE)
            )
        )

    def test_invalid_settings_are_rejected(self) -> None:
        with self.assertRaisesRegex(HdcTransportError, "PSI interval"):
            HdcMpegTsWriter(io.BytesIO(), psi_interval=0)
        with self.assertRaisesRegex(HdcTransportError, "UDP destination"):
            HdcMpegTsWriter("udp://127.0.0.1")
        with self.assertRaisesRegex(HdcTransportError, "unsupported"):
            HdcMpegTsWriter("tcp://127.0.0.1:5000")


class HdcMpegTsExtractionTests(TestCase):
    def test_strict_extractor_round_trips_repeated_tables_and_large_pes(self) -> None:
        frames = [
            _hdc_frame(bytes((index,)) * (index + 1))
            for index in range(40)
        ]
        frames.append(
            _hdc_frame(bytes(index % 251 for index in range(3000)))
        )
        transport = _transport_stream(frames, psi_interval=7)

        self.assertEqual(
            list(iter_hdc_from_mpegts(_ShortReader(transport))),
            frames,
        )
        extracted = io.BytesIO()
        count = extract_hdc_from_mpegts(io.BytesIO(transport), extracted)
        self.assertEqual(count, len(frames))
        self.assertEqual(extracted.getvalue(), b"".join(frames))

    def test_tables_only_stream_is_valid_and_extracts_zero_frames(self) -> None:
        transport = _transport_stream([])
        self.assertEqual(list(iter_hdc_from_mpegts(io.BytesIO(transport))), [])

    def test_extraction_output_refuses_overwrite(self) -> None:
        frame = _hdc_frame(b"preserve")
        transport = _transport_stream([frame])
        with TemporaryDirectory() as directory_name:
            output = Path(directory_name) / "capture.hdc"
            output.write_bytes(b"existing")
            with self.assertRaises(FileExistsError):
                extract_hdc_from_mpegts(io.BytesIO(transport), output)
            self.assertEqual(output.read_bytes(), b"existing")

            count = extract_hdc_from_mpegts(
                io.BytesIO(transport),
                output,
                overwrite=True,
            )
            self.assertEqual(count, 1)
            self.assertEqual(output.read_bytes(), frame)

    def test_packet_sync_truncation_and_continuity_corruption_are_rejected(
        self,
    ) -> None:
        transport = _transport_stream(
            [_hdc_frame(bytes(index % 251 for index in range(1000)))]
        )

        bad_sync = bytearray(transport)
        bad_sync[0] = 0
        with self.assertRaisesRegex(HdcTransportError, "sync"):
            list(iter_hdc_from_mpegts(io.BytesIO(bad_sync)))

        with self.assertRaisesRegex(HdcTransportError, "truncated MPEG-TS"):
            list(iter_hdc_from_mpegts(io.BytesIO(transport[:-1])))

        packets = [bytearray(packet) for packet in _packets(transport)]
        hdc_indexes = [
            index
            for index, packet in enumerate(packets)
            if _pid(packet) == HDC_PID
        ]
        self.assertGreater(len(hdc_indexes), 1)
        first_counter = packets[hdc_indexes[0]][3] & 0x0F
        second = packets[hdc_indexes[1]]
        second[3] = (second[3] & 0xF0) | first_counter
        with self.assertRaisesRegex(HdcTransportError, "continuity"):
            list(
                iter_hdc_from_mpegts(
                    io.BytesIO(b"".join(bytes(packet) for packet in packets))
                )
            )

    def test_pat_and_pmt_crc_or_registration_corruption_is_rejected(self) -> None:
        transport = _transport_stream([_hdc_frame(b"one")])

        bad_crc = bytearray(transport)
        bad_crc[8] ^= 0x01
        with self.assertRaisesRegex(HdcTransportError, "PSI CRC"):
            list(iter_hdc_from_mpegts(io.BytesIO(bad_crc)))

        no_registration = _replace_psi_section(
            transport,
            1,
            lambda section: section.__setitem__(
                section.index(b"HDRD"),
                ord("X"),
            ),
        )
        with self.assertRaisesRegex(HdcTransportError, "HDRD registration"):
            list(iter_hdc_from_mpegts(io.BytesIO(no_registration)))

        wrong_stream_type = _replace_psi_section(
            transport,
            1,
            lambda section: section.__setitem__(
                section.index(b"\x06\xE1\x01"),
                0x0F,
            ),
        )
        with self.assertRaisesRegex(HdcTransportError, "stream type"):
            list(iter_hdc_from_mpegts(io.BytesIO(wrong_stream_type)))

    def test_missing_tables_are_rejected(self) -> None:
        transport = _transport_stream([_hdc_frame(b"one")])
        packets = _packets(transport)
        with self.assertRaisesRegex(HdcTransportError, "PMT precedes"):
            list(iter_hdc_from_mpegts(io.BytesIO(b"".join(packets[1:]))))
        with self.assertRaisesRegex(HdcTransportError, "no valid HDRD PMT"):
            list(iter_hdc_from_mpegts(io.BytesIO(packets[0])))

    def test_pes_structure_length_and_embedded_hdc_are_validated(self) -> None:
        transport = _transport_stream([_hdc_frame(b"opaque")])
        packets = [bytearray(packet) for packet in _packets(transport)]
        hdc_packet = next(packet for packet in packets if _pid(packet) == HDC_PID)
        start = _payload_offset(hdc_packet)

        bad_start_packets = [bytearray(packet) for packet in packets]
        bad_start = next(
            packet for packet in bad_start_packets if _pid(packet) == HDC_PID
        )
        bad_start[_payload_offset(bad_start)] = 0x01
        with self.assertRaisesRegex(HdcTransportError, "PES start"):
            list(
                iter_hdc_from_mpegts(
                    io.BytesIO(
                        b"".join(bytes(packet) for packet in bad_start_packets)
                    )
                )
            )

        bad_header_packets = [bytearray(packet) for packet in packets]
        bad_header = next(
            packet for packet in bad_header_packets if _pid(packet) == HDC_PID
        )
        bad_header[_payload_offset(bad_header) + 6] = 0x00
        with self.assertRaisesRegex(HdcTransportError, "optional header"):
            list(
                iter_hdc_from_mpegts(
                    io.BytesIO(
                        b"".join(bytes(packet) for packet in bad_header_packets)
                    )
                )
            )

        bad_hdc_packets = [bytearray(packet) for packet in packets]
        bad_hdc = next(
            packet for packet in bad_hdc_packets if _pid(packet) == HDC_PID
        )
        bad_hdc[_payload_offset(bad_hdc) + 9] = 0x00
        with self.assertRaisesRegex(HdcTransportError, "invalid HDC record"):
            list(
                iter_hdc_from_mpegts(
                    io.BytesIO(
                        b"".join(bytes(packet) for packet in bad_hdc_packets)
                    )
                )
            )

        # Keep this assertion tied to the known PES layout so accidental test
        # mutations cannot silently target adaptation stuffing.
        self.assertEqual(bytes(hdc_packet[start : start + 4]), b"\x00\x00\x01\xBD")
