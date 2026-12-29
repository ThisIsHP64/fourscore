"""tests for the offline jailbreak: volume copy, hard links and the bootstrap overlay."""

from __future__ import annotations

import io
import plistlib
import tarfile
from pathlib import Path

import pytest

from conftest import FIRMWARE, ROOT
from fourscore_tools import devprefs, hfsplus, hfsplus_writer as hw, jailbreak, lwvm

ROOTFS = FIRMWARE / "rootfs" / "rootfs.hfs"
G1LBERT_PAYLOAD = ROOT / "g1lbertJB-main" / "payload"
MIB = 1 << 20

FSTAB = "/dev/disk0s1s1 / hfs ro 0 1\n/dev/disk0s1s2 /private/var hfs rw,nosuid,nodev 0 2\n"
PASSWD = "# users\nroot:*:0:0:root:/var/root:/bin/sh\nmobile:*:501:501:Mobile:/var/mobile:/bin/sh\n"
GROUP = "wheel:*:0:root\nadmin:*:80:root\nmobile:*:501:mobile\n"


def _write(tmp_path: Path, builder: hw.VolumeBuilder, name: str = "vol.img") -> Path:
    path = tmp_path / name
    builder.build().write(path)
    return path


def _volume_with_hardlink() -> hw.VolumeBuilder:
    b = hw.VolumeBuilder(32 * MIB, "Src", journal_bytes=1 * MIB)
    # the stock root folder is 1775 root:admin; a copy that lost it left / untraversable for mobile
    b.set_root_attrs(0o1775, 0, 80)
    b.add_dir("/" + hfsplus.PRIVATE_DATA_DIR, 0o000)
    # the writer stores 1 in every bsd special field, so the link resolves to iNode1
    b.add_file(f"/{hfsplus.PRIVATE_DATA_DIR}/iNode1", b"TZif shared", 0o644, 0, 80)
    b.add_dir("/zone", 0o755)
    b.add_file("/zone/Asmara", b"", 0o444)
    b._items["/zone/Asmara"].finder_info = hfsplus.HARDLINK_FINDER
    b.add_file("/zone/plain", b"plain", 0o640, 501, 501)
    b.add_symlink("/zone/link", "plain")
    b.add_dir("/bin", 0o755)
    b.add_file("/bin/su", b"\x7fsu", 0o4555)
    return b


def test_hardlink_reads_inode_content(tmp_path: Path) -> None:
    path = _write(tmp_path, _volume_with_hardlink())
    with hfsplus.Volume(str(path)) as vol:
        link = vol.resolve("/zone/Asmara")
        assert link.link_inode == 1 and not link.dir_link
        assert vol.read_file(link) == b"TZif shared"
        target = vol.link_target(link)
        assert (target.mode & 0o7777, target.gid) == (0o644, 80)
        plain = vol.resolve("/zone/plain")
        assert vol.link_target(plain) is plain
        assert vol.volume_name() == "Src"


def test_copy_volume_materializes_links_and_skips_bookkeeping(tmp_path: Path) -> None:
    src_path = _write(tmp_path, _volume_with_hardlink(), "src.img")
    dst = hw.VolumeBuilder(32 * MIB, "Dst", journal_bytes=1 * MIB)
    with hfsplus.Volume(str(src_path)) as src:
        hw.copy_volume(dst, src)
    dst_path = _write(tmp_path, dst, "dst.img")
    with hfsplus.Volume(str(dst_path)) as vol:
        root = vol.resolve("/")
        assert (root.mode, root.uid, root.gid) == (0o041775, 0, 80)
        names = {e.name for e in vol.listdir(root)}
        # the builder's own journal files are present, the source's private folder is not
        assert names == {".journal", ".journal_info_block", "zone", "bin"}
        copy = vol.resolve("/zone/Asmara")
        assert copy.link_inode == 0 and vol.read_file(copy) == b"TZif shared"
        assert (copy.mode & 0o7777, copy.uid, copy.gid) == (0o644, 0, 80)
        assert vol.read_file(vol.resolve("/zone/link")) == b"plain"
        assert vol.resolve("/bin/su").mode & 0o7777 == 0o4555
        plain = vol.resolve("/zone/plain")
        assert (plain.uid, plain.gid) == (501, 501)


def test_required_bytes_is_enough_and_tight(tmp_path: Path) -> None:
    b = _volume_with_hardlink()
    b.add_file("/big", bytes(5 * MIB))
    need = b.required_bytes()
    b.set_size(need)
    b.build()
    b.set_size(need - b.block)
    with pytest.raises(hw.HfsWriteError):
        b.build()


def test_replace_file_and_queries() -> None:
    b = hw.VolumeBuilder(16 * MIB)
    b.add_dir("/etc")
    b.add_file("/etc/fstab", b"old", 0o644)
    b.add_symlink("/link", "etc")
    assert b.exists("/etc/fstab") and b.is_dir("/etc") and not b.is_dir("/etc/fstab")
    b.replace_file("/etc/fstab", b"new", 0o600, 0, 3)
    assert b.read("/etc/fstab") == b"new"
    with pytest.raises(hw.HfsWriteError):
        b.replace_file("/link", b"x")
    with pytest.raises(hw.HfsWriteError):
        b.replace_file("/missing", b"x")
    with pytest.raises(hw.HfsWriteError):
        b.set_size(12345)


def test_edit_fstab_makes_root_writable_and_suid() -> None:
    out = jailbreak.edit_fstab(FSTAB)
    assert out == "/dev/disk0s1s1 / hfs rw 0 1\n/dev/disk0s1s2 /private/var hfs rw 0 2\n"
    assert jailbreak.edit_fstab("# comment ro\n") == "# comment ro\n"


def test_add_afc2_keeps_format_and_services() -> None:
    for fmt in (plistlib.FMT_BINARY, plistlib.FMT_XML):
        src = plistlib.dumps({"com.apple.afc": {"Label": "com.apple.afc"}}, fmt=fmt)
        out = jailbreak.add_afc2(src)
        assert out.startswith(b"bplist") == (fmt == plistlib.FMT_BINARY)
        table = plistlib.loads(out)
        assert "com.apple.afc" in table
        assert table["com.apple.afc2"]["ProgramArguments"] == ["/usr/libexec/afcd", "--lockdown", "-d", "/"]
    with pytest.raises(jailbreak.JailbreakError):
        jailbreak.add_afc2(plistlib.dumps([1, 2]))


def test_tar_path_rejects_escapes() -> None:
    assert jailbreak.tar_path("./") is None
    assert jailbreak.tar_path("./usr/bin/") == "/usr/bin"
    assert jailbreak.tar_path("bin/sh") == "/bin/sh"
    for bad in ("/etc/passwd", "./usr/../../etc", "../x"):
        with pytest.raises(jailbreak.JailbreakError):
            jailbreak.tar_path(bad)


def test_route_splits_at_the_data_mount() -> None:
    assert jailbreak.route("/private/var/lib/dpkg") == ("data", "/lib/dpkg")
    assert jailbreak.route("/private/var") == ("data", "/")
    assert jailbreak.route("/private/variable") == ("system", "/private/variable")
    assert jailbreak.route("/usr/bin") == ("system", "/usr/bin")


def test_id_map_falls_back_to_root_or_mobile() -> None:
    ids = jailbreak.IdMap(jailbreak.parse_ids(PASSWD), jailbreak.parse_ids(GROUP))
    assert ids.owner(0, 80) == (0, 80)
    assert ids.owner(0, 1000) == (0, 0)
    assert ids.owner(501, 1000) == (501, 501)
    assert ids.owner(12270, 11) == (0, 0)


def _system() -> hw.VolumeBuilder:
    b = hw.VolumeBuilder(32 * MIB, "Sys")
    for d in ("/private", "/private/etc", "/System", "/System/Library", "/System/Library/Lockdown", "/usr",
              "/Applications"):
        b.add_dir(d, 0o755)
    b.add_symlink("/etc", "private/etc")
    b.add_file("/private/etc/fstab", FSTAB.encode())
    b.add_file("/private/etc/passwd", PASSWD.encode())
    b.add_file("/private/etc/group", GROUP.encode())
    b.add_file("/System/Library/Lockdown/Services.plist", plistlib.dumps({}, fmt=plistlib.FMT_BINARY))
    return b


def _data() -> hw.VolumeBuilder:
    b = hw.VolumeBuilder(32 * MIB, "Data")
    b.add_dir("/root", 0o755)
    b.add_dir("/mobile", 0o755, 501, 501)
    return b


def _tar(tmp_path: Path, members: list[tuple[str, bytes, int, int, int, bytes | str]]) -> Path:
    """members: (name, type, mode, uid, gid, content or link target)."""
    path = tmp_path / "boot.tar"
    with tarfile.open(path, "w") as tar:
        for name, kind, mode, uid, gid, payload in members:
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.uid, info.gid = kind, mode, uid, gid
            body = None
            if kind == tarfile.REGTYPE:
                assert isinstance(payload, bytes)
                info.size = len(payload)
                body = io.BytesIO(payload)
            elif kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                assert isinstance(payload, str)
                info.linkname = payload
            tar.addfile(info, body)
    return path


def _payload(tmp_path: Path, tar_path: Path) -> jailbreak.Payload:
    debs = []
    for name in jailbreak.AUTOINSTALL_DEBS:
        deb = tmp_path / name
        deb.write_bytes(b"!<arch>\n" + name.encode())
        debs.append(deb)
    return jailbreak.Payload(tar_path, tuple(debs))


def test_apply_lays_the_bootstrap_across_both_volumes(tmp_path: Path) -> None:
    tar_path = _tar(tmp_path, [
        ("./", tarfile.DIRTYPE, 0o775, 1000, 1000, b""),
        ("./etc", tarfile.SYMTYPE, 0o777, 0, 0, "private/etc"),
        ("./private/", tarfile.DIRTYPE, 0o775, 1000, 1000, b""),
        ("./usr/", tarfile.DIRTYPE, 0o700, 0, 0, b""),
        ("./usr/bin/", tarfile.DIRTYPE, 0o755, 0, 1000, b""),
        ("./usr/bin/uncompress", tarfile.REGTYPE, 0o755, 0, 0, b"gzip"),
        ("./usr/bin/gunzip", tarfile.LNKTYPE, 0o755, 0, 0, "./usr/bin/uncompress"),
        ("./usr/libexec/", tarfile.DIRTYPE, 0o755, 0, 0, b""),
        ("./usr/libexec/cydo", tarfile.REGTYPE, 0o6755, 0, 0, b"cydo"),
        ("./Applications/Cydia.app/", tarfile.DIRTYPE, 0o755, 0, 0, b""),
        ("./Applications/Cydia.app/MobileCydia", tarfile.REGTYPE, 0o755, 0, 1000, b"cydia"),
        ("./Library/", tarfile.DIRTYPE, 0o775, 0, 80, b""),
        ("./Library/Preferences", tarfile.SYMTYPE, 0o777, 0, 0, "../private/var/preferences/"),
        ("./private/var/", tarfile.DIRTYPE, 0o755, 1000, 1000, b""),
        ("./private/var/lib/", tarfile.DIRTYPE, 0o755, 0, 0, b""),
        ("./private/var/lib/dpkg/", tarfile.DIRTYPE, 0o755, 0, 0, b""),
        ("./private/var/lib/dpkg/status", tarfile.REGTYPE, 0o644, 0, 0, b"Package: cydia\n"),
        ("./private/var/mobile/Library/", tarfile.DIRTYPE, 0o755, 501, 1000, b""),
        ("./private/var/root/Media/Cydia/AutoInstall/", tarfile.DIRTYPE, 0o755, 0, 0, b""),
    ])
    sys_b, data_b = _system(), _data()
    stats = jailbreak.apply(_payload(tmp_path, tar_path), sys_b, data_b)
    assert stats.replaced == 0 and stats.added > 0

    sys_path, data_path = _write(tmp_path, sys_b, "sys.img"), _write(tmp_path, data_b, "data.img")
    with hfsplus.Volume(str(sys_path)) as vol:
        # existing folders keep their metadata instead of the archive's
        assert vol.resolve("/usr").mode & 0o7777 == 0o755
        assert vol.read_file(vol.resolve("/usr/bin/gunzip")) == b"gzip"
        cydo = vol.resolve("/usr/libexec/cydo")
        assert cydo.mode & 0o7777 == 0o6755
        mobile_cydia = vol.resolve("/Applications/Cydia.app/MobileCydia")
        assert (mobile_cydia.mode & 0o7777, mobile_cydia.uid, mobile_cydia.gid) == (0o6755, 0, 0)
        assert vol.resolve("/usr/bin").gid == 0
        assert vol.read_file(vol.resolve("/Library/Preferences")) == b"../private/var/preferences/"
        assert vol.read_file(vol.resolve("/private/etc/fstab")).decode() == jailbreak.edit_fstab(FSTAB)
        services = plistlib.loads(vol.read_file(vol.resolve("/System/Library/Lockdown/Services.plist")))
        assert "com.apple.afc2" in services
        assert not any(e.name == "var" for e in vol.listdir(vol.resolve("/private")))
    with hfsplus.Volume(str(data_path)) as vol:
        assert vol.read_file(vol.resolve("/lib/dpkg/status")) == b"Package: cydia\n"
        lib = vol.resolve("/mobile/Library")
        assert (lib.uid, lib.gid) == (501, 501)
        names = sorted(e.name for e in vol.listdir(vol.resolve(jailbreak.AUTOINSTALL_DIR)))
        assert names == sorted(jailbreak.AUTOINSTALL_DEBS)


def test_overlay_rejects_device_nodes_and_escapes(tmp_path: Path) -> None:
    ids = jailbreak.IdMap(frozenset({0}), frozenset({0}))
    for members in ([("./dev/", tarfile.DIRTYPE, 0o755, 0, 0, b""), ("./dev/null", tarfile.CHRTYPE, 0o666, 0, 0, b"")],
                    [("./../escape", tarfile.REGTYPE, 0o644, 0, 0, b"x")],
                    [("./etc/passwd", tarfile.REGTYPE, 0o644, 0, 0, b"through a symlink")]):
        path = _tar(tmp_path, members)
        with pytest.raises(jailbreak.JailbreakError):
            jailbreak.overlay_tar(path, _system(), _data(), ids)


def test_payload_from_dir_reports_missing_files(tmp_path: Path) -> None:
    with pytest.raises(jailbreak.JailbreakError, match="Cydia.tar"):
        jailbreak.Payload.from_dir(tmp_path)


def test_aquila_from_dir_reports_missing_files(tmp_path: Path) -> None:
    with pytest.raises(jailbreak.JailbreakError, match="bootstrap.tar and truststore.tar"):
        jailbreak.AquilaPayload.from_dir(tmp_path)


def test_aquila_install_keeps_the_stock_signature_library(tmp_path: Path) -> None:
    for name in jailbreak.AQUILA_TARS:
        with tarfile.open(tmp_path / name, "w"):
            pass
    system, data = _system(), _data()
    jailbreak.apply_aquila(jailbreak.AquilaPayload.from_dir(tmp_path), system, data, "N42AP")
    assert system.exists(jailbreak.AQUILA_SOURCE_PATH)
    # either file would make dyld load a stand in for libmis, which hangs setup
    assert not system.exists("/usr/lib/libmis.dylib")
    assert not system.exists("/System/Library/Caches/com.apple.dyld/enable-dylibs-to-override-cache")


def test_springboard_prefs_merge_keeps_bootstrap_keys() -> None:
    base = plistlib.dumps({"SBShowNonDefaultSystemApps": True}, fmt=plistlib.FMT_BINARY)
    merged = plistlib.loads(devprefs.springboard_prefs(base=base))
    assert merged == {"SBShowNonDefaultSystemApps": True, "SBAutoLockTime": devprefs.AUTOLOCK_NEVER}
    with pytest.raises(ValueError):
        devprefs.springboard_prefs(base=b"not a plist")


def test_system_chunks_grow_with_the_image() -> None:
    chunk = 1 << lwvm.range_shift(lwvm.EXPORTED_PAGES * lwvm.PAGE_BYTES)
    assert lwvm.system_chunks_for(100 * MIB) == lwvm.DEFAULT_SYSTEM_CHUNKS
    assert lwvm.system_chunks_for(2534 * MIB) == -(-(2534 * MIB) // chunk)


def test_real_rootfs_links_and_label() -> None:
    if not ROOTFS.is_file():
        pytest.skip("firmware/rootfs/rootfs.hfs not present")
    with hfsplus.Volume(str(ROOTFS)) as vol:
        assert vol.volume_name() == "Hoodoo9B208.N90OS"
        root = vol.resolve("/")
        assert (root.mode, root.uid, root.gid, root.cnid) == (0o041775, 0, 80, hfsplus.ROOT_FOLDER_ID)
        a, b = vol.resolve("/usr/share/zoneinfo/Africa/Asmara"), vol.resolve("/usr/share/zoneinfo/Africa/Asmera")
        assert a.link_inode and a.link_inode == b.link_inode
        assert vol.read_file(a).startswith(b"TZif")


def test_real_payload_overlays_without_conflicts(tmp_path: Path) -> None:
    if not ROOTFS.is_file() or not (G1LBERT_PAYLOAD / jailbreak.CYDIA_TAR).is_file():
        pytest.skip("rootfs or g1lbertJB payload not present")
    payload = jailbreak.Payload.from_dir(G1LBERT_PAYLOAD)
    system = hw.VolumeBuilder(1 << 30, block_bytes=hw.DEVICE_BLOCK_BYTES)
    data = hw.VolumeBuilder(1 << 30, block_bytes=hw.DEVICE_BLOCK_BYTES)
    with hfsplus.Volume(str(ROOTFS)) as vol:
        # only the folders the bootstrap lands in and the files the edits read, not the whole volume
        for path, entry in vol.walk(vol.resolve("/")):
            top = path.split("/")[1]
            if top in hw.COPY_SKIP_ROOT_NAMES or path.startswith("/private/var/"):
                continue
            if entry.is_dir:
                system.add_dir(path, entry.mode & 0o7777, entry.uid, entry.gid)
            elif entry.is_symlink:
                system.add_symlink(path, vol.read_file(entry).decode(), entry.uid, entry.gid)
            elif path.startswith(("/private/etc/", "/System/Library/Lockdown/")):
                system.add_file(path, vol.read_file(entry), entry.mode & 0o7777, entry.uid, entry.gid)
            else:
                system.add_file(path, b"", entry.mode & 0o7777, entry.uid, entry.gid)
        hw.populate_from_template(data, vol, "/private/var")
    stats = jailbreak.apply(payload, system, data)
    assert stats.replaced <= 2 and stats.added > 1000
    assert system.exists("/Applications/Cydia.app/Cydia")
    assert data.exists("/lib/dpkg/status")
