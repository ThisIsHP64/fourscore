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


# the sandbox kext (com.apple.security.sandbox 154.9) is prelinked at vma 0x805e9000,
# file 0x5a6000 in this 9b208 kernelcache. the evaluator at vma 0x805ee0ec is referenced
# by ~40 mac_policy_ops entries (including index 91, op code 0x1e, through the literal
# 0x805ee0ed at text 0x805e9f5c): it governs the executable-mapping check that gates a
# dylib load by path, as well as the file-read checks for those same paths. patching it
# alone lets substrate load into the hardened apps and read tweak filters and preferences;
# the narrower file-read evaluator at 0x805ed63c (ops 140-153, op 0x26/0x27) is not on that
# path and is left untouched. file offset is 0x5a6000 + (0x805ee0ec - 0x805e9000).
SANDBOX_EVAL_OFFSET = 0x5ab0ec
SANDBOX_EVAL_PROLOGUE = bytes.fromhex("f0b503af2de9000dd0b06c46")
# the evaluator returns its decision through its first argument: the epilogue does
# ldr r0,[sp,#4] then stm.w r0,{r5,r6}, so the allow pair is {0,0} written to [r0] and
# [r0+4]. the twelve byte stub writes both words, also sets r0 for callers that inspect it,
# and returns. it is: movs r1,#0; str r1,[r0]; str r1,[r0,#4]; movs r0,#0; bx lr; nop
SANDBOX_EVAL_ALLOW = bytes.fromhex("0021016041600020704700bf")


def patch_sandbox_allow_all(kernel: bytes) -> bytes:
    """makes the sandbox exec-map evaluator return allow for every check.

    this is the one gate that refuses the substrate dylib in the hardened apps (safari,
    mail, web, websheet); with it allowing, substrate loads, reads its tweak filter plists
    and preferences, and the tweaks hook as on a real jailbreak.
    """
    offset, prologue, replacement = SANDBOX_EVAL_OFFSET, SANDBOX_EVAL_PROLOGUE, SANDBOX_EVAL_ALLOW
    got = kernel[offset:offset + len(prologue)]
    if got != prologue:
        raise KernelPatchError(
            f"sandbox evaluator at {offset:#x} does not match: "
            f"got {got.hex()}, expected {prologue.hex()}")
    if len(replacement) > len(prologue):
        raise KernelPatchError(f"sandbox replacement at {offset:#x} is longer than its prologue")
    patched = bytes(kernel[:offset]) + replacement + bytes(kernel[offset + len(replacement):])
    if len(patched) != len(kernel):
        raise KernelPatchError("patched image changed size")
    return patched


# the vxd375 kext (com.apple.driver.AppleVXD375) is prelinked at vma 0x80455000, file
# 0x412000. its submit wrapper at vma 0x80457a88 hands the user client's words +0x84 / +0x88
# to the message builder as r2 / r3; r2 is never read there and r3 becomes word +0xc of the
# 0x81 render message, which the real firmware ignores and is always 0. one ldrd immediate
# moves the pair by one word so r3 is the user client's +0x8c, the in-kernel decoder object
# (h264 or mpeg-4). the emulated decoder follows that pointer to the parameter sets the
# kernel parsed, which the command stream does not carry. file offset is 0x412000 +
# (0x80457a9a - 0x80455000).
VXD_SUBMIT_OFFSET = 0x414A9A
# ldr r0,[r5,#0x78] ; ldrd r2,r3,[r5,#0x84] ; ldr r1,[r4,#0x64]
VXD_SUBMIT_ORIGINAL = bytes.fromhex("a86f" "d5e92123" "616e")
# the same with ldrd r2,r3,[r5,#0x88]
VXD_SUBMIT_PATCHED = bytes.fromhex("a86f" "d5e92223" "616e")
# the stored instruction starts two bytes into the matched span, after the ldr
VXD_SUBMIT_LEAD = 2


def patch_vxd_decoder_context(kernel: bytes) -> bytes:
    """puts the in-kernel decoder object pointer into word +0xc of every vxd render message.

    without it the emulated decoder sees slice data but not the sequence and picture
    parameter sets, which the kernel keeps to itself after parsing them.
    """
    start = VXD_SUBMIT_OFFSET - VXD_SUBMIT_LEAD
    got = kernel[start:start + len(VXD_SUBMIT_ORIGINAL)]
    if got != VXD_SUBMIT_ORIGINAL:
        raise KernelPatchError(
            f"vxd submit at {VXD_SUBMIT_OFFSET:#x} does not match: "
            f"got {got.hex()}, expected {VXD_SUBMIT_ORIGINAL.hex()}")
    patched = bytes(kernel[:start]) + VXD_SUBMIT_PATCHED + bytes(kernel[start + len(VXD_SUBMIT_PATCHED):])
    if len(patched) != len(kernel):
        raise KernelPatchError("patched image changed size")
    return patched


# the vxd390 kext of 7.0.6 (com.apple.driver.AppleVXD390) hands over its decoder object the same way, in two
# places. its user client (vma 0x8051e2b0) passes its words +0x84 and +0x88 to the submit path, where the first is
# never read; moving the pair by one word passes +0x8c, the decoder object:
# ldrd r2,r3,[r4,#0x84] ; ldr r1,[r5,#0x7c] ; ldr r0,[r4,#0x78]
VXD390_SUBMIT_ORIGINAL = bytes.fromhex("d4e92123" "e96f" "a06f")
VXD390_SUBMIT_PATCHED = bytes.fromhex("d4e92223" "e96f" "a06f")
# the message builder (vma 0x8051b9be) then writes the core's page directory over that word. the core already has
# the page directory in a register, so the builder stores what the user client passed:
# ldr.w r0,[r4,#0x29c] ; bl ; str r0,[sp,#0x40] ; ldr r0,[r6,#0x14]
VXD390_MESSAGE_ORIGINAL = bytes.fromhex("d4f89c02" "17f0e5fc" "1090" "7069")
# ldr r0,[sp,#0x18] ; nop ; nop.w ; str r0,[sp,#0x40] ; ldr r0,[r6,#0x14]
VXD390_MESSAGE_PATCHED = bytes.fromhex("0698" "00bf" "aff30080" "1090" "7069")


def patch_vxd390_decoder_context(kernel: bytes) -> bytes:
    """puts the in-kernel decoder object pointer into word +0xc of every vxd390 render message.

    the iphone 5 form of patch_vxd_decoder_context.
    """
    for original, replacement in ((VXD390_SUBMIT_ORIGINAL, VXD390_SUBMIT_PATCHED),
                                  (VXD390_MESSAGE_ORIGINAL, VXD390_MESSAGE_PATCHED)):
        if kernel.count(original) != 1:
            raise KernelPatchError(
                f"expected exactly one vxd390 sequence {original.hex()}, found {kernel.count(original)}")
        kernel = kernel.replace(original, replacement)
    return kernel


# mount_common in the 7.0.6 kernel turns every mount over the root volume into an update and answers EPERM
# unless it is read only (vma 0x80132e98). the match runs from the load of the root's mount to that branch:
# ldr.w r0,[r6,#0x84] ; ldrb.w r0,[r0,#0x3d] ; tst.w r0,#0x40 ; beq ; bic r5,r4,#0x10000 ; tst.w r4,#0x20 ;
# mov.w sl,#1 ; it eq ; orreq r5,r4,#0x10000 ; tst.w r5,#1
ROOT_REMOUNT_CHECK = bytes.fromhex(
    "d6f8840090f83d0010f0400f0fd0" "24f4803514f0200f" "4ff0010a08bf44f4803515f0010f")
# beq.w to the error return
ROOT_REMOUNT_REFUSE = bytes.fromhex("01f02680")
NOP_W = bytes.fromhex("aff30080")


def patch_root_remount_rw(kernel: bytes) -> bytes:
    """lets launchd remount the root volume read-write.

    a root on a ram disk holds /private/var too, because the kernel takes only one ram disk from the device
    tree. on flash /private/var is a volume of its own and the check can stay.
    """
    target = ROOT_REMOUNT_CHECK + ROOT_REMOUNT_REFUSE
    if kernel.count(target) != 1:
        raise KernelPatchError(f"expected exactly one root remount check, found {kernel.count(target)}")
    pos = kernel.index(target) + len(ROOT_REMOUNT_CHECK)
    return bytes(kernel[:pos]) + NOP_W + bytes(kernel[pos + len(NOP_W):])


# the ios 7 sandbox exec-map evaluator at file 0xb28ef4. Aquila's find_sb_patch_ios_7
# finder resolves this from the "control_name" string backwards through a literal ref
# to the function's push/LR prologue; the same finder gave 0xb28ef4 for the 7.0.6
# kernelcache. Aquila installs a code hook here that reads the vnode's path via
# vn_getpath and allows reads of /private/var/mobile and /private/var/mobile/Library/
# Preferences (but not its com.apple subfolder). the hook's allow path writes {0, 0x18}
# to the caller's result struct and returns; that is the convention our stub reproduces.
# Aquila needs vn_getpath and memcmp because it wants per-path scoping; we allow every
# path, so the path check goes and the stub is the whole logic.
SANDBOX7_EVAL_OFFSET = 0xb28ef4
# the 10 byte prologue: push {r4, r5, r6, r7, lr} ; add r7, sp, #0xc ;
# push.w {r8, sl, fp} ; sub sp, #0x140
SANDBOX7_EVAL_ORIGINAL = bytes.fromhex("f0b503af2de9000dd0b0")
# movs r1,#0 ; str r1,[r0] ; movs r1,#0x18 ; str r1,[r0,#4] ; bx lr
# arg1 is the caller's result struct pointer (r0 on entry); the caller reads {code, extra}
# from it. 0x18 is the extra field Aquila's allow path writes; r0 is preserved as arg1.
SANDBOX7_EVAL_ALLOW = bytes.fromhex("00210160182141607047")


def patch_sandbox_ios7_allow_all(kernel: bytes) -> bytes:
    """makes the ios 7 sandbox exec-map evaluator return allow for every check.

    this is what fixes Substrate loading into the hardened apps (Safari, Mail, Web, WebSheet):
    without it they crash once Substrate is installed, as they did on the iPhone 4 with iOS 5.
    overwrites the evaluator's 10 byte prologue with a return-allow stub (same size, so the
    mach-o layout is unchanged). the stub writes {0, 0x18} to the caller's result struct
    and returns, matching Aquila's L_allow convention. r0 is left as the arg1 pointer the
    caller passed in, matching Aquila; r1 is clobbered (caller saved per aapcs).
    """
    got = kernel[SANDBOX7_EVAL_OFFSET:SANDBOX7_EVAL_OFFSET + len(SANDBOX7_EVAL_ORIGINAL)]
    if got != SANDBOX7_EVAL_ORIGINAL:
        raise KernelPatchError(
            f"sandbox7 evaluator at {SANDBOX7_EVAL_OFFSET:#x} does not match: "
            f"got {got.hex()}, expected {SANDBOX7_EVAL_ORIGINAL.hex()}")
    if len(SANDBOX7_EVAL_ALLOW) != len(SANDBOX7_EVAL_ORIGINAL):
        raise KernelPatchError("sandbox7 replacement size mismatch")
    patched = (bytes(kernel[:SANDBOX7_EVAL_OFFSET]) + SANDBOX7_EVAL_ALLOW
               + bytes(kernel[SANDBOX7_EVAL_OFFSET + len(SANDBOX7_EVAL_ALLOW):]))
    if len(patched) != len(kernel):
        raise KernelPatchError("patched image changed size")
    return patched
