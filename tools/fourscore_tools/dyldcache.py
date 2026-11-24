"""reads the armv7 dyld shared cache of the guest rootfs: symbols, strings, slide and annotated disassembly.

the cache is slid per boot, so a live user pc is symbolized as cache address = pc - slide. the
slide is found from a unique syscall stub: the live pc of a thread parked in that stub minus the
cache address of the stub's bytes (plus the pc offset of the trapping instruction). system
frameworks are stripped of most local symbols, so names are the nearest exported or local symbol
in the LC_SYMTAB of the image that holds the address; treat a large +offset as "somewhere after".

layout (dyld_v1 armv7): header +0x10 mapping offset and count, +0x18 image offset and count;
mapping entries are (address, size, file offset, max prot, init prot) as three u64 and two u32,
image entries are (address, mod time, inode) as u64 then the path file offset as u32.
"""

from __future__ import annotations

import bisect
import os
import re
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

CACHE_MAGIC = b"dyld_v1"
ROOTFS_CACHE_PATH = "/System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7"
LC_SYMTAB = 2
# a symbol is defined in a section (n_type & N_TYPE == N_SECT)
N_TYPE_MASK = 0x0E
N_SECT = 0x0E
MAX_CSTRING = 300
# the __pthread_kill stub (mov r12, #0x148; svc 0x80), unique in the cache; the abort pc is its svc + 8
PTHREAD_KILL_STUB = bytes.fromhex("52cfa0e3800000ef")
# arm import stub: ldr r12, [pc, #4]; add r12, pc, r12; ldr pc, [r12]; .word offset of the bound pointer
ARM_STUB = struct.pack("<3I", 0xE59FC004, 0xE08FC00C, 0xE59CF000)
OBJCOPY = "llvm-objcopy-21"
OBJDUMP = "llvm-objdump-21"


class DyldCacheError(ValueError):
    """raised for a file that is not an armv7 dyld cache or an address outside it."""


@dataclass(frozen=True)
class Image:
    path: str
    address: int

    @property
    def short_name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Mapping:
    address: int
    size: int
    file_offset: int


class DyldCache:
    def __init__(self, blob: bytes) -> None:
        if not blob.startswith(CACHE_MAGIC) or len(blob) < 0x20:
            raise DyldCacheError("not a dyld_v1 shared cache")
        self.blob = blob
        map_off, map_count, img_off, img_count = struct.unpack_from("<4I", blob, 0x10)
        self.mappings = [Mapping(*struct.unpack_from("<QQQ", blob, map_off + 32 * i)) for i in range(map_count)]
        self.images = []
        for i in range(img_count):
            address, _, _, path_off = struct.unpack_from("<QQQI", blob, img_off + 32 * i)
            end = blob.index(b"\0", path_off)
            self.images.append(Image(blob[path_off:end].decode("utf-8", "replace"), address))
        self._symbols: list[tuple[int, str, str]] | None = None
        self._keys: list[int] = []

    @classmethod
    def load(cls, path: Path, rootfs: Path | None = None) -> DyldCache:
        """reads a cache file; when it is missing and a rootfs image is given, extracts it there first."""
        if not path.exists():
            if rootfs is None:
                raise FileNotFoundError(f"{path} does not exist and no rootfs image was given to extract it from")
            from .hfsplus import Volume

            vol = Volume(str(rootfs))
            path.write_bytes(vol.read_file(vol.resolve(ROOTFS_CACHE_PATH)))
        return cls(path.read_bytes())

    def offset_of(self, address: int) -> int | None:
        for m in self.mappings:
            if m.address <= address < m.address + m.size:
                return m.file_offset + address - m.address
        return None

    def address_of(self, offset: int) -> int | None:
        for m in self.mappings:
            if m.file_offset <= offset < m.file_offset + m.size:
                return m.address + offset - m.file_offset
        return None

    def read(self, address: int, size: int) -> bytes:
        off = self.offset_of(address)
        if off is None:
            raise DyldCacheError(f"address {address:#x} is outside the cache mappings")
        return self.blob[off:off + size]

    def image_named(self, name: str) -> Image:
        for image in self.images:
            if image.short_name == name or image.path == name:
                return image
        raise DyldCacheError(f"no image named {name}")

    def _image_symbols(self, image: Image) -> list[tuple[int, str, str]]:
        header = self.offset_of(image.address)
        if header is None:
            return []
        ncmds = struct.unpack_from("<I", self.blob, header + 16)[0]
        pos = header + 28
        out = []
        for _ in range(ncmds):
            cmd, size = struct.unpack_from("<II", self.blob, pos)
            if cmd == LC_SYMTAB:
                symoff, nsyms, stroff, _ = struct.unpack_from("<4I", self.blob, pos + 8)
                for j in range(nsyms):
                    strx, ntype, _, _, value = struct.unpack_from("<IBBHI", self.blob, symoff + 12 * j)
                    if ntype & N_TYPE_MASK == N_SECT and value:
                        end = self.blob.index(b"\0", stroff + strx)
                        name = self.blob[stroff + strx:end].decode("utf-8", "replace")
                        out.append((value & ~1, name, image.short_name))
            pos += size
        return out

    def symbols(self) -> list[tuple[int, str, str]]:
        """every defined symbol as (address, name, image), sorted; built on first use (a few seconds)."""
        if self._symbols is None:
            syms = [s for image in self.images for s in self._image_symbols(image)]
            syms.sort()
            self._symbols = syms
            self._keys = [s[0] for s in syms]
        return self._symbols

    def symbol_address(self, name: str) -> int:
        for address, sym, _ in self.symbols():
            if sym == name:
                return address
        raise DyldCacheError(f"no symbol named {name}")

    def symbolize(self, address: int) -> str:
        """names an unslid cache address as image:symbol+offset."""
        syms = self.symbols()
        k = bisect.bisect_right(self._keys, address & ~1) - 1
        if k < 0:
            return "?"
        base, name, image = syms[k]
        return f"{image}:{name}+{(address & ~1) - base:#x}"

    def stub_target(self, address: int) -> int | None:
        """the function an import stub jumps to; the cache binds the stub's pointer ahead of time."""
        off = self.offset_of(address)
        if off is None or self.blob[off:off + 12] != ARM_STUB:
            return None
        literal = struct.unpack_from("<I", self.blob, off + 12)[0]
        pointer = self.offset_of((address + 12 + literal) & 0xFFFFFFFF)
        if pointer is None:
            return None
        return int(struct.unpack_from("<I", self.blob, pointer)[0])

    def name_call(self, address: int) -> str:
        """names a call target, following an import stub to the function it binds to."""
        target = self.stub_target(address)
        if target is not None:
            return f"stub -> {self.symbolize(target)}"
        return self.symbolize(address)

    def cstring(self, address: int) -> str | None:
        """a printable nul terminated string of at least three characters at address, else None."""
        off = self.offset_of(address)
        if off is None:
            return None
        end = self.blob.find(b"\0", off, off + MAX_CSTRING)
        raw = self.blob[off:end] if end > 0 else b""
        if len(raw) >= 3 and all(32 <= b < 127 for b in raw):
            return raw.decode("ascii")
        return None

    def describe(self, address: int) -> str:
        """explains a pc relative constant: a c string, a constant CFString, a pointer to either, or a symbol."""
        text = self.cstring(address)
        if text is not None:
            return f'"{text}"'
        off = self.offset_of(address)
        if off is None or off + 16 > len(self.blob):
            return self.symbolize(address)
        pointer, _, cf_chars = struct.unpack_from("<3I", self.blob, off)
        text = self.cstring(cf_chars)
        if text is not None:
            return f'@"{text}"'
        text = self.cstring(pointer)
        if text is not None:
            return f'->"{text}"'
        return f"[{pointer:#x}] {self.symbolize(pointer)}"

    def find(self, pattern: bytes) -> list[int]:
        """cache addresses of every occurrence of pattern."""
        hits: list[int] = []
        start = 0
        while True:
            off = self.blob.find(pattern, start)
            if off < 0:
                return hits
            address = self.address_of(off)
            if address is not None:
                hits.append(address)
            start = off + 1

    def slide_from(self, pc: int, stub: bytes = PTHREAD_KILL_STUB, pc_offset: int = 8) -> int:
        """the slide of a live process, given the pc it reports inside a unique stub.

        pc_offset is the distance from the stub start to the reported pc (svc + 4 for the stub above
        on a syscall return, + 8 by the session 27 convention for an abort pc).
        """
        hits = self.find(stub)
        if len(hits) != 1:
            raise DyldCacheError(f"stub {stub.hex()} occurs {len(hits)} times, it must be unique")
        return pc - (hits[0] + pc_offset)

    def disassemble(self, address: int, length: int = 0x200) -> list[str]:
        """thumb disassembly with bl targets named and movw/movt + add pc constants explained."""
        for tool in (OBJCOPY, OBJDUMP):
            if shutil.which(tool) is None:
                raise DyldCacheError(f"{tool} is not installed")
        code = self.read(address & ~1, length)
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, "code.bin")
            elf = os.path.join(tmp, "code.o")
            Path(raw).write_bytes(code)
            subprocess.run([OBJCOPY, "-I", "binary", "-O", "elf32-littlearm", "--rename-section",
                            ".data=.text,code", raw, elf], check=True, capture_output=True)
            out = subprocess.run([OBJDUMP, "-d", "--triple=thumbv7-apple-ios", "--no-show-raw-insn", elf],
                                 check=True, capture_output=True, text=True).stdout
        return annotate(self, out, address & ~1)


def annotate(cache: DyldCache, objdump_text: str, start: int) -> list[str]:
    """turns llvm-objdump output of a blob loaded at 0 into lines at cache addresses with notes."""
    pending: dict[str, int] = {}
    lines = []
    for line in objdump_text.splitlines():
        m = re.match(r"\s*([0-9a-f]+):\s+(\S+)\s*(.*)", line)
        if not m:
            continue
        address = int(m.group(1), 16) + start
        op = m.group(2)
        args = re.sub(r"\s*@.*$", "", re.sub(r"\s*<[^>]*>", "", m.group(3))).strip()
        if op.startswith(("b", "cb")) and not op.startswith(("bic", "bfc", "bfi")):
            # objdump prints targets relative to the blob, rebase them to cache addresses
            args = re.sub(r"0x([0-9a-f]+)$", lambda t: f"0x{(int(t.group(1), 16) + start) & 0xFFFFFFFF:08x}", args)
        note = ""
        imm = re.match(r"(r\d+), #(0x[0-9a-f]+|\d+)$", args)
        if op.startswith("movw") and imm:
            pending[imm.group(1)] = int(imm.group(2), 0)
        elif op.startswith("movt") and imm and imm.group(1) in pending:
            pending[imm.group(1)] |= int(imm.group(2), 0) << 16
        elif op.startswith("add") and re.match(r"(r\d+), pc$", args):
            reg = args.split(",")[0]
            if reg in pending:
                note = cache.describe((pending.pop(reg) + address + 4) & 0xFFFFFFFF)
        elif op in ("bl", "blx"):
            target = re.search(r"0x([0-9a-f]+)$", args)
            if target:
                note = cache.name_call(int(target.group(1), 16))
        lines.append(f"{address:08x}: {op:8s} {args}" + (f"   ; {note}" if note else ""))
    return lines
