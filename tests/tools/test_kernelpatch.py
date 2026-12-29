from __future__ import annotations

import struct
from pathlib import Path

import pytest

from fourscore_tools import cli, kernelpatch, macho
from fourscore_tools.devices import IPHONE5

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


def _sandbox_kernel(with_idle: bool = False) -> bytearray:
    """an image carrying the evaluator prologue at its offset, filler elsewhere.

    with_idle also lays the idle sleep stub at the front so the combined cli patch run
    (--disable-idle-sleep --sandbox-allow-all) finds every target it needs.
    """
    off, pro = kernelpatch.SANDBOX_EVAL_OFFSET, kernelpatch.SANDBOX_EVAL_PROLOGUE
    buf = bytearray(b"\x11" * (off + len(pro) + 8))
    buf[off:off + len(pro)] = pro
    if with_idle:
        stub = kernelpatch.IDLE_SLEEP_STUB + kernelpatch.IDLE_SLEEP_STUB_ENTRY
        buf[0:len(stub)] = stub
    return buf


def test_sandbox_patch_writes_the_allow_stub_at_the_evaluator() -> None:
    kernel = bytes(_sandbox_kernel())
    patched = kernelpatch.patch_sandbox_allow_all(kernel)
    off, allow = kernelpatch.SANDBOX_EVAL_OFFSET, kernelpatch.SANDBOX_EVAL_ALLOW
    assert len(patched) == len(kernel)
    assert patched[off:off + len(allow)] == allow
    # every byte that moved lies inside the replacement span
    changed = {i for i, (a, b) in enumerate(zip(kernel, patched)) if a != b}
    assert changed and changed <= set(range(off, off + len(allow)))


def test_sandbox_patch_rejects_a_mismatch_at_the_evaluator() -> None:
    off = kernelpatch.SANDBOX_EVAL_OFFSET
    with pytest.raises(kernelpatch.KernelPatchError, match=f"{off:#x} does not match"):
        kernelpatch.patch_sandbox_allow_all(b"\x00" * (off + 32))


def test_sandbox_patch_applies_to_the_real_kernel() -> None:
    path = Path(__file__).resolve().parents[2] / "firmware" / "decrypted" / "kernelcache.release.n90.macho"
    if not path.exists():
        pytest.skip("decrypted kernelcache not present")
    patched = kernelpatch.patch_sandbox_allow_all(path.read_bytes())
    off, allow = kernelpatch.SANDBOX_EVAL_OFFSET, kernelpatch.SANDBOX_EVAL_ALLOW
    assert patched[off:off + len(allow)] == allow


def test_cli_reports_each_selected_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "k.macho"
    out = tmp_path / "k2.macho"
    src.write_bytes(_sandbox_kernel(with_idle=True))
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(out),
                     "--disable-idle-sleep", "--sandbox-allow-all"]) == 0
    printed = capsys.readouterr().out
    assert "disable-idle-sleep" in printed and "sandbox-allow-all" in printed


def test_cli_idle_sleep_alone_is_a_selection(tmp_path: Path) -> None:
    src = tmp_path / "k.macho"
    src.write_bytes(_stub_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(tmp_path / "o"),
                     "--disable-idle-sleep"]) == 0


def _vxd_kernel() -> bytes:
    """an image carrying the vxd submit sequence at its offset, filler elsewhere."""
    start = kernelpatch.VXD_SUBMIT_OFFSET - kernelpatch.VXD_SUBMIT_LEAD
    buf = bytearray(b"\x22" * (start + len(kernelpatch.VXD_SUBMIT_ORIGINAL) + 8))
    buf[start:start + len(kernelpatch.VXD_SUBMIT_ORIGINAL)] = kernelpatch.VXD_SUBMIT_ORIGINAL
    return bytes(buf)


def test_vxd_patch_changes_only_the_ldrd_offset() -> None:
    kernel = _vxd_kernel()
    patched = kernelpatch.patch_vxd_decoder_context(kernel)
    assert len(patched) == len(kernel)
    changed = [i for i, (a, b) in enumerate(zip(kernel, patched)) if a != b]
    # the imm8 byte of ldrd (word offset 0x21 -> 0x22) is the only difference
    assert changed == [kernelpatch.VXD_SUBMIT_OFFSET + 2]
    assert patched[changed[0]] == 0x22 and kernel[changed[0]] == 0x21


def test_vxd_patch_rejects_a_mismatch() -> None:
    off = kernelpatch.VXD_SUBMIT_OFFSET
    with pytest.raises(kernelpatch.KernelPatchError, match=f"{off:#x} does not match"):
        kernelpatch.patch_vxd_decoder_context(b"\x00" * (off + 32))


def test_vxd_patch_refuses_an_already_patched_image() -> None:
    once = kernelpatch.patch_vxd_decoder_context(_vxd_kernel())
    with pytest.raises(kernelpatch.KernelPatchError):
        kernelpatch.patch_vxd_decoder_context(once)


def test_vxd_patch_applies_to_the_real_kernel() -> None:
    path = Path(__file__).resolve().parents[2] / "firmware" / "decrypted" / "kernelcache.release.n90.macho"
    if not path.exists():
        pytest.skip("decrypted kernelcache not present")
    kernel = path.read_bytes()
    patched = kernelpatch.patch_vxd_decoder_context(kernel)
    # the kext is prelinked at vma 0x80455000, file 0x412000
    assert kernelpatch.VXD_SUBMIT_OFFSET == 0x80457A9A - 0x80455000 + 0x412000
    assert sum(a != b for a, b in zip(kernel, patched)) == 1


def test_cli_applies_the_vxd_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "k.macho"
    out = tmp_path / "k2.macho"
    src.write_bytes(_vxd_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(out), "--vxd-decoder-context"]) == 0
    assert "vxd-decoder-context" in capsys.readouterr().out
    assert out.read_bytes() == kernelpatch.patch_vxd_decoder_context(src.read_bytes())


def _vxd390_kernel() -> bytes:
    """an image carrying both sequences of the iphone 5's video kext, filler elsewhere."""
    return (b"\x22" * 0x100 + kernelpatch.VXD390_MESSAGE_ORIGINAL + b"\x33" * 0x80
            + kernelpatch.VXD390_SUBMIT_ORIGINAL + b"\x44" * 0x40)


def test_vxd390_patch_changes_only_its_two_places() -> None:
    kernel = _vxd390_kernel()
    patched = kernelpatch.patch_vxd390_decoder_context(kernel)
    assert len(patched) == len(kernel)
    changed = [i for i, (a, b) in enumerate(zip(kernel, patched)) if a != b]
    submit = kernel.index(kernelpatch.VXD390_SUBMIT_ORIGINAL)
    # one load and one call in the message builder, whose store and next load stay, and the ldrd offset
    assert changed == [*range(0x100, 0x108), submit + 2]
    assert patched[submit + 2] == 0x22 and kernel[submit + 2] == 0x21


@pytest.mark.parametrize("missing", [kernelpatch.VXD390_SUBMIT_ORIGINAL, kernelpatch.VXD390_MESSAGE_ORIGINAL])
def test_vxd390_patch_needs_each_place_exactly_once(missing: bytes) -> None:
    kernel = _vxd390_kernel()
    with pytest.raises(kernelpatch.KernelPatchError, match="found 0"):
        kernelpatch.patch_vxd390_decoder_context(kernel.replace(missing, b"\x00" * len(missing)))
    with pytest.raises(kernelpatch.KernelPatchError, match="found 2"):
        kernelpatch.patch_vxd390_decoder_context(kernel + missing)


def test_vxd390_patch_refuses_an_already_patched_image() -> None:
    once = kernelpatch.patch_vxd390_decoder_context(_vxd390_kernel())
    with pytest.raises(kernelpatch.KernelPatchError):
        kernelpatch.patch_vxd390_decoder_context(once)


def test_cli_applies_the_vxd390_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "k.macho"
    out = tmp_path / "k2.macho"
    src.write_bytes(_vxd390_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(out), "--vxd390-decoder-context"]) == 0
    assert "vxd390-decoder-context" in capsys.readouterr().out
    assert out.read_bytes() == kernelpatch.patch_vxd390_decoder_context(src.read_bytes())


N42_KERNEL = Path(__file__).resolve().parents[2] / "firmware/n42/decrypted" / IPHONE5.firmware.kernel_name


def _sandbox7_kernel() -> bytes:
    """an image carrying the ios 7 evaluator prologue at its offset, filler elsewhere."""
    off, original = kernelpatch.SANDBOX7_EVAL_OFFSET, kernelpatch.SANDBOX7_EVAL_ORIGINAL
    return b"\x11" * off + original + b"\x11" * 16


def test_ios7_sandbox_patch_changes_only_the_prologue() -> None:
    kernel = _sandbox7_kernel()
    patched = kernelpatch.patch_sandbox_ios7_allow_all(kernel)
    off = kernelpatch.SANDBOX7_EVAL_OFFSET
    # movs r1, #0; str r1, [r0]; movs r1, #0x18; str r1, [r0, #4]; bx lr
    stub = struct.pack("<5H", 0x2100, 0x6001, 0x2118, 0x6041, 0x4770)
    assert patched == kernel[:off] + stub + kernel[off + len(stub):]


def test_ios7_sandbox_patch_rejects_other_or_patched_kernels() -> None:
    off = kernelpatch.SANDBOX7_EVAL_OFFSET
    once = kernelpatch.patch_sandbox_ios7_allow_all(_sandbox7_kernel())
    for kernel in (b"\x00" * (off + 32), b"short", once):
        with pytest.raises(kernelpatch.KernelPatchError, match=f"{off:#x} does not match"):
            kernelpatch.patch_sandbox_ios7_allow_all(kernel)


def test_cli_applies_the_ios7_sandbox_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "k.macho"
    out = tmp_path / "k2.macho"
    src.write_bytes(_sandbox7_kernel())
    assert cli.main(["kernel-patch", "--kernel", str(src), "--out", str(out), "--ios7-sandbox-allow-all"]) == 0
    assert "ios7-sandbox-allow-all" in capsys.readouterr().out
    assert out.read_bytes() == kernelpatch.patch_sandbox_ios7_allow_all(src.read_bytes())


@pytest.mark.skipif(not N42_KERNEL.is_file(), reason="needs the decrypted iphone 5 firmware")
def test_all_jailbreak_patches_apply_to_the_real_iphone5_kernel(tmp_path: Path) -> None:
    stock, jailbroken = tmp_path / "stock", tmp_path / "jailbroken"
    base = ["kernel-patch", "--kernel", str(N42_KERNEL), "--out"]
    assert cli.main([*base, str(stock), *IPHONE5.kernel_patches]) == 0
    assert cli.main([*base, str(jailbroken), *IPHONE5.kernel_patches, *IPHONE5.jailbreak_kernel_patches]) == 0
    before, after = stock.read_bytes(), jailbroken.read_bytes()
    off = kernelpatch.SANDBOX7_EVAL_OFFSET
    allow = kernelpatch.SANDBOX7_EVAL_ALLOW
    assert before[off:off + len(allow)] == kernelpatch.SANDBOX7_EVAL_ORIGINAL
    remount = before.index(kernelpatch.ROOT_REMOUNT_CHECK) + len(kernelpatch.ROOT_REMOUNT_CHECK)
    expected = bytearray(before)
    expected[off:off + len(allow)] = allow
    expected[remount:remount + len(kernelpatch.NOP_W)] = kernelpatch.NOP_W
    # a stock phone gets neither patch, and a jailbroken one gets nothing else
    assert after == expected
