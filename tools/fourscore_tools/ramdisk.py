"""builds a root filesystem small enough to boot from memory.

the ios 7 system volume is larger than the phone's dram, so the copy leaves out the contents of the folders
the device profile names. it lets launchd run before the flash is emulated; the flash image keeps the whole
volume.
"""

from __future__ import annotations

from . import hfsplus
from .devices import Device
from .hfsplus_writer import HfsxImage, VolumeBuilder, copy_volume

FSTAB_PATH = "/private/etc/fstab"
# one volume holds both the system and /private/var, so it has to be writable
FSTAB = "/dev/md0 / hfs rw 0 1\n"
# room for what the daemons write under /private/var
DEFAULT_FREE_BYTES = 32 << 20
MIB = 1 << 20
# the localizations kept; everything falls back to english
LANGUAGE_SUFFIX = ".lproj"
LANGUAGES = frozenset({"Base.lproj", "English.lproj", "en.lproj"})


def left_out(path: str, device: Device) -> bool:
    """whether the copy skips a path: the profile's choices, and every other language."""
    if path in device.ramdisk_missing_files:
        return True
    if any(path.startswith(f"{folder}/") for folder in device.ramdisk_empty_folders):
        return True
    return any(part.endswith(LANGUAGE_SUFFIX) and part not in LANGUAGES for part in path.split("/"))


def build(src: hfsplus.Volume, device: Device, free_bytes: int = DEFAULT_FREE_BYTES) -> HfsxImage:
    """copies the system volume without the folders the profile empties, sized to its contents plus free space."""
    for path in device.ramdisk_empty_folders:
        if not src.resolve(path).is_dir:
            raise hfsplus.HfsError(f"{path} is not a folder")
    for path in device.ramdisk_missing_files:
        # a path that does not exist would leave the file in unnoticed
        src.resolve(path)
    # the copy sets the real size once the contents are known
    builder = VolumeBuilder(MIB, name=src.volume_name())
    copy_volume(builder, src, lambda path: left_out(path, device))
    builder.replace_file(FSTAB_PATH, FSTAB.encode("ascii"))
    size = builder.required_bytes() + free_bytes
    builder.set_size(-(-size // MIB) * MIB)
    return builder.build()
