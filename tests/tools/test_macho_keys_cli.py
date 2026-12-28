from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from fourscore_tools import cli, img3, keys, macho

PRELINK_XML = (
    b"<dict><key>_PrelinkInfoDictionary</key><array>"
    b"<dict><key>_PrelinkBundlePath</key><string>/a</string>"
    b"<key>CFBundleIdentifier</key><string ID=\"1\">com.apple.driver.Foo</string>"
    b"<key>CFBundleVersion</key><string>1.2</string></dict>"
    b"<dict><key>_PrelinkBundlePath</key><string>/b</string>"
    b"<key>CFBundleIdentifier</key><string IDREF=\"1\"/><key>CFBundleIdentifier</key><string>com.apple.Bar</string></dict>"
    b"</array></dict>\x00"
)


def _macho() -> bytes:
    seg_cmd_size = 56
    info_off = 28 + seg_cmd_size
    seg = struct.pack("<II16s4I4I", macho.LC_SEGMENT, seg_cmd_size, b"__PRELINK_INFO", 0x80AC8000, len(PRELINK_XML), info_off, len(PRELINK_XML), 3, 3, 0, 0)
    hdr = struct.pack("<7I", macho.MH_MAGIC, macho.CPU_TYPE_ARM, 9, 2, 1, seg_cmd_size, 0)
    return hdr + seg + PRELINK_XML


def test_macho_segments_and_kexts() -> None:
    mo = macho.MachO.parse(_macho())
    assert mo.segment("__PRELINK_INFO") is not None
    assert mo.prelinked_kexts() == [macho.Kext("com.apple.Bar", "?"), macho.Kext("com.apple.driver.Foo", "1.2")]


def test_macho_rejects_wrong_magic() -> None:
    with pytest.raises(macho.MachOError):
        macho.MachO.parse(b"\xcf\xfa\xed\xfe" + b"\x00" * 40)


def _write_keys(path: Path, iv: bytes, key: bytes) -> None:
    path.write_text(json.dumps({"keys": [
        {"image": "LLB", "filename": "LLB.test.img3", "iv": iv.hex(), "key": key.hex()},
        {"image": "RootFS", "filename": "root.dmg", "key": "ab" * 36},
    ]}))


def test_key_loading_and_validation(tmp_path: Path) -> None:
    good = tmp_path / "k.json"
    _write_keys(good, b"\x01" * 16, b"\x02" * 32)
    db = keys.load(good)
    assert db["LLB.test.img3"].is_img3 and not db["root.dmg"].is_img3
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"keys": [{"image": "LLB", "filename": "x", "iv": "zz", "key": "00"}]}))
    with pytest.raises(keys.KeyDatabaseError):
        keys.load(bad)


def test_key_loading_accepts_current_ipsw_me_shape(tmp_path: Path) -> None:
    # the live api gives archive paths, repeats entries and an empty rootfs iv
    path = tmp_path / "k.json"
    logo = {"image": "AppleLogo", "filename": "Firmware/all_flash/all_flash.n90ap.production/logo.img3",
            "iv": "01" * 16, "key": "02" * 32}
    path.write_text(json.dumps({"keys": [logo, logo, {"image": "RootFS", "filename": "root.dmg", "iv": "",
                                                      "key": "ab" * 36}]}))
    db = keys.load(path)
    assert sorted(db) == ["logo.img3", "root.dmg"]
    assert db["logo.img3"].is_img3 and not db["root.dmg"].is_img3


def _wiki_entry(filename: str, key: str, iv: str | None) -> dict[str, list[str]]:
    return {"filename": [filename], "device": [], "key": [key], "devkbag": [], "iv": [iv] if iv else [], "kbag": []}


def test_key_loading_accepts_the_apple_wiki_shape(tmp_path: Path) -> None:
    path = tmp_path / "k.json"
    page = "Train_11B651_(iPhone5,2)#2304##"
    path.write_text(json.dumps({
        page + "kernelcache": _wiki_entry("kernelcache.release.n42", "02" * 32, "01" * 16),
        page + "devicetree": _wiki_entry("DeviceTree.n42ap.img3", "04" * 32, "03" * 16),
        page + "applelogo": _wiki_entry("logo.img3", "06" * 32, "05" * 16),
        page + "rootfs": _wiki_entry("root.dmg", "ab" * 36, None),
    }))
    db = keys.load(path)
    assert {name: k.image for name, k in db.items()} == {
        "kernelcache.release.n42": "Kernelcache", "DeviceTree.n42ap.img3": "DeviceTree",
        "logo.img3": "AppleLogo", "root.dmg": "RootFS"}
    assert db["kernelcache.release.n42"].key == b"\x02" * 32
    assert db["kernelcache.release.n42"].iv == b"\x01" * 16
    assert not db["root.dmg"].is_img3


@pytest.mark.parametrize("doc", [
    [],
    {},
    {"unrelated": 1},
    {"p#1##llb": "text"},
    {"p#1##llb": {"filename": ["a"], "key": "00", "iv": []}},
    {"p#1##llb": {"filename": ["a"], "key": ["02" * 32, "03" * 32], "iv": ["01" * 16]}},
    {"p#1##llb": {"filename": ["a"], "key": [], "iv": ["01" * 16]}},
])
def test_key_loading_rejects_other_shapes(tmp_path: Path, doc: object) -> None:
    path = tmp_path / "k.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(keys.KeyDatabaseError):
        keys.load(path)


def test_extract_end_to_end(tmp_path: Path) -> None:
    iv, key = b"\x11" * 16, b"\x22" * 32
    plain = b"iBoot-test" + b"\x00" * 50
    padded = plain + b"\x00" * (-len(plain) % 16)
    cipher = img3.aes_cbc_encrypt(padded, iv, key)
    kbag = img3.Kbag(img3.KBAG_PRODUCTION, 256, b"\x33" * 16, b"\x44" * 32)
    image = img3.Img3("illb", [img3.Img3Tag("DATA", cipher[: len(plain)], cipher[len(plain):]), img3.Img3Tag("KBAG", kbag.serialize())])
    ipsw = tmp_path / "test.ipsw"
    with zipfile.ZipFile(ipsw, "w") as zf:
        zf.writestr("Firmware/all_flash/LLB.test.img3", image.serialize())
    keyfile = tmp_path / "keys.json"
    _write_keys(keyfile, iv, key)
    out = tmp_path / "out"
    assert cli.main(["extract", "--ipsw", str(ipsw), "--keys", str(keyfile), "--out", str(out)]) == 0
    assert (out / "LLB.test.img3.dec").read_bytes() == plain
    table = json.loads((out / "gid_kbag_table.json").read_text())
    assert table[kbag.wrapped_hex] == {"image": "LLB", "iv": iv.hex(), "key": key.hex()}


def test_extract_reports_missing_ipsw(tmp_path: Path) -> None:
    keyfile = tmp_path / "keys.json"
    _write_keys(keyfile, b"\x01" * 16, b"\x02" * 32)
    assert cli.main(["extract", "--ipsw", str(tmp_path / "none.ipsw"), "--keys", str(keyfile), "--out", str(tmp_path / "o")]) == 1


def test_real_firmware_decrypts(real_firmware: tuple[Path, Path], tmp_path: Path) -> None:
    ipsw, keyfile = real_firmware
    assert cli.main(["extract", "--ipsw", str(ipsw), "--keys", str(keyfile), "--out", str(tmp_path)]) == 0
    assert b"iBoot-1219.62.16" in (tmp_path / "iBoot.n90ap.RELEASE.img3.dec").read_bytes()
    assert "| 0xbf200000 | 0x40000 | /arm-io/vic | vic,pl192 |" in (tmp_path / "peripheral-map.md").read_text()
    assert "com.apple.IMGSGX535" in (tmp_path / "kexts.txt").read_text()
    assert len(json.loads((tmp_path / "gid_kbag_table.json").read_text())) == 17


def test_parse_data_file() -> None:
    from fourscore_tools.cli import parse_data_file
    assert parse_data_file("a/b:/var/root/x:755") == (Path("a/b"), "/root/x", 0o755)
    assert parse_data_file("b:/private/var/mobile/y") == (Path("b"), "/mobile/y", 0o644)
    for bad in ("b", "b:/etc/x", ":/var/x", "b:/var/../etc/x", "b:/var/x:9", "b:/var/x:17777"):
        with pytest.raises(ValueError):
            parse_data_file(bad)
