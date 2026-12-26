from __future__ import annotations

import bz2
import hashlib
import hmac
import io
import plistlib
import struct
import zlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from fourscore_tools import lwvm, rootfs
from fourscore_tools import nandimg as ni

AES_KEY = bytes(range(16))
HMAC_KEY = bytes(range(100, 120))
KEY = AES_KEY + HMAC_KEY


def _mish(first_sector: int, chunks: list[tuple[int, int, int, int, int]]) -> bytes:
    blob = bytearray(204)
    blob[:4] = b"mish"
    struct.pack_into(">Q", blob, 8, first_sector)
    struct.pack_into(">I", blob, 200, len(chunks))
    for kind, sector, sectors, offset, length in chunks:
        blob += struct.pack(">IIQQQQ", kind, 0, sector, sectors, offset, length)
    return bytes(blob)


def _udif(pieces: list[tuple[str, bytes]]) -> bytes:
    """a udif image with one table; pieces are (codec, plain bytes) in 512 byte multiples."""
    body = bytearray()
    chunks = []
    sector = 0
    for codec, plain in pieces:
        sectors = len(plain) // 512
        if codec == "zero":
            chunks.append((0, sector, sectors, 0, 0))
        else:
            raw = {"raw": plain, "zlib": zlib.compress(plain), "bz2": bz2.compress(plain)}[codec]
            kind = {"raw": 1, "zlib": 0x80000005, "bz2": 0x80000006}[codec]
            chunks.append((kind, sector, sectors, len(body), len(raw)))
            body += raw
        sector += sectors
    chunks.append((0xFFFFFFFF, sector, 0, len(body), 0))
    plist = plistlib.dumps({"resource-fork": {"blkx": [
        {"Name": "disk image (Apple_HFS : 0)", "Data": _mish(0, chunks)},
        {"Name": "tiny (Apple_Free : 1)", "Data": _mish(0, [(0xFFFFFFFF, 0, 0, 0, 0)])},
    ]}}, fmt=plistlib.FMT_XML)
    koly = bytearray(512)
    koly[:4] = b"koly"
    struct.pack_into(">QQ", koly, 0xD8, len(body), len(plist))
    return bytes(body) + plist + bytes(koly)


def _encrypt_vf(plain: bytes, block_size: int = 4096, offset: int = 0x2000) -> bytes:
    hdr = bytearray(rootfs.VF_HEADER_BYTES)
    hdr[:8] = b"encrcdsa"
    struct.pack_into(">II", hdr, 8, 2, 16)
    struct.pack_into(">I", hdr, 0x34, block_size)
    struct.pack_into(">QQ", hdr, 0x38, len(plain), offset)
    out = bytearray(hdr).ljust(offset, b"\0")
    for no in range(0, (len(plain) + block_size - 1) // block_size):
        block = plain[no * block_size:(no + 1) * block_size]
        block = block.ljust(-(-len(block) // 16) * 16, b"\0")
        iv = hmac.new(HMAC_KEY, struct.pack(">I", no), hashlib.sha1).digest()[:16]
        enc = Cipher(algorithms.AES(AES_KEY), modes.CBC(iv)).encryptor()
        out += enc.update(block) + enc.finalize()
    return bytes(out)


def test_vf_round_trip_with_partial_last_block() -> None:
    plain = bytes(i % 256 for i in range(4096 * 2 + 1000))
    out = io.BytesIO()
    assert rootfs.vf_decrypt(io.BytesIO(_encrypt_vf(plain)), out, KEY) == len(plain)
    assert out.getvalue() == plain


def test_vf_rejects_bad_input() -> None:
    with pytest.raises(rootfs.RootfsError):
        rootfs.vf_decrypt(io.BytesIO(b"x" * 100), io.BytesIO(), KEY)
    with pytest.raises(rootfs.RootfsError):
        rootfs.vf_decrypt(io.BytesIO(_encrypt_vf(b"a" * 4096)), io.BytesIO(), b"short")
    truncated = _encrypt_vf(b"a" * 8192)[:-2048]
    with pytest.raises(rootfs.RootfsError):
        rootfs.vf_decrypt(io.BytesIO(truncated), io.BytesIO(), KEY)


def test_udif_extract_all_codecs() -> None:
    a, b, c = b"A" * 1024, bytes(range(256)) * 4, b"hello world " * 100 + b"\0" * 1
    c = c.ljust(1536, b"\0")
    image = _udif([("zlib", a), ("bz2", b), ("zero", bytes(512)), ("raw", c)])
    out = io.BytesIO()
    assert rootfs.udif_extract(io.BytesIO(image), out) == 1024 + 1024 + 512 + 1536
    assert out.getvalue() == a + b + bytes(512) + c


def test_udif_rejects_garbage() -> None:
    with pytest.raises(rootfs.RootfsError):
        rootfs.udif_extract(io.BytesIO(b"\0" * 1024), io.BytesIO())


def test_encrypted_udif_end_to_end() -> None:
    fs = (b"H+" + bytes(510)) * 4
    plain_dmg = _udif([("zlib", fs)])
    dmg = io.BytesIO()
    rootfs.vf_decrypt(io.BytesIO(_encrypt_vf(plain_dmg)), dmg, KEY)
    dmg.seek(0)
    out = io.BytesIO()
    rootfs.udif_extract(dmg, out)
    assert out.getvalue() == fs


def test_range_shift_matches_the_spec() -> None:
    assert lwvm.range_shift(943 << 24) == 24
    assert lwvm.range_shift(1 << 30) == 20


def test_lwvm_header_layout_and_crc() -> None:
    media = 943 << 24
    hdr = lwvm.build_header(media, [
        lwvm.LwvmPartition("system", lwvm.GUID_SYSTEM, 64),
        lwvm.LwvmPartition("data", lwvm.GUID_DATA, 878),
    ])
    assert len(hdr) == 0x1000 and hdr[:16] == lwvm.LWVM_MAGIC
    assert struct.unpack_from("<QI", hdr, 0x20) == (media, 2)
    crc = struct.unpack_from("<I", hdr, 0x2C)[0]
    zeroed = hdr[:0x2C] + bytes(4) + hdr[0x30:]
    assert crc == zlib.crc32(zeroed) & 0xFFFFFFFF
    assert hdr[0x200:0x210] == lwvm.GUID_SYSTEM
    assert struct.unpack_from("<QQQ", hdr, 0x200 + 32) == (1 << 24, 65 << 24, 0)
    assert struct.unpack_from("<QQQ", hdr, 0x280 + 32) == (65 << 24, 943 << 24, 0)
    assert hdr[0x200 + 56:0x200 + 56 + 12].decode("utf-16-le") == "system"
    assert hdr[0x280:0x290] == lwvm.GUID_DATA
    chunks = struct.unpack_from("<1024H", hdr, 0x800)
    assert chunks[0] == 0xF000
    assert chunks[1] == 0x0000 and chunks[64] == 63
    assert chunks[65] == 0x1000 and chunks[942] == 0x1000 + 877
    assert chunks[943] == 0xF3FF and chunks[1023] == 0xF3FF
    # unmapped slots inside the media are free, not beyond it
    hdr2 = lwvm.build_header(943 << 24, [lwvm.LwvmPartition("system", lwvm.GUID_SYSTEM, 64)])
    assert struct.unpack_from("<1024H", hdr2, 0x800)[65] == 0xF111


def test_lwvm_header_rejects_oversize() -> None:
    with pytest.raises(lwvm.LwvmError):
        lwvm.build_header(943 << 24, [lwvm.LwvmPartition("system", lwvm.GUID_SYSTEM, 943)])
    with pytest.raises(lwvm.LwvmError):
        lwvm.build_header(943 << 24, [])


def test_lwvm_source_pages(tmp_path: Path) -> None:
    img = tmp_path / "sys.hfs"
    data = b"".join(bytes([i + 1]) * ni.PAGE_BYTES for i in range(3)) + b"tail"
    img.write_bytes(data)
    src = lwvm.LwvmSource(img)
    try:
        chunk_pages = (1 << 24) // ni.PAGE_BYTES
        assert len(src) == 65 * chunk_pages
        assert src.page(0)[:16] == lwvm.LWVM_MAGIC
        # the kernel only accepts a header whose media size equals its block device size
        assert struct.unpack_from("<Q", src.header, 0x20)[0] == 1913076 * ni.PAGE_BYTES
        # the data partition ends 8 chunks before the end of the 934 chunk media
        assert struct.unpack_from("<QQQ", src.header, 0x280 + 32) == (65 << 24, 926 << 24, 0)
        assert src.page(1) == bytes(ni.PAGE_BYTES)
        assert src.page(chunk_pages) == bytes([1]) * ni.PAGE_BYTES
        assert src.page(chunk_pages + 3)[:4] == b"tail"
        assert src.page(chunk_pages + 3)[4:] == bytes(ni.PAGE_BYTES - 4)
        assert src.page(chunk_pages + 4) == bytes(ni.PAGE_BYTES)
        with pytest.raises(lwvm.LwvmError):
            src.page(len(src))
    finally:
        src.close()


def test_lwvm_source_serves_the_data_volume_pages(tmp_path: Path) -> None:
    system = tmp_path / "sys.hfs"
    system.write_bytes(b"s" * ni.PAGE_BYTES)
    data = tmp_path / "data.hfs"
    data.write_bytes(b"H" * ni.PAGE_BYTES + b"tail")
    src = lwvm.LwvmSource(system, data_image=data)
    try:
        chunk_pages = (1 << 24) // ni.PAGE_BYTES
        data_start = 65 * chunk_pages
        # the data pages follow the system chunks without a gap, and the first data chunk is chunk 65
        assert len(src) == data_start + 2
        assert src.page(chunk_pages) == b"s" * ni.PAGE_BYTES
        assert src.page(data_start - 1) == bytes(ni.PAGE_BYTES)
        assert src.page(data_start) == b"H" * ni.PAGE_BYTES
        assert src.page(data_start + 1)[:4] == b"tail" and src.page(data_start + 1)[4:] == bytes(ni.PAGE_BYTES - 4)
        with pytest.raises(lwvm.LwvmError):
            src.page(data_start + 2)
    finally:
        src.close()


def test_lwvm_source_rejects_an_oversize_data_image(tmp_path: Path) -> None:
    system = tmp_path / "sys.hfs"
    system.write_bytes(b"s")
    data = tmp_path / "data.hfs"
    with data.open("wb") as f:
        f.truncate(862 << 24)
    with pytest.raises(lwvm.LwvmError):
        lwvm.LwvmSource(system, data_image=data)


def _sparse(path: Path, size: int, parts: dict[int, bytes]) -> Path:
    with path.open("wb") as f:
        f.truncate(size)
        for offset, blob in parts.items():
            f.seek(offset)
            f.write(blob)
    return path


def test_blocks_of_the_sixteen_gigabyte_phone(tmp_path: Path) -> None:
    mib = 1 << 20
    system = _sparse(tmp_path / "s", 1100 * mib, {0: b"\x01" * 4096, 1100 * mib - 4096: b"\x02" * 4096})
    data_bytes = lwvm.data_partition_bytes(system.stat().st_size)
    # 953 chunks of 16 mib, less the header, the tail the kernel keeps, and 69 for the system volume
    assert data_bytes == (953 - 1 - 8 - 69) * 16 * mib
    data = _sparse(tmp_path / "d", data_bytes, {8 * mib: b"\x03" * 8192, data_bytes - 4096: b"\x04" * 4096})
    blocks = lwvm.LwvmBlocks(system, data)
    try:
        header = blocks.read(0, 1)
        assert struct.unpack_from("<QI", header, 0x20) == (16_000_000_000, 2)
        assert blocks.read(4095, 1) == header
        assert blocks.read(1, 1) == bytes(4096)
        first_data = 70 * 4096
        assert blocks.read(4096, 1) == b"\x01" * 4096
        assert blocks.read(first_data + 2047, 4) == bytes(4096) + b"\x03" * 8192 + bytes(4096)
        end = first_data + data_bytes // 4096
        assert blocks.read(end - 1, 2) == b"\x04" * 4096 + bytes(4096)
        covered = {lba for lba, count in blocks.extents() for lba in range(lba, lba + count)}
        assert {0, 4095, 4096, first_data + 2048, first_data + 2049, end - 1} <= covered
        # what the two files leave as holes costs nothing
        assert len(covered) < 1000
    finally:
        blocks.close()


def test_blocks_refuse_images_that_do_not_fit(tmp_path: Path) -> None:
    system = _sparse(tmp_path / "s", 1 << 20, {})
    data = _sparse(tmp_path / "d", lwvm.data_partition_bytes(1 << 20) + 4096, {})
    with pytest.raises(lwvm.LwvmError):
        lwvm.LwvmBlocks(system, data)
    with pytest.raises(lwvm.LwvmError):
        lwvm.data_partition_bytes(16_000_000_000)
