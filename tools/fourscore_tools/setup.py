"""build a bootable phone from user supplied firmware in one command.

the pipeline is the same five commands used during development (extract,
rootfs-extract, kernel-patch, kernel-prep, nand-build). each step is kept as the
argv of its subcommand, so the recipe reads like the documented commands and
stays checked against the real parser. nothing apple or third party ships with
the project: the user brings the ipsw, its published keys and, for cydia, a
jailbreak payload (g1lbertJB for ios 5 phones, Aquila for ios 7 phones).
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
from .devices import DEFAULT_PHONE, DEVICES, Device

# the images the pipeline decrypts; the key file may hold more, which are ignored
REQUIRED_KEY_IMAGES = ("Kernelcache", "DeviceTree", "AppleLogo", "RootFS")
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
    # the payload folder the device's jailbreak source needs, or None for a stock phone
    payload: Path | None
    ipsw_sha1: str
    # the location the phone reports from its first boot; None reports none
    location: location.Location | None = None
    # False leaves an earlier location choice as it was
    set_location: bool = False
    # the phone to build, by its name in DEVICES
    phone: str = DEFAULT_PHONE

    @property
    def device(self) -> Device:
        return DEVICES[self.phone]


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


def check_jailbreak(phone: str) -> None:
    if not DEVICES[phone].jailbreak:
        raise SetupError(f"the {DEVICES[phone].name} has no offline jailbreak")


def resolve_payload(path: Path, phone: str = DEFAULT_PHONE) -> Path:
    """accepts a jailbreak source checkout or its payload folder and returns the payload folder.

    g1lbertJB ships its payload in payload/ (Cydia.tar + debs/); Aquila ships it in resources/
    (bootstrap.tar and truststore.tar). the returned path is what cli.py's
    _make_payload calls .from_dir on for the same phone."""
    device = DEVICES[phone]
    source = device.jailbreak_source
    if source is None:
        raise SetupError(f"the {device.name} has no offline jailbreak")
    if source.kind == "aquila":
        try:
            return jailbreak.AquilaPayload.from_dir(path).resources
        except jailbreak.JailbreakError as exc:
            raise SetupError(str(exc)) from exc
    if source.kind == "g1lbertjb":
        candidates = [path, path / "payload"]
        for candidate in candidates:
            if (candidate / jailbreak.CYDIA_TAR).is_file():
                try:
                    jailbreak.Payload.from_dir(candidate)
                except jailbreak.JailbreakError as exc:
                    raise SetupError(str(exc)) from exc
                return candidate
        raise SetupError(f"{path} is not a g1lbertJB checkout: no {jailbreak.CYDIA_TAR} in it or in its payload folder")
    raise SetupError(f"unknown jailbreak source {source.kind!r}")


def _existing_parent(path: Path) -> Path:
    """the nearest folder that exists, so free space can be measured before the data home is created."""
    path = path.absolute()
    while not path.exists():
        path = path.parent
    return path


def outputs(home: Path, phone: str = DEFAULT_PHONE) -> tuple[Path, Path]:
    return paths.bundle_path(phone, home), paths.base_image_path(phone, home)


def check_existing(home: Path, force: bool, phone: str = DEFAULT_PHONE) -> None:
    if not force:
        present = [str(p) for p in outputs(home, phone) if p.exists()]
        if present:
            raise SetupError(f"a phone is already built ({', '.join(present)}); pass --force to rebuild it")


def check_keys(keys_path: Path, phone: str = DEFAULT_PHONE) -> None:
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
    # every phone's list has the same images, so only the kernel's file name says whose keys these are
    if DEVICES[phone].firmware.kernelcache_name not in keydb:
        raise SetupError("Selected keys do not match this device.")


def check_helper(helper: Path = LOCATION_HELPER) -> None:
    if not helper.is_file():
        raise SetupError(f"the location helper {helper} is missing from this checkout (tools/guestlocation/build.sh "
                         "builds it)")
    # nand-build's --data-file splits its argument at colons
    if ":" in str(helper):
        raise SetupError(f"the checkout path {helper.parents[2]} must not contain a colon")


def min_free_bytes(phone: str = DEFAULT_PHONE) -> int:
    return DEVICES[phone].setup_free_gib << 30


def check_space(home: Path, free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
                phone: str = DEFAULT_PHONE) -> None:
    needed = min_free_bytes(phone)
    where = _existing_parent(home)
    free = free_bytes(where)
    if free < needed:
        raise SetupError(f"setup needs {needed >> 30} GiB free under {where}, only {free >> 30} GiB are free")


def check_ipsw(ipsw: Path, progress: Callable[[int, int], None] | None = None, phone: str = DEFAULT_PHONE) -> str:
    """returns the sha1 after confirming it is the phone's one supported firmware."""
    if not ipsw.is_file():
        raise SetupError(f"ipsw {ipsw} not found")
    digest = sha1_file(ipsw, progress)
    firmware = DEVICES[phone].firmware
    if digest != firmware.ipsw_sha1:
        raise SetupError(f"{ipsw} is not the {firmware.ipsw_name} this emulator needs "
                         f"(sha1 {digest}, expected {firmware.ipsw_sha1})")
    return digest


def check_inputs(ipsw: Path, keys_path: Path, payload: Path | None, home: Path, force: bool = False,
                 free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
                 progress: Callable[[int, int], None] | None = None, phone: str = DEFAULT_PHONE) -> SetupInputs:
    """validates everything before a byte is written; the slow ipsw hash goes last."""
    if payload is not None:
        check_jailbreak(phone)
    check_existing(home, force, phone)
    check_helper()
    if not ipsw.is_file():
        raise SetupError(f"ipsw {ipsw} not found")
    check_keys(keys_path, phone)
    resolved = resolve_payload(payload, phone) if payload is not None else None
    check_space(home, free_bytes, phone)
    digest = check_ipsw(ipsw, progress, phone)
    return SetupInputs(ipsw, keys_path, resolved, digest, phone=phone)


def recipe(inputs: SetupInputs, work: Path, bundle_out: Path, nand_out: Path,
           extra_nand_args: Sequence[str] = ()) -> list[Step]:
    """the subcommands that turn the ipsw into a boot bundle and a base nand image."""
    decrypted = work / "decrypted"
    rootfs_dir = work / "rootfs"
    kernel = work / "kernel.macho"
    device = inputs.device
    size = [] if device.data_size_gib is None else ["--data-size", device.data_size_gib]
    nand = ["nand-build", "--device", inputs.phone, "--rootfs", str(rootfs_dir / "rootfs.hfs"), *size,
            *(arg for patch in device.file_patches for arg in ("--patch-file", patch)),
            *(arg for job in device.job_programs for arg in ("--job-program", job)),
            *(arg for daemon in device.disabled_daemons for arg in ("--disable-daemon", daemon)),
            *(arg for row in device.removed_settings for arg in ("--remove-setting", row)),
            "--data-file", f"{LOCATION_HELPER}:{LOCATION_HELPER_GUEST}:755", "--boot-job", LOCATION_HELPER_GUEST]
    if inputs.payload is not None:
        nand += ["--jailbreak", str(inputs.payload)]
    nand += [*extra_nand_args, "--out", str(nand_out)]
    patch_args = list(device.kernel_patches)
    if inputs.payload is not None:
        patch_args += device.jailbreak_kernel_patches
    return [
        Step("decrypting firmware images",
             ["extract", "--ipsw", str(inputs.ipsw), "--keys", str(inputs.keys), "--out", str(decrypted)]),
        Step("decrypting the root filesystem",
             ["rootfs-extract", "--ipsw", str(inputs.ipsw), "--keys", str(inputs.keys), "--out", str(rootfs_dir)]),
        Step("patching the kernel",
             ["kernel-patch", *patch_args,
              "--kernel", str(decrypted / device.firmware.kernel_name), "--out", str(kernel)]),
        Step("building the boot bundle",
             ["kernel-prep", "--device", inputs.phone, "--kernel", str(kernel),
              "--devicetree", str(decrypted / device.firmware.devicetree_name),
              "--logo", str(decrypted / device.firmware.logo_name), "--out", str(bundle_out)]),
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
    phone_home = paths.phone_home(inputs.phone, home)
    phone_home.mkdir(parents=True, exist_ok=True)
    bundle, base = outputs(home, inputs.phone)
    partials = [_partial(bundle), _partial(base)]
    for p in partials:
        p.unlink(missing_ok=True)
    work = Path(tempfile.mkdtemp(prefix="setup-work-", dir=phone_home))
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
        paths.setup_record_path(inputs.phone, home).write_text(json.dumps(record, indent=1) + "\n")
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
            # the folders were empty before a first setup; leave nothing behind but saved state
            for folder in dict.fromkeys((phone_home, home)):
                try:
                    folder.rmdir()
                except OSError:
                    break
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


def _run_flags(phone: str) -> str:
    """what ./fourscore needs to start this phone when the saved options do not name it."""
    return "" if phone == DEFAULT_PHONE else f" --phone {phone}"


def cmd_setup(args: argparse.Namespace, run_command: RunCommand,
              start_phone: Callable[[], int] | None = None) -> int:
    """builds from flags, or opens the setup window when the flags leave the files out."""
    home = paths.data_home()
    if args.phone is not None and args.jailbreak is not None:
        check_jailbreak(args.phone)
    if args.ipsw is None or args.keys is None:
        return _cmd_setup_window(args, home, start_phone)
    phone = args.phone or DEFAULT_PHONE
    try:
        chosen, set_location = location_from_args(args)
        inputs = check_inputs(args.ipsw, args.keys, args.jailbreak, home, force=args.force,
                              progress=_hash_progress(), phone=phone)
        inputs = dataclasses.replace(inputs, location=chosen, set_location=set_location)
        print(file=sys.stderr)
        run_setup(inputs, home, run_command, keep_work=args.keep_work)
    except (SetupError, location.LocationError) as exc:
        print(f"\nerror: {exc}", file=sys.stderr)
        return 1
    print(f"\nthe phone is ready in {paths.phone_home(phone, home)}")
    chosen_now = None
    try:
        chosen_now = location.load(home)
    except location.LocationError:
        pass
    print(f"it reports {chosen_now.describe()} as its location; change it with ./fourscore location" if chosen_now
          else "it reports no location; give it one with ./fourscore location")
    state_image = paths.state_dir(phone, home) / "nand.img"
    if state_image.exists():
        print(f"your existing phone ({state_image}) was kept; ./fourscore{_run_flags(phone)} --reset erases it "
              "and starts again from the new build")
    print(f"start it with ./fourscore{_run_flags(phone)}, or add it to the app menu with ./fourscore install-launcher")
    return 0


def _cmd_setup_window(args: argparse.Namespace, home: Path, start_phone: Callable[[], int] | None) -> int:
    from . import setup_gui

    try:
        outcome = setup_gui.open_setup(home, args.ipsw, args.keys, args.jailbreak, start_after=False,
                                       phone=args.phone)
    except setup_gui.GuiUnavailable as exc:
        phone = args.phone or DEFAULT_PHONE
        source = DEVICES[phone].jailbreak_source
        jailbreak_flag = f" [--jailbreak {source.name}]" if source else ""
        print(f"error: {exc}; without a window, pass the files as flags:\n"
              f"  ./fourscore setup{_run_flags(phone)} --ipsw {DEVICES[phone].firmware.ipsw_name} "
              f"--keys keys.json{jailbreak_flag}",
              file=sys.stderr)
        return 2
    if outcome is setup_gui.Outcome.START and start_phone is not None:
        return start_phone()
    if outcome is setup_gui.Outcome.CLOSED:
        print("setup closed, nothing was built")
    return 0
