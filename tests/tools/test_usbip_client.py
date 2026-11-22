"""tests the usb/ip client against a tiny in process server speaking the same wire format."""

from __future__ import annotations

import socket
import struct
import threading

import pytest

from fourscore_tools import usbip_client as uc

DEVICE_DESC = bytes.fromhex("1201000200000040ac058112000002030401")


def _string_desc(text: str) -> bytes:
    body = text.encode("utf-16-le")
    return bytes([2 + len(body), uc.USB_DT_STRING]) + body


def _recv(conn: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise ConnectionError
        buf += chunk
    return bytes(buf)


def _device_record() -> bytes:
    rec = b"/sys/devices/fake".ljust(uc.PATH_BYTES, b"\0") + b"1-1".ljust(uc.BUSID_BYTES, b"\0")
    rec += struct.pack(">III", 1, 2, 3) + struct.pack(">HHH", 0x05AC, 0x1281, 0x0100)
    return rec + struct.pack("6B", 0, 0, 0, 1, 1, 2)


def _serve(listener: socket.socket, refuse: bool) -> None:
    conn, _ = listener.accept()
    with conn:
        _recv(conn, 8 + uc.BUSID_BYTES)
        if refuse:
            conn.sendall(struct.pack(">HHI", uc.USBIP_VERSION, uc.OP_REP_IMPORT, 1))
            return
        conn.sendall(struct.pack(">HHI", uc.USBIP_VERSION, uc.OP_REP_IMPORT, 0) + _device_record())
        while True:
            try:
                head = _recv(conn, uc.HEADER_BYTES)
            except ConnectionError:
                return
            seq = struct.unpack_from(">I", head, 4)[0]
            setup = head[40:48]
            dtype, index = setup[3], setup[2]
            data = DEVICE_DESC if dtype == uc.USB_DT_DEVICE else _string_desc(f"string-{index}")
            length = struct.unpack_from("<H", setup, 6)[0]
            data = data[:length]
            reply = struct.pack(">IIIII", uc.RET_SUBMIT, seq, 0, 0, 0) + struct.pack(">iIiII", 0, len(data), 0, 0, 0)
            conn.sendall(reply.ljust(uc.HEADER_BYTES, b"\0") + data)


def test_import_and_descriptors() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    t = threading.Thread(target=_serve, args=(listener, False), daemon=True)
    t.start()
    with uc.UsbipClient("127.0.0.1", port) as dev:
        assert dev.device is not None
        assert (dev.device.vendor, dev.device.product) == (0x05AC, 0x1281)
        assert dev.device.num_interfaces == 2
        assert dev.get_descriptor(uc.USB_DT_DEVICE, length=18) == DEVICE_DESC
        assert dev.get_string(3) == "string-3"
    t.join(timeout=5)
    listener.close()


def test_refused_import_raises() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    t = threading.Thread(target=_serve, args=(listener, True), daemon=True)
    t.start()
    with pytest.raises(uc.UsbipError):
        with uc.UsbipClient("127.0.0.1", port):
            pass
    t.join(timeout=5)
    listener.close()


def test_parse_import_reply_rejects_short_record() -> None:
    with pytest.raises(uc.UsbipError):
        uc.parse_import_reply(b"\0" * 10)
