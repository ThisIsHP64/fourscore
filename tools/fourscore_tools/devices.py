"""what differs between the phones the tools can build: addresses, clocks, device tree values, firmware
names, and the guest addresses the debug commands use.

a profile holds data only. the code that applies it lives with each step (kernelboot, setup, launch, and
the debug tools), which take the profile as an argument.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class Memory:
    """the dram map iboot leaves behind; video memory and the panic log sit in the reserved top."""

    virt_base: int
    phys_base: int
    dram_size: int
    vram_size: int
    pram_size: int
    reserved_top: int

    @property
    def usable_size(self) -> int:
        return self.dram_size - self.reserved_top

    @property
    def vram_base(self) -> int:
        return self.phys_base + self.usable_size

    @property
    def pram_base(self) -> int:
        return self.vram_base + self.vram_size


@dataclass(frozen=True)
class Panel:
    """the boot framebuffer, which is always xrgb8888."""

    width: int
    height: int
    depth: int = 32

    @property
    def row_bytes(self) -> int:
        return self.width * self.depth // 8


@dataclass(frozen=True)
class TreeValue:
    """a device tree property iboot fills. text is padded to the property, the other kinds must fit exactly."""

    path: str
    name: str
    value: bytes | int | str


@dataclass(frozen=True)
class Firmware:
    """the one supported restore image and the files the extract step makes from it."""

    ipsw_name: str
    ipsw_sha1: str
    kernel_name: str
    devicetree_name: str
    logo_name: str


@dataclass(frozen=True)
class KernelSymbols:
    """guest addresses in the supported kernelcache, the defaults of the live debug commands."""

    kernproc: int
    # the store that sets P_LEXIT in p_lflag inside exit1: r4 is the proc, r6 the wait status
    exit1: int
    # IOUserClient::externalMethod
    external_method: int
    # the gRegistryRoot pointer
    registry_root: int


@dataclass(frozen=True)
class Device:
    # the qemu machine type
    machine: str
    memory: Memory
    panel: Panel
    # the kernel's pe_identify_machine panics with "epoch mismatch" on any other version
    boot_args_revision: int
    boot_args_version: int
    tree_values: tuple[TreeValue, ...]
    wifi_node: str
    # nodes removed before boot because the machine does not emulate the hardware behind them
    absent_hardware: tuple[str, ...]
    firmware: Firmware
    # kernel-patch flags every phone needs, and the ones only the jailbreak adds
    kernel_patches: tuple[str, ...]
    jailbreak_kernel_patches: tuple[str, ...]
    # nand-build --patch-file arguments
    file_patches: tuple[str, ...]
    symbols: KernelSymbols


def _tree(path: str, values: dict[str, bytes | int | str]) -> tuple[TreeValue, ...]:
    return tuple(TreeValue(path, name, value) for name, value in values.items())


# the clock table iboot builds at /arm-io/clock-frequencies, read from a running iboot on
# the emulated clock tree (55 words; the property holds 64, the rest are zero). slots 5 and
# 6 are the cpu and memory clocks, which iboot only programs later in its boot, so they carry
# the values the performance state settles on.
_IPHONE4_CLOCKS = (
    24000000, 800000000, 500000000, 1026000000, 0, 800000000, 200000000, 800000000,
    0, 800000000, 200000000, 102600000, 1026000000, 160000000, 51300000, 200000000,
    100000000, 0, 102600000, 51300000, 200000000, 48857142, 0, 2000000,
    342000000, 0, 200000000, 100000000, 200000000, 160000000, 200000000, 171000000,
    100000000, 102600000, 100000000, 100000000, 51300000, 54000000, 0, 68400000,
    342000000, 51300000, 0, 51300000, 0, 0, 12000000, 24000000,
    24000000, 48857142, 24000000, 24000000, 1000000, 1000000, 1000000,
)
_IPHONE4_CLOCK_ENTRIES = 64

# geometry and timing iboot's nand driver writes into /arm-io/flash-controller0/disk from its chip
# table (docs/nand-a4.md section 3.3); the kernel counts chips from these, so zeros mean "no nand".
# chips sit on fmi0 ce0, ce1 and fmi1 ce8, ce9. the timing words only matter on silicon.
_IPHONE4_NAND_CLOCKS = 10
_IPHONE4_NAND: dict[str, bytes | int | str] = {
    "#ce": 4, "#ce-blocks": 4152, "#block-pages": 128, "#page-bytes": 8192, "#spare-bytes": 436,
    "#databus": 8, "#die-ce": 1, "caus-ce": 1, "blocks-cau": 4152, "cau-bits": 13,
    "page-bits": 13, "block-bits": 7, "bbt-format": 8, "ce-bitmap": 0x303,
    "meta-per-logical-page": 12, "valid-meta-per-logical-page": 10, "logical-page-size": 8192,
    "vendor-type": 0x100014, "ecc-correctable": 30, "ecc-threshold": 25,
    "mlc-pages": 128, "slc-pages": 64, "max-transaction-size": 0x4000,
    **{name: _IPHONE4_NAND_CLOCKS for name in (
        "ce-setup-clks", "ce-hold-clks", "read-setup-clks", "read-hold-clks", "read-pre-clks",
        "read-post-clks", "read-dccycle-clks", "write-setup-clks", "write-hold-clks", "write-pre-clks",
        "write-post-clks", "whr-clks", "adl-clks")},
    "device-readid": struct.pack("<Q", 0x000043547294D7EC),
}

IPHONE4 = Device(
    machine="fourscore-n90",
    # the top of dram is carved out the way iboot does it: video memory and the persistent ram the
    # kernel scans for a previous panic log, both described by the /vram and /pram tree nodes
    memory=Memory(virt_base=0x80000000, phys_base=0x40000000, dram_size=0x20000000,
                  vram_size=0x00800000, pram_size=0x00100000, reserved_top=0x01000000),
    panel=Panel(width=640, height=960),
    # the revision is not checked by the kernel and keeps the value ios 4 and 5 iboots wrote
    boot_args_revision=2,
    boot_args_version=3,
    tree_values=(
        *_tree("/", {"clock-frequency": 24000000, "platform-name": "s5l8930x", "model-number": "MC318",
                     "region-info": "LL/A"}),
        *_tree("/chosen", {"firmware-version": "iBoot-1219.62.16", "chip-id": 0x8930, "board-id": 0}),
        *_tree("/cpus/cpu0", {
            "clock-frequency": 800000000, "memory-frequency": 200000000, "bus-frequency": 100000000,
            "peripheral-frequency": 100000000, "fixed-frequency": 24000000, "timebase-frequency": 24000000,
            # the cortex-a8 midr
            "cpu-version": 0x410FC080}),
        *_tree("/arm-io", {
            "clock-frequencies": struct.pack(f"<{len(_IPHONE4_CLOCKS)}I", *_IPHONE4_CLOCKS).ljust(
                4 * _IPHONE4_CLOCK_ENTRIES, b"\x00"),
            "usbphy-frequency": 24000000, "chip-revision": 0x50}),
        *_tree("/arm-io/flash-controller0/disk", _IPHONE4_NAND),
        # iboot reads the panel id over mipi and stores it here; ApplePinotLCD::start refuses to start (and
        # AppleCLCD then waits forever on function-lcd_enable) while it is zero. bits 5:3 pick the panel class
        *_tree("/arm-io/mipi-dsim/lcd", {"lcd-panel-id": 1}),
        # AppleEmbeddedAccelerometer fails its start when this factory calibration is all zero (the restore image
        # ships it blank, iboot fills it from syscfg). words 0, 4 and 8 are the 16.16 diagonal of the axis gain
        # matrix, so identity passes the samples through unchanged; the tenth word is not read
        *_tree("/arm-io/i2c2/accelerometer", {
            "accel-sensitivity-calibration": struct.pack("<10I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x10000, 0)}),
    ),
    wifi_node="/arm-io/sdio",
    # without their nodes the kernel never loads the drivers, so nothing waits on a chip that cannot answer:
    # bluetooth (blueTool retried every 11 s), the baseband and its spi and audio links (spi timeouts,
    # commcenter, the "restore needed" alert), the camera isp (mailbox timeouts), the ambient light sensor, the
    # vibrator and the dock video out (springboard's power down blocks forever closing its framebuffer), and the
    # audio media coprocessor (every aac or mp3 sound first tried its hardware decoder and only fell back to
    # software after the driver timed out, seconds late or never for short system sounds). the audio codec
    # stays, so sound and the microphone path still work
    absent_hardware=(
        "/arm-io/uart3/bluetooth",
        "/baseband",
        "/arm-io/spi2",
        "/arm-io/i2s2/audio2",
        "/arm-io/isp",
        "/arm-io/i2c0/als",
        "/arm-io/pwm/vibrator",
        "/arm-io/rgbout",
        "/arm-io/amc",
    ),
    firmware=Firmware(
        ipsw_name="iPhone3,1_5.1.1_9B208_Restore.ipsw",
        ipsw_sha1="1209f57051f675d0328c08a894b073589f9eeb20",
        kernel_name="kernelcache.release.n90.macho",
        devicetree_name="DeviceTree.n90ap.img3.dec",
        logo_name="applelogo@2x.s5l8930x.img3.dec",
    ),
    # a private match category lets the partition scheme start beside the ftl, and the idle sleep path has no
    # wake source in the emulator; the video decoder needs the kernel's decoder object to find the stream's
    # parameter sets
    kernel_patches=("--scheme-match-category", "--disable-idle-sleep", "--vxd-decoder-context"),
    jailbreak_kernel_patches=("--sandbox-allow-all",),
    file_patches=(
        # activation skips the albert server check, which the emulated phone can never reach
        "/usr/libexec/lockdownd:b956:3ff471af:00bf00bf",
        # without the push certificate that activation hands out, springboard answers every push registration of
        # the frontmost app with a "connect to itunes" alert; games that register on each activation then loop on
        # it. the branch after the push connection's hasidentity check (vm 0xe49aa) is made unconditional, so
        # registration goes on
        "/System/Library/CoreServices/SpringBoard.app/SpringBoard:e39aa:5dd1:5de0",
    ),
    symbols=KernelSymbols(kernproc=0x802F44E8, exit1=0x8019EA4A, external_method=0x80234B50,
                          registry_root=0x8031A254),
)
