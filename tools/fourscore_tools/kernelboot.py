"""builds the boot bundle that starts the kernel directly, standing in for iboot's last steps.

iboot loads the kernel segments, fills the device tree it received, writes a
boot_args block and jumps in with the mmu off. this module reproduces that
contract offline so the emulator only has to copy the result into dram.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .devices import IPHONE4, Device, Memory, TreeValue
from .devicetree import DtNode, parse, serialize
from .macho import MachO

# boot_video display word: 1 selects graphics mode, which is what iboot reports after drawing the logo
VIDEO_GRAPHICS_MODE = 1
PAGE = 0x1000
# the kernel puts its first level translation table at topOfKernelData
TTB_ALIGN = 0x4000

BOOT_ARGS_BYTES = 320
COMMAND_LINE_BYTES = 256
# amfi honours the two code signing switches only because /chosen debug-enabled is set (PE_i_can_has_debugger),
# which is what lets patched system binaries run without touching the kernelcache
CODE_SIGNING_ARGS = "cs_enforcement_disable=1 amfi_get_out_of_my_way=1"
DEFAULT_COMMAND_LINE = "-v serial=3 debug=0x14e rd=disk0s1 " + CODE_SIGNING_ARGS
RAMDISK_COMMAND_LINE = "-v serial=3 debug=0x14e rd=md0 " + CODE_SIGNING_ARGS
# partition id 1 is the system volume of the lwvm layout
ROOT_MATCHING = ("<dict><key>IOProviderClass</key><string>IOMedia</string><key>IOPropertyMatch</key>"
                 "<dict><key>Partition ID</key><integer>1</integer></dict></dict>")

# locally administered, so it never collides with a vendor range; qemu's wi-fi chips use the same default
DEFAULT_WIFI_MAC = bytes.fromhex("024653430001")

BUNDLE_MAGIC = b"FSBT"
BUNDLE_VERSION = 1
BUNDLE_HEADER = struct.Struct("<4sIIII")
BUNDLE_SEGMENT = struct.Struct("<II")


# open firmware nvram: partitions in 16 byte blocks, each with a signature, a header checksum, and a name
NVRAM_BLOCK = 16
NVRAM_COMMON = 0x70
NVRAM_FREE = 0x7F
NVRAM_COMMON_SIZE = 0x800


class KernelBootError(ValueError):
    """raised when the kernel or tree cannot be laid out for a boot."""


@dataclass(frozen=True)
class BootConfig:
    device: Device = IPHONE4
    command_line: str = DEFAULT_COMMAND_LINE
    ecid: int = 0x0000001C008EF4C5
    serial_number: str = "FOURSC0RE001"
    # the wi-fi chip reports its own address too; both must agree (the mac property of qemu's chip)
    wifi_mac: bytes = DEFAULT_WIFI_MAC
    # the stub converts only r0 to virtual, so pointers inside boot_args are assumed virtual
    pointers_virtual: bool = True
    # describe the framebuffer in boot_args so the kernel draws on it; off keeps the console serial only
    video: bool = True
    # xrgb8888 contents of the boot framebuffer (see bootlogo.render_framebuffer), black when absent
    logo: bytes | None = None
    # device tree nodes removed before boot; kernel-prep passes the device's absent_hardware unless told to keep them
    drop_nodes: tuple[str, ...] = ()
    # fills /chosen random-seed on the trees that have one; zeros when absent, which keeps a bundle reproducible
    random_seed: bytes | None = None
    # a volume the kernel sees as /dev/md0
    ramdisk: bytes | None = None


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


def virt_to_phys(memory: Memory, vaddr: int) -> int:
    return vaddr - memory.virt_base + memory.phys_base


def phys_to_virt(memory: Memory, paddr: int) -> int:
    return paddr - memory.phys_base + memory.virt_base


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


def _set_text(node: DtNode, name: str, value: str) -> None:
    """replaces an existing property with zero terminated text, padded to the size the tree gives it."""
    old = node.props.get(name)
    if old is None:
        raise KernelBootError(f"{node.path} has no property {name}")
    node.props[name] = _text(value, len(old))


def _set_value(root: DtNode, entry: TreeValue) -> None:
    node = _node(root, entry.path)
    if isinstance(entry.value, str):
        _set_text(node, entry.name, entry.value)
    else:
        _set(node, entry.name, _u32(entry.value) if isinstance(entry.value, int) else entry.value)


def drop_devicetree_nodes(root: DtNode, paths: tuple[str, ...]) -> None:
    """removes nodes (and everything below them) from the tree; a path the tree lacks is an error, so a typo
    cannot silently leave hardware in."""
    for path in paths:
        node = _node(root, path)
        if node.parent is None:
            raise KernelBootError("the root node cannot be removed")
        node.parent.children.remove(node)
        node.parent = None


def _nvram_partition(signature: int, name: str, size: int) -> bytes:
    """one partition of an open firmware nvram image, empty; the size includes its 16 byte header."""
    label = name.encode().ljust(12, b"\0")
    header = struct.pack("<BxH12s", signature, size // NVRAM_BLOCK, label)
    total = sum(header)
    while total > 0xFF:
        total = (total & 0xFF) + (total >> 8)
    return (header[:1] + bytes((total,)) + header[2:]).ljust(size, b"\0")


def empty_nvram(size: int) -> bytes:
    """a formatted nvram image without variables. ios 7 walks the partitions and never ends on a zeroed one."""
    if size <= NVRAM_COMMON_SIZE or size % NVRAM_BLOCK:
        raise KernelBootError(f"nvram of {size:#x} bytes cannot be formatted")
    return (_nvram_partition(NVRAM_COMMON, "common", NVRAM_COMMON_SIZE) +
            _nvram_partition(NVRAM_FREE, "w" * 12, size - NVRAM_COMMON_SIZE))


def patch_devicetree(root: DtNode, cfg: BootConfig) -> None:
    """fills the properties iboot's UpdateDeviceTree sets, from the emulated machine."""
    memory = cfg.device.memory
    for entry in cfg.device.tree_values:
        _set_value(root, entry)
    chosen = _node(root, "/chosen")
    ecid = struct.pack("<Q", cfg.ecid)
    _set_text(chosen, "root-matching", ROOT_MATCHING)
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
    if cfg.random_seed is not None and "random-seed" in chosen.props:
        _set(chosen, "random-seed", cfg.random_seed)
    if "nvram-proxy-data" in chosen.props:
        _set(chosen, "nvram-proxy-data", empty_nvram(len(chosen.props["nvram-proxy-data"])))

    if len(cfg.wifi_mac) != 6:
        raise KernelBootError("the wi-fi mac address must be 6 bytes")
    _set(_node(root, cfg.device.wifi_node), "local-mac-address", cfg.wifi_mac)

    _set(_node(root, "/memory"), "reg", struct.pack("<II", memory.phys_base, memory.usable_size))
    _set(_node(root, "/vram"), "reg", struct.pack("<II", memory.vram_base, memory.vram_size))
    _set(_node(root, "/pram"), "reg", struct.pack("<II", memory.pram_base, memory.pram_size))
    _set_text(root, "serial-number", cfg.serial_number)
    _set_text(root, "mlb-serial-number", cfg.serial_number)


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
                   video: bool = False, device: Device = IPHONE4) -> bytes:
    memory, panel = device.memory, device.panel
    cmdline = command_line.encode("ascii")
    if len(cmdline) >= COMMAND_LINE_BYTES:
        raise KernelBootError("command line too long")
    # an all zero video block keeps the console serial only; the base is the physical vram address
    if video:
        video_block = struct.pack("<6I", memory.vram_base, VIDEO_GRAPHICS_MODE, panel.row_bytes, panel.width,
                                  panel.height, panel.depth)
    else:
        video_block = bytes(24)
    out = struct.pack("<HHIIII", device.boot_args_revision, device.boot_args_version, memory.virt_base,
                      memory.phys_base, memory.usable_size, top_of_kernel_data)
    out += video_block + struct.pack("<III", 0, dt_addr, dt_len)
    out += cmdline.ljust(COMMAND_LINE_BYTES, b"\x00") + struct.pack("<II", 0, memory.dram_size)
    assert len(out) == BOOT_ARGS_BYTES
    return out


RANDOM_SEED_BYTES = 64
# where the command line sits in boot_args: the header, the video block, then the device tree words
COMMAND_LINE_OFFSET = struct.calcsize("<HHIIII") + 24 + 12
# the device tree's address and length, the last two of those words
DEVICE_TREE_OFFSET = COMMAND_LINE_OFFSET - 8
# the value of /product device-color-policy that makes ios 7 draw a black logo on white
WHITE_COLOR_POLICY = 1
_INVERTED = bytes(255 - value for value in range(256))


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


def with_white_boot(bundle: Bundle, memory: Memory) -> Bundle:
    """a copy of the bundle that boots with a black logo on white, as a phone with a white front does.

    iboot draws the first logo in the colors of the cover glass and stores its choice in the device tree. ios reads it
    there (MobileGestalt's DeviceColorMapPolicy) for the logo and the progress bar it draws itself."""
    args_index, _ = command_line_of(bundle)
    dt_pointer, dt_len = struct.unpack_from("<II", bundle.segments[args_index].data, DEVICE_TREE_OFFSET)
    # the pointer is virtual unless the bundle was built with pointers_virtual off
    addresses = (dt_pointer, virt_to_phys(memory, dt_pointer))
    segments = list(bundle.segments)
    found = False
    for i, seg in enumerate(segments):
        if seg.phys in addresses and len(seg.data) == dt_len:
            root = parse(seg.data)
            _set(_node(root, "/product"), "device-color-policy", _u32(WHITE_COLOR_POLICY))
            segments[i] = BundleSegment(seg.phys, serialize(root))
            found = True
        elif seg.phys == memory.vram_base:
            inverted = bytearray(seg.data.translate(_INVERTED))
            # the unused byte of each xrgb8888 pixel stays zero
            inverted[3::4] = bytes(len(inverted[3::4]))
            segments[i] = BundleSegment(seg.phys, bytes(inverted))
    if not found:
        raise KernelBootError("bundle has no device tree segment")
    return Bundle(bundle.entry, bundle.r0, segments)


def build_bundle(kernel: MachO, devicetree: DtNode, cfg: BootConfig = BootConfig()) -> Bundle:
    """lays out kernel, device tree and boot_args, patches the tree, returns the bundle."""
    if kernel.entry is None:
        raise KernelBootError("kernel has no unix thread entry point")
    memory = cfg.device.memory
    dram_end = memory.phys_base + memory.usable_size
    segments: list[BundleSegment] = []
    kernel_base = 0xFFFFFFFF
    kernel_end = 0
    for seg in kernel.segments:
        if seg.vmsize == 0:
            continue
        if seg.vmaddr < memory.virt_base:
            raise KernelBootError(f"segment {seg.name} lies below the kernel virtual base")
        phys = virt_to_phys(memory, seg.vmaddr)
        kernel_base = min(kernel_base, phys)
        kernel_end = max(kernel_end, phys + seg.vmsize)
        if seg.filesize:
            segments.append(BundleSegment(phys, kernel.blob[seg.fileoff:seg.fileoff + seg.filesize]))
    if kernel_end == 0 or kernel_end > dram_end:
        raise KernelBootError("kernel does not fit in dram")

    drop_devicetree_nodes(devicetree, cfg.drop_nodes)
    patch_devicetree(devicetree, cfg)
    ramdisk_addr = align_up(kernel_end, PAGE)
    ramdisk_len = 0
    if cfg.ramdisk is not None:
        # the memory device counts whole pages
        if not cfg.ramdisk or len(cfg.ramdisk) % PAGE:
            raise KernelBootError("the ram disk must be a whole number of pages")
        ramdisk_len = len(cfg.ramdisk)
        segments.append(BundleSegment(ramdisk_addr, cfg.ramdisk))
    # everything below topOfKernelData stays mapped, so the ram disk goes under it with the rest
    dt_addr = ramdisk_addr + ramdisk_len
    # the memory map values are fixed size, so a first pass gives the final tree length
    regions = {"Kernel": (kernel_base, kernel_end - kernel_base), "DeviceTree": (dt_addr, 0),
               "BootArgs": (0, BOOT_ARGS_BYTES)}
    if ramdisk_len:
        regions["RAMDisk"] = (ramdisk_addr, ramdisk_len)
    _set_memory_map(devicetree, regions)
    dt_len = len(serialize(devicetree))
    args_addr = align_up(dt_addr + dt_len, PAGE)
    top = align_up(args_addr + BOOT_ARGS_BYTES, TTB_ALIGN)
    if top + 0x10000 > dram_end:
        raise KernelBootError("no room for the kernel page tables" if not ramdisk_len else
                              "the ram disk does not fit in dram")
    _set_memory_map(devicetree, {"DeviceTree": (dt_addr, dt_len), "BootArgs": (args_addr, BOOT_ARGS_BYTES)})
    dt_blob = serialize(devicetree)
    assert len(dt_blob) == dt_len

    dt_pointer = phys_to_virt(memory, dt_addr) if cfg.pointers_virtual else dt_addr
    args = pack_boot_args(top, dt_pointer, dt_len, cfg.command_line, cfg.video, cfg.device)
    segments.append(BundleSegment(dt_addr, dt_blob))
    segments.append(BundleSegment(args_addr, args))
    if cfg.logo is not None:
        if len(cfg.logo) > memory.vram_size:
            raise KernelBootError("boot framebuffer does not fit in vram")
        segments.append(BundleSegment(memory.vram_base, cfg.logo))
    return Bundle(virt_to_phys(memory, kernel.entry), args_addr, segments)
