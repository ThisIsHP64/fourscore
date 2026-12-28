from __future__ import annotations

import os
import shutil
import struct
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from conftest import FIRMWARE
from fourscore_tools import hfsplus, hfsplus_patch as hp

ROOTFS = FIRMWARE / "rootfs" / "rootfs.hfs"
NODE = 512


@pytest.fixture
def rootfs_copy(tmp_path: Path) -> Iterator[Path]:
    """a writable copy of the real rootfs, deleted after the test because pytest keeps old tmp dirs in /tmp."""
    if not ROOTFS.is_file():
        pytest.skip("firmware/rootfs/rootfs.hfs not present")
    copy = tmp_path / "rootfs.hfs"
    shutil.copyfile(ROOTFS, copy)
    try:
        yield copy
    finally:
        copy.unlink(missing_ok=True)


def _attr_record(cnid: int, value: bytes) -> bytes:
    name = hfsplus.DECMPFS_ATTR.encode("utf-16-be")
    key = struct.pack(">HII", 0, cnid, 0) + struct.pack(">H", len(name) // 2) + name
    rec = struct.pack(">H", len(key)) + key
    rec += b"\0" * (len(rec) & 1)
    rec += struct.pack(">III", hfsplus.ATTR_INLINE, 0, 0) + struct.pack(">I", len(value)) + value
    return rec + b"\0" * (len(rec) & 1)


def _leaf(records: list[bytes]) -> bytes:
    buf = bytearray(NODE)
    struct.pack_into(">IIbBHH", buf, 0, 0, 0, -1, 1, len(records), 0)
    off = hp.NODE_DESC_BYTES
    offs = []
    for rec in records:
        offs.append(off)
        buf[off:off + len(rec)] = rec
        off += len(rec)
    offs.append(off)
    for i, value in enumerate(offs):
        struct.pack_into(">H", buf, NODE - 2 * (i + 1), value)
    return bytes(buf)


def _value_at(node: bytes, index: int) -> bytes:
    count = struct.unpack_from(">H", node, 10)[0]
    offs = [struct.unpack_from(">H", node, NODE - 2 * (i + 1))[0] for i in range(count + 1)]
    rec = node[offs[index]:offs[index + 1]]
    key_end = 2 + struct.unpack_from(">H", rec, 0)[0]
    body = rec[key_end + (key_end & 1):]
    size = struct.unpack_from(">I", body, 12)[0]
    return body[16:16 + size]


def test_rewrite_leaf_grows_and_shifts_neighbours() -> None:
    node = _leaf([_attr_record(10, b"aaaa"), _attr_record(11, b"bbbbb"), _attr_record(12, b"cc")])
    out = hp._rewrite_leaf(node, 1, b"B" * 31)
    assert (_value_at(out, 0), _value_at(out, 1), _value_at(out, 2)) == (b"aaaa", b"B" * 31, b"cc")
    shrunk = hp._rewrite_leaf(out, 1, b"b")
    assert (_value_at(shrunk, 0), _value_at(shrunk, 1), _value_at(shrunk, 2)) == (b"aaaa", b"b", b"cc")
    assert len(out) == NODE and shrunk[:hp.NODE_DESC_BYTES] == node[:hp.NODE_DESC_BYTES]


def test_rewrite_leaf_refuses_to_overflow() -> None:
    node = _leaf([_attr_record(10, b"aaaa"), _attr_record(11, b"bbbb")])
    with pytest.raises(hfsplus.HfsError):
        hp._rewrite_leaf(node, 0, bytes(NODE))


def test_encoded_value_reads_back() -> None:
    vol = hfsplus.Volume.__new__(hfsplus.Volume)
    entry = hfsplus.Entry(1, "x", False, 99, 0o100644, None, None)
    for content in (b"/dev/disk0s1s1 / hfs ro 0 1\n" * 4, b"x", bytes(range(256))):
        attr = hp.encode_decmpfs_inline(content)
        magic, kind, size = struct.unpack_from("<IIQ", attr, 0)
        assert (magic, kind, size) == (hfsplus.DECMPFS_MAGIC, hfsplus.DECMPFS_ZLIB_INLINE, len(content))
        assert vol._read_decmpfs(entry, attr, kind, size) == content


def test_smallest_encoding_reads_back_and_never_grows() -> None:
    vol = hfsplus.Volume.__new__(hfsplus.Volume)
    entry = hfsplus.Entry(1, "x", False, 99, 0o100644, None, None)
    for content in (b"com.apple.backboard.checkin com.apple.backboard.watchdog " * 9, bytes(range(256))):
        attr = hp.encode_decmpfs_smallest(content)
        _, kind, size = struct.unpack_from("<IIQ", attr, 0)
        assert vol._read_decmpfs(entry, attr, kind, size) == content
        assert len(attr) <= len(hp.encode_decmpfs_inline(content))


def test_backboardd_env_lands_in_its_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fourscore_tools import cli
    rootfs = tmp_path / "rootfs.hfs"
    rootfs.write_bytes(b"volume")
    calls: list[tuple[str, dict[str, str]]] = []

    def record(image: str, job: str, variables: dict[str, str]) -> dict[str, str]:
        calls.append((job, variables))
        return variables

    monkeypatch.setattr(hp, "set_job_environment", record)
    monkeypatch.setattr(hp, "rewrite_fstab", lambda image: "")
    cli._build_volumes(rootfs, 0, tmp_path, disable_autolock=False, backboardd_env={"CA_ENABLE_OGL": "0"})
    assert calls == [("/System/Library/LaunchDaemons/com.apple.backboardd.plist", {"CA_ENABLE_OGL": "0"})]


def test_rewrite_fstab_on_the_real_rootfs(rootfs_copy: Path) -> None:
    copy = rootfs_copy
    with hfsplus.Volume(str(copy)) as vol:
        before_launchd = vol.read_file(vol.resolve("/sbin/launchd"))
        before_hosts = vol.read_file(vol.resolve("/etc/hosts", True))
    text = hp.rewrite_fstab(str(copy))
    assert text.splitlines()[0] == "/dev/disk0s1s1 / hfs ro 0 1"
    with hfsplus.Volume(str(copy)) as vol:
        assert vol.read_file(vol.resolve("/etc/fstab", True)).decode() == text
        assert "/dev/disk0s1s2 /private/var hfs rw,nosuid,nodev 0 2" in text
        assert vol.read_file(vol.resolve("/sbin/launchd")) == before_launchd
        assert vol.read_file(vol.resolve("/etc/hosts", True)) == before_hosts
    # a second pass finds nothing to change and leaves the image byte for byte alone
    stamp = copy.read_bytes()[:0x400000]
    assert hp.rewrite_fstab(str(copy)) == text
    assert copy.read_bytes()[:0x400000] == stamp


def test_set_job_environment_on_the_real_rootfs(rootfs_copy: Path) -> None:
    import plistlib
    copy = rootfs_copy
    with hfsplus.Volume(str(copy)) as vol:
        before = plistlib.loads(vol.read_file(vol.resolve(hp.SPRINGBOARD_JOB_PATH, True)))
        before_launchd = vol.read_file(vol.resolve("/sbin/launchd"))
    env = hp.set_job_environment(str(copy), hp.SPRINGBOARD_JOB_PATH, {"CA_NO_ACCEL": "1"})
    assert env["CA_NO_ACCEL"] == "1"
    with hfsplus.Volume(str(copy)) as vol:
        after = plistlib.loads(vol.read_file(vol.resolve(hp.SPRINGBOARD_JOB_PATH, True)))
        assert vol.read_file(vol.resolve("/sbin/launchd")) == before_launchd
    assert after["EnvironmentVariables"]["CA_NO_ACCEL"] == "1"
    assert {k: v for k, v in after.items() if k != "EnvironmentVariables"} == \
        {k: v for k, v in before.items() if k != "EnvironmentVariables"}
    # an unchanged table leaves the image alone
    stamp = copy.read_bytes()[:0x400000]
    hp.set_job_environment(str(copy), hp.SPRINGBOARD_JOB_PATH, {"CA_NO_ACCEL": "1"})
    assert copy.read_bytes()[:0x400000] == stamp
    assert hp.set_job_environment(str(copy), hp.SPRINGBOARD_JOB_PATH, {}) == {}


def test_set_job_keys_adds_console_paths(rootfs_copy: Path) -> None:
    import plistlib
    copy = rootfs_copy
    keys = {"StandardErrorPath": "/dev/console", "StandardOutPath": "/dev/console"}
    hp.set_job_keys(str(copy), hp.SPRINGBOARD_JOB_PATH, keys)
    with hfsplus.Volume(str(copy)) as vol:
        job = plistlib.loads(vol.read_file(vol.resolve(hp.SPRINGBOARD_JOB_PATH, True)))
    assert job["StandardErrorPath"] == "/dev/console" and job["Label"] == "com.apple.SpringBoard"
    # environment and console keys can both be applied to the same job
    hp.set_job_environment(str(copy), hp.SPRINGBOARD_JOB_PATH, {"CA_NO_ACCEL": "1"})
    with hfsplus.Volume(str(copy)) as vol:
        job = plistlib.loads(vol.read_file(vol.resolve(hp.SPRINGBOARD_JOB_PATH, True)))
    assert job["StandardOutPath"] == "/dev/console" and job["EnvironmentVariables"] == {"CA_NO_ACCEL": "1"}


def test_daemon_job_path_rejects_escapes() -> None:
    assert hp.daemon_job_path("com.apple.mediaserverd") == "/System/Library/LaunchDaemons/com.apple.mediaserverd.plist"
    for bad in ("", "../etc/passwd", "a/b", ".hidden"):
        with pytest.raises(ValueError):
            hp.daemon_job_path(bad)


def test_disable_daemon_sets_disabled_and_keeps_the_rest(rootfs_copy: Path) -> None:
    import plistlib
    copy = rootfs_copy
    path = hp.daemon_job_path("com.apple.mediaserverd")
    with hfsplus.Volume(str(copy)) as vol:
        before = plistlib.loads(vol.read_file(vol.resolve(path, True)))
    hp.disable_daemon(str(copy), "com.apple.mediaserverd")
    with hfsplus.Volume(str(copy)) as vol:
        after = plistlib.loads(vol.read_file(vol.resolve(path, True)))
    assert after["Disabled"] is True
    assert {k: v for k, v in after.items() if k != "Disabled"} == before


def test_parse_job_program() -> None:
    assert hp.parse_job_program("com.apple.x:/usr/bin/y") == ("com.apple.x", ["/usr/bin/y"])
    assert hp.parse_job_program("com.apple.x:/usr/bin/y:-L:1") == ("com.apple.x", ["/usr/bin/y", "-L", "1"])
    for bad in ("com.apple.x", "com.apple.x:", "com.apple.x:usr/bin/y", "../x:/usr/bin/y", ":/usr/bin/y"):
        with pytest.raises(ValueError):
            hp.parse_job_program(bad)


def test_set_job_program_replaces_only_the_arguments(rootfs_copy: Path) -> None:
    import plistlib
    path = hp.daemon_job_path("com.apple.mediaserverd")
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        before = plistlib.loads(vol.read_file(vol.resolve(path, True)))
    hp.set_job_program(str(rootfs_copy), "com.apple.mediaserverd", ["/usr/libexec/configd", "-v"])
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        after = plistlib.loads(vol.read_file(vol.resolve(path, True)))
    assert after == {**before, "ProgramArguments": ["/usr/libexec/configd", "-v"]}
    with pytest.raises(hfsplus.HfsError):
        hp.set_job_program(str(rootfs_copy), "com.apple.mediaserverd", ["/usr/libexec/missing"])


def test_parse_setting() -> None:
    assert hp.parse_setting("/a/General.plist:ROW") == ("/a/General.plist", "ROW")
    for bad in ("General.plist:ROW", "/a/General.plist", "/a/General.plist:"):
        with pytest.raises(ValueError):
            hp.parse_setting(bad)


def test_remove_setting_takes_only_that_row(rootfs_copy: Path) -> None:
    import plistlib
    page = "/Applications/Preferences.app/General.plist"
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        before = plistlib.loads(vol.read_file(vol.resolve(page, True)))
    hp.remove_setting(str(rootfs_copy), page, "SOFTWARE_UPDATE_LINK")
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        after = plistlib.loads(vol.read_file(vol.resolve(page, True)))
    rows = [row for row in before["items"] if row.get("id") != "SOFTWARE_UPDATE_LINK"]
    assert len(rows) == len(before["items"]) - 1
    assert after == {**before, "items": rows}
    with pytest.raises(hfsplus.HfsError, match="no row"):
        hp.remove_setting(str(rootfs_copy), page, "SOFTWARE_UPDATE_LINK")


def test_parse_file_patch() -> None:
    assert hp.parse_file_patch("/usr/libexec/configd:f3fa:5fe0:5de0") == ("/usr/libexec/configd", 0xF3FA,
                                                                          b"\x5f\xe0", b"\x5d\xe0")
    for bad in ("usr/x:0:00:01", "/x:0:00:0102", "/x:0::", "/x:00:01"):
        with pytest.raises(ValueError):
            hp.parse_file_patch(bad)


def test_recompress_to_fit_falls_back_to_raw() -> None:
    noise = os.urandom(1000)
    raw = hp._recompress_to_fit(noise, 1001)
    assert raw == b"\xff" + noise
    with pytest.raises(hfsplus.HfsError):
        hp._recompress_to_fit(noise, 900)
    text = b"a" * 1000
    assert zlib.decompress(hp._recompress_to_fit(text, 100)) == text


def test_patch_file_bytes_in_a_resource_compressed_file(rootfs_copy: Path) -> None:
    copy = rootfs_copy
    path = "/usr/libexec/configd"
    with hfsplus.Volume(str(copy)) as vol:
        entry = vol.resolve(path)
        assert vol.decmpfs_kind(entry) == hfsplus.DECMPFS_ZLIB_RSRC
        before = vol.read_file(entry)
    offset = 0xF3FA
    old = before[offset:offset + 2]
    hp.patch_file_bytes(str(copy), path, offset, old, b"\x5d\xe0")
    with hfsplus.Volume(str(copy)) as vol:
        after = vol.read_file(vol.resolve(path))
    assert after == before[:offset] + b"\x5d\xe0" + before[offset + 2:]
    # a patch written for other bytes is refused and leaves the file as it is
    with pytest.raises(hfsplus.HfsError):
        hp.patch_file_bytes(str(copy), path, offset, old, b"\x00\x00")
    hp.patch_file_bytes(str(copy), path, offset, b"\x5d\xe0", old)
    with hfsplus.Volume(str(copy)) as vol:
        assert vol.read_file(vol.resolve(path)) == before


def test_patch_file_bytes_reuses_the_space_an_earlier_patch_freed(rootfs_copy: Path) -> None:
    path, offset, size = "/usr/libexec/configd", 0xF000, 0x400
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        before = vol.read_file(vol.resolve(path))
    old = before[offset:offset + size]
    # the zeros make the compressed block much shorter, and putting the old bytes back needs all of its room again
    hp.patch_file_bytes(str(rootfs_copy), path, offset, old, bytes(size))
    hp.patch_file_bytes(str(rootfs_copy), path, offset, bytes(size), old)
    with hfsplus.Volume(str(rootfs_copy)) as vol:
        assert vol.read_file(vol.resolve(path)) == before


def test_configd_quiet_patch_matches_the_shipped_binary(rootfs_copy: Path) -> None:
    copy = rootfs_copy
    path, offset, old, new = hp.CONFIGD_QUIET_PATCH
    hp.patch_configd_quiet_without_wifi(str(copy))
    with hfsplus.Volume(str(copy)) as vol:
        assert vol.read_file(vol.resolve(path))[offset:offset + len(new)] == new


def test_set_boot_job_replaces_the_sharktrace_job(rootfs_copy: Path) -> None:
    import plistlib
    copy = rootfs_copy
    hp.set_boot_job(str(copy), ["/var/root/glprobe", "--delay", "120"])
    with hfsplus.Volume(str(copy)) as vol:
        job = plistlib.loads(vol.read_file(vol.resolve(hp.daemon_job_path(hp.BOOT_JOB_LABEL), True)))
    assert job == {"Label": "com.apple.sharktrace", "ProgramArguments": ["/var/root/glprobe", "--delay", "120"],
                   "RunAtLoad": True, "UserName": "root", "StandardOutPath": "/dev/console",
                   "StandardErrorPath": "/dev/console"}


def test_set_boot_job_needs_an_absolute_program() -> None:
    for bad in ([], ["glprobe"]):
        with pytest.raises(ValueError):
            hp.set_boot_job("/nonexistent", bad)
