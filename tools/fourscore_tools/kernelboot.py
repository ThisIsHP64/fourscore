"""builds the boot bundle that starts the kernel directly, standing in for iboot's last steps.

iboot loads the kernel segments, fills the device tree it received, writes a
boot_args block and jumps in with the mmu off. this module reproduces that
contract offline so the emulator only has to copy the result into dram.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .devicetree import DtNode, serialize
from .macho import MachO

VIRT_BASE = 0x80000000
PHYS_BASE = 0x40000000
DRAM_SIZE = 0x20000000
# the top of dram is carved out the way iboot does it: video memory and the persistent ram the
# kernel scans for a previous panic log, both described by the /vram and /pram tree nodes
VRAM_SIZE = 0x00800000
PRAM_SIZE = 0x00100000
RESERVED_TOP = 0x01000000
USABLE_SIZE = DRAM_SIZE - RESERVED_TOP
VRAM_BASE = PHYS_BASE + USABLE_SIZE
PRAM_BASE = VRAM_BASE + VRAM_SIZE
# the panel is 640x960 and the boot framebuffer is xrgb8888, the one format both iboot and the
# emulator's display pipe model support; the boot args describe it so the kernel console can draw
PANEL_WIDTH = 640
PANEL_HEIGHT = 960
PANEL_DEPTH = 32
PANEL_ROW_BYTES = PANEL_WIDTH * PANEL_DEPTH // 8
# boot_video display word: 1 selects graphics mode, which is what iboot reports after drawing the logo
VIDEO_GRAPHICS_MODE = 1
PAGE = 0x1000
# the kernel puts its first level translation table at topOfKernelData
TTB_ALIGN = 0x4000

# the kernel's pe_identify_machine panics with "epoch mismatch" unless the version is 3;
# the revision is not checked there and keeps the value ios 4 and 5 iboots wrote
BOOT_ARGS_REVISION = 2
BOOT_ARGS_VERSION = 3
BOOT_ARGS_BYTES = 320
COMMAND_LINE_BYTES = 256
# amfi honours the two code signing switches only because /chosen debug-enabled is set (PE_i_can_has_debugger),
# which is what lets patched system binaries run without touching the kernelcache
CODE_SIGNING_ARGS = "cs_enforcement_disable=1 amfi_get_out_of_my_way=1"
DEFAULT_COMMAND_LINE = "-v serial=3 debug=0x14e rd=disk0s1 " + CODE_SIGNING_ARGS
FIRMWARE_VERSION = "iBoot-1219.62.16"
# partition id 1 is the system volume of the lwvm layout
ROOT_MATCHING = ("<dict><key>IOProviderClass</key><string>IOMedia</string><key>IOPropertyMatch</key>"
                 "<dict><key>Partition ID</key><integer>1</integer></dict></dict>")

# the clock table iboot builds at /arm-io/clock-frequencies, read from a running iboot on
# the emulated clock tree (55 words; the property holds 64, the rest are zero). slots 5 and
# 6 are the cpu and memory clocks, which iboot only programs later in its boot, so they carry
# the values the performance state settles on.
CLOCK_FREQUENCIES = [
    24000000, 800000000, 500000000, 1026000000, 0, 800000000, 200000000, 800000000,
    0, 800000000, 200000000, 102600000, 1026000000, 160000000, 51300000, 200000000,
    100000000, 0, 102600000, 51300000, 200000000, 48857142, 0, 2000000,
    342000000, 0, 200000000, 100000000, 200000000, 160000000, 200000000, 171000000,
    100000000, 102600000, 100000000, 100000000, 51300000, 54000000, 0, 68400000,
    342000000, 51300000, 0, 51300000, 0, 0, 12000000, 24000000,
    24000000, 48857142, 24000000, 24000000, 1000000, 1000000, 1000000,
]
CLOCK_TABLE_ENTRIES = 64
FREQ_CPU = 800000000
FREQ_MEMORY = 200000000
FREQ_BUS = 100000000
FREQ_PERIPHERAL = 100000000
FREQ_FIXED = 24000000
FREQ_TIMEBASE = 24000000
FREQ_USBPHY = 24000000
CHIP_ID = 0x8930
CHIP_REVISION = 0x50
CORTEX_A8_MIDR = 0x410FC080

# geometry and timing iboot's nand driver writes into /arm-io/flash-controller0/disk from its chip
# table (docs/nand-a4.md section 3.3); the kernel counts chips from these, so zeros mean "no nand".
# chips sit on fmi0 ce0, ce1 and fmi1 ce8, ce9. the timing words only matter on silicon.
NAND_NODE = "/arm-io/flash-controller0/disk"
# iboot reads the panel id over mipi and stores it here; ApplePinotLCD::start refuses to start (and
# AppleCLCD then waits forever on function-lcd_enable) while it is zero. bits 5:3 pick the panel class
LCD_NODE = "/arm-io/mipi-dsim/lcd"
WIFI_NODE = "/arm-io/sdio"
# AppleEmbeddedAccelerometer fails its start when this factory calibration is all zero (the restore image ships
# it blank, iboot fills it from syscfg). words 0, 4 and 8 are the 16.16 diagonal of the axis gain matrix, so
# identity passes the samples through unchanged; the tenth word is not read
ACCEL_NODE = "/arm-io/i2c2/accelerometer"
ACCEL_CALIBRATION_WORDS = 10
ACCEL_CALIBRATION = [0x10000 if i in (0, 4, 8) else 0 for i in range(ACCEL_CALIBRATION_WORDS)]
# locally administered, so it never collides with a vendor range; the qemu bcm4329-sdio model uses the same default
DEFAULT_WIFI_MAC = bytes.fromhex("024653430001")
LCD_PANEL_ID = 0x00000001
NAND_CHIP_ID = 0x000043547294D7EC
NAND_CLOCKS = 10
NAND_U32_PROPS: dict[str, int] = {
    "#ce": 4, "#ce-blocks": 4152, "#block-pages": 128, "#page-bytes": 8192, "#spare-bytes": 436,
    "#databus": 8, "#die-ce": 1, "caus-ce": 1, "blocks-cau": 4152, "cau-bits": 13,
    "page-bits": 13, "block-bits": 7, "bbt-format": 8, "ce-bitmap": 0x303,
    "meta-per-logical-page": 12, "valid-meta-per-logical-page": 10, "logical-page-size": 8192,
    "vendor-type": 0x100014, "ecc-correctable": 30, "ecc-threshold": 25,
    "mlc-pages": 128, "slc-pages": 64, "max-transaction-size": 0x4000,
    "ce-setup-clks": NAND_CLOCKS, "ce-hold-clks": NAND_CLOCKS, "read-setup-clks": NAND_CLOCKS,
    "read-hold-clks": NAND_CLOCKS, "read-pre-clks": NAND_CLOCKS, "read-post-clks": NAND_CLOCKS,
    "read-dccycle-clks": NAND_CLOCKS, "write-setup-clks": NAND_CLOCKS,
    "write-hold-clks": NAND_CLOCKS, "write-pre-clks": NAND_CLOCKS,
    "write-post-clks": NAND_CLOCKS, "whr-clks": NAND_CLOCKS, "adl-clks": NAND_CLOCKS,
}

# hardware the machine does not emulate. without their nodes the kernel never loads the drivers, so nothing
# waits on a chip that cannot answer: bluetooth (blueTool retried every 11 s), the baseband and its spi and
# audio links (spi timeouts, commcenter, the "restore needed" alert), the camera isp (mailbox timeouts), the
# ambient light sensor, the vibrator and the dock video out (springboard's power down blocks forever closing
# its framebuffer), and the audio media coprocessor (every aac or mp3 sound first tried its hardware decoder
# and only fell back to software after the driver timed out, seconds late or never for short system sounds).
# the audio codec stays, so sound and the microphone path still work
ABSENT_HARDWARE: tuple[str, ...] = (
    "/arm-io/uart3/bluetooth",
    "/baseband",
    "/arm-io/spi2",
    "/arm-io/i2s2/audio2",
    "/arm-io/isp",
    "/arm-io/i2c0/als",
    "/arm-io/pwm/vibrator",
    "/arm-io/rgbout",
    "/arm-io/amc",
)

BUNDLE_MAGIC = b"FSBT"
BUNDLE_VERSION = 1
BUNDLE_HEADER = struct.Struct("<4sIIII")
BUNDLE_SEGMENT = struct.Struct("<II")


class KernelBootError(ValueError):
    """raised when the kernel or tree cannot be laid out for a boot."""


@dataclass(frozen=True)
class BootConfig:
    command_line: str = DEFAULT_COMMAND_LINE
    ecid: int = 0x0000001C008EF4C5
    serial_number: str = "FOURSC0RE001"
    # the wi-fi chip reports its own address too; both must agree (bcm4329-sdio property mac)
    wifi_mac: bytes = DEFAULT_WIFI_MAC
    # the stub converts only r0 to virtual, so pointers inside boot_args are assumed virtual
    pointers_virtual: bool = True
    # describe the framebuffer in boot_args so the kernel draws on it; off keeps the console serial only
    video: bool = True
    # xrgb8888 contents of the boot framebuffer (see bootlogo.render_framebuffer), black when absent
    logo: bytes | None = None
    # device tree nodes removed before boot; kernel-prep passes ABSENT_HARDWARE unless told to keep them
    drop_nodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleSegment:
    phys: int
    data: bytes


@dataclass
class Bundle:
    entry: int
    r0: int
    segments: list[BundleSegment] = field(default_factory=list)

    def serialize(self) -> bytes:
        out = bytearray(BUNDLE_HEADER.pack(BUNDLE_MAGIC, BUNDLE_VERSION, self.entry, self.r0,
                                           len(self.segments)))
        for seg in self.segments:
            out += BUNDLE_SEGMENT.pack(seg.phys, len(seg.data))
        for seg in self.segments:
            out += seg.data
        return bytes(out)

    @classmethod
    def parse(cls, blob: bytes) -> Bundle:
        if len(blob) < BUNDLE_HEADER.size:
            raise KernelBootError("bundle truncated")
        magic, version, entry, r0, count = BUNDLE_HEADER.unpack_from(blob, 0)
        if magic != BUNDLE_MAGIC or version != BUNDLE_VERSION:
            raise KernelBootError("not a fourscore boot bundle")
        table = BUNDLE_HEADER.size
        data_off = table + count * BUNDLE_SEGMENT.size
        if data_off > len(blob):
            raise KernelBootError("segment table truncated")
        segments = []
        for i in range(count):
            phys, length = BUNDLE_SEGMENT.unpack_from(blob, table + i * BUNDLE_SEGMENT.size)
            if data_off + length > len(blob):
                raise KernelBootError("segment data truncated")
            segments.append(BundleSegment(phys, blob[data_off:data_off + length]))
            data_off += length
        return cls(entry, r0, segments)


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) & ~(alignment - 1)


def virt_to_phys(vaddr: int) -> int:
    return vaddr - VIRT_BASE + PHYS_BASE


def phys_to_virt(paddr: int) -> int:
    return paddr - PHYS_BASE + VIRT_BASE


def _text(value: str, size: int) -> bytes:
    raw = value.encode("ascii") + b"\x00"
    if len(raw) > size:
        raise KernelBootError(f"{value!r} does not fit a {size} byte property")
    return raw.ljust(size, b"\x00")


def _u32(value: int) -> bytes:
    return struct.pack("<I", value)


def _set(node: DtNode, name: str, value: bytes) -> None:
    """replaces an existing property; the tree layout fixes each property's size."""
    old = node.props.get(name)
    if old is None:
        raise KernelBootError(f"{node.path} has no property {name}")
    if len(value) != len(old):
        raise KernelBootError(f"{node.path}/{name} is {len(old)} bytes, not {len(value)}")
    node.props[name] = value


def _node(root: DtNode, path: str) -> DtNode:
    found = root.find(path)
    if found is None:
        raise KernelBootError(f"device tree has no {path}")
    return found


def drop_devicetree_nodes(root: DtNode, paths: tuple[str, ...]) -> None:
    """removes nodes (and everything below them) from the tree; a path the tree lacks is an error, so a typo
    cannot silently leave hardware in."""
    for path in paths:
        node = _node(root, path)
        if node.parent is None:
            raise KernelBootError("the root node cannot be removed")
        node.parent.children.remove(node)
        node.parent = None


def patch_devicetree(root: DtNode, cfg: BootConfig) -> None:
    """fills the properties iboot's UpdateDeviceTree sets, from the emulated machine."""
    chosen = _node(root, "/chosen")
    ecid = struct.pack("<Q", cfg.ecid)
    _set(chosen, "firmware-version", _text(FIRMWARE_VERSION, 256))
    _set(chosen, "root-matching", _text(ROOT_MATCHING, 256))
    _set(chosen, "chip-id", _u32(CHIP_ID))
    _set(chosen, "board-id", _u32(0))
    _set(chosen, "unique-chip-id", ecid)
    _set(chosen, "die-id", ecid)
    _set(chosen, "display-scale", _u32(2))
    _set(chosen, "display-rotation", _u32(0))
    # debug-enabled is what PE_i_can_has_debugger reports, which relaxes several kernel checks
    _set(chosen, "debug-enabled", _u32(1))
    _set(chosen, "secure-boot", _u32(1))
    _set(chosen, "production-cert", _u32(1))
    _set(chosen, "development-cert", _u32(0))
    _set(chosen, "system-trusted", _u32(1))

    cpu = _node(root, "/cpus/cpu0")
    for name, freq in (("clock-frequency", FREQ_CPU), ("memory-frequency", FREQ_MEMORY),
                       ("bus-frequency", FREQ_BUS), ("peripheral-frequency", FREQ_PERIPHERAL),
                       ("fixed-frequency", FREQ_FIXED), ("timebase-frequency", FREQ_TIMEBASE)):
        _set(cpu, name, _u32(freq))
    _set(cpu, "cpu-version", _u32(CORTEX_A8_MIDR))

    arm_io = _node(root, "/arm-io")
    table = CLOCK_FREQUENCIES + [0] * (CLOCK_TABLE_ENTRIES - len(CLOCK_FREQUENCIES))
    _set(arm_io, "clock-frequencies", struct.pack(f"<{CLOCK_TABLE_ENTRIES}I", *table))
    _set(arm_io, "usbphy-frequency", _u32(FREQ_USBPHY))
    _set(arm_io, "chip-revision", _u32(CHIP_REVISION))

    nand = _node(root, NAND_NODE)
    for name, value in NAND_U32_PROPS.items():
        _set(nand, name, _u32(value))
    _set(nand, "device-readid", struct.pack("<Q", NAND_CHIP_ID))
    _set(_node(root, LCD_NODE), "lcd-panel-id", _u32(LCD_PANEL_ID))
    if len(cfg.wifi_mac) != 6:
        raise KernelBootError("the wi-fi mac address must be 6 bytes")
    _set(_node(root, WIFI_NODE), "local-mac-address", cfg.wifi_mac)
    _set(_node(root, ACCEL_NODE), "accel-sensitivity-calibration",
         struct.pack(f"<{ACCEL_CALIBRATION_WORDS}I", *ACCEL_CALIBRATION))

    _set(_node(root, "/memory"), "reg", struct.pack("<II", PHYS_BASE, USABLE_SIZE))
    _set(_node(root, "/vram"), "reg", struct.pack("<II", VRAM_BASE, VRAM_SIZE))
    _set(_node(root, "/pram"), "reg", struct.pack("<II", PRAM_BASE, PRAM_SIZE))
    _set(root, "clock-frequency", _u32(FREQ_FIXED))
    _set(root, "platform-name", _text("s5l8930x", 32))
    _set(root, "model-number", _text("MC318", 32))
    _set(root, "region-info", _text("LL/A", 32))
    _set(root, "serial-number", _text(cfg.serial_number, 32))
    _set(root, "mlb-serial-number", _text(cfg.serial_number, 32))


def _set_memory_map(root: DtNode, entries: dict[str, tuple[int, int]]) -> None:
    """creates or refreshes /chosen/memory-map with one (address, size) pair per region."""
    chosen = _node(root, "/chosen")
    node = chosen.find("memory-map")
    if node is None:
        node = DtNode(props={"name": b"memory-map\x00"}, parent=chosen)
        chosen.children.append(node)
    for name, (addr, size) in entries.items():
        node.props[name] = struct.pack("<II", addr, size)


def pack_boot_args(top_of_kernel_data: int, dt_addr: int, dt_len: int, command_line: str,
                   video: bool = False) -> bytes:
    cmdline = command_line.encode("ascii")
    if len(cmdline) >= COMMAND_LINE_BYTES:
        raise KernelBootError("command line too long")
    # an all zero video block keeps the console serial only; the base is the physical vram address
    if video:
        video_block = struct.pack("<6I", VRAM_BASE, VIDEO_GRAPHICS_MODE, PANEL_ROW_BYTES, PANEL_WIDTH,
                                  PANEL_HEIGHT, PANEL_DEPTH)
    else:
        video_block = bytes(24)
    out = struct.pack("<HHIIII", BOOT_ARGS_REVISION, BOOT_ARGS_VERSION, VIRT_BASE, PHYS_BASE,
                      USABLE_SIZE, top_of_kernel_data)
    out += video_block + struct.pack("<III", 0, dt_addr, dt_len)
    out += cmdline.ljust(COMMAND_LINE_BYTES, b"\x00") + struct.pack("<II", 0, DRAM_SIZE)
    assert len(out) == BOOT_ARGS_BYTES
    return out


# where the command line sits in boot_args: the header, the video block, then the device tree words
COMMAND_LINE_OFFSET = struct.calcsize("<HHIIII") + 24 + 12


def command_line_of(bundle: Bundle) -> tuple[int, str]:
    """index of the boot_args segment and the command line it holds."""
    for i, seg in enumerate(bundle.segments):
        if seg.phys == bundle.r0 and len(seg.data) == BOOT_ARGS_BYTES:
            field_bytes = seg.data[COMMAND_LINE_OFFSET:COMMAND_LINE_OFFSET + COMMAND_LINE_BYTES]
            return i, field_bytes.split(b"\x00", 1)[0].decode("ascii")
    raise KernelBootError("bundle has no boot_args segment at its entry argument")


def with_boot_arg(bundle: Bundle, key: str, value: str | None) -> Bundle:
    """a copy of the bundle whose command line has key=value in place of any earlier key=, or no key when None."""
    if not key or "=" in key or " " in key:
        raise KernelBootError(f"not a boot argument name: {key!r}")
    if value is not None and (" " in value or "\x00" in value or not value.isascii()):
        raise KernelBootError(f"boot argument {key} has a value the command line cannot hold: {value!r}")
    index, line = command_line_of(bundle)
    words = [w for w in line.split(" ") if w and not w.startswith(key + "=")]
    if value is not None:
        words.append(f"{key}={value}")
    cmdline = " ".join(words).encode("ascii")
    if len(cmdline) >= COMMAND_LINE_BYTES:
        raise KernelBootError("command line too long")
    old = bundle.segments[index].data
    data = old[:COMMAND_LINE_OFFSET] + cmdline.ljust(COMMAND_LINE_BYTES, b"\x00") + \
        old[COMMAND_LINE_OFFSET + COMMAND_LINE_BYTES:]
    segments = list(bundle.segments)
    segments[index] = BundleSegment(bundle.segments[index].phys, data)
    return Bundle(bundle.entry, bundle.r0, segments)


def build_bundle(kernel: MachO, devicetree: DtNode, cfg: BootConfig = BootConfig()) -> Bundle:
    """lays out kernel, device tree and boot_args, patches the tree, returns the bundle."""
    if kernel.entry is None:
        raise KernelBootError("kernel has no unix thread entry point")
    segments: list[BundleSegment] = []
    kernel_base = 0xFFFFFFFF
    kernel_end = 0
    for seg in kernel.segments:
        if seg.vmsize == 0:
            continue
        if seg.vmaddr < VIRT_BASE:
            raise KernelBootError(f"segment {seg.name} lies below the kernel virtual base")
        phys = virt_to_phys(seg.vmaddr)
        kernel_base = min(kernel_base, phys)
        kernel_end = max(kernel_end, phys + seg.vmsize)
        if seg.filesize:
            segments.append(BundleSegment(phys, kernel.blob[seg.fileoff:seg.fileoff + seg.filesize]))
    if kernel_end == 0 or kernel_end > PHYS_BASE + USABLE_SIZE:
        raise KernelBootError("kernel does not fit in dram")

    drop_devicetree_nodes(devicetree, cfg.drop_nodes)
    patch_devicetree(devicetree, cfg)
    dt_addr = align_up(kernel_end, PAGE)
    # the memory map values are fixed size, so a first pass gives the final tree length
    regions = {"Kernel": (kernel_base, kernel_end - kernel_base), "DeviceTree": (dt_addr, 0),
               "BootArgs": (0, BOOT_ARGS_BYTES)}
    _set_memory_map(devicetree, regions)
    dt_len = len(serialize(devicetree))
    args_addr = align_up(dt_addr + dt_len, PAGE)
    top = align_up(args_addr + BOOT_ARGS_BYTES, TTB_ALIGN)
    if top + 0x10000 > PHYS_BASE + USABLE_SIZE:
        raise KernelBootError("no room for the kernel page tables")
    _set_memory_map(devicetree, {"DeviceTree": (dt_addr, dt_len), "BootArgs": (args_addr, BOOT_ARGS_BYTES)})
    dt_blob = serialize(devicetree)
    assert len(dt_blob) == dt_len

    dt_pointer = phys_to_virt(dt_addr) if cfg.pointers_virtual else dt_addr
    args = pack_boot_args(top, dt_pointer, dt_len, cfg.command_line, cfg.video)
    segments.append(BundleSegment(dt_addr, dt_blob))
    segments.append(BundleSegment(args_addr, args))
    if cfg.logo is not None:
        if len(cfg.logo) > VRAM_SIZE:
            raise KernelBootError("boot framebuffer does not fit in vram")
        segments.append(BundleSegment(VRAM_BASE, cfg.logo))
    return Bundle(virt_to_phys(kernel.entry), args_addr, segments)
