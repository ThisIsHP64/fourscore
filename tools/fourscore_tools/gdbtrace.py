"""minimal gdb remote serial protocol client for tracing a guest started with qemu -s -S.

the host has no arm gdb, so this speaks just enough rsp to set breakpoints on guest
addresses, log the core registers at every hit, optionally rewrite one register, and
resume. thumb breakpoints use the even address.
"""

from __future__ import annotations

import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TextIO

CORE_REGS = 16
SP, LR, PC = 13, 14, 15


class RspError(RuntimeError):
    """raised when the stub closes the connection or answers unexpectedly."""


def checksum(payload: bytes) -> bytes:
    return b"%02x" % (sum(payload) & 0xFF)


class RspClient:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = b""

    @classmethod
    def connect(cls, port: int, host: str = "127.0.0.1", timeout: float = 30.0) -> RspClient:
        sock = socket.create_connection((host, port), timeout=timeout)
        # the timeout only bounds the connect, a breakpoint hit can take minutes of guest boot
        sock.settimeout(None)
        return cls(sock)

    def send(self, payload: str) -> None:
        data = payload.encode()
        self._sock.sendall(b"$" + data + b"#" + checksum(data))

    def recv(self) -> str:
        """reads one packet and acknowledges it."""
        while True:
            start = self._buf.find(b"$")
            end = self._buf.find(b"#", start + 1) if start >= 0 else -1
            if start >= 0 and end >= 0 and len(self._buf) >= end + 3:
                payload = self._buf[start + 1:end]
                self._buf = self._buf[end + 3:]
                self._sock.sendall(b"+")
                return payload.decode()
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RspError("connection closed by the gdb stub")
            self._buf += chunk

    def command(self, payload: str) -> str:
        self.send(payload)
        return self.recv()

    def registers(self) -> list[int]:
        reply = self.command("g")
        if len(reply) < CORE_REGS * 8:
            raise RspError(f"short register reply: {reply!r}")
        return [struct.unpack("<I", bytes.fromhex(reply[i:i + 8]))[0] for i in range(0, CORE_REGS * 8, 8)]

    def read_register(self, index: int) -> int:
        """reads one register by gdb register number (the stub lists cp15 registers such as TPIDRPRW = 278)."""
        reply = self.command(f"p{index:x}")
        if reply.startswith("E") or len(reply) < 8:
            raise RspError(f"register {index} refused: {reply!r}")
        return int(struct.unpack("<I", bytes.fromhex(reply[:8]))[0])

    def write_register(self, index: int, value: int) -> None:
        reply = self.command(f"P{index:x}={struct.pack('<I', value).hex()}")
        if reply != "OK":
            raise RspError(f"register write refused: {reply!r}")

    def read_memory(self, addr: int, size: int) -> bytes:
        """returns the bytes at a guest virtual address, or b"" when the stub refuses the read."""
        reply = self.command(f"m{addr:x},{size:x}")
        if reply.startswith("E"):
            return b""
        return bytes.fromhex(reply)

    def read_physical(self, addr: int, size: int) -> bytes:
        """returns bytes at a guest physical address through qemu's physical memory mode, empty when not backed."""
        self.command("Qqemu.PhyMemMode:1")
        try:
            return self.read_memory(addr, size)
        finally:
            # a stub left in physical mode would break every later virtual read
            self.command("Qqemu.PhyMemMode:0")

    def set_timeout(self, seconds: float | None) -> None:
        """bounds the next receive, None waits forever."""
        self._sock.settimeout(seconds)

    def stop_and_detach(self, *breakpoints: int) -> None:
        """halts a running guest, removes the breakpoints and lets it run on.

        a guest that is already stopped (a breakpoint was just reported) answers the interrupt byte
        with nothing, so the reply is only awaited when the guest was running.
        """
        self._sock.settimeout(5.0)
        self._sock.sendall(b"\x03")
        try:
            self.recv()
        except (socket.timeout, RspError):
            pass
        self._sock.settimeout(None)
        for addr in breakpoints:
            self.clear_breakpoint(addr)
        self.detach()

    def detach(self) -> None:
        """detaches from the stub, which lets the guest run on (qemu stops it when a client connects)."""
        self.command("D")

    def set_breakpoint(self, addr: int) -> None:
        self.command(f"Z0,{addr & ~1:x},2")

    def clear_breakpoint(self, addr: int) -> None:
        self.command(f"z0,{addr & ~1:x},2")

    def resume(self) -> None:
        self.send("c")

    def step_over(self, addr: int) -> None:
        """executes the instruction under a breakpoint, then restores the breakpoint."""
        self.clear_breakpoint(addr)
        self.command("s")
        self.set_breakpoint(addr)


# rewrites registers at a hit: returns (register index, new value) or None to leave them alone
Rewrite = Callable[[list[int]], tuple[int, int] | None]


@dataclass
class TraceHit:
    seconds: float
    pc: int
    regs: list[int]
    rewritten: tuple[int, int] | None


def format_hit(hit: TraceHit) -> str:
    args = " ".join(f"{r:08x}" for r in hit.regs[:4])
    line = (f"t={hit.seconds:.0f} pc={hit.pc:08x} r0-3={args} lr={hit.regs[LR]:08x} "
            f"sp={hit.regs[SP]:08x}")
    if hit.rewritten is not None:
        line += f" rewrote r{hit.rewritten[0]}=0x{hit.rewritten[1]:x}"
    return line


# returns extra text for a hit's log line, it may read guest memory through the client
Annotate = Callable[[RspClient, list[int]], str]


def trace(client: RspClient, addrs: list[int], out: TextIO, rewrites: dict[int, Rewrite] | None = None,
          max_hits: int | None = None, annotate: Annotate | None = None) -> int:
    """breaks on every address, logs a line per hit and resumes until the guest exits or max_hits."""
    rules = {a & ~1: fn for a, fn in (rewrites or {}).items()}
    for addr in addrs:
        client.set_breakpoint(addr)
    client.resume()
    start = time.monotonic()
    hits = 0
    while max_hits is None or hits < max_hits:
        try:
            client.recv()
        except (RspError, OSError):
            break
        regs = client.registers()
        at = regs[PC] & ~1
        change = rules[at](regs) if at in rules else None
        if change is not None:
            client.write_register(*change)
        line = format_hit(TraceHit(time.monotonic() - start, regs[PC], regs, change))
        if annotate is not None:
            line += " " + annotate(client, regs)
        out.write(line + "\n")
        out.flush()
        hits += 1
        client.step_over(at)
        client.resume()
    return hits
