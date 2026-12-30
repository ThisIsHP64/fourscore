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
from typing import Callable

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


# --- Aquila (iPhone 5, iOS 7) ---------------------------------------------------------------
#
# the offline install for ios 7. lays the two bootstrap tars, adds the cydia source and both
# springboard markers so cydia shows on the home screen, drops an empty
# com.apple.mobile.installation.plist to trigger a rebuild of the icon database, and installs
# a boot job in /System/Library/LaunchDaemons that replaces the untether: it waits for
# /private/var, loads /Library/LaunchDaemons, runs /etc/rc.d/* and starts substrate if it is
# there. no substrate.deb, safemode.deb or openssh (the user installs those from cydia after
# first boot), and no runtime hooks.
#
# springboard is up before the job gets to substrate and would run without its tweaks, so the
# job stops it afterwards and launchd starts it again.
#
# aquila's amfi bypass, a stand-in /usr/lib/libmis.dylib, is left out: the boot args already
# keep amfi from checking signatures, and in this emulator the library crashed system
# services and hung setup after the diagnostics screen.

AQUILA_RESOURCES = Path("resources")
AQUILA_TARS = ("bootstrap.tar", "truststore.tar")

AQUILA_MARKER = "/.aquila_installed"
NO_STASH_MARKER = "/.cydia_no_stash"
AQUILA_SOURCE_PATH = "/private/etc/apt/sources.list.d/aquila.list"
AQUILA_SOURCE_TEXT = "deb https://lukezgd.github.io/repo ./\n"
SPRINGBOARD_CAPS_DIR = "/System/Library/CoreServices/SpringBoard.app"
SPRINGBOARD_PREFS_IN_DATA = "/mobile/Library/Preferences/com.apple.springboard.plist"
MOBILE_INSTALL_CACHE = "/mobile/Library/Caches/com.apple.mobile.installation.plist"

BOOT_JOB_LABEL = "com.fourscore.jailbreak-boot"
BOOT_JOB_PLIST = "/System/Library/LaunchDaemons/" + BOOT_JOB_LABEL + ".plist"
BOOT_SCRIPT = "/usr/libexec/fourscore-jailbreak-boot"
BOOT_SCRIPT_BODY = b"""#!/bin/sh
while [ ! -d /private/var/mobile ]; do
    sleep 1
done
/bin/launchctl load /Library/LaunchDaemons/*.plist 2>/dev/null
if [ -d /etc/rc.d ]; then
    for script in /etc/rc.d/*; do
        [ -x "$script" ] && "$script"
    done
fi
if [ -x /usr/libexec/substrate ]; then
    /usr/libexec/substrate
    /bin/launchctl stop com.apple.SpringBoard
fi
exit 0
"""


@dataclass(frozen=True)
class AquilaPayload:
    """the parts of an Aquila checkout the offline install uses."""

    resources: Path

    @classmethod
    def from_dir(cls, root: Path) -> "AquilaPayload":
        """accepts an Aquila checkout (resources/ inside) or the resources folder itself."""
        for candidate in (root / AQUILA_RESOURCES, root):
            if all((candidate / n).is_file() for n in AQUILA_TARS):
                return cls(candidate)
        raise JailbreakError(
            f"{root} has no Aquila bootstrap: expected {' and '.join(AQUILA_TARS)} "
            f"in it or in its {AQUILA_RESOURCES}/ folder"
        )


def _ensure_file(vol: VolumeBuilder, path: str, body: bytes, mode: int) -> None:
    _ensure_dirs(vol, posixpath.dirname(path), 0o755, ROOT_ID, ROOT_ID)
    if vol.exists(path):
        vol.replace_file(path, body, mode, ROOT_ID, ROOT_ID)
    else:
        vol.add_file(path, body, mode, ROOT_ID, ROOT_ID)


def _edit_plist(vol: VolumeBuilder, path: str, action: Callable[[dict[str, object]], None],
                uid: int, gid: int) -> None:
    """reads a property list, runs action on the dict, writes it back in the same format."""
    fmt = plistlib.FMT_BINARY
    table: dict[str, object] = {}
    if vol.exists(path):
        raw = vol.read(path)
        fmt = plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML
        try:
            loaded = plistlib.loads(raw)
        except plistlib.InvalidFileException as exc:
            raise JailbreakError(f"{path} is not a property list") from exc
        if isinstance(loaded, dict):
            table = loaded
    action(table)
    body = plistlib.dumps(table, fmt=fmt, sort_keys=True)
    if vol.exists(path):
        vol.replace_file(path, body, 0o644, uid, gid)
    else:
        vol.add_file(path, body, 0o644, uid, gid)


def _springboard_caps(system: VolumeBuilder, hw_model: str) -> None:
    """sets hide-non-default-apps to false in SpringBoard.app/<hw_model>.plist, when such a file exists.

    ios 5 and 6 shipped a per-model capabilities plist (N90AP.plist etc.) that SpringBoard read to
    decide whether to hide apps without a provisioning profile. ios 7 dropped it: a 7.0.6 rootfs has
    no *.plist matching hw.model under SpringBoard.app. Aquila's own show_non_default_apps does the
    same edit_plist call and does not check the -1 it gets when the file is missing, so a missing
    file is treated as best effort here too. SBShowNonDefaultSystemApps in _springboard_prefs is the
    mechanism ios 7 actually relies on to unhide Cydia.
    """
    path = f"{SPRINGBOARD_CAPS_DIR}/{hw_model}.plist"
    if not system.exists(path):
        return

    def action(table: dict[str, object]) -> None:
        caps = table.get("capabilities")
        if not isinstance(caps, dict):
            caps = {}
            table["capabilities"] = caps
        caps["hide-non-default-apps"] = False

    _edit_plist(system, path, action, ROOT_ID, ROOT_ID)


def _springboard_prefs(data: VolumeBuilder) -> None:
    """sets SBShowNonDefaultSystemApps to true so cydia's icon appears."""
    def action(table: dict[str, object]) -> None:
        table["SBShowNonDefaultSystemApps"] = True

    _ensure_dirs(data, posixpath.dirname(SPRINGBOARD_PREFS_IN_DATA), 0o755, MOBILE_ID, MOBILE_ID)
    _edit_plist(data, SPRINGBOARD_PREFS_IN_DATA, action, MOBILE_ID, MOBILE_ID)


def _drop_installation_cache(data: VolumeBuilder) -> None:
    """empties com.apple.mobile.installation.plist so springboard rescans /Applications and picks
    up cydia at first boot. VolumeBuilder has no remove() yet, so the plist is replaced with an
    empty dict (springboard treats an empty table as "no apps known" and rebuilds). the launch-
    services .csstore cache is left alone; if springboard shows stale icons on the first build,
    we add a remove() method to VolumeBuilder and delete that too."""
    if data.exists(MOBILE_INSTALL_CACHE):
        data.replace_file(MOBILE_INSTALL_CACHE, plistlib.dumps({}, fmt=plistlib.FMT_XML),
                          0o644, MOBILE_ID, MOBILE_ID)


def _install_boot_job(system: VolumeBuilder) -> None:
    """writes the boot script and its plist in /System/Library/LaunchDaemons so launchd picks it up
    at boot, and it in turn loads /Library/LaunchDaemons and runs /etc/rc.d."""
    _ensure_file(system, BOOT_SCRIPT, BOOT_SCRIPT_BODY, 0o755)
    body = plistlib.dumps({
        "Label": BOOT_JOB_LABEL,
        "ProgramArguments": [BOOT_SCRIPT],
        "RunAtLoad": True,
        "KeepAlive": False,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
    }, fmt=plistlib.FMT_XML, sort_keys=True)
    _ensure_file(system, BOOT_JOB_PLIST, body, 0o644)


def apply_aquila(payload: AquilaPayload, system: VolumeBuilder, data: VolumeBuilder,
                 hw_model: str) -> OverlayStats:
    """the whole offline install for ios 7: bootstrap, truststore, cydia source,
    springboard markers, first-boot job. no untether, no substrate, no ssh."""
    try:
        ids = IdMap(parse_ids(system.read(PASSWD_PATH).decode("utf-8")),
                    parse_ids(system.read(GROUP_PATH).decode("utf-8")))
    except (HfsWriteError, UnicodeDecodeError) as exc:
        raise JailbreakError(f"cannot read the system's user and group files: {exc}") from exc
    stats = OverlayStats()
    try:
        for name in AQUILA_TARS:
            result = overlay_tar(payload.resources / name, system, data, ids)
            stats.added += result.added
            stats.replaced += result.replaced
            stats.kept_dirs += result.kept_dirs

        system.replace_file(FSTAB_PATH, edit_fstab(system.read(FSTAB_PATH).decode("utf-8")).encode("utf-8"))
        system.replace_file(SERVICES_PLIST, add_afc2(system.read(SERVICES_PLIST)))

        _ensure_file(system, AQUILA_SOURCE_PATH, AQUILA_SOURCE_TEXT.encode(), 0o644)
        _ensure_file(system, AQUILA_MARKER, b"", 0o644)
        _ensure_file(system, NO_STASH_MARKER, b"", 0o644)

        _springboard_caps(system, hw_model)
        _install_boot_job(system)
        _springboard_prefs(data)
        _drop_installation_cache(data)
    except (HfsWriteError, UnicodeDecodeError) as exc:
        raise JailbreakError(str(exc)) from exc
    return stats
