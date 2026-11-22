"""minimal usb/ip client for checking that the emulated phone enumerates.

it speaks just enough of the protocol (import and control in transfers) to read
descriptors straight from the emulator's usb/ip server, so no root, vhci driver
or usbip binary is needed.
"""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass
from types import TracebackType

USBIP_VERSION = 0x0111
OP_REQ_IMPORT = 0x8003
OP_REP_IMPORT = 0x0003
CMD_SUBMIT = 1
RET_SUBMIT = 3
DIR_OUT = 0
DIR_IN = 1
HEADER_BYTES = 48
BUSID_BYTES = 32
PATH_BYTES = 256
USB_DT_DEVICE = 1
USB_DT_STRING = 3
USB_DIR_IN_STANDARD = 0x80
USB_REQ_GET_DESCRIPTOR = 6
DEFAULT_TIMEOUT_S = 10.0


class UsbipError(Exception):
    """raised for protocol violations and failed transfers."""


@dataclass(frozen=True)
class DeviceInfo:
    busid: str
    busnum: int
    devnum: int
    vendor: int
    product: int
    bcd_device: int
    dev_class: int
    num_configs: int
    num_interfaces: int


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise UsbipError("connection closed by the server")
        buf += chunk
    return bytes(buf)


def parse_import_reply(data: bytes) -> DeviceInfo:
    """decodes the device record that follows an import reply header."""
    record = PATH_BYTES + BUSID_BYTES + 12 + 6 + 6
    if len(data) < record:
        raise UsbipError("short device record")
    busid = data[PATH_BYTES:PATH_BYTES + BUSID_BYTES].split(b"\0", 1)[0].decode("ascii", "replace")
    busnum, devnum, _speed = struct.unpack_from(">III", data, PATH_BYTES + BUSID_BYTES)
    off = PATH_BYTES + BUSID_BYTES + 12
    vendor, product, bcd = struct.unpack_from(">HHH", data, off)
    dev_class, _sub, _proto, _cfg, num_configs, num_interfaces = struct.unpack_from("6B", data, off + 6)
    return DeviceInfo(busid, busnum, devnum, vendor, product, bcd, dev_class, num_configs, num_interfaces)


class UsbipClient:
    """one imported device; use as a context manager."""

    def __init__(self, host: str, port: int, busid: str = "1-1", timeout: float = DEFAULT_TIMEOUT_S) -> None:
        self._busid = busid
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._seq = 0
        self.device: DeviceInfo | None = None

    def __enter__(self) -> UsbipClient:
        self.device = self._import()
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self._sock.close()

    def _import(self) -> DeviceInfo:
        bus = self._busid.encode("ascii")
        if len(bus) >= BUSID_BYTES:
            raise UsbipError("busid too long")
        self._sock.sendall(struct.pack(">HHI", USBIP_VERSION, OP_REQ_IMPORT, 0) + bus.ljust(BUSID_BYTES, b"\0"))
        _version, code, status = struct.unpack(">HHI", _recv_exact(self._sock, 8))
        if code != OP_REP_IMPORT or status != 0:
            raise UsbipError(f"import of {self._busid} refused (code {code:#x}, status {status})")
        return parse_import_reply(_recv_exact(self._sock, PATH_BYTES + BUSID_BYTES + 12 + 6 + 6))

    def _submit(self, direction: int, endpoint: int, setup: bytes, length: int, payload: bytes = b"") -> bytes:
        """sends one cmd_submit and waits for its reply, returning the data of an in transfer."""
        if self.device is None:
            raise UsbipError("device not imported")
        self._seq += 1
        devid = (self.device.busnum << 16) | self.device.devnum
        header = struct.pack(">IIIII", CMD_SUBMIT, self._seq, devid, direction, endpoint)
        header += struct.pack(">IIiII", 0, length, 0, 0, 0) + setup.ljust(8, b"\0")
        self._sock.sendall(header + payload)
        reply = _recv_exact(self._sock, HEADER_BYTES)
        command, seq = struct.unpack_from(">II", reply)
        status, actual = struct.unpack_from(">iI", reply, 20)
        if command != RET_SUBMIT or seq != self._seq:
            raise UsbipError(f"unexpected reply {command:#x} for sequence {seq}")
        data = _recv_exact(self._sock, actual) if direction == DIR_IN and actual else b""
        if status != 0:
            raise UsbipError(f"transfer failed with status {status}")
        return data

    def control_in(self, request_type: int, request: int, value: int, index: int, length: int) -> bytes:
        """runs one device to host control transfer on endpoint 0 and returns its data."""
        setup = struct.pack("<BBHHH", request_type, request, value, index, length)
        return self._submit(DIR_IN, 0, setup, length)

    def control_out(self, request_type: int, request: int, value: int, index: int, data: bytes) -> None:
        """runs one host to device control transfer on endpoint 0."""
        setup = struct.pack("<BBHHH", request_type, request, value, index, len(data))
        self._submit(DIR_OUT, 0, setup, len(data), data)

    def set_configuration(self, value: int) -> None:
        self.control_out(0x00, 9, value, 0, b"")

    def set_interface(self, interface: int, alt: int) -> None:
        """alt setting 1 of interface 1 is what enables iboot's console endpoints."""
        self.control_out(0x01, 11, alt, interface, b"")

    def bulk_in(self, endpoint: int, length: int) -> bytes:
        """reads from a bulk in endpoint; returns empty bytes if nothing arrives before the timeout.

        a timed out request stays queued on the server, so the connection is only good
        for closing afterwards.
        """
        try:
            return self._submit(DIR_IN, endpoint, b"", length)
        except TimeoutError:
            return b""

    def get_descriptor(self, dtype: int, index: int = 0, lang: int = 0, length: int = 255) -> bytes:
        return self.control_in(USB_DIR_IN_STANDARD, USB_REQ_GET_DESCRIPTOR, (dtype << 8) | index, lang, length)

    def get_string(self, index: int, lang: int = 0x0409) -> str:
        raw = self.get_descriptor(USB_DT_STRING, index, lang)
        if len(raw) < 2 or raw[1] != USB_DT_STRING:
            raise UsbipError(f"string {index} is not a string descriptor")
        return raw[2:raw[0]].decode("utf-16-le", "replace")
