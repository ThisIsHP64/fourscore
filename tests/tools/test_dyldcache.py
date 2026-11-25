"""tests for the dyld shared cache reader, run against a small synthetic armv7 cache."""

from __future__ import annotations

import shutil
import struct
from pathlib import Path

import pytest

from fourscore_tools import dyldcache

BASE = 0x30000000
IMAGE = BASE + 0x1000
FUNC = BASE + 0x2000
STRING = BASE + 0x3000
CFSTRING = BASE + 0x3100
STUB = BASE + 0x3200
IMPORT_STUB = BASE + 0x3300
BOUND_POINTER = BASE + 0x3400


def build_cache() -> bytes:
    """one mapping at BASE (file offset 0), one image with an LC_SYMTAB naming two functions."""
    blob = bytearray(0x5000)
    blob[0:16] = b"dyld_v1   armv7\0"
    map_off, img_off, path_off = 0x100, 0x140, 0x180
    struct.pack_into("<4I", blob, 0x10, map_off, 1, img_off, 1)
    struct.pack_into("<QQQII", blob, map_off, BASE, len(blob), 0, 5, 5)
    struct.pack_into("<QQQI", blob, img_off, IMAGE, 0, 0, path_off)
    path = b"/System/Library/Frameworks/Fake.framework/Fake\0"
    blob[path_off:path_off + len(path)] = path
    # mach header at the image: ncmds at +16, load commands from +28
    header = IMAGE - BASE
    symoff, stroff = 0x4000, 0x4100
    struct.pack_into("<I", blob, header + 16, 1)
    struct.pack_into("<6I", blob, header + 28, dyldcache.LC_SYMTAB, 24, symoff, 2, stroff, 0x40)
    names = b"\0_first\0_second\0"
    blob[stroff:stroff + len(names)] = names
    # thumb functions carry bit 0 in the symbol value
    struct.pack_into("<IBBHI", blob, symoff, 1, 0x0F, 1, 0, FUNC | 1)
    struct.pack_into("<IBBHI", blob, symoff + 12, 8, 0x0F, 1, 0, FUNC + 0x40 | 1)
    blob[STRING - BASE:STRING - BASE + 6] = b"hello\0"
    struct.pack_into("<4I", blob, CFSTRING - BASE, 0, 0x7C8, STRING, 5)
    blob[STUB - BASE:STUB - BASE + 8] = dyldcache.PTHREAD_KILL_STUB
    stub = dyldcache.ARM_STUB + struct.pack("<I", BOUND_POINTER - (IMPORT_STUB + 12))
    blob[IMPORT_STUB - BASE:IMPORT_STUB - BASE + 16] = stub
    struct.pack_into("<I", blob, BOUND_POINTER - BASE, FUNC + 0x40 | 1)
    return bytes(blob)


def test_images_and_symbols() -> None:
    cache = dyldcache.DyldCache(build_cache())
    assert cache.image_named("Fake").address == IMAGE
    assert cache.symbol_address("_second") == FUNC + 0x40
    assert cache.symbolize(FUNC + 0x44) == "Fake:_second+0x4"
    assert cache.symbolize(FUNC + 0x11) == "Fake:_first+0x10"
    assert cache.symbolize(BASE) == "?"


def test_describe_strings() -> None:
    cache = dyldcache.DyldCache(build_cache())
    assert cache.describe(STRING) == '"hello"'
    assert cache.describe(CFSTRING) == '@"hello"'


def test_slide_from_unique_stub() -> None:
    cache = dyldcache.DyldCache(build_cache())
    assert cache.slide_from(STUB + 8 + 0x28F000) == 0x28F000
    with pytest.raises(dyldcache.DyldCacheError):
        cache.slide_from(0, stub=b"\0\0\0\0")


def test_rejects_other_files() -> None:
    with pytest.raises(dyldcache.DyldCacheError):
        dyldcache.DyldCache(b"\xcf\xfa\xed\xfe" + bytes(64))


def test_annotate_rebases_branches_and_resolves_pc_constants() -> None:
    cache = dyldcache.DyldCache(build_cache())
    # movw/movt load STRING - (pc of add + 4), the add then forms the string address
    offset = STRING - (FUNC + 8 + 4)
    text = "\n".join([
        f"       0: movw\tr0, #0x{offset & 0xffff:x}",
        f"       4: movt\tr0, #0x{offset >> 16:x}",
        "       8: add\tr0, pc",
        "       a: bl\t0x40 @ imm = #0x34",
        "       e: beq\t0xfffffff0 @ imm = #-0x20",
    ])
    lines = dyldcache.annotate(cache, text, FUNC)
    assert lines[2].endswith('; "hello"')
    assert f"0x{FUNC + 0x40:08x}" in lines[3] and lines[3].endswith("; Fake:_second+0x0")
    assert f"0x{FUNC - 0x10:08x}" in lines[4]


@pytest.mark.skipif(shutil.which(dyldcache.OBJDUMP) is None, reason="llvm-objdump-21 not installed")
def test_disassemble_runs_objdump(tmp_path: Path) -> None:
    blob = bytearray(build_cache())
    # push {r7, lr}; pop {r7, pc}
    blob[FUNC - BASE:FUNC - BASE + 4] = bytes.fromhex("80b580bd")
    path = tmp_path / "cache"
    path.write_bytes(bytes(blob))
    lines = dyldcache.DyldCache.load(path).disassemble(FUNC, 4)
    assert lines[0].startswith(f"{FUNC:08x}: push") and "pop" in lines[1]


def test_load_without_cache_or_rootfs_fails(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        dyldcache.DyldCache.load(tmp_path / "missing")


def test_import_stub_names_its_target() -> None:
    cache = dyldcache.DyldCache(build_cache())
    assert cache.stub_target(IMPORT_STUB) == FUNC + 0x40 | 1
    assert cache.name_call(IMPORT_STUB) == "stub -> Fake:_second+0x0"
    assert cache.stub_target(FUNC) is None


def build_dylib_cache() -> bytes:
    """two images: an umbrella with LC_ID_DYLIB and LC_REEXPORT_DYLIB, and the library it re-exports."""
    blob = bytearray(0x3000)
    blob[0:16] = b"dyld_v1   armv7\0"
    map_off, img_off = 0x100, 0x140
    struct.pack_into("<4I", blob, 0x10, map_off, 1, img_off, 2)
    struct.pack_into("<QQQII", blob, map_off, BASE, len(blob), 0, 5, 5)
    paths = {0x180: b"/usr/lib/libUmbrella.dylib\0", 0x1c0: b"/usr/lib/system/libpart.dylib\0"}
    for off, path in paths.items():
        blob[off:off + len(path)] = path
    struct.pack_into("<QQQI", blob, img_off, BASE + 0x400, 0, 0, 0x180)
    struct.pack_into("<QQQI", blob, img_off + 32, BASE + 0x800, 0, 0, 0x1c0)

    def symtab(pos: int, symoff: int, stroff: int, syms: list[tuple[bytes, int]]) -> None:
        struct.pack_into("<6I", blob, pos, dyldcache.LC_SYMTAB, 24, symoff, len(syms), stroff, 0x80)
        cursor = 1
        for j, (name, ntype) in enumerate(syms):
            blob[stroff + cursor:stroff + cursor + len(name) + 1] = name + b"\0"
            struct.pack_into("<IBBHI", blob, symoff + 12 * j, cursor, ntype, 1, 0, 0x100 + j)
            cursor += len(name) + 1

    # umbrella: id dylib (current 1.2.3, compat 1.0.0), re-export of libpart, one export and one local symbol
    umbrella = 0x400
    struct.pack_into("<I", blob, umbrella + 16, 3)
    pos = umbrella + 28
    struct.pack_into("<6I", blob, pos, dyldcache.LC_ID_DYLIB, 56, 24, 0, 0x10203, 0x10000)
    blob[pos + 24:pos + 24 + 27] = paths[0x180]
    pos += 56
    struct.pack_into("<6I", blob, pos, dyldcache.LC_REEXPORT_DYLIB, 56, 24, 0, 0x10000, 0x10000)
    blob[pos + 24:pos + 24 + 30] = paths[0x1c0]
    pos += 56
    symtab(pos, 0x1000, 0x1100, [(b"_umbrella_fn", 0x0F), (b"_local_fn", 0x0E)])
    # part: one exported, one private extern
    part = 0x800
    struct.pack_into("<I", blob, part + 16, 1)
    symtab(part + 28, 0x1200, 0x1300, [(b"_part_fn", 0x0F), (b"_hidden_fn", 0x1F)])
    return bytes(blob)


def test_exports_skip_local_and_private_symbols() -> None:
    cache = dyldcache.DyldCache(build_dylib_cache())
    assert cache.exports(cache.image_named("libUmbrella.dylib")) == ["_umbrella_fn"]
    assert cache.exports(cache.image_named("libpart.dylib")) == ["_part_fn"]
    assert cache.dylib_id(cache.image_named("libUmbrella.dylib")) == ("/usr/lib/libUmbrella.dylib", 0x10203, 0x10000)
    assert cache.reexports(cache.image_named("libUmbrella.dylib")) == ["/usr/lib/system/libpart.dylib"]


def test_tbd_folds_reexported_symbols() -> None:
    text = dyldcache.DyldCache(build_dylib_cache()).tbd("libUmbrella.dylib")
    assert text.startswith("--- !tapi-tbd-v2\n") and text.endswith("...\n")
    assert "install-name: '/usr/lib/libUmbrella.dylib'" in text
    assert "current-version: 1.2.3" in text and "compatibility-version: 1.0.0" in text
    assert "'_part_fn',\n      '_umbrella_fn'\n    ]" in text
    assert "_hidden_fn" not in text and "_local_fn" not in text
    assert dyldcache.format_version(0x00A10203) == "161.2.3"
