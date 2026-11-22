"""tests for the gdb remote client, run against a tiny fake stub."""

from __future__ import annotations

import io
import socket
import struct
import threading

from fourscore_tools import gdbtrace

BREAK = 0x8023A86C


def _packet(payload: str) -> bytes:
    data = payload.encode()
    return b"$" + data + b"#" + gdbtrace.checksum(data)


def _regs_hex(regs: list[int]) -> str:
    return "".join(struct.pack("<I", r).hex() for r in regs)


class FakeStub(threading.Thread):
    """stops twice at BREAK then drops the connection, recording the commands it saw."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(daemon=True)
        self.sock = sock
        self.seen: list[str] = []
        self.regs = [0] * 16
        self.regs[1], self.regs[2], self.regs[15] = 3, 0x7FFFFFFF, BREAK
        self.stops = 0

    def _read(self, buf: bytes) -> tuple[str, bytes]:
        while b"#" not in buf or len(buf) < buf.index(b"#") + 3:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError
            buf += chunk
        start, end = buf.index(b"$"), buf.index(b"#")
        return buf[start + 1:end].decode(), buf[end + 3:]

    def run(self) -> None:
        buf = b""
        try:
            while True:
                while buf.startswith(b"+"):
                    buf = buf[1:]
                cmd, buf = self._read(buf)
                self.seen.append(cmd)
                self.sock.sendall(b"+")
                if cmd == "c":
                    self.stops += 1
                    if self.stops > 2:
                        self.sock.close()
                        return
                    self.sock.sendall(_packet("S05"))
                elif cmd == "g":
                    self.sock.sendall(_packet(_regs_hex(self.regs)))
                elif cmd.startswith("P"):
                    index, value = cmd[1:].split("=")
                    self.regs[int(index, 16)] = struct.unpack("<I", bytes.fromhex(value))[0]
                    self.sock.sendall(_packet("OK"))
                else:
                    self.sock.sendall(_packet("S05" if cmd == "s" else "OK"))
        except (EOFError, OSError):
            return


def test_trace_logs_hits_rewrites_registers_and_steps_over() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client_sock = socket.create_connection(server.getsockname())
    stub = FakeStub(server.accept()[0])
    stub.start()
    out = io.StringIO()

    def zero_sleep_timer(regs: list[int]) -> tuple[int, int] | None:
        return (2, 0) if regs[1] == 3 and regs[2] != 0 else None

    hits = gdbtrace.trace(gdbtrace.RspClient(client_sock), [BREAK | 1], out,
                          rewrites={BREAK: zero_sleep_timer})
    stub.join(timeout=5)
    assert hits == 2
    assert stub.seen[0] == f"Z0,{BREAK:x},2"
    assert f"z0,{BREAK:x},2" in stub.seen and "s" in stub.seen
    assert "P2=00000000" in stub.seen
    lines = out.getvalue().splitlines()
    assert len(lines) == 2 and f"pc={BREAK:08x}" in lines[0] and "rewrote r2=0x0" in lines[0]
    server.close()
    client_sock.close()


def test_trace_appends_the_annotation_to_every_hit_line() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client_sock = socket.create_connection(server.getsockname())
    stub = FakeStub(server.accept()[0])
    stub.start()
    out = io.StringIO()

    def annotate(client: gdbtrace.RspClient, regs: list[int]) -> str:
        return f"note r1={regs[1]}"

    gdbtrace.trace(gdbtrace.RspClient(client_sock), [BREAK], out, annotate=annotate)
    stub.join(timeout=5)
    assert all(line.endswith("note r1=3") for line in out.getvalue().splitlines())
    server.close()
    client_sock.close()
