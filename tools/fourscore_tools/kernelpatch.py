"""static edits of the decompressed kernelcache that keep every offset in place.

most edits touch the xml of __PRELINK_INFO, which iokit parses at boot to build its
driver personalities, and are padded to the original length. the idle sleep edit
overwrites one code stub of the same size. either way the mach-o layout, segment sizes
and prelink offsets stay valid.
"""

from __future__ import annotations

from .macho import MachO, MachOError


class KernelPatchError(ValueError):
    """raised when a patch target is missing, ambiguous or does not fit."""


# the scheme personality is the only one that carries a score of 4 as a 32 bit integer
SCHEME_SCORE = b'<key>IOProbeScore</key><integer size="32">0x4</integer>'
SCHEME_CATEGORY = b"<key>IOMatchCategory</key><string>S</string>"


def replace_same_length(blob: bytes, old: bytes, new: bytes, start: int = 0, end: int | None = None) -> bytes:
    """swaps one unique occurrence of old for new, space padding new up to len(old).

    spaces between xml elements are ignored by the plist parser, so padding is safe there.
    """
    if len(new) > len(old):
        raise KernelPatchError(f"replacement is {len(new) - len(old)} bytes longer than the original")
    stop = len(blob) if end is None else end
    count = blob.count(old, start, stop)
    if count != 1:
        raise KernelPatchError(f"expected exactly one match, found {count}")
    pos = blob.index(old, start, stop)
    patched = bytes(blob[:pos]) + new.ljust(len(old), b" ") + bytes(blob[pos + len(old):])
    if len(patched) != len(blob):
        raise KernelPatchError("patched image changed size")
    return patched


def patch_scheme_match_category(kernel: bytes) -> bytes:
    """gives IOFlashPartitionScheme its own match category instead of a probe score.

    the scheme and the ftl compete in the default category and only one of them starts: with the
    stock score of 4 the boot deadlocks, with a lowered score the ftl always wins and the scheme
    never runs. a private category lets iokit start both.
    """
    try:
        seg = MachO.parse(kernel).segment("__PRELINK_INFO")
    except MachOError as exc:
        raise KernelPatchError(str(exc)) from exc
    if seg is None:
        raise KernelPatchError("kernel has no __PRELINK_INFO segment")
    return replace_same_length(kernel, SCHEME_SCORE, SCHEME_CATEGORY, seg.fileoff, seg.fileoff + seg.filesize)


# IOPMrootDomain::setAggressiveness(type, value) is a 12 byte thumb stub in this kernel build:
# ldr.w r9, [pc, #4] ; movs r3, #0 ; bx r9 ; .word 0x8023a879 (the real function, thumb bit set)
IDLE_SLEEP_STUB = bytes.fromhex("dff80490" "0023" "4847" "79a82380")
# cmp r1, #3 ; it eq ; moveq r2, #0 ; movs r3, #0 ; b.w +0 (falls on the real entry right after the stub)
IDLE_SLEEP_STUB_PATCHED = bytes.fromhex("0329" "08bf" "0022" "0023" "00f000b8")
# the stub and the real function entry must stay adjacent for the zero offset branch to land
IDLE_SLEEP_STUB_ENTRY = bytes.fromhex("f0b5" "03af")


def patch_disable_idle_sleep(kernel: bytes) -> bytes:
    """forces the system sleep timer (aggressiveness type 3, minutes to sleep) to 0, which means never.

    the emulator has no wake source and several sleep path drivers (usb arbitrator, pmu) panic when
    the system powers down, so the idle sleep that follows the screen going off is never wanted.
    userspace sets the timer to 0x7fffffff, which overflows the kernel's minutes to ticks arithmetic
    and sleeps the system a few seconds later, so a value of 0 is substituted before the real setter.
    """
    if kernel.count(IDLE_SLEEP_STUB + IDLE_SLEEP_STUB_ENTRY) != 1:
        raise KernelPatchError(
            f"expected exactly one setAggressiveness stub, found {kernel.count(IDLE_SLEEP_STUB + IDLE_SLEEP_STUB_ENTRY)}")
    pos = kernel.index(IDLE_SLEEP_STUB + IDLE_SLEEP_STUB_ENTRY)
    patched = bytes(kernel[:pos]) + IDLE_SLEEP_STUB_PATCHED + bytes(kernel[pos + len(IDLE_SLEEP_STUB):])
    if len(patched) != len(kernel):
        raise KernelPatchError("patched image changed size")
    return patched
