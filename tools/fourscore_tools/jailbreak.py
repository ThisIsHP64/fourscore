"""offline jailbreak: lays g1lbertJB's ios 5 bootstrap into freshly built system and data volumes.

g1lbertJB gets code execution through a backup restore and a kernel exploit, then (pwn4.m)
makes the root mount writable and suid capable, adds the afc2 lockdown service, unpacks
Cydia.tar over / and makes MobileCydia setuid root. it also drops openssl, openssh,
mobilesubstrate and substrate safe mode into cydia's AutoInstall folder, which cydia's own
startup daemon installs with dpkg on the first boot.
the emulator boots the kernel directly with code signing off (kernelboot.CODE_SIGNING_ARGS),
so only the file system half is needed, and it is done here before the image ever boots.
the tar and debs are third party input: paths are checked so nothing lands outside a volume.
"""

from __future__ import annotations

import plistlib
import posixpath
import tarfile
from dataclasses import dataclass
from pathlib import Path

from .hfsplus_writer import PERM_MASK, HfsWriteError, VolumeBuilder

CYDIA_TAR = Path("common") / "Cydia.tar"
DEBS_DIR = Path("debs")
# the debs g1lbertJB queues for ios 5, in its install order (dpkg -i sorts them itself)
AUTOINSTALL_DEBS = ("1-openssl.deb", "2-openssh.deb", "substrate4g1lbert.deb", "safemode4g1lbert.deb")
# cydia's startup script runs dpkg -i on every deb here, then deletes them
AUTOINSTALL_DIR = "/root/Media/Cydia/AutoInstall"

DATA_MOUNT = "/private/var"
FSTAB_PATH = "/private/etc/fstab"
PASSWD_PATH = "/private/etc/passwd"
GROUP_PATH = "/private/etc/group"
SERVICES_PLIST = "/System/Library/Lockdown/Services.plist"
MOBILE_CYDIA = "/Applications/Cydia.app/MobileCydia"
MOBILE_CYDIA_MODE = 0o6755

ROOT_ID = 0
MOBILE_ID = 501
AFC2_LABEL = "com.apple.afc2"


class JailbreakError(ValueError):
    """raised for a missing or malformed payload, or a tar entry the volumes cannot take."""


@dataclass(frozen=True)
class Payload:
    """the parts of a g1lbertJB payload folder the offline install uses."""

    cydia_tar: Path
    debs: tuple[Path, ...]

    @classmethod
    def from_dir(cls, root: Path) -> "Payload":
        tar = root / CYDIA_TAR
        debs = tuple(root / DEBS_DIR / name for name in AUTOINSTALL_DEBS)
        missing = [str(p) for p in (tar, *debs) if not p.is_file()]
        if missing:
            raise JailbreakError(f"g1lbertJB payload incomplete, missing: {', '.join(missing)}")
        return cls(tar, debs)


@dataclass(frozen=True)
class IdMap:
    """ids the guest knows; anything else (the tar was packed on a pc) falls back to root."""

    users: frozenset[int]
    groups: frozenset[int]

    def owner(self, uid: int, gid: int) -> tuple[int, int]:
        uid = uid if uid in self.users else ROOT_ID
        if gid not in self.groups:
            gid = MOBILE_ID if uid == MOBILE_ID else ROOT_ID
        return uid, gid


def parse_ids(text: str) -> frozenset[int]:
    """numeric ids (third colon field) of an /etc/passwd or /etc/group file."""
    ids = set()
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split(":")
        if len(fields) >= 3:
            try:
                ids.add(int(fields[2]))
            except ValueError:
                continue
    return frozenset(ids)


def edit_fstab(text: str) -> str:
    """mounts / read write and drops nosuid and nodev everywhere, as pwn4.m does."""
    out = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 4 and not line.lstrip().startswith("#"):
            opts = [o for o in fields[3].split(",") if o not in ("nosuid", "nodev")]
            if fields[1] == "/":
                opts = ["rw" if o == "ro" else o for o in opts]
            fields[3] = ",".join(opts) or "rw"
            line = " ".join(fields)
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def add_afc2(services: bytes) -> bytes:
    """adds lockdownd's afc2 service (afcd rooted at /), keeping the plist's own format."""
    fmt = plistlib.FMT_BINARY if services.startswith(b"bplist") else plistlib.FMT_XML
    try:
        table = plistlib.loads(services)
    except plistlib.InvalidFileException as exc:
        raise JailbreakError(f"{SERVICES_PLIST} is not a property list") from exc
    if not isinstance(table, dict):
        raise JailbreakError(f"{SERVICES_PLIST} is not a dictionary")
    table[AFC2_LABEL] = {
        "AllowUnauthenticatedServices": True,
        "Label": AFC2_LABEL,
        "ProgramArguments": ["/usr/libexec/afcd", "--lockdown", "-d", "/"],
    }
    return plistlib.dumps(table, fmt=fmt, sort_keys=True)


def tar_path(name: str) -> str | None:
    """the absolute guest path of a tar member, None for the archive root.

    rejects absolute names and any .. component so a crafted archive cannot escape a volume.
    """
    if name.startswith("/"):
        raise JailbreakError(f"absolute path in tar: {name!r}")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise JailbreakError(f"path climbs out of the archive: {name!r}")
    return "/" + "/".join(parts) if parts else None


def route(path: str) -> tuple[str, str]:
    """('system' | 'data', path inside that volume); /private/var is the data volume's root."""
    if path == DATA_MOUNT or path.startswith(DATA_MOUNT + "/"):
        return "data", path[len(DATA_MOUNT):] or "/"
    return "system", path


@dataclass
class OverlayStats:
    added: int = 0
    replaced: int = 0
    kept_dirs: int = 0


def overlay_tar(tar_file: Path, system: VolumeBuilder, data: VolumeBuilder, ids: IdMap) -> OverlayStats:
    """unpacks a bootstrap tar across both volumes, the way tar -x over the live / would."""
    stats = OverlayStats()
    volumes = {"system": system, "data": data}
    try:
        archive = tarfile.open(tar_file, "r:*")
    except (tarfile.TarError, OSError) as exc:
        raise JailbreakError(f"cannot read {tar_file}: {exc}") from exc
    with archive:
        for member in archive:
            path = tar_path(member.name)
            if path is None:
                continue
            kind, inner = route(path)
            if inner == "/":
                continue
            vol = volumes[kind]
            uid, gid = ids.owner(member.uid, member.gid)
            perm = member.mode & PERM_MASK
            try:
                # tar -x makes missing parents; a parent that is a symlink or file is refused
                _ensure_dirs(vol, posixpath.dirname(inner), 0o755, ROOT_ID, ROOT_ID)
                if member.isdir():
                    if vol.exists(inner):
                        if not vol.is_dir(inner):
                            raise JailbreakError(f"{path}: tar folder over an existing non folder")
                        # the system's own folders keep their modes, as tar -x over / leaves them
                        stats.kept_dirs += 1
                        continue
                    vol.add_dir(inner, perm, uid, gid)
                elif member.issym():
                    if not member.linkname:
                        raise JailbreakError(f"{path}: empty symlink target")
                    if vol.exists(inner):
                        # the archive repeats links the system already has (/etc, /var, /tmp)
                        stats.kept_dirs += 1
                        continue
                    vol.add_symlink(inner, member.linkname, uid, gid)
                elif member.isfile() or member.islnk():
                    if member.islnk():
                        # a tar hard link names an earlier member; the volume stores a copy
                        target = tar_path(member.linkname)
                        if target is None:
                            raise JailbreakError(f"{path}: hard link to the archive root")
                        tkind, tinner = route(target)
                        body = volumes[tkind].read(tinner)
                    else:
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise JailbreakError(f"{path}: unreadable member")
                        body = extracted.read()
                    if vol.exists(inner):
                        vol.replace_file(inner, body, perm, uid, gid)
                        stats.replaced += 1
                        continue
                    vol.add_file(inner, body, perm, uid, gid)
                else:
                    raise JailbreakError(f"{path}: unsupported tar member type {member.type!r}")
            except HfsWriteError as exc:
                raise JailbreakError(f"{path}: {exc}") from exc
            stats.added += 1
    return stats


def _ensure_dirs(vol: VolumeBuilder, path: str, mode: int, uid: int, gid: int) -> None:
    parts = [p for p in path.split("/") if p]
    for i in range(1, len(parts) + 1):
        sub = "/" + "/".join(parts[:i])
        if not vol.exists(sub):
            vol.add_dir(sub, mode, uid, gid)
        elif not vol.is_dir(sub):
            raise JailbreakError(f"{sub} exists and is not a folder")


def apply(payload: Payload, system: VolumeBuilder, data: VolumeBuilder) -> OverlayStats:
    """the whole offline install: bootstrap, root mount options, afc2, setuid cydia, autoinstall."""
    try:
        ids = IdMap(parse_ids(system.read(PASSWD_PATH).decode("utf-8")),
                    parse_ids(system.read(GROUP_PATH).decode("utf-8")))
    except (HfsWriteError, UnicodeDecodeError) as exc:
        raise JailbreakError(f"cannot read the system's user and group files: {exc}") from exc
    stats = overlay_tar(payload.cydia_tar, system, data, ids)
    try:
        system.replace_file(FSTAB_PATH, edit_fstab(system.read(FSTAB_PATH).decode("utf-8")).encode("utf-8"))
        system.replace_file(SERVICES_PLIST, add_afc2(system.read(SERVICES_PLIST)))
        # old cydia relaunched itself through a setuid MobileCydia; 1.1 runs apt through the
        # setuid cydo helper the tar already carries, so pwn4.m's chmod only matters when present
        if system.exists(MOBILE_CYDIA):
            system.replace_file(MOBILE_CYDIA, system.read(MOBILE_CYDIA), MOBILE_CYDIA_MODE, ROOT_ID, ROOT_ID)
        _ensure_dirs(data, AUTOINSTALL_DIR, 0o755, ROOT_ID, ROOT_ID)
        for deb in payload.debs:
            data.add_file(posixpath.join(AUTOINSTALL_DIR, deb.name), deb.read_bytes(), 0o644, ROOT_ID, ROOT_ID)
    except (HfsWriteError, UnicodeDecodeError) as exc:
        raise JailbreakError(str(exc)) from exc
    return stats
