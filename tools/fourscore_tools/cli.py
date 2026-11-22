"""command line entry point for fourscore firmware tooling."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from . import (devicetree, devprefs, gdbtrace, hfsplus, hfsplus_patch, hfsplus_writer, img3, kernelboot, kernelpatch,
               kernelps, keybag, keys, lwvm, lzss, macho, nandcrypto, nandimg, rootfs, usbip_client, vsvfl, yaftl)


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


def cmd_kexts(args: argparse.Namespace) -> int:
    for k in macho.MachO.parse(args.file.read_bytes()).prelinked_kexts():
        print(k.bundle_id, k.version)
    return 0


VAR_TEMPLATE = "/private/var"
GIB = 1 << 30


def _build_rootfs_source(rootfs_path: Path, data_size: int, work: Path,
                         store: keybag.Keystore | None = None, keybagd_console: bool = False,
                         disable_autolock: bool = True) -> lwvm.LwvmSource:
    """patches a copy of the root filesystem and formats a data volume from its var template."""
    system = work / "system.hfs"
    shutil.copyfile(rootfs_path, system)
    hfsplus_patch.rewrite_fstab(str(system))
    data_image: Path | None = None
    if data_size:
        builder = hfsplus_writer.VolumeBuilder(data_size)
        with hfsplus.Volume(str(system)) as vol:
            hfsplus_writer.populate_from_template(builder, vol, VAR_TEMPLATE)
        if store is not None:
            builder.add_dir("/keybags", 0o755, 0, 0)
            builder.add_file("/keybags/systembag.kb", store.systembag, 0o600, 0, 0)
        if keybagd_console:
            # keybagd logs only to this file, so point it at the uart console for bring up
            builder.add_symlink("/logs/keybagd.log", "/dev/console")
        if disable_autolock:
            builder.add_file(devprefs.SPRINGBOARD_PREFS_PATH, devprefs.springboard_prefs(), 0o600,
                             devprefs.MOBILE_UID, devprefs.MOBILE_GID)
        data_image = work / "data.hfs"
        builder.build().write(data_image)
    return lwvm.LwvmSource(system, data_image=data_image)


def cmd_nand_build(args: argparse.Namespace) -> int:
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
            data_size = 0 if args.no_data_volume else int(args.data_size * GIB)
            source = _build_rootfs_source(args.rootfs, data_size, Path(tmp), store, args.keybagd_console,
                                          not args.allow_autolock)
        else:
            payload = args.payload.read_bytes() if args.payload else b""
            source = yaftl.BytesSource(payload or bytes(nandimg.PAGE_BYTES))
        lay = yaftl.write_yaftl(writer, source)
        if isinstance(source, lwvm.LwvmSource):
            source.close()
        print(f"yaftl: {lay.pages} logical pages in {lay.user_blocks} user blocks")
    print(f"wrote boot area and vfl structures to {args.out}")
    return 0


def cmd_usbip_probe(args: argparse.Namespace) -> int:
    with usbip_client.UsbipClient(args.host, args.port, args.busid) as dev:
        info = dev.device
        assert info is not None
        print(f"device {info.vendor:04x}:{info.product:04x} bcd {info.bcd_device:04x}, "
              f"{info.num_configs} config(s), {info.num_interfaces} interface(s)")
        desc = dev.get_descriptor(usbip_client.USB_DT_DEVICE, length=18)
        print(f"device descriptor: {desc.hex()}")
        for idx in (1, 2, 3, 4):
            try:
                print(f"string {idx}: {dev.get_string(idx)}")
            except usbip_client.UsbipError as exc:
                print(f"string {idx}: {exc}")
    return 0


def cmd_usbip_shell(args: argparse.Namespace) -> int:
    """sends recovery commands and prints what iboot writes back on its bulk in endpoint."""
    chunks: list[bytes] = []
    with usbip_client.UsbipClient(args.host, args.port, args.busid, timeout=args.wait) as dev:
        dev.set_configuration(1)
        dev.set_interface(1, 1)
        for command in args.cmd:
            dev.control_out(0x40, 0, 0, 0, command.encode("ascii") + b"\0")
        while True:
            data = dev.bulk_in(0x81, 0x1000)
            if not data:
                break
            chunks.append(data)
    sys.stdout.write(b"".join(chunks).decode("utf-8", "replace"))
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


def cmd_kernel_prep(args: argparse.Namespace) -> int:
    """writes the boot bundle the emulator loads to start the kernel without iboot."""
    kernel = macho.MachO.parse(args.kernel.read_bytes())
    tree = devicetree.parse(args.devicetree.read_bytes())
    cfg = kernelboot.BootConfig(command_line=args.bootargs, ecid=args.ecid, serial_number=args.serial,
                                pointers_virtual=not args.physical_dt_pointer)
    bundle = kernelboot.build_bundle(kernel, tree, cfg)
    args.out.write_bytes(bundle.serialize())
    print(f"entry 0x{bundle.entry:08x} r0 0x{bundle.r0:08x}, {len(bundle.segments)} segments, wrote {args.out}")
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
    finally:
        client.detach()
    if not args.threads:
        print(kernelps.format_procs(procs))
        return 0
    for p in procs:
        print(kernelps.format_procs([p]))
        listing = kernelps.format_threads(threads[p.pid])
        if listing:
            print(listing)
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fourscore-tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("extract", help="decrypt ipsw components and derive emulator inputs")
    p.add_argument("--ipsw", type=Path, required=True)
    p.add_argument("--keys", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.set_defaults(func=cmd_extract)
    p = sub.add_parser("dt", help="print the peripheral map of a decrypted device tree")
    p.add_argument("file", type=Path)
    p.set_defaults(func=cmd_dt)
    p = sub.add_parser("kexts", help="list prelinked kexts in a decompressed kernelcache")
    p.add_argument("file", type=Path)
    p.set_defaults(func=cmd_kexts)
    p = sub.add_parser("nand-build", help="build a raw nand image for the emulator")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--rootfs", type=Path,
                   help="raw hfs+ system image (from rootfs-extract) to serve through lwvm")
    p.add_argument("--payload", type=Path,
                   help="raw logical image served as ftl pages (default: one zero page)")
    p.add_argument("--data-size", type=float, default=1.0,
                   help="size of the formatted data volume in GiB (default 1, the partition is 13.4)")
    p.add_argument("--no-data-volume", action="store_true",
                   help="leave the data partition unformatted")
    p.add_argument("--no-keybag", action="store_true",
                   help="skip the system keybag and the BAG1 effaceable locker")
    p.add_argument("--keybagd-console", action="store_true",
                   help="debug: make /var/logs/keybagd.log a symlink to /dev/console")
    p.add_argument("--allow-autolock", action="store_true",
                   help="keep springboard's default autolock (the idle sleep that follows panics for now)")
    p.add_argument("--keystore-seed", type=int, default=None,
                   help="seed for the keybag and locker random material (default: os.urandom)")
    p.add_argument("--uid-selector", type=int, default=keybag.DEFAULT_UID_SELECTOR, choices=range(4),
                   help="cdma hardware key selector the kernel uses for the uid key")
    p.add_argument("--no-whitening", action="store_true",
                   help="store plain metadata (the signature page still announces whitening)")
    p.set_defaults(func=cmd_nand_build)
    p = sub.add_parser("usbip-probe", help="read descriptors from the emulator's usb/ip server")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=3240)
    p.add_argument("--busid", default="1-1")
    p.set_defaults(func=cmd_usbip_probe)
    p = sub.add_parser("usbip-shell", help="send recovery commands and print iboot's console output")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=3240)
    p.add_argument("--busid", default="1-1")
    p.add_argument("--cmd", action="append", default=[], help="recovery command, repeatable")
    p.add_argument("--wait", type=float, default=3.0, help="seconds of silence that end the read")
    p.set_defaults(func=cmd_usbip_shell)
    p = sub.add_parser("rootfs-extract", help="decrypt the ipsw root filesystem and unpack its hfs+ image")
    p.add_argument("--ipsw", type=Path, required=True)
    p.add_argument("--keys", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.set_defaults(func=cmd_rootfs_extract)
    p = sub.add_parser("kernel-prep", help="build the boot bundle that starts the kernel directly")
    p.add_argument("--kernel", type=Path, required=True, help="decompressed kernelcache mach-o")
    p.add_argument("--devicetree", type=Path, required=True, help="decrypted DeviceTree payload")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--bootargs", default=kernelboot.DEFAULT_COMMAND_LINE)
    p.add_argument("--ecid", type=lambda s: int(s, 0), default=kernelboot.BootConfig.ecid)
    p.add_argument("--serial", default=kernelboot.BootConfig.serial_number)
    p.add_argument("--physical-dt-pointer", action="store_true",
                   help="store the device tree pointer in boot_args as a physical address")
    p.set_defaults(func=cmd_kernel_prep)
    p = sub.add_parser("kernel-patch", help="apply offset preserving static patches to a decompressed kernelcache")
    p.add_argument("--kernel", type=Path, required=True, help="decompressed kernelcache mach-o")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--scheme-match-category", action="store_true",
                   help="give IOFlashPartitionScheme a private match category so it starts next to the ftl")
    p.add_argument("--disable-idle-sleep", action="store_true",
                   help="force the system sleep timer to never so the idle sleep path (no wake source) is not entered")
    p.set_defaults(func=cmd_kernel_patch)
    p = sub.add_parser("trace", help="log registers at guest addresses through qemu's gdb stub (-s -S)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--addr", action="append", required=True, help="hex guest address, thumb code uses the even address")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-hits", type=int, default=None)
    p.set_defaults(func=cmd_trace)
    p = sub.add_parser("ps", help="list guest processes through qemu's gdb stub (-s, the guest keeps running)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=kernelps.KERNPROC_ADDR,
                   help="hex address of the kernproc pointer (default: 9b208 n90 kernelcache)")
    p.add_argument("--threads", action="store_true", help="also list the mach threads of each process with their wait state")
    p.add_argument("--pid", type=int, default=None, help="only this pid (a full thread dump of kernel_task is slow)")
    p.set_defaults(func=cmd_ps)
    p = sub.add_parser("exits", help="log process exits and their wait status (qemu -s, the guest keeps running)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--max-hits", type=int, default=40)
    p.add_argument("--exit1", type=lambda v: int(v, 16), default=kernelps.EXIT1_ADDR,
                   help="hex address of the P_LEXIT store in exit1 (default: 9b208 n90 kernelcache)")
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=kernelps.KERNPROC_ADDR)
    p.set_defaults(func=cmd_exits)
    p = sub.add_parser("watch", help="print process starts and exits seen through the gdb stub (-s)")
    p.add_argument("--port", type=int, default=1234)
    p.add_argument("--seconds", type=float, default=300.0)
    p.add_argument("--interval", type=float, default=0.3)
    p.add_argument("--kernproc", type=lambda v: int(v, 16), default=kernelps.KERNPROC_ADDR)
    p.set_defaults(func=cmd_watch)
    args = parser.parse_args(argv)
    try:
        result: int = args.func(args)
        return result
    except (OSError, zipfile.BadZipFile, img3.Img3Error, keys.KeyDatabaseError,
            usbip_client.UsbipError, gdbtrace.RspError, rootfs.RootfsError, kernelboot.KernelBootError, devicetree.DeviceTreeError,
            macho.MachOError, zlib.error, hfsplus.HfsError, hfsplus_writer.HfsWriteError,
            lwvm.LwvmError, yaftl.YaftlError, kernelpatch.KernelPatchError, kernelps.ProcWalkError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
