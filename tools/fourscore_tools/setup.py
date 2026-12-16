"""build a bootable phone from user supplied firmware in one command.

the pipeline is the same five commands used during development (extract,
rootfs-extract, kernel-patch, kernel-prep, nand-build). each step is kept as the
argv of its subcommand, so the recipe reads like the documented commands and
stays checked against the real parser. nothing apple or third party ships with
the project: the user brings the ipsw, its published keys and, for cydia, the
g1lbertJB payload.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from . import jailbreak, keys, location, paths

IPSW_NAME = "iPhone3,1_5.1.1_9B208_Restore.ipsw"
IPSW_SHA1 = "1209f57051f675d0328c08a894b073589f9eeb20"
# the images the pipeline decrypts; the key file may hold more, which are ignored
REQUIRED_KEY_IMAGES = ("Kernelcache", "DeviceTree", "AppleLogo", "RootFS")
# activation skips the albert server check, which the emulated phone can never reach
LOCKDOWND_PATCH = "/usr/libexec/lockdownd:b956:3ff471af:00bf00bf"
# without the push certificate that activation hands out, springboard answers every push registration of the
# frontmost app with a "connect to itunes" alert; games that register on each activation then loop on it. the
# branch after the push connection's hasidentity check (vm 0xe49aa) is made unconditional, so registration goes on
SPRINGBOARD_PUSH_PATCH = "/System/Library/CoreServices/SpringBoard.app/SpringBoard:e39aa:5dd1:5de0"
# the whole data partition, so the phone shows its full 16 GB capacity
DATA_SIZE_GIB = "11.96875"
# 15 GiB nand image plus the decrypted rootfs and the rebuilt system volume in the work dir
MIN_FREE_BYTES = 20 << 30
KERNEL_NAME = "kernelcache.release.n90.macho"
DEVICETREE_NAME = "DeviceTree.n90ap.img3.dec"
LOGO_NAME = "applelogo@2x.s5l8930x.img3.dec"
PARTIAL_SUFFIX = ".partial"
# the guest helper that gives the phone the location chosen on the host (tools/guestlocation); it is
# committed prebuilt, so setup needs no ios toolchain. it runs at every boot from the reused sharktrace job
LOCATION_HELPER = Path(__file__).resolve().parents[1] / "guestlocation" / "fslocate"
LOCATION_HELPER_GUEST = "/var/root/fslocate"
_HASH_CHUNK = 8 << 20

# runs one subcommand argv and returns its exit status
RunCommand = Callable[[list[str]], int]
Log = Callable[[str], None]
# step number, step count, title
OnStep = Callable[[int, int, str], None]


class SetupError(Exception):
    """raised when the inputs are unusable or a pipeline step fails."""


@dataclass(frozen=True)
class SetupInputs:
    ipsw: Path
    keys: Path
    # the folder holding common/Cydia.tar and debs/, or None for a stock phone
    payload: Path | None
    ipsw_sha1: str
    # the location the phone reports from its first boot; None reports none
    location: location.Location | None = None
    # False leaves an earlier location choice as it was
    set_location: bool = False


@dataclass(frozen=True)
class Step:
    title: str
    argv: list[str]


def _print(message: str) -> None:
    print(message, flush=True)


def sha1_file(path: Path, progress: Callable[[int, int], None] | None = None) -> str:
    digest = hashlib.sha1()
    total = path.stat().st_size
    done = 0
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            digest.update(chunk)
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    return digest.hexdigest()


def resolve_payload(path: Path) -> Path:
    """accepts a g1lbertJB checkout or its payload folder and returns the payload folder."""
    candidates = [path, path / "payload"]
    for candidate in candidates:
        if (candidate / jailbreak.CYDIA_TAR).is_file():
            try:
                jailbreak.Payload.from_dir(candidate)
            except jailbreak.JailbreakError as exc:
                raise SetupError(str(exc)) from exc
            return candidate
    raise SetupError(f"{path} is not a g1lbertJB checkout: no {jailbreak.CYDIA_TAR} in it or in its payload folder")


def _existing_parent(path: Path) -> Path:
    """the nearest folder that exists, so free space can be measured before the data home is created."""
    path = path.absolute()
    while not path.exists():
        path = path.parent
    return path


def outputs(home: Path) -> tuple[Path, Path]:
    return home / paths.BUNDLE_NAME, home / paths.BASE_IMAGE_NAME


def check_existing(home: Path, force: bool) -> None:
    if not force:
        present = [str(p) for p in outputs(home) if p.exists()]
        if present:
            raise SetupError(f"a phone is already built ({', '.join(present)}); pass --force to rebuild it")


def check_keys(keys_path: Path) -> None:
    if not keys_path.is_file():
        raise SetupError(f"key file {keys_path} not found")
    try:
        keydb = keys.load(keys_path)
    except (keys.KeyDatabaseError, json.JSONDecodeError, KeyError, UnicodeDecodeError, AttributeError,
            TypeError, ValueError) as exc:
        raise SetupError(f"key file {keys_path} is not a usable key list: {exc}") from exc
    have = {k.image for k in keydb.values()}
    missing = [name for name in REQUIRED_KEY_IMAGES if name not in have]
    if missing:
        raise SetupError(f"key file {keys_path} has no entry for {', '.join(missing)}")


def check_helper(helper: Path = LOCATION_HELPER) -> None:
    if not helper.is_file():
        raise SetupError(f"the location helper {helper} is missing from this checkout (tools/guestlocation/build.sh "
                         "builds it)")
    # nand-build's --data-file splits its argument at colons
    if ":" in str(helper):
        raise SetupError(f"the checkout path {helper.parents[2]} must not contain a colon")


def check_space(home: Path, free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free) -> None:
    where = _existing_parent(home)
    free = free_bytes(where)
    if free < MIN_FREE_BYTES:
        raise SetupError(f"setup needs {MIN_FREE_BYTES >> 30} GiB free under {where}, only {free >> 30} GiB are free")


def check_ipsw(ipsw: Path, progress: Callable[[int, int], None] | None = None) -> str:
    """returns the sha1 after confirming it is the one supported firmware."""
    if not ipsw.is_file():
        raise SetupError(f"ipsw {ipsw} not found")
    digest = sha1_file(ipsw, progress)
    if digest != IPSW_SHA1:
        raise SetupError(f"{ipsw} is not the {IPSW_NAME} this emulator needs (sha1 {digest}, expected {IPSW_SHA1})")
    return digest


def check_inputs(ipsw: Path, keys_path: Path, payload: Path | None, home: Path, force: bool = False,
                 free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
                 progress: Callable[[int, int], None] | None = None) -> SetupInputs:
    """validates everything before a byte is written; the slow ipsw hash goes last."""
    check_existing(home, force)
    check_helper()
    if not ipsw.is_file():
        raise SetupError(f"ipsw {ipsw} not found")
    check_keys(keys_path)
    resolved = resolve_payload(payload) if payload is not None else None
    check_space(home, free_bytes)
    digest = check_ipsw(ipsw, progress)
    return SetupInputs(ipsw, keys_path, resolved, digest)


def recipe(inputs: SetupInputs, work: Path, bundle_out: Path, nand_out: Path,
           extra_nand_args: Sequence[str] = ()) -> list[Step]:
    """the subcommands that turn the ipsw into a boot bundle and a base nand image."""
    decrypted = work / "decrypted"
    rootfs_dir = work / "rootfs"
    kernel = work / "kernel.macho"
    nand = ["nand-build", "--rootfs", str(rootfs_dir / "rootfs.hfs"), "--data-size", DATA_SIZE_GIB,
            "--patch-file", LOCKDOWND_PATCH, "--patch-file", SPRINGBOARD_PUSH_PATCH,
            "--data-file", f"{LOCATION_HELPER}:{LOCATION_HELPER_GUEST}:755", "--boot-job", LOCATION_HELPER_GUEST]
    if inputs.payload is not None:
        nand += ["--jailbreak", str(inputs.payload)]
    nand += [*extra_nand_args, "--out", str(nand_out)]
    patch_args = ["--scheme-match-category", "--disable-idle-sleep", "--vxd-decoder-context"]
    if inputs.payload is not None:
        patch_args.append("--sandbox-allow-all")
    return [
        Step("decrypting firmware images",
             ["extract", "--ipsw", str(inputs.ipsw), "--keys", str(inputs.keys), "--out", str(decrypted)]),
        Step("decrypting the root filesystem",
             ["rootfs-extract", "--ipsw", str(inputs.ipsw), "--keys", str(inputs.keys), "--out", str(rootfs_dir)]),
        # a private match category lets the partition scheme start beside the ftl, and the
        # idle sleep path has no wake source in the emulator; the video decoder needs the
        # kernel's decoder object to find the stream's parameter sets
        Step("patching the kernel",
             ["kernel-patch", *patch_args,
              "--kernel", str(decrypted / KERNEL_NAME), "--out", str(kernel)]),
        Step("building the boot bundle",
             ["kernel-prep", "--kernel", str(kernel), "--devicetree", str(decrypted / DEVICETREE_NAME),
              "--logo", str(decrypted / LOGO_NAME), "--out", str(bundle_out)]),
        Step("building the phone's flash" + (" with the jailbreak" if inputs.payload else ""), nand),
    ]


def _partial(path: Path) -> Path:
    return path.with_name(path.name + PARTIAL_SUFFIX)


def run_setup(inputs: SetupInputs, home: Path, run_command: RunCommand, keep_work: bool = False,
              extra_nand_args: Sequence[str] = (), log: Log = _print,
              on_step: OnStep | None = None) -> tuple[Path, Path]:
    """runs the recipe into home and returns the bundle and base image paths.

    outputs are written as .partial files and renamed only after every step passed, so an
    interrupted setup never leaves something run would mistake for a working phone."""
    home.mkdir(parents=True, exist_ok=True)
    bundle, base = outputs(home)
    partials = [_partial(bundle), _partial(base)]
    for p in partials:
        p.unlink(missing_ok=True)
    work = Path(tempfile.mkdtemp(prefix="setup-work-", dir=home))
    succeeded = False
    try:
        steps = recipe(inputs, work, partials[0], partials[1], extra_nand_args)
        for n, step in enumerate(steps, 1):
            if on_step is not None:
                on_step(n, len(steps), step.title)
            else:
                log(f"[{n}/{len(steps)}] {step.title}")
            try:
                status = run_command(step.argv)
            except Exception as exc:
                raise SetupError(f"{step.title} failed: {exc}") from exc
            if status != 0:
                raise SetupError(f"{step.title} failed (its output explains why); "
                                 "a wrong key file is the usual cause")
        os.replace(partials[0], bundle)
        os.replace(partials[1], base)
        record = {
            "ipsw_sha1": inputs.ipsw_sha1,
            "jailbreak": inputs.payload is not None,
            "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        }
        (home / paths.SETUP_RECORD_NAME).write_text(json.dumps(record, indent=1) + "\n")
        if inputs.set_location:
            if inputs.location is not None:
                location.save(home, inputs.location)
            else:
                location.clear(home)
        succeeded = True
    finally:
        for p in partials:
            p.unlink(missing_ok=True)
        if keep_work:
            log(f"kept the work files in {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
        if not succeeded and not keep_work:
            # the data home was empty before a first setup; leave nothing behind but saved state
            try:
                home.rmdir()
            except OSError:
                pass
    return bundle, base


def _hash_progress() -> Callable[[int, int], None]:
    """prints the ipsw hash progress on one line, once per percent."""
    shown = [-1]

    def report(done: int, total: int) -> None:
        pct = done * 100 // max(total, 1)
        if pct != shown[0]:
            shown[0] = pct
            print(f"\rchecking the ipsw: {pct}%", end="", file=sys.stderr, flush=True)
    return report


def location_from_args(args: argparse.Namespace) -> tuple[location.Location | None, bool]:
    """the location the setup flags ask for, and whether they ask for one at all."""
    if args.no_location:
        return None, True
    if args.location_here:
        print("asking this computer's location service (geoclue); your desktop may ask you to allow it", file=sys.stderr)
        return location.from_geoclue(), True
    if args.location is not None:
        return location.parse(args.location), True
    return None, False


def cmd_setup(args: argparse.Namespace, run_command: RunCommand,
              start_phone: Callable[[], int] | None = None) -> int:
    """builds from flags, or opens the setup window when the flags leave the files out."""
    home = paths.data_home()
    if args.ipsw is None or args.keys is None:
        return _cmd_setup_window(args, home, start_phone)
    try:
        chosen, set_location = location_from_args(args)
        inputs = check_inputs(args.ipsw, args.keys, args.jailbreak, home, force=args.force,
                              progress=_hash_progress())
        inputs = dataclasses.replace(inputs, location=chosen, set_location=set_location)
        print(file=sys.stderr)
        run_setup(inputs, home, run_command, keep_work=args.keep_work)
    except (SetupError, location.LocationError) as exc:
        print(f"\nerror: {exc}", file=sys.stderr)
        return 1
    print(f"\nthe phone is ready in {home}")
    chosen_now = None
    try:
        chosen_now = location.load(home)
    except location.LocationError:
        pass
    print(f"it reports {chosen_now.describe()} as its location; change it with ./fourscore location" if chosen_now
          else "it reports no location; give it one with ./fourscore location")
    state_image = home / paths.STATE_DIR_NAME / "nand.img"
    if state_image.exists():
        print(f"your existing phone ({state_image}) was kept; ./fourscore --reset erases it and starts "
              "again from the new build")
    print("start it with ./fourscore, or add it to the app menu with ./fourscore install-launcher")
    return 0


def _cmd_setup_window(args: argparse.Namespace, home: Path, start_phone: Callable[[], int] | None) -> int:
    from . import setup_gui

    try:
        outcome = setup_gui.open_setup(home, args.ipsw, args.keys, args.jailbreak, start_after=False)
    except setup_gui.GuiUnavailable as exc:
        print(f"error: {exc}; without a window, pass the files as flags:\n"
              f"  ./fourscore setup --ipsw {IPSW_NAME} --keys keys.json [--jailbreak g1lbertJB]",
              file=sys.stderr)
        return 2
    if outcome is setup_gui.Outcome.START and start_phone is not None:
        return start_phone()
    if outcome is setup_gui.Outcome.CLOSED:
        print("setup closed, nothing was built")
    return 0
