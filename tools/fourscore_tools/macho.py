"""minimal 32 bit mach-o reader for armv7 kernelcaches.

only what the emulator tooling needs: segment layout and the prelinked kext list,
which tells us which drivers the guest kernel will probe on boot.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass

MH_MAGIC = 0xFEEDFACE
LC_SEGMENT = 0x1
LC_SYMTAB = 0x2
NLIST_SIZE = 12
LC_UNIXTHREAD = 0x5
ARM_THREAD_STATE = 1
ARM_PC_INDEX = 15
CPU_TYPE_ARM = 12


class MachOError(ValueError):
    """raised when a blob is not a parseable 32 bit mach-o."""


@dataclass(frozen=True)
class Segment:
    name: str
    vmaddr: int
    vmsize: int
    fileoff: int
    filesize: int


@dataclass(frozen=True)
class Kext:
    bundle_id: str
    version: str


@dataclass
class MachO:
    cputype: int
    filetype: int
    segments: list[Segment]
    blob: bytes
    # virtual address the kernel starts at, from the unix thread load command
    entry: int | None = None

    @classmethod
    def parse(cls, blob: bytes) -> MachO:
        if len(blob) < 28:
            raise MachOError("mach-o header truncated")
        magic, cputype, _sub, filetype, ncmds, sizeofcmds, _flags = struct.unpack_from("<7I", blob, 0)
        if magic != MH_MAGIC:
            raise MachOError(f"not a 32 bit little endian mach-o (magic 0x{magic:08x})")
        segments: list[Segment] = []
        entry: int | None = None
        off = 28
        end = off + sizeofcmds
        for _ in range(ncmds):
            if off + 8 > min(end, len(blob)):
                raise MachOError("load commands truncated")
            cmd, cmdsize = struct.unpack_from("<II", blob, off)
            if cmdsize < 8:
                raise MachOError("zero sized load command")
            if cmd == LC_SEGMENT:
                raw_name, vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<16s4I", blob, off + 8)
                segments.append(Segment(raw_name.split(b"\x00", 1)[0].decode("ascii"), vmaddr, vmsize, fileoff, filesize))
            elif cmd == LC_UNIXTHREAD and off + 16 + 4 * (ARM_PC_INDEX + 1) <= len(blob):
                flavor, count = struct.unpack_from("<II", blob, off + 8)
                if flavor == ARM_THREAD_STATE and count > ARM_PC_INDEX:
                    entry = struct.unpack_from("<I", blob, off + 16 + 4 * ARM_PC_INDEX)[0]
            off += cmdsize
        return cls(cputype, filetype, segments, blob, entry)

    def symbols(self) -> list[tuple[int, str]]:
        """returns the (address, name) pairs of the symtab with a non zero value, sorted by address.

        thumb function symbols carry the thumb bit in their value, it is cleared so that lookups
        by instruction address work. a kernelcache without a symtab gives an empty list.
        """
        off = 28
        ncmds, sizeofcmds = struct.unpack_from("<II", self.blob, 16)
        end = min(off + sizeofcmds, len(self.blob))
        for _ in range(ncmds):
            if off + 8 > end:
                break
            cmd, cmdsize = struct.unpack_from("<II", self.blob, off)
            if cmdsize < 8:
                break
            if cmd == LC_SYMTAB and off + 24 <= len(self.blob):
                symoff, nsyms, stroff, strsize = struct.unpack_from("<4I", self.blob, off + 8)
                return self._read_symtab(symoff, nsyms, stroff, strsize)
            off += cmdsize
        return []

    def _read_symtab(self, symoff: int, nsyms: int, stroff: int, strsize: int) -> list[tuple[int, str]]:
        symbols: list[tuple[int, str]] = []
        for i in range(nsyms):
            at = symoff + i * NLIST_SIZE
            if at + NLIST_SIZE > len(self.blob):
                break
            strx, _type, _sect, _desc, value = struct.unpack_from("<IBBHI", self.blob, at)
            if not value or strx >= strsize:
                continue
            name_end = self.blob.find(b"\x00", stroff + strx, stroff + strsize)
            if name_end < 0:
                continue
            symbols.append((value & ~1, self.blob[stroff + strx:name_end].decode("ascii", errors="replace")))
        symbols.sort()
        return symbols

    def segment(self, name: str) -> Segment | None:
        return next((s for s in self.segments if s.name == name), None)

    def segment_bytes(self, name: str) -> bytes:
        seg = self.segment(name)
        if seg is None:
            raise MachOError(f"segment {name} not present")
        return self.blob[seg.fileoff : seg.fileoff + seg.filesize]

    def prelinked_kexts(self) -> list[Kext]:
        """reads __PRELINK_INFO by regex because its xml uses ID/IDREF attributes plistlib rejects."""
        info = self.segment_bytes("__PRELINK_INFO").split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        kexts: list[Kext] = []
        id_re = re.compile(r"<key>CFBundleIdentifier</key>\s*<string[^>]*>([^<]+)</string>")
        ver_re = re.compile(r"<key>CFBundleVersion</key>\s*<string[^>]*>([^<]+)</string>")
        # each kext dict starts with _PrelinkBundlePath, which gives us reliable record boundaries
        for record in info.split("<key>_PrelinkBundlePath</key>")[1:]:
            id_match = id_re.search(record)
            if id_match is None:
                continue
            ver_match = ver_re.search(record)
            kexts.append(Kext(id_match.group(1), ver_match.group(1) if ver_match else "?"))
        return sorted(set(kexts), key=lambda k: k.bundle_id)
