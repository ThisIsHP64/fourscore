from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, kernelpatch, macho

SCHEME_XML = (
    b"<dict><key>IOFlashPartitionScheme</key><dict><key>IOClass</key><string>IOFlashPartitionScheme</string>"
    b"<key>IONameMatch</key><string>disk</string>" + kernelpatch.SCHEME_SCORE + b"</dict></dict>\x00"
)


def _kernel(xml: bytes = SCHEME_XML) -> bytes:
    seg_cmd_size = 56
    info_off = 28 + seg_cmd_size
    seg = struct.pack("<II16s4I4I", macho.LC_SEGMENT, seg_cmd_size, b"__PRELINK_INFO", 0x80AC8000, len(xml),
                      info_off, len(xml), 3, 3, 0, 0)
    hdr = struct.pack("<7I", macho.MH_MAGIC, macho.CPU_TYPE_ARM, 9, 2, 1, seg_cmd_size, 0)
    return hdr + seg + xml


def test_scheme_category_keeps_size_and_swaps_score() -> None:
    kernel = _kernel()
    patched = kernelpatch.patch_scheme_match_category(kernel)
    assert len(patched) == len(kernel)
    assert kernelpatch.SCHEME_SCORE not in patched
    assert kernelpatch.SCHEME_CATEGORY in patched
    # only the score element differs
    diff = [i for i, (a, b) in enumerate(zip(kernel, patched)) if a != b]
    start = kernel.index(kernelpatch.SCHEME_SCORE)
    assert diff and start <= diff[0] and diff[-1] < start + len(kernelpatch.SCHEME_SCORE)


def test_scheme_category_padding_is_whitespace() -> None:
    patched = kernelpatch.patch_scheme_match_category(_kernel())
    pad_at = patched.index(kernelpatch.SCHEME_CATEGORY) + len(kernelpatch.SCHEME_CATEGORY)
    pad_len = len(kernelpatch.SCHEME_SCORE) - len(kernelpatch.SCHEME_CATEGORY)
    assert pad_len > 0 and patched[pad_at:pad_at + pad_len] == b" " * pad_len


def test_missing_target_is_an_error() -> None:
    with pytest.raises(kernelpatch.KernelPatchError, match="found 0"):
        kernelpatch.patch_scheme_match_category(_kernel(b"<dict></dict>\x00"))


def test_ambiguous_target_is_an_error() -> None:
    with pytest.raises(kernelpatch.KernelPatchError, match="found 2"):
        kernelpatch.patch_scheme_match_category(_kernel(SCHEME_XML + kernelpatch.SCHEME_SCORE + b"\x00"))


def test_target_outside_prelink_info_is_ignored() -> None:
    # a copy of the score text in another segment must neither count nor be touched
    kernel = _kernel() + kernelpatch.SCHEME_SCORE
    patched = kernelpatch.patch_scheme_match_category(kernel)
    assert patched.endswith(kernelpatch.SCHEME_SCORE)


def test_replacement_longer_than_original_is_rejected() -> None:
    with pytest.raises(kernelpatch.KernelPatchError, match="longer"):
        kernelpatch.replace_same_length(b"abc", b"b", b"bb")


def test_cli_writes_patched_kernel(tmp_path: Path) -> None:
    src = tmp_path / "k.macho"
    out = tmp_path / "k2.macho"
    src.write_bytes(_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(out), "--scheme-match-category"]) == 0
    assert kernelpatch.SCHEME_CATEGORY in out.read_bytes()


def test_cli_requires_a_patch_selection(tmp_path: Path) -> None:
    src = tmp_path / "k.macho"
    src.write_bytes(_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(tmp_path / "o")]) == 1


def _stub_kernel(prefix: bytes = b"\x00\x00\x00\x00") -> bytes:
    return prefix + kernelpatch.IDLE_SLEEP_STUB + kernelpatch.IDLE_SLEEP_STUB_ENTRY + b"\x00\x00"


def test_idle_sleep_patch_replaces_only_the_stub() -> None:
    kernel = _stub_kernel()
    patched = kernelpatch.patch_disable_idle_sleep(kernel)
    assert len(patched) == len(kernel)
    assert patched[4:4 + len(kernelpatch.IDLE_SLEEP_STUB)] == kernelpatch.IDLE_SLEEP_STUB_PATCHED
    assert len(kernelpatch.IDLE_SLEEP_STUB_PATCHED) == len(kernelpatch.IDLE_SLEEP_STUB)
    # the real function entry right after the stub is untouched
    assert patched[4 + len(kernelpatch.IDLE_SLEEP_STUB):].startswith(kernelpatch.IDLE_SLEEP_STUB_ENTRY)


def test_idle_sleep_patch_missing_or_ambiguous_is_an_error() -> None:
    with pytest.raises(kernelpatch.KernelPatchError, match="found 0"):
        kernelpatch.patch_disable_idle_sleep(b"\x00" * 64)
    with pytest.raises(kernelpatch.KernelPatchError, match="found 2"):
        kernelpatch.patch_disable_idle_sleep(_stub_kernel() + _stub_kernel())


def test_idle_sleep_patch_applies_to_the_real_kernel() -> None:
    path = Path(__file__).resolve().parents[2] / "firmware" / "decrypted" / "kernelcache.release.n90.macho"
    if not path.exists():
        pytest.skip("decrypted kernelcache not present")
    kernel = path.read_bytes()
    patched = kernelpatch.patch_disable_idle_sleep(kernel)
    at = kernel.index(kernelpatch.IDLE_SLEEP_STUB)
    # the stub lives in __TEXT at vmaddr 0x8023a86c, file offset vmaddr - 0x80001000
    assert at == 0x8023A86C - 0x80001000
    assert len(patched) == len(kernel)
