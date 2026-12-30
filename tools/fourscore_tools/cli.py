"""command line entry point for fourscore firmware tooling."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from . import (bootlogo, codesign, desktop, devicetree, devprefs, dyldcache, gdbtrace, hfsplus, hfsplus_patch, hfsplus_writer, img3, ioreg, jailbreak, kernelboot, kcalls, kernelpatch,
               kernelps, kernelstack, keybag, keys, launch, launchprefs, location, lwvm, remote, lzss, macho, nandcrypto, nandimg, paths, pds, ppnimg, ramdisk, rootfs, setup, sftl, sgxdraw, sgxdump, sgxprog, sgxregress, userspace,
               usse, vsvfl, yaftl)
from .devices import DEFAULT_PHONE, DEVICES, IPHONE4


def _ipsw_members(zf: zipfile.ZipFile) -> dict[str, str]:
    """maps bare filenames to archive paths so keys can name files without their folder."""
    return {PurePosixPath(n).name: n for n in zf.namelist() if not n.endswith("/")}


def _process_devicetree(payload: bytes, out: Path) -> None:
    root = devicetree.parse(payload)
    (out / "devicetree.json").write_text(json.dumps(devicetree.to_json(root), indent=1))
    (out / "peripheral-map.md").write_text(devicetree.peripheral_map_markdown(root))
    print(f"  devicetree: {sum(1 for _ in root.walk())} nodes, {len(devicetree.peripherals(root))} with reg")


def _process_kernelcache(payload: bytes, out: Path, name: str) -> None:
    raw = lzss.decompress(payload)
    (out / f"{name}.macho").write_bytes(raw)
    kc = macho.MachO.parse(raw)
    for seg in kc.segments:
        print(f"  segment {seg.name:<18} vm 0x{seg.vmaddr:08x} size 0x{seg.vmsize:x}")
    kexts = kc.prelinked_kexts()
    (out / "kexts.txt").write_text("".join(f"{k.bundle_id} {k.version}\n" for k in kexts))
    print(f"  kernelcache: {len(raw)} bytes, {len(kexts)} prelinked kexts")


def cmd_extract(args: argparse.Namespace) -> int:
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    keydb = keys.load(args.keys)
    kbag_table: dict[str, dict[str, str]] = {}
    failures = 0
    with zipfile.ZipFile(args.ipsw) as zf:
        members = _ipsw_members(zf)
        for filename, fk in sorted(keydb.items()):
            if not fk.is_img3 or fk.iv is None:
                print(f"skip {filename}: not an img3 key (rootfs vfdecrypt key)")
                continue
            member = members.get(filename)
            if member is None:
                print(f"skip {filename}: not present in ipsw")
                continue
            container = img3.Img3.parse(zf.read(member))
            payload = img3.decrypt_payload(container, fk.iv, fk.key)
            kbag = container.production_kbag
            if kbag is not None:
                kbag_table[kbag.wrapped_hex] = {"image": fk.image, "iv": fk.iv.hex(), "key": fk.key.hex()}
            (out / f"{filename}.dec").write_bytes(payload)
            print(f"{fk.image}: {container.ident} {len(payload)} bytes")
            try:
                if fk.image == "DeviceTree":
                    _process_devicetree(payload, out)
                elif fk.image == "Kernelcache":
                    _process_kernelcache(payload, out, filename)
            except (devicetree.DeviceTreeError, lzss.LzssError, macho.MachOError) as exc:
                # a parse failure right after decryption almost always means a wrong key
                print(f"  error: {exc}", file=sys.stderr)
                failures += 1
    (out / "gid_kbag_table.json").write_text(json.dumps(kbag_table, indent=1, sort_keys=True))
    print(f"wrote {len(kbag_table)} gid kbag entries to {out / 'gid_kbag_table.json'}")
    return 1 if failures else 0


def cmd_dt(args: argparse.Namespace) -> int:
    root = devicetree.parse(args.file.read_bytes())
    sys.stdout.write(devicetree.peripheral_map_markdown(root))
    return 0


def cmd_codesign(args: argparse.Namespace) -> int:
    entitlements: dict[str, object] = {name: True for name in args.entitlement}
    codesign.sign_file(args.file, args.identifier, entitlements)
    print(f"signed {args.file} as {args.identifier} with {len(entitlements)} entitlement(s)")
    return 0


def cmd_kexts(args: argparse.Namespace) -> int:
    for k in macho.MachO.parse(args.file.read_bytes()).prelinked_kexts():
        print(k.bundle_id, k.version)
    return 0


VAR_TEMPLATE = "/private/var"
GIB = 1 << 30


def _build_volumes(rootfs_path: Path, data_size: int, work: Path,
                         store: keybag.Keystore | None = None, keybagd_console: bool = False,
                         disable_autolock: bool = True,
                         springboard_env: dict[str, str] | None = None,
                         springboard_console: bool = False, springboard_root: bool = False,
                         disabled_daemons: list[str] | None = None,
                         job_programs: list[str] | None = None,
                         file_patches: list[str] | None = None,
                         configd_quiet: bool = False, data_files: list[str] | None = None,
                         boot_job: list[str] | None = None,
                         data_journal_bytes: int = hfsplus_writer.DEFAULT_JOURNAL_BYTES,
                         jailbreak_payload: jailbreak.Payload | jailbreak.AquilaPayload | None = None,
                         system_free_bytes: int = 0,
                         system_files: list[str] | None = None,
                         backboardd_env: dict[str, str] | None = None,
                         removed_settings: list[str] | None = None,
                         hw_model: str = "") -> tuple[Path, Path | None]:
    """patches a copy of the root filesystem and formats a data volume from its var template. returns both images.

    with a jailbreak payload the system volume is rebuilt from the patched copy (the stock one
    is full) with the bootstrap on top and system_free_bytes of room for later packages."""
    system = work / "system.hfs"
    shutil.copyfile(rootfs_path, system)
    hfsplus_patch.rewrite_fstab(str(system))
    for label in disabled_daemons or []:
        hfsplus_patch.disable_daemon(str(system), label)
    for spec in job_programs or []:
        label, argv = hfsplus_patch.parse_job_program(spec)
        hfsplus_patch.set_job_program(str(system), label, argv)
    for spec in removed_settings or []:
        page, item_id = hfsplus_patch.parse_setting(spec)
        hfsplus_patch.remove_setting(str(system), page, item_id)
    if configd_quiet:
        hfsplus_patch.patch_configd_quiet_without_wifi(str(system))
    for spec in file_patches or []:
        path, offset, old, new = hfsplus_patch.parse_file_patch(spec)
        hfsplus_patch.patch_file_bytes(str(system), path, offset, old, new)
    if springboard_env:
        hfsplus_patch.set_job_environment(str(system), hfsplus_patch.SPRINGBOARD_JOB_PATH, springboard_env)
    if backboardd_env:
        hfsplus_patch.set_job_environment(str(system), hfsplus_patch.daemon_job_path("com.apple.backboardd"),
                                          backboardd_env)
    if springboard_console:
        # springboard logs through NSLog to stderr, the uart console is the only log we can read
        hfsplus_patch.set_job_keys(str(system), hfsplus_patch.SPRINGBOARD_JOB_PATH,
                                   {"StandardErrorPath": "/dev/console", "StandardOutPath": "/dev/console"})
    if boot_job:
        hfsplus_patch.set_boot_job(str(system), boot_job)
    if springboard_root:
        # the console device is not writable by mobile, so logging needs the job to run as root
        hfsplus_patch.set_job_keys(str(system), hfsplus_patch.SPRINGBOARD_JOB_PATH, {"UserName": "root"})
    data_image: Path | None = None
    if system_files and jailbreak_payload is None:
        raise ValueError("--system-file needs --jailbreak (only the rebuilt system volume has room)")
    if jailbreak_payload is not None and not data_size:
        raise ValueError("the jailbreak needs the data volume (its packages live under /var)")
    if data_size:
        # journaled like the device's own data volume, so an emulator stop that skips the guest's
        # unmount is replayed at the next mount instead of leaving /var dirty and unmountable
        builder = hfsplus_writer.VolumeBuilder(data_size, journal_bytes=data_journal_bytes,
                                               block_bytes=hfsplus_writer.DEVICE_BLOCK_BYTES)
        with hfsplus.Volume(str(system)) as vol:
            hfsplus_writer.populate_from_template(builder, vol, VAR_TEMPLATE)
        if jailbreak_payload is not None:
            system = _build_jailbroken_system(system, work, builder, jailbreak_payload, system_free_bytes,
                                              system_files or [], hw_model)
        if store is not None:
            builder.add_dir("/keybags", 0o755, 0, 0)
            builder.add_file("/keybags/systembag.kb", store.systembag, 0o600, 0, 0)
        if keybagd_console:
            # keybagd logs only to this file, so point it at the uart console for bring up
            builder.add_symlink("/logs/keybagd.log", "/dev/console")
        if disable_autolock:
            path = devprefs.SPRINGBOARD_PREFS_PATH
            if builder.exists(path):
                builder.replace_file(path, devprefs.springboard_prefs(base=builder.read(path)), 0o600,
                                     devprefs.MOBILE_UID, devprefs.MOBILE_GID)
            else:
                builder.add_file(path, devprefs.springboard_prefs(), 0o600, devprefs.MOBILE_UID, devprefs.MOBILE_GID)
        for spec in data_files or []:
            host, guest, mode = parse_data_file(spec)
            builder.add_file(guest, host.read_bytes(), mode, 0, 0)
        data_image = work / "data.hfs"
        builder.build().write(data_image)
    return system, data_image


def _build_jailbroken_system(patched: Path, work: Path, data: hfsplus_writer.VolumeBuilder,
                             payload: jailbreak.Payload | jailbreak.AquilaPayload, free_bytes: int,
                             extra_files: list[str], hw_model: str) -> Path:
    """rebuilds the system volume from the patched copy with the bootstrap laid over both volumes."""
    with hfsplus.Volume(str(patched)) as vol:
        # journaled with the device's 8 KiB blocks like the stock root, so a writable root
        # survives an emulator stop that skips the guest's unmount
        system = hfsplus_writer.VolumeBuilder(1 << 30, vol.volume_name(),
                                              journal_bytes=hfsplus_writer.DEFAULT_JOURNAL_BYTES,
                                              block_bytes=hfsplus_writer.DEVICE_BLOCK_BYTES)
        copied = hfsplus_writer.copy_volume(system, vol)
    if isinstance(payload, jailbreak.AquilaPayload):
        stats = jailbreak.apply_aquila(payload, system, data, hw_model)
    else:
        stats = jailbreak.apply(payload, system, data)
    for spec in extra_files:
        host, guest, mode = parse_system_file(spec)
        if system.exists(guest):
            system.replace_file(guest, host.read_bytes(), mode, 0, 0)
        else:
            system.add_file(guest, host.read_bytes(), mode, 0, 0)
    block = system.block
    system.set_size(-(-(system.required_bytes() + free_bytes) // block) * block)
    out = work / "system-jailbroken.hfs"
    system.build().write(out)
    patched.unlink()
    print(f"jailbreak: {copied} system entries copied, bootstrap added {stats.added}, replaced {stats.replaced}; "
          f"system volume {system.size >> 20} MiB")
    return out


def parse_data_file(spec: str) -> tuple[Path, str, int]:
    """splits HOST:GUEST[:MODE] where GUEST is a path under /private/var and MODE is octal (default 644)."""
    parts = spec.split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(f"expected HOST:GUEST[:MODE], got {spec!r}")
    guest = parts[1]
    for prefix in ("/private/var/", "/var/"):
        if guest.startswith(prefix):
            guest = "/" + guest[len(prefix):]
            break
    else:
        raise ValueError(f"data volume files live under /var, got {parts[1]!r}")
    if ".." in guest.split("/"):
        raise ValueError(f"guest path must not climb out of /var: {parts[1]!r}")
    mode = int(parts[2], 8) if len(parts) == 3 else 0o644
    if not 0 <= mode <= 0o7777:
        raise ValueError(f"bad file mode {parts[2]!r}")
    return Path(parts[0]), guest, mode


def parse_system_file(spec: str) -> tuple[Path, str, int]:
    """splits HOST:GUEST[:MODE] where GUEST is an absolute system volume path outside /private/var."""
    parts = spec.split(":")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1].startswith("/"):
        raise ValueError(f"expected HOST:/GUEST[:MODE], got {spec!r}")
    guest = parts[1]
    if ".." in guest.split("/"):
        raise ValueError(f"guest path must not contain ..: {guest!r}")
    if guest == "/private/var" or guest.startswith("/private/var/") or guest.startswith(("/var/", "/etc/", "/tmp/")):
        raise ValueError(f"use the real path on the system volume (/private/etc, not /etc; /var is --data-file): {guest!r}")
    mode = int(parts[2], 8) if len(parts) == 3 else 0o644
    if not 0 <= mode <= 0o7777:
        raise ValueError(f"bad file mode {parts[2]!r}")
    return Path(parts[0]), guest, mode


def _parse_env(items: list[str]) -> dict[str, str]:
    """turns NAME=VALUE arguments into a table, rejecting anything without a name."""
    table: dict[str, str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise ValueError(f"expected NAME=VALUE, got {item!r}")
        table[name] = value
    return table


def _make_payload(args: argparse.Namespace) -> jailbreak.Payload | jailbreak.AquilaPayload | None:
    """loads the jailbreak payload for the chosen device, from the same --jailbreak directory.

    each device's JailbreakSource names which payload format its upstream ships: g1lbertJB's
    payload/ folder for the iPhone 4, an Aquila checkout (or its resources/ folder) for the
    iPhone 5. returning None when --jailbreak is not given is what makes a stock build."""
    if not args.jailbreak:
        return None
    source = DEVICES[args.device].jailbreak_source
    if source.kind == "aquila":
        return jailbreak.AquilaPayload.from_dir(args.jailbreak)
    if source.kind == "g1lbertjb":
        return jailbreak.Payload.from_dir(args.jailbreak)
    raise jailbreak.JailbreakError(f"unknown jailbreak source {source.kind!r}")


def _volumes_from_args(args: argparse.Namespace, data_size: int, work: Path,
                       store: keybag.Keystore | None) -> tuple[Path, Path | None]:
    return _build_volumes(args.rootfs, data_size, work, store, args.keybagd_console,
                          not args.allow_autolock, _parse_env(args.springboard_env), args.springboard_console,
                          args.springboard_root, args.disable_daemon, args.job_program, args.patch_file,
                          args.configd_quiet_without_wifi, args.data_file,
                          shlex.split(args.boot_job) if args.boot_job else None,
                          int(args.data_journal_mib) << 20,
                          _make_payload(args),
                          int(args.system_free_mib) << 20, args.system_file,
                          _parse_env(args.backboardd_env), args.remove_setting,
                          DEVICES[args.device].hw_model)


def _build_ppn_image(args: argparse.Namespace) -> int:
    """the iphone 5's flash: partition table, vfl, and an ftl holding both volumes."""
    if args.rootfs is None or args.payload or args.no_whitening:
        print("error: this phone's image takes --rootfs, and no --payload or --no-whitening",
              file=sys.stderr)
        return 1
    data_size = 0
    if not args.no_data_volume:
        # the data volume fills what the system volume and the partition limits leave of the 16 gb
        data_size = lwvm.data_partition_bytes(args.rootfs.stat().st_size)
        if args.data_size is not None:
            data_size = min(data_size, int(args.data_size * GIB))
    rng = keybag.seeded_rng(args.keystore_seed) if args.keystore_seed is not None else os.urandom
    # superblocks of an older image would be replayed over the new one, so the file starts empty
    args.out.unlink(missing_ok=True)
    with ppnimg.PpnImage(args.out, writable=True) as img, tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        ppnimg.write_partition_table(img, rng(ppnimg.SALT_BYTES))
        store: keybag.Keystore | None = None
        if data_size and not args.no_keybag:
            store = keybag.build_keystore(args.uid_selector, rng, DEVICES[args.device].keybag_version)
            ppnimg.write_effaceable_unit(img, store.effaceable_unit)
        sftl.write_vfl(img)
        system, data = _volumes_from_args(args, data_size, Path(tmp), store)
        # a jailbreak grows the system volume (bootstrap + free space), so a data_size computed from
        # the stock system no longer fits inside the partition budget. recompute from the rebuilt system.
        rebuilt_size = system.stat().st_size
        if args.rootfs is not None and rebuilt_size > args.rootfs.stat().st_size:
            new_data_size = lwvm.data_partition_bytes(rebuilt_size)
            if args.data_size is not None:
                new_data_size = min(new_data_size, int(args.data_size * GIB))
            if new_data_size < data_size:
                data_size = new_data_size
                system, data = _volumes_from_args(args, data_size, Path(tmp), store)
        source = lwvm.LwvmBlocks(system, data)
        try:
            used = sftl.write_ftl(img, source)
        finally:
            source.close()
    print(f"wrote {args.out}: {used} superblocks, data volume of {data_size} bytes on a {sftl.MEDIA_BYTES} byte disk")
    return 0


def cmd_nand_build(args: argparse.Namespace) -> int:
    if DEVICES[args.device].flash_format == "sftl":
        return _build_ppn_image(args)
    with nandimg.NandImage(args.out) as img, tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        nandimg.write_boot_area(img)
        store: keybag.Keystore | None = None
        if args.rootfs and not args.no_keybag and not args.no_data_volume:
            rng = keybag.seeded_rng(args.keystore_seed) if args.keystore_seed is not None else os.urandom
            store = keybag.build_keystore(args.uid_selector, rng)
            nandimg.write_effaceable_unit(img, store.effaceable_unit)
        writer = nandcrypto.FlashWriter(img, whitening=not args.no_whitening)
        vsvfl.write_vfl(writer)
        source: yaftl.LpnSource
        if args.rootfs:
            data_size = 0 if args.no_data_volume else int((1.0 if args.data_size is None else args.data_size) * GIB)
            system, data_image = _volumes_from_args(args, data_size, Path(tmp), store)
            source = lwvm.LwvmSource(system, system_chunks=lwvm.system_chunks_for(system.stat().st_size),
                                     data_image=data_image)
        else:
            payload = args.payload.read_bytes() if args.payload else b""
            source = yaftl.BytesSource(payload or bytes(nandimg.PAGE_BYTES))
        lay = yaftl.write_yaftl(writer, source)
        if isinstance(source, lwvm.LwvmSource):
            source.close()
        print(f"yaftl: {lay.pages} logical pages in {lay.user_blocks} user blocks")
    print(f"wrote boot area and vfl structures to {args.out}")
    return 0


def cmd_rootfs_extract(args: argparse.Namespace) -> int:
    """decrypts the root filesystem dmg of an ipsw and unpacks its hfs+ partition."""
    keydb = keys.load(args.keys)
    entry = next((k for k in keydb.values() if k.image == "RootFS"), None)
    if entry is None:
        print("error: key database has no RootFS entry", file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    dmg = args.out / "rootfs.dmg.dec"
    hfs = args.out / "rootfs.hfs"
    with zipfile.ZipFile(args.ipsw) as zf:
        member = _ipsw_members(zf).get(entry.filename)
        if member is None:
            print(f"error: {entry.filename} not present in ipsw", file=sys.stderr)
            return 1
        with zf.open(member) as src, dmg.open("wb") as out:
            plain = rootfs.vf_decrypt(src, out, entry.key)
    print(f"decrypted {plain} bytes to {dmg}")
    with dmg.open("rb") as src, hfs.open("wb") as out:
        size = rootfs.udif_extract(src, out)
    print(f"unpacked {size} bytes to {hfs}")
    return 0


def _mac_address(text: str) -> bytes:
    """parses aa:bb:cc:dd:ee:ff for argparse."""
    parts = text.split(":")
    try:
        raw = bytes(int(p, 16) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"bad mac address {text!r}") from exc
    if len(parts) != 6 or any(len(p) != 2 for p in parts):
        raise argparse.ArgumentTypeError(f"bad mac address {text!r}")
    return raw


def cmd_kernel_prep(args: argparse.Namespace) -> int:
    """writes the boot bundle the emulator loads to start the kernel without iboot."""
    device = DEVICES[args.device]
    kernel = macho.MachO.parse(args.kernel.read_bytes())
    tree = devicetree.parse(args.devicetree.read_bytes())
    logo = None
    if args.logo is not None:
        image = bootlogo.parse_ibootim(args.logo.read_bytes())
        logo = bootlogo.render_framebuffer(image, device.panel.width, device.panel.height)
    unknown = [path for path in args.keep_node if path not in device.absent_hardware]
    if unknown:
        print(f"error: --keep-node takes one of {', '.join(device.absent_hardware)}, not {', '.join(unknown)}",
              file=sys.stderr)
        return 1
    drop = () if args.keep_all_hardware else tuple(p for p in device.absent_hardware if p not in args.keep_node)
    ramdisk_image = None if args.ramdisk is None else args.ramdisk.read_bytes()
    bootargs = args.bootargs
    if bootargs is None:
        bootargs = kernelboot.DEFAULT_COMMAND_LINE if ramdisk_image is None else kernelboot.RAMDISK_COMMAND_LINE
    cfg = kernelboot.BootConfig(device=device, command_line=bootargs, ramdisk=ramdisk_image, ecid=args.ecid, serial_number=args.serial,
                                wifi_mac=args.wifi_mac, pointers_virtual=not args.physical_dt_pointer, video=not args.no_video, logo=logo,
                                drop_nodes=drop, random_seed=secrets.token_bytes(kernelboot.RANDOM_SEED_BYTES))
    bundle = kernelboot.build_bundle(kernel, tree, cfg)
    args.out.write_bytes(bundle.serialize())
    print(f"entry 0x{bundle.entry:08x} r0 0x{bundle.r0:08x}, {len(bundle.segments)} segments, wrote {args.out}")
    return 0


def cmd_ramdisk_build(args: argparse.Namespace) -> int:
    """writes the trimmed system volume that kernel-prep --ramdisk puts in memory."""
    device = DEVICES[args.device]
    with hfsplus.Volume(str(args.rootfs)) as vol:
        image = ramdisk.build(vol, device, args.free_mib * ramdisk.MIB)
    image.write(args.out)
    print(f"{image.size // ramdisk.MIB} MiB volume, wrote {args.out}")
    return 0


def cmd_kernel_patch(args: argparse.Namespace) -> int:
    """applies the selected static kernelcache patches and writes the patched mach-o."""
    kernel = args.kernel.read_bytes()
    applied: list[str] = []
    if args.scheme_match_category:
        kernel = kernelpatch.patch_scheme_match_category(kernel)
        applied.append("scheme-match-category")
    if args.disable_idle_sleep:
        kernel = kernelpatch.patch_disable_idle_sleep(kernel)
        applied.append("disable-idle-sleep")
    if args.sandbox_allow_all:
        kernel = kernelpatch.patch_sandbox_allow_all(kernel)
        applied.append("sandbox-allow-all")
    if args.vxd_decoder_context:
        kernel = kernelpatch.patch_vxd_decoder_context(kernel)
        applied.append("vxd-decoder-context")
    if args.vxd390_decoder_context:
        kernel = kernelpatch.patch_vxd390_decoder_context(kernel)
        applied.append("vxd390-decoder-context")
    if args.root_remount_rw:
        kernel = kernelpatch.patch_root_remount_rw(kernel)
        applied.append("root-remount-rw")
    if args.ios7_sandbox_allow_all:
        kernel = kernelpatch.patch_sandbox_ios7_allow_all(kernel)
        applied.append("ios7-sandbox-allow-all")
    if not applied:
        print("error: no patch selected", file=sys.stderr)
        return 1
    args.out.write_bytes(kernel)
    print(f"applied {', '.join(applied)}, wrote {args.out}")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    """logs registers at guest addresses over the gdb stub of a qemu started with -s -S."""
    client = gdbtrace.RspClient.connect(args.port)
    with args.out.open("w") as out:
        hits = gdbtrace.trace(client, [int(a, 16) for a in args.addr], out, max_hits=args.max_hits)
    print(f"logged {hits} hits to {args.out}")
    return 0


def cmd_ps(args: argparse.Namespace) -> int:
    """prints the guest process list; qemu stops the guest while the client is attached."""
    client = gdbtrace.RspClient.connect(args.port)
    try:
        procs = kernelps.walk_procs(client.read_memory, args.kernproc)
        if args.pid is not None:
            procs = [p for p in procs if p.pid == args.pid]
        threads = {p.pid: kernelps.walk_threads(client.read_memory, p) for p in procs} if args.threads else {}
        if args.tid is not None:
            threads = {pid: [t for t in ts if t.tid == args.tid] for pid, ts in threads.items()}
        user_states: dict[int, list[str]] = {}
        if args.user:
            # the page table walk needs the process's own table, so this only makes sense for a chosen process
            if args.pid is None or len(procs) != 1:
                print("error: --user needs --pid of an existing process", file=sys.stderr)
                return 1
            task = int.from_bytes(client.read_memory(procs[0].addr + kernelps.PROC_TASK, 4), "little")
            ttb = userspace.task_ttb(client.read_memory, client.read_physical, task)
            user_read = userspace.make_user_reader(client.read_physical, ttb)
            user_states[procs[0].pid] = [kernelps.describe_user_state(client.read_memory, t.addr, user_read, deep=False)
                                         for t in threads[procs[0].pid]]
    finally:
        client.detach()
    if not args.threads:
        print(kernelps.format_procs(procs))
        return 0
    for p in procs:
        print(kernelps.format_procs([p]))
        for i, t in enumerate(threads[p.pid]):
            print(kernelps.format_threads([t]))
            if p.pid in user_states:
                print(f"         user: {user_states[p.pid][i]}")
    return 0


def cmd_kstack(args: argparse.Namespace) -> int:
    """prints kernel backtraces of the threads of one process that sleep inside the kernel."""
    symbols = kernelstack.KernelSymbols(macho.MachO.parse(args.kernel.read_bytes()))
    client = gdbtrace.RspClient.connect(args.port)
    try:
        procs = [p for p in kernelps.walk_procs(client.read_memory, args.kernproc) if p.pid == args.pid]
        if not procs:
            print(f"error: no process with pid {args.pid}", file=sys.stderr)
            return 1
        threads = kernelps.walk_threads(client.read_memory, procs[0])
        if args.tid is not None:
            threads = [t for t in threads if t.tid == args.tid]
        else:
            # a thread parked on a continuation has given its stack up, so only the others have one to show
            threads = [t for t in threads if t.waiting and not t.continuation]
        listings = []
        for t in threads:
            header = f"   tid 0x{t.tid:x}  wait event 0x{t.wait_event:x}"
            try:
                base, stack = kernelstack.read_stack(client.read_memory, client.read_memory(t.addr, kernelps.THREAD_SIZE))
            except kernelstack.StackError as exc:
                listings.append(f"{header}\n      ({exc})")
                continue
            frames = kernelstack.raw_returns(base, stack, symbols) if args.raw else kernelstack.frame_chain(base, stack, symbols)
            listings.append(f"{header}\n{kernelstack.format_frames(frames, symbols)}")
    finally:
        client.detach()
    print("\n".join(listings) if listings else "no matching threads")
    return 0


def cmd_exits(args: argparse.Namespace) -> int:
    """logs every process exit with its wait status, breaking on the kernel's exit1."""
    client = gdbtrace.RspClient.connect(args.port)
    decoder = kernelps.ExitDecoder(client.read_memory, args.kernproc)

    def annotate(cl: gdbtrace.RspClient, regs: list[int]) -> str:
        # r4 is the proc and r6 the wait status at exit1's P_LEXIT store
        thread = next((v for v in (cl.read_register(n) for n in kernelps.TPIDRPRW_REGNUMS) if v), None)
        return decoder.describe(cl.read_memory, regs[4], regs[6], thread)

    with args.out.open("w") as out:
        hits = gdbtrace.trace(client, [args.exit1], out, max_hits=args.max_hits, annotate=annotate)
    print(f"logged {hits} exits to {args.out}")
    return 0


def cmd_kcalls(args: argparse.Namespace) -> int:
    """counts iokit user client calls per process, class and selector for a fixed time."""
    client = gdbtrace.RspClient.connect(args.port)
    if args.out is not None:
        with args.out.open("w") as out:
            table = kcalls.run(client, args.kernproc, args.seconds, out, args.addr)
    else:
        table = kcalls.run(client, args.kernproc, args.seconds, None, args.addr)
    print(table.format())
    return 0


def cmd_ioreg(args: argparse.Namespace) -> int:
    """prints the guest's IORegistry, the guest is stopped while the walk runs."""
    client = gdbtrace.RspClient.connect(args.port)
    try:
        read = ioreg.CachedReader(client.read_memory)
        tree = ioreg.walk(read, ioreg.registry_root(read, args.root_ptr), args.plane, args.properties)
    finally:
        client.detach()
    print(ioreg.format_tree(tree, args.match, args.properties))
    return 0


def cmd_sgx_dump(args: argparse.Namespace) -> int:
    """prints packets from an sgx535 capture, one by one or as a per word summary."""
    records = sgxdump.parse(Path(args.file).read_bytes())
    if args.kind:
        records = [r for r in records if r.kind_name == args.kind]
    if args.index is not None:
        records = [r for r in records if r.index in args.index]
    surfaces: list[sgxdump.Surface] = args.surface
    if args.search:
        if not surfaces:
            print("error: --search needs at least one --surface", file=sys.stderr)
            return 1
        print(sgxdump.format_hits(sgxdump.search(records, surfaces)))
        return 0
    if args.diff:
        for kind in sorted({r.kind for r in records}):
            print(sgxdump.format_diff([r for r in records if r.kind == kind], limit=args.limit))
        return 0
    for rec in records:
        print(sgxdump.format_record(rec, surfaces, zeros=args.zeros))
        if args.blocks:
            for block in rec.blocks[1:]:
                if block.depth <= args.blocks:
                    print(sgxdump.format_block(block))
    return 0


def cmd_sgx_draws(args: argparse.Namespace) -> int:
    """decodes the draws of captured renders: vdm stream, ta state blocks, pixel programs, textures."""
    records = [r for r in sgxdump.parse(Path(args.file).read_bytes()) if r.kind_name == "render"]
    if args.full:
        records = [r for r in records if r.full.pages]
    if not records:
        print("error: the capture holds no matching render packets", file=sys.stderr)
        return 1
    chosen = [r for r in records if r.index in args.index] if args.index else records[-1:]
    if not chosen:
        print("error: no render packet with that number", file=sys.stderr)
        return 1
    for rec in chosen:
        print(sgxdraw.format_render_draws(rec))
    return 0


def cmd_sgx_export(args: argparse.Namespace) -> int:
    """writes captured renders and transfers as job files for the C replay tool: one render by --index, or
    every packet with a full memory snapshot into the output directory with --all."""
    packets = [r for r in sgxdump.parse(Path(args.file).read_bytes()) if r.kind_name in ("render", "transfer")]
    renders = [r for r in packets if r.kind_name == "render"]
    if args.all:
        out_dir = Path(args.output)
        out_dir.mkdir(parents=True, exist_ok=True)
        written = 0
        for rec in packets:
            if not rec.full.pages:
                continue
            try:
                blob = sgxdraw.export_job(rec)
            except sgxdraw.JobError as exc:
                print(f"{rec.kind_name} {rec.index}: skipped, {exc}", file=sys.stderr)
                continue
            (out_dir / f"{rec.index:05d}.job").write_bytes(blob)
            written += 1
        print(f"wrote {written} jobs to {out_dir}")
        return 0 if written else 1
    if args.index is None:
        print("error: give --index N or --all", file=sys.stderr)
        return 1
    records = [r for r in renders if r.index == args.index]
    if not records:
        print("error: no render packet with that number", file=sys.stderr)
        return 1
    try:
        blob = sgxdraw.export_job(records[0])
    except sgxdraw.JobError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    Path(args.output).write_bytes(blob)
    print(f"wrote {len(blob)} bytes to {args.output}")
    return 0


def _notify(summary: str, body: str) -> None:
    """shows a desktop notification; a launch from the app menu has no terminal to print to."""
    exe = shutil.which("notify-send")
    if exe is None:
        return
    try:
        subprocess.run([exe, "--app-name=Fourscore", "--icon", str(desktop.ICON), summary, body],
                       check=False, timeout=10, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        # a missing notification must never turn into a second error
        pass


def _phone_files(args: argparse.Namespace, phone: str) -> tuple[Path, Path, Path]:
    """the bundle, base image, and state folder of a run: the paths given as flags, else the phone's own.

    looked up now rather than at import, so FOURSCORE_HOME set after loading still counts."""
    return (Path(args.bundle) if args.bundle else paths.bundle_path(phone),
            Path(args.base) if args.base else paths.base_image_path(phone),
            Path(args.state_dir) if args.state_dir else paths.state_dir(phone))


def _needs_setup(args: argparse.Namespace, phone: str) -> bool:
    """true when run would use the setup outputs and they are not built yet; custom paths fail as before."""
    bundle, base, _ = _phone_files(args, phone)
    defaults = bundle == paths.bundle_path(phone) and base == paths.base_image_path(phone)
    return defaults and not paths.is_built(phone)


def _shows_launcher(args: argparse.Namespace) -> bool:
    """the options window opens unless asked not to, or the run is scripted or headless."""
    from . import setup_gui

    return (not args.no_launcher and args.display != "none" and args.qmp is None
            and setup_gui.gui_available())


def _upgrade_app_menu_entry() -> None:
    """an app menu entry from before the launcher pinned the renderer; it is rewritten once so the saved
    option wins. a failure here only means the old entry stays."""
    try:
        if desktop.upgrade_old_entry():
            print("updated the app menu entry so the launcher's options apply", file=sys.stderr)
    except (desktop.DesktopError, OSError) as exc:
        print(f"warning: could not update the app menu entry ({exc})", file=sys.stderr)


def _setup_before_run(phone: str) -> str | None:
    """opens the setup window for a first launch; returns why the phone cannot start, or None to go on."""
    from . import setup_gui

    try:
        outcome = setup_gui.open_setup(paths.data_home(), start_after=True, phone=phone)
    except setup_gui.GuiUnavailable:
        return launch.SETUP_HINT
    if outcome is not setup_gui.Outcome.START:
        return launch.SETUP_HINT
    return None


def cmd_run(args: argparse.Namespace) -> int:
    """boots the phone in a window; the nand image persists between runs unless --ephemeral."""
    def fail(message: str) -> int:
        print(f"error: {message}", file=sys.stderr)
        if args.notify:
            _notify("Fourscore could not start", message)
        return 1

    if args.reset and args.ephemeral:
        return fail("--reset and --ephemeral exclude each other")
    extra = list(args.qemu_args)
    if extra[:1] == ["--"]:
        extra = extra[1:]
    if args.hostfwd and args.net == "none":
        return fail("--hostfwd needs a network, it cannot go with --net none")
    try:
        # checked before the state image is touched, so a typo costs nothing
        launch.nic_option(launch.LaunchConfig(net=args.net or "user", hostfwd=list(args.hostfwd)))
    except launch.LaunchError as exc:
        return fail(str(exc))

    home = paths.data_home()
    _upgrade_app_menu_entry()
    try:
        saved = launchprefs.load(home)
    except launchprefs.PrefsError as exc:
        # damaged options must not keep the phone from starting
        print(f"warning: {exc}; using the default options", file=sys.stderr)
        saved = launchprefs.LaunchPrefs()
    prefs = launchprefs.merged(saved, args.renderer, args.skin, args.audio, args.net, args.headphones, args.phone)
    ephemeral, reset = args.ephemeral, args.reset

    opened = False
    if _shows_launcher(args):
        from . import launcher_gui, setup_gui

        try:
            saved_image = _phone_files(args, prefs.phone)[2] / launch.STATE_IMAGE_NAME
            # paths given as flags belong to one phone, so the window cannot offer the other
            fixed = bool(args.bundle or args.base or args.state_dir)
            choice = launcher_gui.open_launcher(home, prefs, needs_setup=_needs_setup(args, prefs.phone),
                                                ephemeral=ephemeral, reset=reset,
                                                has_saved_phone=saved_image.exists(), fixed_phone=fixed,
                                                ask=args.phone is None)
            opened = True
        except setup_gui.GuiUnavailable as exc:
            print(f"warning: {exc}; starting with the saved options", file=sys.stderr)
        else:
            if choice is None:
                print("the launcher was closed, the phone was not started", file=sys.stderr)
                return 0
            prefs, ephemeral, reset = choice.prefs, choice.ephemeral, choice.reset
    if not opened and _needs_setup(args, prefs.phone):
        message = _setup_before_run(prefs.phone)
        if message is not None:
            return fail(message)
    bundle, base, state_dir = _phone_files(args, prefs.phone)
    render_cache = launch.default_render_cache(prefs.phone) if args.render_cache is None else (
        Path(args.render_cache) if args.render_cache else None)
    hostfwd = list(args.hostfwd) + [rule for rule in prefs.hostfwd() if rule not in args.hostfwd]
    if hostfwd and prefs.net == "none":
        return fail("--hostfwd needs a network, it cannot go with --net none")

    shown = [-1]

    def report(done: int, total: int) -> None:
        # small extents call back many times per mebibyte, so print only whole percent steps
        pct = done * 100 // max(total, 1)
        if pct == shown[0]:
            return
        shown[0] = pct
        print(f"\rcopying base image: {pct}% of {total >> 20} MiB", end="", file=sys.stderr, flush=True)

    try:
        chosen = location.load(paths.data_home())
    except location.LocationError as exc:
        # a damaged location file must not keep the phone from starting
        print(f"warning: {exc}; starting without a location", file=sys.stderr)
        chosen = None

    remote_port, remote_file, remote_links = _remote_for_run(args)
    window = None

    try:
        # taken before a reset can delete the image, and held until qemu exits
        with launch.state_lock(state_dir) as lock_fd:
            if ephemeral:
                nand = base
            else:
                nand, fresh = launch.ensure_state_image(base, state_dir, reset=reset, progress=report)
                if fresh:
                    print(f"\ncreated persistent nand image {nand} from {base}", file=sys.stderr)
                else:
                    print(f"using persistent nand image {nand}", file=sys.stderr)
            cfg = launch.LaunchConfig(device=DEVICES[prefs.phone], qemu=Path(args.qemu), bundle=bundle,
                                      nand=nand, log_dir=state_dir,
                                      ephemeral=ephemeral, display=args.display,
                                      qmp=Path(args.qmp) if args.qmp else None, net=prefs.net,
                                      hostfwd=hostfwd, renderer=prefs.renderer, skin=prefs.skin,
                                      audio=prefs.audio, headphones=prefs.headphones,
                                      render_cache=render_cache,
                                      extra=extra, inherit_fds=(lock_fd,),
                                      location=chosen.boot_value() if chosen else None,
                                      remote_port=remote_port, remote_code_file=remote_file)
            if chosen is not None:
                print(f"the phone will report {chosen.describe()}", file=sys.stderr)
            if remote_port is not None:
                window = _open_remote_window(args)
            status = launch.run(cfg)
    except (launch.LaunchError, OSError) as exc:
        return fail(str(exc))
    finally:
        if window is not None:
            window.terminate()
    if status != 0:
        message = f"qemu exited with status {status}, see {state_dir / 'qemu.log'}"
        print(message, file=sys.stderr)
        if args.notify:
            _notify("Fourscore stopped with an error", message)
    return 0 if status == 0 else 1


def _remote_for_run(args: argparse.Namespace) -> tuple[int | None, Path | None, list[str]]:
    """the web remote's port, code file and links for this launch, or Nones when it stays off.

    nothing about the remote may keep the phone from starting, so every problem is a warning."""
    home = paths.data_home()
    try:
        settings = remote.load(home)
    except remote.RemoteError as exc:
        print(f"warning: {exc}; starting without the web remote", file=sys.stderr)
        return None, None, []
    if not settings.enabled:
        return None, None, []
    if not remote.port_free(settings.port):
        print(f"warning: port {settings.port} is in use, so the web remote is off this time; pick another with "
              "./fourscore remote on --port N", file=sys.stderr)
        return None, None, []
    try:
        code = remote.ensure_code(home)
    except OSError as exc:
        print(f"warning: cannot keep the web remote's access code ({exc}); starting without it", file=sys.stderr)
        return None, None, []
    links = [remote.link(addr, settings.port, code) for addr in remote.lan_addresses()]
    if links:
        print("web remote: open this on a phone on the same network (./fourscore remote shows its qr code):",
              file=sys.stderr)
        for url in links:
            print(f"  {url}", file=sys.stderr)
    else:
        print("warning: the web remote is on, but this computer has no home network address for a phone to reach",
              file=sys.stderr)
    return settings.port, remote.code_path(home), links


def _open_remote_window(args: argparse.Namespace) -> subprocess.Popen[bytes] | None:
    """the qr code window, in its own process as tk needs the main thread and the launcher waits on qemu."""
    if args.display == "none" or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    env = dict(os.environ)
    tools_dir = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = tools_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        return subprocess.Popen([sys.executable, "-m", "fourscore_tools.cli", "remote", "--window-only", "--running"],
                                env=env, stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"warning: cannot open the web remote's qr code window ({exc})", file=sys.stderr)
        return None


def cmd_remote(args: argparse.Namespace) -> int:
    """turns the web remote on or off, replaces its access code, or shows its link and qr code."""
    home = paths.data_home()
    settings = remote.load(home)
    changed = False
    if args.port is not None:
        remote.check_port(args.port)
    if args.state == "on":
        settings = remote.RemoteSettings(True, args.port if args.port is not None else settings.port)
        changed = True
    elif args.state == "off":
        if args.port is not None:
            print("error: --port only goes with on", file=sys.stderr)
            return 1
        settings = remote.RemoteSettings(False, settings.port)
        changed = True
    elif args.port is not None:
        print("error: --port only goes with on", file=sys.stderr)
        return 1
    if changed:
        remote.save(home, settings)
    if args.new_code:
        remote.ensure_code(home, renew=True)
        print("made a new access code: links and qr codes from before stop working from the next launch")
    if not settings.enabled:
        if not args.window_only:
            print("the web remote is off; ./fourscore remote on turns it on from the next launch")
        return 0
    code = remote.ensure_code(home)
    links = [remote.link(addr, settings.port, code) for addr in remote.lan_addresses()]
    if not args.window_only:
        if changed:
            print(f"the web remote is on at port {settings.port} from the next launch")
        else:
            print(f"the web remote is on at port {settings.port}")
        if links:
            print("open this on a phone on the same network while the emulator runs:")
            for url in links:
                print(f"  {url}")
        else:
            print("this computer has no home network address for a phone to reach")
        print("if the phone cannot connect, a firewall may block the port; with ufw:\n"
              f"  sudo ufw allow from 192.168.0.0/16 to any port {settings.port} proto tcp")
    if args.window_only or not args.no_window:
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return 0
        try:
            remote.show_window(links, above_phone=args.running)
        except ImportError:
            print("the qr code window needs tkinter (python3-tk)", file=sys.stderr)
    return 0


def cmd_location(args: argparse.Namespace) -> int:
    """shows or changes the location the phone reports; a change applies at the next boot."""
    home = paths.data_home()
    if args.coordinates and (args.clear or args.here or args.ip):
        print("error: give coordinates or one of --here, --ip and --clear, not both", file=sys.stderr)
        return 2
    if args.clear:
        if location.clear(home):
            print("the location is cleared; the phone reports none from its next boot")
        else:
            print("no location was set")
        return 0
    if args.here:
        print("asking this computer's location service (geoclue); your desktop may ask you to allow it", file=sys.stderr)
        chosen = location.from_geoclue()
    elif args.ip:
        print(f"looking the location up from this computer's ip address at {location.IP_SERVICE}", file=sys.stderr)
        chosen = location.from_ip()
    elif args.coordinates:
        chosen = location.parse(" ".join(args.coordinates))
    else:
        current = location.load(home)
        print(f"the phone reports {current.describe()} (from {current.source})" if current
              else "no location is set; the phone reports none")
        return 0
    location.save(home, chosen)
    print(f"the phone will report {chosen.describe()} from its next boot")
    return 0


def cmd_install_launcher(args: argparse.Namespace) -> int:
    """adds or removes the app menu entry that boots the phone without a terminal."""
    if args.uninstall:
        removed = desktop.uninstall()
        print(f"removed {removed}" if removed else "no launcher was installed")
        return 0
    run_args = list(args.run_args)
    if run_args[:1] == ["--"]:
        run_args = run_args[1:]
    if not run_args:
        run_args = list(desktop.DEFAULT_RUN_ARGS)
    try:
        # the same parser as a real launch, so a bad option is refused now rather than on every click
        build_parser().parse_args(["run", *run_args])
    except SystemExit:
        print("error: the run options above are not valid", file=sys.stderr)
        return 1
    try:
        path = desktop.install(desktop.entry_args(run_args))
    except desktop.DesktopError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"installed {path}; Fourscore is now in the app menu")
    return 0


def _run_subcommand(argv: list[str]) -> int:
    """runs one fourscore-tools subcommand in this process, for setup's pipeline."""
    sub_args = build_parser().parse_args(argv)
    status: int = sub_args.func(sub_args)
    return status


def cmd_setup(args: argparse.Namespace) -> int:
    """builds the boot bundle and base nand image from the user's ipsw and keys."""
    def start() -> int:
        from . import setup_gui

        # setup just remembered the phone it built; naming it keeps the launcher from asking again
        phone = setup_gui.saved_phone(paths.data_home())
        return cmd_run(build_parser().parse_args(["run", "--phone", phone]))
    return setup.cmd_setup(args, _run_subcommand, start_phone=start)


def cmd_sgx_regress(args: argparse.Namespace) -> int:
    """replays every job in a directory and compares each frame with the golden hashes kept beside them."""
    try:
        report = sgxregress.run(Path(args.jobs), Path(args.replay), update=args.update, workers=args.workers)
    except sgxregress.RegressError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(report.format())
    return 0 if report.ok else 1


def cmd_sgx_disasm(args: argparse.Namespace) -> int:
    """disassembles sgx535 programs: the microkernel from a kernelcache, or what a captured render runs."""
    if args.ukernel:
        programs = sgxprog.kext_programs(Path(args.file).read_bytes())
        if args.program:
            programs = [p for p in programs if p[0] == args.program]
            if not programs:
                print(f"error: no microkernel program named {args.program}", file=sys.stderr)
                return 1
        for name, va, code in programs:
            insns = usse.decode_program(code)
            if args.stats:
                print(f"{name} {va:#010x}: " + usse.Stats.collect(insns).format())
            else:
                print(f"{name} {va:#010x}:")
                print(usse.disassemble(code))
        return 0
    records = [r for r in sgxdump.parse(Path(args.file).read_bytes()) if r.kind_name == "render"]
    if not records:
        print("error: the capture holds no render packets", file=sys.stderr)
        return 1
    if args.targets:
        print(sgxprog.format_targets(records))
        return 0
    chosen = [r for r in records if r.index in args.index] if args.index else records[-1:]
    if not chosen:
        print("error: no render packet with that number", file=sys.stderr)
        return 1
    for rec in chosen:
        print(sgxprog.format_render(rec))
    return 0


def cmd_dyld(args: argparse.Namespace) -> int:
    """symbolizes, disassembles or finds the slide in the guest's armv7 dyld shared cache."""
    try:
        cache = dyldcache.DyldCache.load(args.cache, args.rootfs)
        if args.dyld_cmd == "sym":
            for addr in args.addr:
                print(f"{addr:08x} {cache.symbolize(addr - args.slide)}")
        elif args.dyld_cmd == "dis":
            start = int(args.target, 16) - args.slide if re.fullmatch(r"(0x)?[0-9a-fA-F]+", args.target) \
                else cache.symbol_address(args.target)
            print("\n".join(cache.disassemble(start, args.bytes)))
        elif args.dyld_cmd == "slide":
            stub = bytes.fromhex(args.stub) if args.stub else dyldcache.PTHREAD_KILL_STUB
            print(f"0x{cache.slide_from(args.pc, stub, args.pc_offset) & 0xffffffff:x}")
        elif args.dyld_cmd == "find":
            for name in args.names:
                print(f"{cache.symbol_address(name) + args.slide:08x} {name}")
        elif args.dyld_cmd == "tbd":
            args.out.mkdir(parents=True, exist_ok=True)
            for name in args.images:
                tbd_text = cache.tbd(name)
                target = args.out / (cache.image_named(name).short_name + ".tbd")
                target.write_text(tbd_text)
                print(f"{target} {tbd_text.count(chr(10)) - 10} symbols")
    except (dyldcache.DyldCacheError, OSError) as exc:
        print(f"dyld: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """polls the process list and prints starts and exits, which shows crash looping jobs by name."""
    deadline = time.monotonic() + args.seconds
    known: dict[int, kernelps.Proc] = {}
    first = True
    while time.monotonic() < deadline:
        client = gdbtrace.RspClient.connect(args.port)
        try:
            procs = kernelps.walk_procs(client.read_memory, args.kernproc)
        finally:
            client.detach()
        snapshot = {p.pid: p for p in procs}
        stamp = f"{args.seconds - (deadline - time.monotonic()):7.1f}s"
        if not first:
            for kind, p in kernelps.diff_procs(known, snapshot):
                print(f"{stamp} {kind:5s} {p.pid:5d} {p.name}", flush=True)
        known, first = snapshot, False
        time.sleep(args.interval)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fourscore-tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("extract", help="decrypt ipsw components and derive emulator inputs")
    p.add_argument("--ipsw", type=Path, required=True)
    p.add_argument("--keys", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.set_defaults(func=cmd_extract)
    p = sub.add_parser("codesign", help="ad-hoc sign a guest executable whose signature space codesign_allocate "
                                        "reserved, with boolean entitlements")
    p.add_argument("file", type=Path)
    p.add_argument("--identifier", required=True)
    p.add_argument("--entitlement", action="append", default=[], help="entitlement set to true (repeatable)")
    p.set_defaults(func=cmd_codesign)
    p = sub.add_parser("dt", help="print the peripheral map of a decrypted device tree")
    p.add_argument("file", type=Path)
    p.set_defaults(func=cmd_dt)
    p = sub.add_parser("kexts", help="list prelinked kexts in a decompressed kernelcache")
    p.add_argument("file", type=Path)
    p.set_defaults(func=cmd_kexts)
    p = sub.add_parser("nand-build", help="build a raw nand image for the emulator")
    p.add_argument("--device", choices=tuple(DEVICES), default="iphone4")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rootfs", type=Path,
                   help="raw hfs+ system image (from rootfs-extract) to serve through lwvm")
    p.add_argument("--payload", type=Path,
                   help="raw logical image served as ftl pages (default: one zero page)")
    p.add_argument("--data-size", type=float, default=None,
                   help="size of the formatted data volume in GiB (default 1 on the iphone 4, where the partition is "
                        "13.4, and the whole partition on the iphone 5)")
    p.add_argument("--data-journal-mib", type=int, default=hfsplus_writer.DEFAULT_JOURNAL_BYTES >> 20,
                   help="journal size of the data volume in MiB, 0 for no journal (default 8, as on the device)")
    p.add_argument("--no-data-volume", action="store_true",
                   help="leave the data partition unformatted")
    p.add_argument("--no-keybag", action="store_true",
                   help="skip the system keybag and the BAG1 effaceable locker")
    p.add_argument("--keybagd-console", action="store_true",
                   help="debug: make /var/logs/keybagd.log a symlink to /dev/console")
    p.add_argument("--allow-autolock", action="store_true",
                   help="keep springboard's default autolock (the idle sleep that follows panics for now)")
    p.add_argument("--springboard-env", action="append", default=[], metavar="NAME=VALUE",
                   help="add an environment variable to the SpringBoard launchd job (repeatable)")
    p.add_argument("--backboardd-env", action="append", default=[], metavar="NAME=VALUE",
                   help="add an environment variable to the backboardd launchd job, which draws the screen since "
                        "ios 6 (repeatable)")
    p.add_argument("--springboard-console", action="store_true",
                   help="debug: send springboard's stdout and stderr to /dev/console")
    p.add_argument("--springboard-root", action="store_true",
                   help="debug: run the springboard job as root (needed to write /dev/console)")
    p.add_argument("--disable-daemon", action="append", default=[], metavar="PLIST",
                   help="disable a launchd daemon job by its plist name without .plist, such as "
                        "com.apple.mediaserverd (repeatable)")
    p.add_argument("--job-program", action="append", default=[], metavar="PLIST:/PROGRAM[:ARG...]",
                   help="make a launchd daemon job, named by its plist without .plist, run another program of the "
                        "root filesystem (repeatable)")
    p.add_argument("--remove-setting", action="append", default=[], metavar="/PLIST:ID",
                   help="take the row with this id off a page of the settings app (repeatable)")
    p.add_argument("--configd-quiet-without-wifi", action="store_true",
                   help="patch configd so it announces iokit quiet without a built in network interface, which "
                        "otherwise blocks commcenter, lockdownd and datamigrator (needs the code signing boot-args)")
    p.add_argument("--patch-file", action="append", default=[], metavar="/PATH:OFFSET:OLDHEX:NEWHEX",
                   help="replace bytes of a root filesystem file at a hex file offset, old bytes must match "
                        "(compressed files are recompressed in place, repeatable)")
    p.add_argument("--data-file", action="append", default=[], metavar="HOST:GUEST[:MODE]",
                   help="add a host file to the data volume at a /var path, root owned, octal mode (repeatable)")
    p.add_argument("--boot-job", default=None, metavar="ARGV",
                   help="run this command line as root at boot, output on the uart console (reuses the unused "
                        "sharktrace launchd job), such as '/var/root/glprobe --delay 200'")
    p.add_argument("--jailbreak", type=Path, default=None, metavar="PAYLOAD_DIR",
                   help="lay the offline jailbreak bootstrap into the image: for the iphone 4 the directory "
                        "holding g1lbertJB's payload (Cydia.tar and debs), for the iphone 5 an Aquila "
                        "checkout or its resources/ folder (bootstrap.tar and truststore.tar)")
    p.add_argument("--system-free-mib", type=int, default=1024,
                   help="free space left on the rebuilt system volume for packages (default 1024, with --jailbreak)")
    p.add_argument("--system-file", action="append", default=[], metavar="HOST:GUEST[:MODE]",
                   help="with --jailbreak: add or replace a root owned file on the system volume, such as "
                        "/private/etc/syslog.conf (repeatable)")
    p.add_argument("--keystore-seed", type=int, default=None,
                   help="seed for the keybag and locker random material (default: os.urandom)")
    p.add_argument("--uid-selector", type=int, default=keybag.DEFAULT_UID_SELECTOR, choices=range(4),
                   help="cdma hardware key selector the kernel uses for the uid key")
    p.add_argument("--no-whitening", action="store_true",
                   help="store plain metadata (the signature page still announces whitening)")
    p.set_defaults(func=cmd_nand_build)
    p = sub.add_parser("rootfs-extract", help="decrypt the ipsw root filesystem and unpack its hfs+ image")
    p.add_argument("--ipsw", type=Path, required=True)
    p.add_argument("--keys", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.set_defaults(func=cmd_rootfs_extract)
    p = sub.add_parser("kernel-prep", help="build the boot bundle that starts the kernel directly")
    p.add_argument("--device", choices=tuple(DEVICES), default="iphone4")
    p.add_argument("--kernel", type=Path, required=True, help="decompressed kernelcache mach-o")
    p.add_argument("--devicetree", type=Path, required=True, help="decrypted DeviceTree payload")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--bootargs", default=None, help="kernel command line (default roots from disk0s1, or md0 with --ramdisk)")
    p.add_argument("--ramdisk", type=Path, default=None, help="root filesystem image from ramdisk-build")
    p.add_argument("--ecid", type=lambda s: int(s, 0), default=kernelboot.BootConfig.ecid)
    p.add_argument("--serial", default=kernelboot.BootConfig.serial_number)
    p.add_argument("--wifi-mac", type=_mac_address, default=kernelboot.DEFAULT_WIFI_MAC,
                   help="wi-fi mac address as aa:bb:cc:dd:ee:ff (must match the mac of qemu's wi-fi chip)")
    p.add_argument("--physical-dt-pointer", action="store_true",
                   help="store the device tree pointer in boot_args as a physical address")
    p.add_argument("--logo", type=Path, default=None,
                   help="decrypted ibootim image (the apple logo) drawn into the boot framebuffer")
    p.add_argument("--keep-node", action="append", default=[], metavar="PATH",
                   help="keep one of the absent hardware nodes the bundle normally removes (repeatable)")
    p.add_argument("--keep-all-hardware", action="store_true",
                   help="keep every device tree node, as boot-video4 and older bundles did")
    p.add_argument("--no-video", action="store_true",
                   help="leave the boot_args video block empty so the kernel console stays serial only")
    p.set_defaults(func=cmd_kernel_prep)

    p = sub.add_parser("ramdisk-build", help="build a trimmed system volume that boots from memory")
    p.add_argument("--device", choices=[name for name, d in DEVICES.items() if d.ramdisk_empty_folders], default="iphone5")
    p.add_argument("--rootfs", type=Path, required=True, help="hfs+ image from rootfs-extract")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--free-mib", type=int, default=ramdisk.DEFAULT_FREE_BYTES // ramdisk.MIB,
                   help="free space left for the guest to write")
    p.set_defaults(func=cmd_ramdisk_build)
    p = sub.add_parser("kernel-patch", help="apply offset preserving static patches to a decompressed kernelcache")
    p.add_argument("--kernel", type=Path, required=True, help="decompressed kernelcache mach-o")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--scheme-match-category", action="store_true",
                   help="give IOFlashPartitionScheme a private match category so it starts next to the ftl")
    p.add_argument("--disable-idle-sleep", action="store_true",
                   help="force the system sleep timer to never so the idle sleep path (no wake source) is not entered")
    p.add_argument("--sandbox-allow-all", action="store_true",
                   help="make the sandbox vnode evaluator return allow "
                        "so tweaks load in sandboxed apps")
    p.add_argument("--vxd-decoder-context", action="store_true",
                   help="pass the kernel's video decoder object to the emulated vxd375 "
                        "so it can read the stream's parameter sets")
    p.add_argument("--vxd390-decoder-context", action="store_true",
                   help="the same for the vxd390 of the iphone 5")
    p.add_argument("--root-remount-rw", action="store_true",
                   help="let launchd remount the root volume read-write, for an iphone 5 root on a ram disk")
    p.add_argument("--ios7-sandbox-allow-all", action="store_true",
                   help="make the ios 7 sandbox exec-map evaluator return allow for every check, so "
                        "tweaks load in Safari, Mail, Web, and WebSheet")
    p.set_defaults(func=cmd_kernel_patch)
    p = sub.add_parser("trace", help="log registers at guest addresses through qemu's gdb stub (-s -S)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--addr", action="append", required=True, help="hex guest address, thumb code uses the even address")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-hits", type=int, default=None)
    p.set_defaults(func=cmd_trace)
    p = sub.add_parser("ps", help="list guest processes through qemu's gdb stub (-s, the guest keeps running)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=IPHONE4.symbols.kernproc,
                   help="hex address of the kernproc pointer (default: 9b208 n90 kernelcache)")
    p.add_argument("--threads", action="store_true", help="also list the mach threads of each process with their wait state")
    p.add_argument("--pid", type=int, default=None, help="only this pid (a full thread dump of kernel_task is slow)")
    p.add_argument("--tid", type=lambda v: int(v, 16), default=None, help="with --threads: only this thread (hex)")
    p.add_argument("--user", action="store_true",
                   help="with --threads and --pid: saved user registers, frame chain and stack strings of each thread")
    p.set_defaults(func=cmd_ps)
    p = sub.add_parser("kstack", help="kernel backtraces of one process's threads that sleep inside the kernel (qemu -s)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--kernel", type=Path, required=True, help="decompressed kernelcache mach-o, the symbol source")
    p.add_argument("--pid", type=int, required=True)
    p.add_argument("--tid", type=lambda v: int(v, 16), default=None, help="hex tid, default: every thread without a continuation")
    p.add_argument("--raw", action="store_true", help="list every stack word that looks like code, stale ones included")
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=IPHONE4.symbols.kernproc)
    p.set_defaults(func=cmd_kstack)
    p = sub.add_parser("exits", help="log process exits and their wait status (qemu -s, the guest keeps running)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-hits", type=int, default=40)
    p.add_argument("--exit1", type=lambda v: int(v, 16), default=IPHONE4.symbols.exit1,
                   help="hex address of the P_LEXIT store in exit1 (default: 9b208 n90 kernelcache)")
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=IPHONE4.symbols.kernproc)
    p.set_defaults(func=cmd_exits)
    p = sub.add_parser("kcalls", help="count iokit user client calls per process, class and selector (qemu -s)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--out", type=Path, default=None, help="also log every call to this file")
    p.add_argument("--addr", type=lambda v: int(v, 16), default=IPHONE4.symbols.external_method,
                   help="hex address of IOUserClient::externalMethod (default: 9b208 n90 kernelcache)")
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=IPHONE4.symbols.kernproc)
    p.set_defaults(func=cmd_kcalls)
    p = sub.add_parser("dyld", help="symbols, disassembly and slide of the guest armv7 dyld shared cache")
    p.add_argument("--cache", type=Path, required=True, help="dyld_shared_cache_armv7 (extracted when missing)")
    p.add_argument("--rootfs", type=Path, default=None, help="rootfs hfs image to extract the cache from")
    hexarg = lambda v: int(v, 16)  # noqa: E731
    dsub = p.add_subparsers(dest="dyld_cmd", required=True)
    q = dsub.add_parser("sym", help="name slid user addresses")
    q.add_argument("--slide", type=hexarg, default=0)
    q.add_argument("addr", type=hexarg, nargs="+")
    q = dsub.add_parser("dis", help="annotated thumb disassembly of a symbol or a slid address")
    q.add_argument("--slide", type=hexarg, default=0)
    q.add_argument("--bytes", type=lambda v: int(v, 0), default=0x200)
    q.add_argument("target")
    q = dsub.add_parser("slide", help="slide from a live pc inside a unique stub")
    q.add_argument("--pc", type=hexarg, required=True)
    q.add_argument("--stub", default=None, help="stub bytes in hex (default: __pthread_kill)")
    q.add_argument("--pc-offset", type=lambda v: int(v, 0), default=8)
    q = dsub.add_parser("find", help="slid addresses of symbols by exact name")
    q.add_argument("--slide", type=hexarg, default=0)
    q.add_argument("names", nargs="+")
    q = dsub.add_parser("tbd", help="write tapi text stubs for images so a host ld64 can link guest programs")
    q.add_argument("--out", type=Path, required=True, help="directory for the .tbd files")
    q.add_argument("images", nargs="+", help="image short names or install paths, such as libSystem.B.dylib")
    p.set_defaults(func=cmd_dyld)
    p = sub.add_parser("ioreg", help="print the guest IORegistry through the gdb stub (qemu -s)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--plane", default="IOService", help="registry plane (IOService, IODeviceTree, IOPower)")
    p.add_argument("--match", default=None, help="only entries whose class or name contains this, with subtrees")
    p.add_argument("-l", "--properties", action="store_true", help="also print properties")
    p.add_argument("--root-ptr", type=lambda v: int(v, 16), default=IPHONE4.symbols.registry_root,
                   help="hex address of the gRegistryRoot pointer (default: 9b208 n90 kernelcache)")
    p.set_defaults(func=cmd_ioreg)
    p = sub.add_parser("sgx-dump", help="decode an sgx535 packet capture (-global s5l8930-sgx535.dump=FILE)")
    p.add_argument("file")
    p.add_argument("--kind", choices=sorted(sgxdump.KIND_NAMES.values()))
    p.add_argument("--index", type=int, action="append", help="only this packet number (repeatable)")
    p.add_argument("--diff", action="store_true", help="per word summary of values across packets")
    p.add_argument("--limit", type=int, default=6, help="values shown per word in --diff")
    p.add_argument("--blocks", type=int, default=0, metavar="DEPTH", help="also dump pointed-at blocks to this depth")
    p.add_argument("--zeros", action="store_true", help="also print zero words")
    p.add_argument("--search", action="store_true",
                   help="list every captured word that maps into a --surface (through the captured mmu)")
    p.add_argument("--surface", action="append", default=[], metavar="NAME=PA:SIZE", type=sgxdump.Surface.parse,
                   help="label pointers into this physical range (repeatable)")
    p.set_defaults(func=cmd_sgx_dump)
    p = sub.add_parser("sgx-export", help="write captured renders and transfers as job files for the C replay tool")
    p.add_argument("file", help="an sgx-dump capture taken with dump-full")
    p.add_argument("--index", type=int, help="render packet number")
    p.add_argument("--all", action="store_true", help="every full render, output is a directory")
    p.add_argument("output", help="job file to write (a directory with --all)")
    p.set_defaults(func=cmd_sgx_export)
    p = sub.add_parser("sgx-regress", help="replay every job in a directory and compare frames with golden.json")
    p.add_argument("jobs", help="directory of .job files from sgx-export --all (searched recursively)")
    p.add_argument("--replay", default=str(sgxregress.DEFAULT_REPLAY), help="the sgx-replay binary")
    p.add_argument("--update", action="store_true", help="write the current frames as the golden hashes")
    p.add_argument("--workers", type=int, default=0, help="parallel replays, 0 = cpu count")
    p.set_defaults(func=cmd_sgx_regress)

    p = sub.add_parser("sgx-disasm", help="disassemble the pds / usse programs of a captured render, or the microkernel")
    p.add_argument("file", help="an sgx-dump capture, or with --ukernel a decrypted n90 9b208 kernelcache")
    p.add_argument("--index", type=int, action="append", help="render packet number (repeatable, default the last)")
    p.add_argument("--targets", action="store_true", help="one line per render: the surface its end of tile program writes")
    p.add_argument("--ukernel", action="store_true", help="file is a kernelcache; list the microkernel programs")
    p.add_argument("--program", help="with --ukernel, only this program (ukernel0 to ukernel4)")
    p.add_argument("--stats", action="store_true", help="with --ukernel, decoder coverage instead of listings")
    p.set_defaults(func=cmd_sgx_disasm)
    p = sub.add_parser("sgx-draws", help="decode the draws, ta state and textures of a captured render")
    p.add_argument("file", help="an sgx-dump capture (best taken with dump-full)")
    p.add_argument("--index", type=int, action="append", help="render packet number (repeatable, default the last)")
    p.add_argument("--full", action="store_true", help="only renders with a full memory snapshot")
    p.set_defaults(func=cmd_sgx_draws)
    p = sub.add_parser("watch", help="print process starts and exits seen through the gdb stub (-s)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--seconds", type=float, default=300.0)
    p.add_argument("--interval", type=float, default=0.3)
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=IPHONE4.symbols.kernproc)
    p.set_defaults(func=cmd_watch)
    p = sub.add_parser("run", help="boot the phone in a window, keeping the nand image between runs")
    p.add_argument("--phone", default=None, choices=tuple(DEVICES), help="Choose which device to use.")
    # the paths default to None because they follow the phone, which the options window can still change
    p.add_argument("--base", default=None,
                   help="built nand image the persistent copy starts from (default from ./fourscore setup, under $FOURSCORE_HOME or ~/.local/share/fourscore)")
    p.add_argument("--state-dir", default=None,
                   help="directory for the persistent nand.img and run logs (default the state folder next to the base image)")
    p.add_argument("--reset", action="store_true",
                   help="discard the persistent image and start again from the base image (erases the phone)")
    p.add_argument("--ephemeral", action="store_true",
                   help="boot the base image with writes discarded at exit, the persistent image is untouched")
    p.add_argument("--bundle", default=None, help="boot bundle from kernel-prep (default from ./fourscore setup)")
    p.add_argument("--qemu", default=str(launch.DEFAULT_QEMU), help="qemu-system-arm binary")
    p.add_argument("--display", default="sdl", choices=("sdl", "none"),
                   help="sdl opens a window (default), none runs headless")
    p.add_argument("--qmp", default=None, metavar="SOCKET",
                   help="also serve qmp on this unix socket path (at most 107 bytes) for scripted input")
    # the next four default to None so a flag can be told apart from the options saved by the launcher
    p.add_argument("--net", default=None, choices=launch.NET_MODES,
                   help="user bridges the emulated wi-fi access point to the host's connection through slirp "
                        "(default), none leaves the phone offline")
    p.add_argument("--hostfwd", action="append", default=[], metavar="RULE",
                   help="forward a host port to the phone, as [tcp|udp]:[hostaddr]:hostport-[guestaddr]:guestport "
                        "(e.g. tcp::2222-:22); binds to 127.0.0.1 unless hostaddr is given; repeatable")
    # vulkan falls back to the cpu on hosts without a usable device, so it is a safe default
    p.add_argument("--renderer", default=None, choices=launch.RENDERERS,
                   help="vulkan runs the pixel stage on the host gpu (default) and falls back to the cpu when no "
                        "device is usable; cpu always draws with the software renderer")
    p.add_argument("--skin", default=None, choices=launch.SKINS,
                   help="device frame around the screen whose buttons take mouse clicks: black (default), white, "
                        "or none for the bare screen without buttons")
    p.add_argument("--audio", default=None, choices=launch.AUDIO_DRIVERS,
                   help="host audio driver for the phone's speaker and microphone (the mic is only opened while "
                        "the phone records): pipewire (default), pa, alsa, sdl, "
                        "or none for silence")
    p.add_argument("--headphones", default=None, action=argparse.BooleanOptionalAction,
                   help="report headphones in the phone's jack, so ios plays full range stereo instead of tuning "
                        "the sound for its small built in speaker (default on); --no-headphones plays as the "
                        "speaker")
    p.add_argument("--render-cache", default=None, metavar="PATH",
                   help="pipeline cache of the vulkan renderer, kept between runs (default ~/.cache/fourscore/sgx-vk); "
                        "an empty value turns it off")
    p.add_argument("--notify", action="store_true",
                   help="also show launch errors as desktop notifications, for runs without a terminal")
    p.add_argument("--no-launcher", action="store_true",
                   help="boot at once with the saved options instead of showing the options window first "
                        "(also implied by --qmp and --display none)")
    p.add_argument("qemu_args", nargs=argparse.REMAINDER,
                   help="extra qemu arguments after --, such as -- -d unimp")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("setup", help="build the phone from your ipsw and key file (run this once before run); "
                       "opens the setup window unless --ipsw and --keys are given")
    p.add_argument("--phone", default=None, choices=tuple(DEVICES), help="Choose which device to use.")
    firmwares = [device.firmware for device in DEVICES.values()]
    p.add_argument("--ipsw", type=Path, default=None,
                   help=f"path to {' or '.join(firmware.ipsw_name for firmware in firmwares)}")
    p.add_argument("--keys", type=Path, default=None,
                   help="firmware key list for " + " or ".join(
                       f"{firmware.ipsw_name.split('_')[0]} build {firmware.build}" for firmware in firmwares)
                   + " as json (the ipsw.me keys api format)")
    p.add_argument("--jailbreak", type=Path, default=None, metavar="PAYLOAD_DIR",
                   help="the jailbreak source for this phone (g1lbertJB checkout or its payload folder for the "
                        "iphone 4, Aquila checkout or its resources folder for the iphone 5); leave out for a "
                        "stock phone")
    p.add_argument("--force", action="store_true", help="rebuild even if a phone is already built (saved state is kept)")
    p.add_argument("--keep-work", action="store_true", help="keep the decrypted intermediate files")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--location", default=None, metavar="'LAT, LON'",
                       help="location the phone reports, in decimal degrees (change it later with ./fourscore location)")
    where.add_argument("--location-here", action="store_true", help="report this computer's location from geoclue")
    where.add_argument("--no-location", action="store_true", help="report no location")
    p.set_defaults(func=cmd_setup)
    p = sub.add_parser("location", help="show or set the location the phone reports (applies at its next boot)")
    p.add_argument("coordinates", nargs="*", metavar="LAT, LON",
                   help="latitude and longitude in decimal degrees, such as 48.8584, 2.2945")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--here", action="store_true", help="use this computer's location from geoclue")
    source.add_argument("--ip", action="store_true",
                        help=f"look the location up from this computer's ip address (sends it to {location.IP_SERVICE})")
    source.add_argument("--clear", action="store_true", help="report no location")
    p.set_defaults(func=cmd_location)
    p = sub.add_parser("remote", help="use the phone from another phone's browser on the same network: show "
                       "the link and qr code, or turn it on or off (applies at the next launch)")
    p.add_argument("state", nargs="?", choices=("on", "off"), help="turn the web remote on or off")
    p.add_argument("--port", type=int, default=None,
                   help=f"port the remote listens on, with on (default {remote.DEFAULT_PORT})")
    p.add_argument("--new-code", action="store_true",
                   help="replace the access code, so every link and qr code given out before stops working")
    p.add_argument("--no-window", action="store_true", help="only print the link, without the qr code window")
    # used by run to open the window next to the phone
    p.add_argument("--window-only", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--running", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_remote)
    p = sub.add_parser("install-launcher", help="add an app menu entry that boots the phone without a terminal")
    p.add_argument("--uninstall", action="store_true", help="remove the app menu entry instead")
    p.add_argument("run_args", nargs=argparse.REMAINDER,
                   help="run options for the entry after --, such as -- --skin white "
                        f"(default {' '.join(desktop.DEFAULT_RUN_ARGS)})")
    p.set_defaults(func=cmd_install_launcher)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
        return result
    except (OSError, zipfile.BadZipFile, img3.Img3Error, codesign.CodeSignError, location.LocationError, keys.KeyDatabaseError,
            gdbtrace.RspError, rootfs.RootfsError, kernelboot.KernelBootError, devicetree.DeviceTreeError,
            macho.MachOError, zlib.error, hfsplus.HfsError, hfsplus_writer.HfsWriteError,
            lwvm.LwvmError, yaftl.YaftlError, kernelpatch.KernelPatchError, kernelps.ProcWalkError,
            bootlogo.BootLogoError, kernelstack.StackError, sgxdump.DumpError, sgxprog.ProgError,
            pds.PdsError, usse.UsseError, jailbreak.JailbreakError, desktop.DesktopError, setup.SetupError,
            remote.RemoteError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
