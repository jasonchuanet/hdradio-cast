"""Byte-preserving transport of opaque HDC records in MPEG-TS.

``nrsc5 --dump-hdc`` writes one HDC record at a time behind a seven-byte,
ADTS-looking header.  The payload is not interoperable AAC, so this module
deliberately identifies it as private data instead of assigning an AAC stream
type.  Every input record is preserved byte-for-byte as one ``private_stream_1``
PES payload.

The generated single-program transport stream uses:

* PID 0x0000 for the PAT;
* PID 0x1000 for the PMT;
* PID 0x0101 for HDC private data;
* PMT stream type 0x06 with a ``HDRD`` registration descriptor.

No external package or media tool is required.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import BinaryIO, Iterator
from urllib.parse import urlsplit

TS_PACKET_SIZE = 188
UDP_PACKET_BATCH = 7
UDP_MAX_DATAGRAM = TS_PACKET_SIZE * UDP_PACKET_BATCH

PAT_PID = 0x0000
HDC_PID = 0x0101
PMT_PID = 0x1000
NULL_PID = 0x1FFF

_HDC_HEADER_SIZE = 7
_PES_PRIVATE_STREAM_1 = 0xBD
_REGISTRATION_DESCRIPTOR = b"\x05\x04HDRD"


class HdcTransportError(ValueError):
    """Base class for malformed HDC input or invalid transport settings."""


class InvalidHdcFrameError(HdcTransportError):
    """An HDC record has an invalid or inconsistent seven-byte header."""


class TruncatedHdcFrameError(HdcTransportError):
    """An HDC input stream ended in the middle of a record."""


def mpeg2_crc32(data: bytes) -> int:
    """Return the non-reflected CRC-32/MPEG-2 value for *data*."""
    crc = 0xFFFFFFFF
    for octet in data:
        crc ^= octet << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


def _read_exact(
    source: BinaryIO,
    size: int,
    *,
    allow_clean_eof: bool = False,
    description: str,
) -> bytes | None:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = source.read(size - received)
        if isinstance(chunk, str):
            raise TypeError("HDC source must be opened in binary mode")
        if not chunk:
            if received == 0 and allow_clean_eof:
                return None
            raise TruncatedHdcFrameError(
                f"truncated HDC {description}: expected {size} bytes, "
                f"received {received}"
            )
        if len(chunk) > size - received:
            raise HdcTransportError(
                "HDC source returned more bytes than requested"
            )
        chunks.append(bytes(chunk))
        received += len(chunk)
    return b"".join(chunks)


def _declared_frame_length(header: bytes) -> int:
    return (
        ((header[3] & 0x03) << 11)
        | (header[4] << 3)
        | ((header[5] & 0xE0) >> 5)
    )


def validate_hdc_frame(frame: bytes) -> None:
    """Validate one complete ADTS-wrapped HDC record.

    Only envelope properties are interpreted.  HDC codec bytes remain opaque.
    """
    if len(frame) < _HDC_HEADER_SIZE:
        raise InvalidHdcFrameError(
            f"HDC frame is shorter than its {_HDC_HEADER_SIZE}-byte header"
        )
    header = frame[:_HDC_HEADER_SIZE]
    if header[0] != 0xFF or header[1] & 0xF0 != 0xF0:
        raise InvalidHdcFrameError("invalid HDC frame sync word")
    if header[1] & 0x06:
        raise InvalidHdcFrameError("invalid non-zero layer in HDC frame header")
    if not header[1] & 0x01:
        raise InvalidHdcFrameError(
            "HDC record does not use the expected seven-byte header"
        )

    declared_length = _declared_frame_length(header)
    if declared_length < _HDC_HEADER_SIZE:
        raise InvalidHdcFrameError(
            f"invalid HDC frame length {declared_length}"
        )
    if declared_length != len(frame):
        raise InvalidHdcFrameError(
            f"HDC frame length mismatch: header declares {declared_length}, "
            f"received {len(frame)}"
        )


def iter_hdc_frames(source: BinaryIO) -> Iterator[bytes]:
    """Yield complete HDC records from a binary ``nrsc5 --dump-hdc`` stream."""
    while True:
        header = _read_exact(
            source,
            _HDC_HEADER_SIZE,
            allow_clean_eof=True,
            description="header",
        )
        if header is None:
            return

        if header[0] != 0xFF or header[1] & 0xF0 != 0xF0:
            raise InvalidHdcFrameError("invalid HDC frame sync word")
        if header[1] & 0x06:
            raise InvalidHdcFrameError(
                "invalid non-zero layer in HDC frame header"
            )
        if not header[1] & 0x01:
            raise InvalidHdcFrameError(
                "HDC record does not use the expected seven-byte header"
            )

        frame_length = _declared_frame_length(header)
        if frame_length < _HDC_HEADER_SIZE:
            raise InvalidHdcFrameError(
                f"invalid HDC frame length {frame_length}"
            )
        payload = _read_exact(
            source,
            frame_length - _HDC_HEADER_SIZE,
            description="payload",
        )
        assert payload is not None
        frame = header + payload
        validate_hdc_frame(frame)
        yield frame


def _write_all(stream: BinaryIO, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = stream.write(view[written:])
        if count is None:
            # Buffered binary writers may document a ``None`` return despite
            # accepting all data.  Flush errors still propagate at close.
            return
        if count <= 0:
            raise OSError("binary destination accepted no data")
        written += count


class _BinaryTarget:
    def __init__(self, stream: BinaryIO, *, owned: bool) -> None:
        self.stream = stream
        self.owned = owned
        self.closed = False

    def write(self, data: bytes) -> None:
        if self.closed:
            raise ValueError("binary target is closed")
        _write_all(self.stream, data)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.owned:
            self.stream.close()
        else:
            self.stream.flush()


class _FilePacketSink:
    def __init__(self, target: _BinaryTarget) -> None:
        self.target = target

    def write_packet(self, packet: bytes) -> None:
        self.target.write(packet)

    def close(self) -> None:
        self.target.close()


class _UdpPacketSink:
    def __init__(self, uri: str) -> None:
        parts = urlsplit(uri)
        try:
            port = parts.port
            username = parts.username
            password = parts.password
        except ValueError as exc:
            raise HdcTransportError(f"invalid UDP destination: {exc}") from exc
        if (
            parts.scheme != "udp"
            or not parts.hostname
            or port is None
            or username is not None
            or password is not None
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise HdcTransportError(
                "UDP destination must use udp://HOST:PORT without "
                "credentials, a path, query, or fragment"
            )
        if not 1 <= port <= 65535:
            raise HdcTransportError("UDP destination port is out of range")

        addresses = socket.getaddrinfo(
            parts.hostname,
            port,
            type=socket.SOCK_DGRAM,
        )
        if not addresses:
            raise OSError(f"could not resolve UDP host: {parts.hostname}")

        udp_socket: socket.socket | None = None
        last_error: OSError | None = None
        for family, socktype, protocol, _, address in addresses:
            candidate = socket.socket(family, socktype, protocol)
            try:
                candidate.connect(address)
            except OSError as exc:
                last_error = exc
                candidate.close()
                continue
            udp_socket = candidate
            break
        if udp_socket is None:
            assert last_error is not None
            raise last_error

        self.socket = udp_socket
        self.buffer = bytearray()
        self.closed = False

    def _flush(self) -> None:
        if not self.buffer:
            return
        payload = bytes(self.buffer)
        count = self.socket.send(payload)
        if count != len(payload):
            raise OSError(
                f"short UDP datagram write: expected {len(payload)}, sent {count}"
            )
        self.buffer.clear()

    def write_packet(self, packet: bytes) -> None:
        if self.closed:
            raise ValueError("UDP packet sink is closed")
        if len(packet) != TS_PACKET_SIZE:
            raise ValueError("MPEG-TS packets must be exactly 188 bytes")
        self.buffer.extend(packet)
        if len(self.buffer) == UDP_MAX_DATAGRAM:
            self._flush()
        elif len(self.buffer) > UDP_MAX_DATAGRAM:
            raise AssertionError("UDP MPEG-TS batch exceeded seven packets")

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._flush()
        finally:
            self.socket.close()


def _open_binary_target(
    target: str | os.PathLike[str] | BinaryIO,
    *,
    overwrite: bool,
) -> _BinaryTarget:
    if isinstance(target, (str, os.PathLike)):
        path = Path(target).expanduser()
        mode = "wb" if overwrite else "xb"
        return _BinaryTarget(path.open(mode), owned=True)
    if not hasattr(target, "write"):
        raise TypeError("binary destination must be a path or writable stream")
    return _BinaryTarget(target, owned=False)


def _open_packet_sink(
    destination: str | os.PathLike[str] | BinaryIO,
    *,
    overwrite: bool,
) -> _FilePacketSink | _UdpPacketSink:
    if isinstance(destination, str) and destination.startswith("udp://"):
        return _UdpPacketSink(destination)
    if isinstance(destination, str) and "://" in destination:
        raise HdcTransportError(
            "unsupported transport destination; use a file or udp://HOST:PORT"
        )
    return _FilePacketSink(
        _open_binary_target(destination, overwrite=overwrite)
    )


def _local_path(
    target: str | os.PathLike[str] | BinaryIO | None,
) -> Path | None:
    if target is None or not isinstance(target, (str, os.PathLike)):
        return None
    if isinstance(target, str) and target.startswith("udp://"):
        return None
    return Path(target).expanduser().resolve()


def _validate_distinct_targets(
    destination: str | os.PathLike[str] | BinaryIO,
    sidecar: str | os.PathLike[str] | BinaryIO | None,
) -> None:
    if sidecar is None:
        return
    if destination is sidecar:
        raise HdcTransportError(
            "MPEG-TS destination and HDC sidecar must be different"
        )
    destination_path = _local_path(destination)
    sidecar_path = _local_path(sidecar)
    if destination_path is None or sidecar_path is None:
        return
    if destination_path == sidecar_path:
        raise HdcTransportError(
            "MPEG-TS destination and HDC sidecar must be different"
        )
    if destination_path.exists() and sidecar_path.exists():
        try:
            if destination_path.samefile(sidecar_path):
                raise HdcTransportError(
                    "MPEG-TS destination and HDC sidecar refer to the same file"
                )
        except OSError:
            # Opening either target will surface inaccessible-path errors.
            pass


def _psi_section(table_id: int, body: bytes) -> bytes:
    section_length = len(body) + 4
    if section_length > 0x03FF:
        raise ValueError("PSI section is too large")
    prefix = bytes(
        (
            table_id,
            0xB0 | ((section_length >> 8) & 0x03),
            section_length & 0xFF,
        )
    )
    without_crc = prefix + body
    return without_crc + mpeg2_crc32(without_crc).to_bytes(4, "big")


def _pat_section() -> bytes:
    body = (
        b"\x00\x01"  # transport_stream_id
        b"\xC1"  # reserved, version 0, current_next_indicator
        b"\x00\x00"  # section_number, last_section_number
        b"\x00\x01"  # program_number
        + bytes((0xE0 | ((PMT_PID >> 8) & 0x1F), PMT_PID & 0xFF))
    )
    return _psi_section(0x00, body)


def _pmt_section() -> bytes:
    body = (
        b"\x00\x01"  # program_number
        b"\xC1"  # reserved, version 0, current_next_indicator
        b"\x00\x00"  # section_number, last_section_number
        + bytes((0xE0 | ((NULL_PID >> 8) & 0x1F), NULL_PID & 0xFF))
        + b"\xF0\x00"  # program_info_length
        + bytes(
            (
                0x06,  # private PES data
                0xE0 | ((HDC_PID >> 8) & 0x1F),
                HDC_PID & 0xFF,
                0xF0,
                len(_REGISTRATION_DESCRIPTOR),
            )
        )
        + _REGISTRATION_DESCRIPTOR
    )
    return _psi_section(0x02, body)


class HdcMpegTsWriter:
    """Write validated opaque HDC records to a private MPEG-TS elementary PID.

    A path destination is opened exclusively unless ``overwrite=True``.  A
    supplied binary stream is flushed but not closed.  UDP output buffers seven
    188-byte packets per 1316-byte datagram and flushes a partial batch on
    :meth:`close`.
    """

    def __init__(
        self,
        destination: str | os.PathLike[str] | BinaryIO,
        *,
        overwrite: bool = False,
        sidecar: str | os.PathLike[str] | BinaryIO | None = None,
        psi_interval: int = 32,
    ) -> None:
        if (
            isinstance(psi_interval, bool)
            or not isinstance(psi_interval, int)
            or psi_interval < 1
        ):
            raise HdcTransportError("PSI interval must be a positive integer")
        _validate_distinct_targets(destination, sidecar)

        self._continuity = {PAT_PID: 0, PMT_PID: 0, HDC_PID: 0}
        self._psi_interval = psi_interval
        self._frame_count = 0
        self._packet_count = 0
        self._closed = False
        self._sidecar: _BinaryTarget | None = None
        self._sink = _open_packet_sink(destination, overwrite=overwrite)
        try:
            if sidecar is not None:
                self._sidecar = _open_binary_target(
                    sidecar,
                    overwrite=overwrite,
                )
            self._emit_program_tables()
        except BaseException:
            if self._sidecar is not None:
                self._sidecar.close()
            self._sink.close()
            raise

    @property
    def frame_count(self) -> int:
        """Number of complete HDC records written."""
        return self._frame_count

    @property
    def packet_count(self) -> int:
        """Number of 188-byte MPEG-TS packets emitted."""
        return self._packet_count

    @property
    def closed(self) -> bool:
        """Whether this writer has been closed."""
        return self._closed

    def _next_continuity_counter(self, pid: int) -> int:
        value = self._continuity[pid]
        self._continuity[pid] = (value + 1) & 0x0F
        return value

    def _write_packet(self, packet: bytes) -> None:
        if len(packet) != TS_PACKET_SIZE or packet[0] != 0x47:
            raise AssertionError("attempted to emit an invalid MPEG-TS packet")
        self._sink.write_packet(packet)
        self._packet_count += 1

    def _emit_psi_packet(self, pid: int, section: bytes) -> None:
        payload = b"\x00" + section
        if len(payload) > 184:
            raise AssertionError("single-section PSI packet overflow")
        header = bytes(
            (
                0x47,
                0x40 | ((pid >> 8) & 0x1F),
                pid & 0xFF,
                0x10 | self._next_continuity_counter(pid),
            )
        )
        self._write_packet(header + payload + b"\xFF" * (184 - len(payload)))

    def _emit_program_tables(self) -> None:
        self._emit_psi_packet(PAT_PID, _pat_section())
        self._emit_psi_packet(PMT_PID, _pmt_section())

    def _emit_pes(self, frame: bytes) -> None:
        # The length covers the three-byte MPEG-2 PES optional header plus the
        # complete HDC record.  ADTS's 13-bit record size is well below the PES
        # 16-bit bounded-packet limit.
        pes_packet_length = len(frame) + 3
        pes = (
            b"\x00\x00\x01"
            + bytes((_PES_PRIVATE_STREAM_1,))
            + pes_packet_length.to_bytes(2, "big")
            + b"\x80\x00\x00"  # MPEG-2 PES, no PTS/DTS, no optional data
            + frame
        )

        offset = 0
        first_packet = True
        while offset < len(pes):
            remaining = len(pes) - offset
            payload_size = min(184, remaining)
            continuity = self._next_continuity_counter(HDC_PID)
            pid_high = (HDC_PID >> 8) & 0x1F
            if first_packet:
                pid_high |= 0x40

            if payload_size == 184:
                header = bytes(
                    (
                        0x47,
                        pid_high,
                        HDC_PID & 0xFF,
                        0x10 | continuity,
                    )
                )
                adaptation = b""
            else:
                adaptation_total = 184 - payload_size
                adaptation_length = adaptation_total - 1
                header = bytes(
                    (
                        0x47,
                        pid_high,
                        HDC_PID & 0xFF,
                        0x30 | continuity,
                    )
                )
                if adaptation_length == 0:
                    adaptation = b"\x00"
                else:
                    adaptation = (
                        bytes((adaptation_length, 0x00))
                        + b"\xFF" * (adaptation_length - 1)
                    )

            payload = pes[offset : offset + payload_size]
            self._write_packet(header + adaptation + payload)
            offset += payload_size
            first_packet = False

    def write_frame(self, frame: bytes) -> None:
        """Validate and write one complete HDC header-plus-payload record."""
        if self._closed:
            raise ValueError("HDC MPEG-TS writer is closed")
        frame = bytes(frame)
        validate_hdc_frame(frame)
        if (
            self._frame_count
            and self._frame_count % self._psi_interval == 0
        ):
            self._emit_program_tables()
        if self._sidecar is not None:
            self._sidecar.write(frame)
        self._emit_pes(frame)
        self._frame_count += 1

    def write_stream(self, source: BinaryIO) -> int:
        """Read, validate, and write all records from *source*.

        Returns the number of records consumed by this call.
        """
        count = 0
        for frame in iter_hdc_frames(source):
            self.write_frame(frame)
            count += 1
        return count

    def close(self) -> None:
        """Flush pending UDP packets and close owned filesystem targets."""
        if self._closed:
            return
        self._closed = True
        sidecar_error: BaseException | None = None
        if self._sidecar is not None:
            try:
                self._sidecar.close()
            except BaseException as exc:
                sidecar_error = exc
        try:
            self._sink.close()
        except BaseException:
            if sidecar_error is None:
                raise
        if sidecar_error is not None:
            raise sidecar_error

    def __enter__(self) -> HdcMpegTsWriter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.close()


def mux_hdc_to_mpegts(
    source: BinaryIO,
    destination: str | os.PathLike[str] | BinaryIO,
    *,
    overwrite: bool = False,
    sidecar: str | os.PathLike[str] | BinaryIO | None = None,
    psi_interval: int = 32,
) -> int:
    """Convert an HDC record stream to opaque private-data MPEG-TS.

    The returned integer is the number of complete HDC records transported.
    """
    with HdcMpegTsWriter(
        destination,
        overwrite=overwrite,
        sidecar=sidecar,
        psi_interval=psi_interval,
    ) as writer:
        return writer.write_stream(source)


def _read_transport_packet(
    source: BinaryIO,
    packet_number: int,
) -> bytes | None:
    chunks: list[bytes] = []
    received = 0
    while received < TS_PACKET_SIZE:
        chunk = source.read(TS_PACKET_SIZE - received)
        if isinstance(chunk, str):
            raise TypeError("MPEG-TS source must be opened in binary mode")
        if not chunk:
            if received == 0:
                return None
            raise HdcTransportError(
                f"truncated MPEG-TS packet {packet_number}: expected "
                f"{TS_PACKET_SIZE} bytes, received {received}"
            )
        if len(chunk) > TS_PACKET_SIZE - received:
            raise HdcTransportError(
                "MPEG-TS source returned more bytes than requested"
            )
        chunks.append(bytes(chunk))
        received += len(chunk)
    return b"".join(chunks)


def _transport_payload(
    packet: bytes,
    packet_number: int,
) -> tuple[int, bool, bool, int, bytes]:
    if packet[0] != 0x47:
        raise HdcTransportError(
            f"MPEG-TS sync byte missing at packet {packet_number}"
        )
    if packet[1] & 0x80:
        raise HdcTransportError(
            f"transport error indicator set at packet {packet_number}"
        )
    if packet[3] & 0xC0:
        raise HdcTransportError(
            f"scrambled MPEG-TS packet {packet_number} is unsupported"
        )

    pid = ((packet[1] & 0x1F) << 8) | packet[2]
    payload_unit_start = bool(packet[1] & 0x40)
    adaptation_control = (packet[3] >> 4) & 0x03
    continuity = packet[3] & 0x0F
    if adaptation_control == 0:
        raise HdcTransportError(
            f"reserved adaptation-field control at packet {packet_number}"
        )

    has_payload = bool(adaptation_control & 0x01)
    offset = 4
    if adaptation_control & 0x02:
        adaptation_length = packet[offset]
        offset += 1
        if adaptation_length > 183 or offset + adaptation_length > TS_PACKET_SIZE:
            raise HdcTransportError(
                f"invalid adaptation field at packet {packet_number}"
            )
        offset += adaptation_length
    payload = packet[offset:] if has_payload else b""
    if has_payload and not payload:
        raise HdcTransportError(
            f"empty MPEG-TS payload at packet {packet_number}"
        )
    return pid, payload_unit_start, has_payload, continuity, payload


def _extract_psi_section(
    payload: bytes,
    *,
    expected_table_id: int,
    packet_number: int,
) -> bytes:
    if not payload:
        raise HdcTransportError(
            f"missing PSI payload at packet {packet_number}"
        )
    pointer = payload[0]
    if pointer != 0:
        raise HdcTransportError(
            f"unexpected PSI pointer {pointer} at packet {packet_number}"
        )
    if len(payload) < 4:
        raise HdcTransportError(
            f"truncated PSI header at packet {packet_number}"
        )
    if payload[1] != expected_table_id:
        raise HdcTransportError(
            f"unexpected PSI table id 0x{payload[1]:02x} at packet "
            f"{packet_number}"
        )
    if payload[2] & 0xF0 != 0xB0:
        raise HdcTransportError(
            f"invalid PSI section flags at packet {packet_number}"
        )

    section_length = ((payload[2] & 0x03) << 8) | payload[3]
    section_size = 3 + section_length
    section_start = 1
    section_end = section_start + section_size
    if section_length < 4 or section_end > len(payload):
        raise HdcTransportError(
            f"truncated PSI section at packet {packet_number}"
        )
    section = payload[section_start:section_end]
    if any(value != 0xFF for value in payload[section_end:]):
        raise HdcTransportError(
            f"non-stuffing bytes follow PSI section at packet {packet_number}"
        )
    if mpeg2_crc32(section) != 0:
        raise HdcTransportError(
            f"invalid PSI CRC at packet {packet_number}"
        )
    return section


def _validate_pat(section: bytes, packet_number: int) -> None:
    if len(section) < 16:
        raise HdcTransportError(
            f"PAT is too short at packet {packet_number}"
        )
    if not section[5] & 0x01:
        raise HdcTransportError(
            f"PAT is not current at packet {packet_number}"
        )
    if section[6] != 0 or section[7] != 0:
        raise HdcTransportError(
            f"multi-section PAT is unsupported at packet {packet_number}"
        )
    entries_end = len(section) - 4
    if (entries_end - 8) % 4:
        raise HdcTransportError(
            f"malformed PAT program loop at packet {packet_number}"
        )

    found = False
    for offset in range(8, entries_end, 4):
        program_number = int.from_bytes(section[offset : offset + 2], "big")
        pid = ((section[offset + 2] & 0x1F) << 8) | section[offset + 3]
        if program_number == 1:
            if found or pid != PMT_PID:
                raise HdcTransportError(
                    f"PAT does not map program 1 to PID 0x{PMT_PID:04x}"
                )
            found = True
    if not found:
        raise HdcTransportError(
            f"PAT lacks program 1 at packet {packet_number}"
        )


def _descriptors(
    data: bytes,
    *,
    packet_number: int,
) -> Iterator[tuple[int, bytes]]:
    offset = 0
    while offset < len(data):
        if len(data) - offset < 2:
            raise HdcTransportError(
                f"truncated descriptor at packet {packet_number}"
            )
        tag = data[offset]
        length = data[offset + 1]
        offset += 2
        end = offset + length
        if end > len(data):
            raise HdcTransportError(
                f"truncated descriptor value at packet {packet_number}"
            )
        yield tag, data[offset:end]
        offset = end


def _validate_pmt(section: bytes, packet_number: int) -> None:
    if len(section) < 16:
        raise HdcTransportError(
            f"PMT is too short at packet {packet_number}"
        )
    if int.from_bytes(section[3:5], "big") != 1:
        raise HdcTransportError(
            f"PMT has an unexpected program number at packet {packet_number}"
        )
    if not section[5] & 0x01:
        raise HdcTransportError(
            f"PMT is not current at packet {packet_number}"
        )
    if section[6] != 0 or section[7] != 0:
        raise HdcTransportError(
            f"multi-section PMT is unsupported at packet {packet_number}"
        )

    streams_end = len(section) - 4
    program_info_length = ((section[10] & 0x0F) << 8) | section[11]
    offset = 12 + program_info_length
    if offset > streams_end:
        raise HdcTransportError(
            f"invalid PMT program descriptor length at packet {packet_number}"
        )
    # Validate descriptor framing even though this version defines no required
    # program-level descriptor.
    tuple(
        _descriptors(
            section[12:offset],
            packet_number=packet_number,
        )
    )

    hdc_streams = 0
    while offset < streams_end:
        if streams_end - offset < 5:
            raise HdcTransportError(
                f"truncated PMT stream entry at packet {packet_number}"
            )
        stream_type = section[offset]
        elementary_pid = (
            ((section[offset + 1] & 0x1F) << 8) | section[offset + 2]
        )
        descriptor_length = (
            ((section[offset + 3] & 0x0F) << 8) | section[offset + 4]
        )
        descriptor_start = offset + 5
        descriptor_end = descriptor_start + descriptor_length
        if descriptor_end > streams_end:
            raise HdcTransportError(
                f"invalid PMT stream descriptor length at packet {packet_number}"
            )
        descriptors = tuple(
            _descriptors(
                section[descriptor_start:descriptor_end],
                packet_number=packet_number,
            )
        )
        if elementary_pid == HDC_PID:
            hdc_streams += 1
            if stream_type != 0x06:
                raise HdcTransportError(
                    f"HDC PID 0x{HDC_PID:04x} has stream type "
                    f"0x{stream_type:02x}, expected 0x06"
                )
            if (0x05, b"HDRD") not in descriptors:
                raise HdcTransportError(
                    "HDC PMT entry lacks the HDRD registration descriptor"
                )
        offset = descriptor_end

    if offset != streams_end:
        raise HdcTransportError(
            f"malformed PMT stream loop at packet {packet_number}"
        )
    if hdc_streams != 1:
        raise HdcTransportError(
            f"PMT must contain exactly one HDC PID 0x{HDC_PID:04x}"
        )


def _extract_pes_frame(pes: bytes, packet_number: int) -> bytes:
    if len(pes) < 9:
        raise HdcTransportError(
            f"private PES is too short near packet {packet_number}"
        )
    if pes[:4] != b"\x00\x00\x01\xBD":
        raise HdcTransportError(
            f"invalid private_stream_1 PES start near packet {packet_number}"
        )
    declared_length = int.from_bytes(pes[4:6], "big")
    if declared_length == 0 or declared_length != len(pes) - 6:
        raise HdcTransportError(
            f"private PES length mismatch near packet {packet_number}"
        )
    if pes[6:9] != b"\x80\x00\x00":
        raise HdcTransportError(
            f"unsupported private PES optional header near packet {packet_number}"
        )
    frame = pes[9:]
    try:
        validate_hdc_frame(frame)
    except InvalidHdcFrameError as exc:
        raise HdcTransportError(
            f"invalid HDC record near packet {packet_number}: {exc}"
        ) from exc
    return frame


def iter_hdc_from_mpegts(source: BinaryIO) -> Iterator[bytes]:
    """Yield verified HDC records from this project's private-data MPEG-TS.

    The parser is intentionally strict and independent of FFmpeg's heuristic
    stream classification.  It validates transport packet framing and
    continuity, PAT/PMT CRCs and the ``HDRD`` registration, bounded
    ``private_stream_1`` PES packets, and each recovered HDC envelope.
    """
    continuity: dict[int, int] = {}
    pat_seen = False
    pmt_seen = False
    active_pes: bytearray | None = None
    active_pes_size: int | None = None
    packet_number = 0

    while True:
        packet = _read_transport_packet(source, packet_number)
        if packet is None:
            break
        (
            pid,
            payload_unit_start,
            has_payload,
            counter,
            payload,
        ) = _transport_payload(packet, packet_number)

        if has_payload and pid != NULL_PID:
            if pid in continuity:
                expected = (continuity[pid] + 1) & 0x0F
                if counter != expected:
                    raise HdcTransportError(
                        f"continuity error for PID 0x{pid:04x} at packet "
                        f"{packet_number}: expected {expected}, got {counter}"
                    )
            continuity[pid] = counter

        if pid == PAT_PID:
            if not payload_unit_start:
                raise HdcTransportError(
                    f"PAT without payload-unit start at packet {packet_number}"
                )
            section = _extract_psi_section(
                payload,
                expected_table_id=0x00,
                packet_number=packet_number,
            )
            _validate_pat(section, packet_number)
            pat_seen = True
        elif pid == PMT_PID:
            if not pat_seen:
                raise HdcTransportError(
                    f"PMT precedes a valid PAT at packet {packet_number}"
                )
            if not payload_unit_start:
                raise HdcTransportError(
                    f"PMT without payload-unit start at packet {packet_number}"
                )
            section = _extract_psi_section(
                payload,
                expected_table_id=0x02,
                packet_number=packet_number,
            )
            _validate_pmt(section, packet_number)
            pmt_seen = True
        elif pid == HDC_PID:
            if not pat_seen or not pmt_seen:
                raise HdcTransportError(
                    f"HDC data precedes valid PAT/PMT at packet {packet_number}"
                )
            if payload_unit_start:
                if active_pes is not None:
                    raise HdcTransportError(
                        f"new HDC PES starts before the prior PES completes at "
                        f"packet {packet_number}"
                    )
                active_pes = bytearray()
                active_pes_size = None
            elif active_pes is None:
                raise HdcTransportError(
                    f"HDC PES continuation without a start at packet "
                    f"{packet_number}"
                )

            assert active_pes is not None
            active_pes.extend(payload)
            if active_pes_size is None and len(active_pes) >= 6:
                if active_pes[:4] != b"\x00\x00\x01\xBD":
                    raise HdcTransportError(
                        f"invalid private_stream_1 PES start at packet "
                        f"{packet_number}"
                    )
                bounded_length = int.from_bytes(active_pes[4:6], "big")
                if bounded_length == 0:
                    raise HdcTransportError(
                        f"unbounded HDC PES at packet {packet_number}"
                    )
                active_pes_size = 6 + bounded_length
            if active_pes_size is not None:
                if len(active_pes) > active_pes_size:
                    raise HdcTransportError(
                        f"bytes follow bounded HDC PES at packet {packet_number}"
                    )
                if len(active_pes) == active_pes_size:
                    yield _extract_pes_frame(
                        bytes(active_pes),
                        packet_number,
                    )
                    active_pes = None
                    active_pes_size = None
        packet_number += 1

    if active_pes is not None:
        expected = (
            str(active_pes_size)
            if active_pes_size is not None
            else "at least 6"
        )
        raise HdcTransportError(
            f"truncated HDC PES at end of stream: expected {expected} bytes, "
            f"received {len(active_pes)}"
        )
    if not pat_seen:
        raise HdcTransportError("MPEG-TS contains no valid PAT")
    if not pmt_seen:
        raise HdcTransportError("MPEG-TS contains no valid HDRD PMT")


def extract_hdc_from_mpegts(
    source: BinaryIO,
    destination: str | os.PathLike[str] | BinaryIO,
    *,
    overwrite: bool = False,
) -> int:
    """Extract and concatenate verified HDC records from private-data MPEG-TS."""
    if isinstance(destination, str) and "://" in destination:
        raise HdcTransportError("HDC extraction output must be a file or stream")
    target = _open_binary_target(destination, overwrite=overwrite)
    try:
        count = 0
        for frame in iter_hdc_from_mpegts(source):
            target.write(frame)
            count += 1
        return count
    finally:
        target.close()


__all__ = [
    "HDC_PID",
    "PAT_PID",
    "PMT_PID",
    "TS_PACKET_SIZE",
    "UDP_MAX_DATAGRAM",
    "HdcMpegTsWriter",
    "HdcTransportError",
    "InvalidHdcFrameError",
    "TruncatedHdcFrameError",
    "extract_hdc_from_mpegts",
    "iter_hdc_from_mpegts",
    "iter_hdc_frames",
    "mpeg2_crc32",
    "mux_hdc_to_mpegts",
    "validate_hdc_frame",
]
