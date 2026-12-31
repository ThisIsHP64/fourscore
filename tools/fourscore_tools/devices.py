"""what differs between the phones the tools can build: addresses, clocks, device tree values, firmware
names, and the guest addresses the debug commands use.

a profile holds data only. the code that applies it lives with each step (kernelboot, setup, launch, and
the debug tools), which take the profile as an argument.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Literal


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

    # the phone's exact model, as ipsw.me names it
    model: str
    ios_version: str
    build: str
    # where the user finds the restore image and its keys
    ipsw_page: str
    keys_url: str
    ipsw_name: str
    ipsw_sha1: str
    kernel_name: str
    devicetree_name: str
    logo_name: str

    @property
    def kernelcache_name(self) -> str:
        """the kernelcache's name in the ipsw and in key lists, which tells the phones' key lists apart."""
        return self.kernel_name.removesuffix(".macho")


@dataclass(frozen=True)
class KernelSymbols:
    """guest addresses in the supported kernelcache, the defaults of the live debug commands."""

    kernproc: int
    # the store that sets P_LEXIT in p_lflag inside exit1: r4 is the proc, r6 the wait status
    # none until it is found in that kernel
    exit1: int | None
    # IOUserClient::externalMethod
    external_method: int
    # the gRegistryRoot pointer
    registry_root: int


@dataclass(frozen=True)
class JailbreakSource:
    """the third party repository that supplies the offline jailbreak for this device."""

    name: str
    project_url: str
    # folder names in a downloads directory that start with this (lowercase) are candidates
    folder_prefix: str
    # which payload format the checkout ships: "g1lbertjb" for ios 5 phones, "aquila" for ios 7
    kind: Literal["g1lbertjb", "aquila"]


@dataclass(frozen=True)
class Device:
    # what the setup and options screens call the phone
    name: str
    # the line under the name on its first setup screen
    welcome: str
    # the qemu machine type, and its gpu, which takes the renderer options
    machine: str
    gpu: str
    memory: Memory
    panel: Panel
    # the kernel's pe_identify_machine panics with "epoch mismatch" on any other version
    boot_args_revision: int
    boot_args_version: int
    tree_values: tuple[TreeValue, ...]
    wifi_node: str
    # qemu's model of the wi-fi chip; the -nic option names it so the backend attaches to that device
    wifi_nic: str
    # nodes removed before boot because the machine does not emulate the hardware behind them
    absent_hardware: tuple[str, ...]
    firmware: Firmware
    # kernel-patch flags every phone needs, and the ones only the jailbreak adds
    kernel_patches: tuple[str, ...]
    jailbreak_kernel_patches: tuple[str, ...]
    # the kernel-patch flags a root on a ram disk needs on top
    ramdisk_kernel_patches: tuple[str, ...]
    # nand-build --patch-file arguments
    file_patches: tuple[str, ...]
    symbols: KernelSymbols
    # the hw.model the SpringBoard.app capabilities plist is named after (N90AP, N42AP)
    hw_model: str
    # the third party source that supplies the offline jailbreak. the ssh server comes with the jailbreak
    # (and on ios 7 must be installed from cydia by the user, since the bootstrap ships without openssh)
    jailbreak_source: JailbreakSource
    # nand-build --job-program arguments
    job_programs: tuple[str, ...] = ()
    # nand-build --disable-daemon and --remove-setting arguments
    disabled_daemons: tuple[str, ...] = ()
    removed_settings: tuple[str, ...] = ()
    # folders whose contents a ram disk root leaves out, because the whole system volume does not fit in dram
    ramdisk_empty_folders: tuple[str, ...] = ()
    # single files it leaves out
    ramdisk_missing_files: tuple[str, ...] = ()
    # which format nand-build writes: yaftl on raw flash, or sftl on a ppn package
    flash_format: Literal["yaftl", "sftl"] = "yaftl"
    # the version of the system keybag this ios writes
    keybag_version: int = 3
    # size of the data volume setup asks for, in gib; None takes the whole partition
    data_size_gib: str | None = None
    # what a build needs while it runs: the image, the decrypted root filesystem, and the rebuilt system volume
    setup_free_gib: int = 20
    # the qemu device that can report headphones in the jack
    headset: str | None = None
    # folder of its frames under assets/skins; empty for the folder itself
    skins_folder: str = ""
    # whether its ios has a black logo on white for phones with a white front (new in ios 7)
    white_boot: bool = False
    # kernel boot arguments the launcher adds at each start, so phones built before one existed get it too
    launch_boot_args: tuple[tuple[str, str], ...] = ()


# an emulated phone cannot install an update. with wi-fi, this service also asks about every file in apple's catalogue
# one by one, which keeps ios 7 busy for minutes after each start
_UPDATE_DAEMONS = ("com.apple.softwareupdateservicesd",)
# the row in settings, general that would wait for the service
_UPDATE_SETTINGS = ("/Applications/Preferences.app/General.plist:SOFTWARE_UPDATE_LINK",)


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

# the accelerometer drivers of both phones fail their start when this factory calibration is all zero (the restore
# image ships it blank, iboot fills it from syscfg). words 0, 4, and 8 are the 16.16 diagonal of the axis gain matrix,
# so identity passes the samples through unchanged; the tenth word is not read
_ACCELEROMETER: dict[str, bytes | int | str] = {
    "accel-sensitivity-calibration": struct.pack("<10I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x10000, 0),
}

IPHONE4 = Device(
    name="iPhone 4",
    welcome="Welcome to 2011 again.",
    machine="fourscore-n90",
    gpu="s5l8930-sgx535",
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
        *_tree("/arm-io/i2c2/accelerometer", _ACCELEROMETER),
    ),
    wifi_node="/arm-io/sdio",
    wifi_nic="bcm4329-sdio",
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
        model="iPhone 4 (GSM)",
        ios_version="5.1.1",
        build="9B208",
        ipsw_page="https://ipsw.me/iPhone3,1",
        keys_url="https://api.ipsw.me/v4/keys/ipsw/iPhone3,1/9B208",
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
    ramdisk_kernel_patches=(),
    file_patches=(
        # activation skips the albert server check, which the emulated phone can never reach
        "/usr/libexec/lockdownd:b956:3ff471af:00bf00bf",
        # without the push certificate that activation hands out, springboard answers every push registration of
        # the frontmost app with a "connect to itunes" alert; games that register on each activation then loop on
        # it. the branch after the push connection's hasidentity check (vm 0xe49aa) is made unconditional, so
        # registration goes on
        "/System/Library/CoreServices/SpringBoard.app/SpringBoard:e39aa:5dd1:5de0",
    ),
    disabled_daemons=_UPDATE_DAEMONS,
    removed_settings=_UPDATE_SETTINGS,
    symbols=KernelSymbols(kernproc=0x802F44E8, exit1=0x8019EA4A, external_method=0x80234B50,
                          registry_root=0x8031A254),
    hw_model="N90AP",
    # the whole data partition, so the phone shows its full 16 GB capacity
    data_size_gib="11.96875",
    jailbreak_source=JailbreakSource(
        name="g1lbertJB",
        project_url="https://github.com/g1lbertJB/g1lbertJB",
        folder_prefix="g1lbertjb",
        kind="g1lbertjb",
    ),
    headset="cd3282-mikey",
)


# the table iboot 1940.3.5 leaves at /arm-io/clock-frequencies, worked out from its divider table (0xbff428c4)
# and the pll and divider words llb programs. slot 0 is the crystal, 1 to 9 are the plls, and 16 is the cpu
# clock. slots 1, 2, and 16 follow the performance state, so they carry its top value
_IPHONE5_CPU_HZ = 1296000000
_IPHONE5_CLOCKS = (
    24000000, _IPHONE5_CPU_HZ, _IPHONE5_CPU_HZ, 400000000, 0, 1026000000, 388000000, 1320000000,
    0, 480000000, 0, 0, 513000000, 388000000, 0, 513000000,
    _IPHONE5_CPU_HZ, 205200000, 256500000, 342000000, 388000000, 513000000, 51300000, 146571428,
    330000000, 330000000, 256500000, 102600000, 20520000, 51300000, 54000000, 513000000,
    205200000, 256500000, 480000000, 240000000, 205200000, 205200000, 256500000, 205200000,
    102600000, 102600000, 256500000, 102600000, 102600000, 342000000, 0, 48000000,
    24000000, 51300000, 205200000, 128250000, 171000000, 256500000, 48857142, 24428571,
    205200000, 11032258, 24000000, 24000000, 24000000, 24000000, 24000000, 1000000,
    50000, 480000000, 48000000, 12000000, 171000000, 0,
)
_IPHONE5_CLOCK_ENTRIES = 96

# the four cpu speeds in llb's performance slots 2 to 5. the kernel wants each as a period in 16.16 nanoseconds
# with a voltage after it, which iboot leaves at zero; nominal-performance1 in the tree is the third of them
_IPHONE5_CPU_SPEEDS = (600000000, 840000000, 1104000000, _IPHONE5_CPU_HZ)
_IPHONE5_VOLTAGE_STATES_BYTES = 64

# iboot fills /arm-io/flash-controller0/disk from the parameter page of the flash package (0xbff08e74 and
# 0xbff231cc in iBoot-1940.3.5). this is the 16 gb package the machine emulates: one chip enable per bus, two
# caus each. the timing words only matter on silicon. toggle-device stays 0, which keeps the driver from
# switching the bus to its faster signalling
# #databus counts the buses, unlike the iphone 4's
_IPHONE5_NAND_CLOCKS = 10
_IPHONE5_NAND: dict[str, bytes | int | str] = {
    "#ce": 2, "ce-bitmap": 0x101, "#databus": 2, "device-readid": b"PPN\x01\x05\x05\x00\x00",
    "#ce-blocks": 2112, "#block-pages": 256, "#page-bytes": 16384, "#spare-bytes": 64, "#die-ce": 1,
    "bbt-format": 10, "meta-per-logical-page": 16, "valid-meta-per-logical-page": 16,
    "logical-page-size": 4096, "ppn-device": 1, "ppn-spec-version": 0x010505, "blocks-cau": 1056,
    "caus-ce": 2, "slc-pages": 128, "mlc-pages": 256, "cau-bits": 4, "page-bits": 8, "block-bits": 11,
    "max-transaction-size": 64,
    **{name: _IPHONE5_NAND_CLOCKS for name in (
        "read-setup-clks", "read-hold-clks", "read-dccycle-clks", "write-setup-clks", "write-hold-clks")},
}

_COMMCENTER_CLASSIC = "/System/Library/Frameworks/CoreTelephony.framework/Support/CommCenterClassic"

IPHONE5 = Device(
    name="iPhone 5",
    welcome="Welcome to 2014 again.",
    machine="fourscore-n42",
    gpu="s5l8950-sgx543",
    memory=Memory(virt_base=0x80000000, phys_base=0x80000000, dram_size=0x40000000,
                  vram_size=0x00800000, pram_size=0x00100000, reserved_top=0x01000000),
    panel=Panel(width=640, height=1136),
    # nothing in this kernel reads either field, so both keep the iphone 4's values
    boot_args_revision=2,
    boot_args_version=3,
    tree_values=(
        *_tree("/", {"clock-frequency": 24000000, "platform-name": "s5l8950x", "model-number": "MD654",
                     "region-info": "LL/A"}),
        *_tree("/chosen", {"firmware-version": "iBoot-1940.3.5", "chip-id": 0x8950, "board-id": 2}),
        *_tree("/cpus/cpu0", {
            "clock-frequency": _IPHONE5_CPU_HZ, "memory-frequency": 513000000, "bus-frequency": 205200000,
            "peripheral-frequency": 102600000, "fixed-frequency": 24000000, "timebase-frequency": 24000000,
            # the swift midr
            "cpu-version": 0x613F0001}),
        *_tree("/arm-io", {
            "clock-frequencies": struct.pack(f"<{len(_IPHONE5_CLOCKS)}I", *_IPHONE5_CLOCKS).ljust(
                4 * _IPHONE5_CLOCK_ENTRIES, b"\x00"),
            # the revision the machine's chip id block reports
            "usbphy-frequency": 24000000, "chip-revision": 0x21}),
        # iboot splits the performance state word at pmgr + 0x6004 into these; llb leaves 0x54325032 there
        *_tree("/arm-io/pmgr", {
            "firmware-v-perf-states": struct.pack("<2I", 3, 2), "firmware-p-perf-state": 5,
            "firmware-m-perf-states": struct.pack("<4I", 2, 3, 4, 5),
            "voltage-states1": b"".join(struct.pack("<2I", (10**9 << 16) // hz, 0) for hz in _IPHONE5_CPU_SPEEDS)
            .ljust(_IPHONE5_VOLTAGE_STATES_BYTES, b"\x00")}),
        *_tree("/arm-io/flash-controller0/disk", _IPHONE5_NAND),
        # iboot names the model here with a digest it carries. MobileGestalt knows the phone by it, and without it
        # the audio server falls back to a list of sound routes that has no microphone
        *_tree("/product", {"product-id": bytes.fromhex("93ea0fa98b3e0814a074a34fd559848430e8a7ca")}),
        # as on the iphone 4, ApplePinotLCD does not start while this is zero. the id of a real panel is not
        # known; bits 5:3 pick the panel class, and 1 selects the first
        *_tree("/arm-io/mipi-dsim/lcd", {"lcd-panel-id": 1}),
        *_tree("/arm-io/i2c1/accelerometer", _ACCELEROMETER),
    ),
    wifi_node="/arm-io/usb-complex/usb-ehci/wlan",
    wifi_nic="bcm4334-usb",
    # bluetooth, the camera, and the baseband audio are not planned. the baseband node itself stays, because ios takes
    # it as the sign of a phone: without it, CoreTelephony never asks CommCenter for a status
    # its usb port stays too: AppleBaseband waits for that port without a limit when the phone powers off, and the
    # kernel panics after 30 s
    absent_hardware=(
        "/arm-io/i2s1/audio-baseband-voice",
        "/arm-io/uart3/bluetooth",
        "/arm-io/isp",
    ),
    firmware=Firmware(
        model="iPhone 5 (Global)",
        ios_version="7.0.6",
        build="11B651",
        ipsw_page="https://ipsw.me/iPhone5,2",
        keys_url="https://api.ipsw.me/v4/keys/ipsw/iPhone5,2/11B651",
        ipsw_name="iPhone5,2_7.0.6_11B651_Restore.ipsw",
        ipsw_sha1="5d053695d6423943f17a91efbdc17ca39df12c3b",
        kernel_name="kernelcache.release.n42.macho",
        devicetree_name="DeviceTree.n42ap.img3.dec",
        logo_name="applelogo@2x~iphone.s5l8950x.img3.dec",
    ),
    # the video decoder needs the kernel's decoder object, as on the iPhone 4
    kernel_patches=("--vxd390-decoder-context",),
    # the boot arguments already turn code signing off, so tweaks only need the sandbox to let apps load them.
    # the jailbreak also makes the root writable in fstab, and the stock kernel refuses that remount
    jailbreak_kernel_patches=("--ios7-sandbox-allow-all", "--root-remount-rw"),
    ramdisk_kernel_patches=("--root-remount-rw",),
    file_patches=(
        # libMobileGestalt keeps its answers across restarts, so a phone would keep the boot logo colors of its first start
        # (see with_white_boot). DeviceColorMapPolicy now has the flags of the answers it reads anew each time, as
        # main-screen-width has
        "/System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7s:da83cd8:18003000:0000ffff",
        # the signature's hash of that page. with a wrong hash, every process that reads the page loses its entitlements,
        # and the data migration crashes because it cannot ask for the device id
        "/System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7s:1272733b:"
        "97eff058e424f18560bf030022660fe6cdf1bc84:"
        "7f7f9ee9a59b4e343a61f7b620213bc937104e95",
        # the same activation check as on the iPhone 4: without this patch setup stops at "connect to itunes"
        "/usr/libexec/lockdownd:e926:6fd1:00bf",
        # without a radio, CommCenterClassic answers requests for the registration status (vm 0x76d20) with nothing,
        # which reads as unknown, and springboard shows "searching" forever. it now answers 1, not registered,
        # without asking the radio object that does not exist, and leaves out the other registration values.
        # the zeros replace code behind the new jump that can no longer run. ios keeps this file compressed in blocks
        # of a fixed size, and without them the changed block does not fit
        f"{_COMMCENTER_CLASSIC}:76160:46f61844c0f226040d987c4421460068cdf8006552f21ee9002848d00e98cdf8"
        "38044ff0ff30cdf83c44cdf800050df22c4049f0:"
        "02f010ba000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000",
        f"{_COMMCENTER_CLASSIC}:75d8e:02f0f983:00bf00bf",
        f"{_COMMCENTER_CLASSIC}:75d9a:b9f0adff0168:0d9500f07eb9",
        f"{_COMMCENTER_CLASSIC}:760bc:0c980168:012504e0",
        # the same push registration check as on the iphone 4 (vm 0xd8506): the branch to the "connect to itunes"
        # alert is taken out, so registration goes on
        "/System/Library/CoreServices/SpringBoard.app/SpringBoard:d7506:01d0:00bf",
        # the hash of that page in the code signature. ios 7 takes the entitlements away from a process that ran a page
        # with a wrong hash, and springboard stops responding without them
        "/System/Library/CoreServices/SpringBoard.app/SpringBoard:3d8872:"
        "f3a7d89f8d84b18dc8b83fe803910b26792651ab:882de72e53b438b5c84d4d53d601819a33854179",
    ),
    # this phone's CommCenter uses the baseband without checking that there is one, crashes, and holds up
    # springboard. ios runs CommCenterClassic on the iphone 4 and on ipads without a radio, and that one copes
    job_programs=(f"com.apple.CommCenter:{_COMMCENTER_CLASSIC}",),
    # without bluetooth, wirelessproxd crashes on the bluetooth service that it does not find. touchsetupd, which sets
    # up an apple tv over bluetooth, crashes in turn without wirelessproxd
    disabled_daemons=(*_UPDATE_DAEMONS, "com.apple.wirelessproxd", "com.apple.touchsetupd"),
    removed_settings=_UPDATE_SETTINGS,
    symbols=KernelSymbols(kernproc=0x8038E1D8, exit1=None, external_method=0x8009CD1C, registry_root=0x8037E11C),
    hw_model="N42AP",
    # apps, media, fonts, language data, and resources of frameworks only apps use; nothing that starts before
    # the home screen reads them. framework code is in the shared cache, so it is not affected
    ramdisk_empty_folders=(
        "/Applications",
        "/Library/Ringtones",
        "/Library/Wallpaper",
        "/System/Library/AccessibilityBundles",
        "/System/Library/Assistant",
        "/System/Library/Audio/UISounds",
        "/System/Library/CoreServices/VoiceOverTouch.app",
        "/System/Library/Fonts/Cache",
        "/System/Library/LinguisticData",
        "/System/Library/PreinstalledAssets",
        "/System/Library/PreferenceBundles",
        "/System/Library/PrivateFrameworks/AirPortAssistant.framework",
        "/System/Library/PrivateFrameworks/CoreHandwriting.framework",
        "/System/Library/PrivateFrameworks/DataDetectorsCore.framework",
        "/System/Library/PrivateFrameworks/FaceCore.framework",
        "/System/Library/PrivateFrameworks/GeoServices.framework",
        "/System/Library/PrivateFrameworks/OpenCL.framework",
        "/System/Library/PrivateFrameworks/ProofReader.framework",
        "/System/Library/PrivateFrameworks/SportsWorkout.framework",
        "/System/Library/PrivateFrameworks/VoiceServices.framework",
        "/System/Library/PrivateFrameworks/Weather.framework",
        "/System/Library/PrivateFrameworks/iWorkImport.framework",
        "/System/Library/ScreenReader",
        "/System/Library/TextInput",
        "/private/var/mobile/Library/PreinstalledAssets",
        "/usr/share/mecabra",
        "/usr/share/tokenizer",
        "/usr/standalone/update",
    ),
    # keybagd restarts the phone into recovery mode when it cannot load the system keybag, which needs the
    # flash's effaceable storage
    ramdisk_missing_files=("/System/Library/LaunchDaemons/com.apple.mobile.keybagd.plist",),
    flash_format="sftl",
    keybag_version=4,
    # a build peaks at 6.5, and the saved phone starts as a copy of the 2 gib image
    setup_free_gib=10,
    jailbreak_source=JailbreakSource(
        name="Aquila",
        project_url="https://github.com/staturnzz/aquila",
        folder_prefix="aquila",
        kind="aquila",
    ),
    skins_folder="iphone5",
    white_boot=True,
    # a locked phone would enter system sleep, which the machine cannot wake from. with usb power, the kernel's power
    # driver only allows that sleep while this interval is not 0
    launch_boot_args=(("charger-sleep-interval", "0"),),
)

# the phone commands and saved options mean when they name none
DEFAULT_PHONE = "iphone4"
# the names the command line and the saved options know the phones by
DEVICES = {"iphone4": IPHONE4, "iphone5": IPHONE5}
