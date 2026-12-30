# Fourscore: direct kernel boot (no iBoot)

The emulator starts the iOS 5.1.1 kernelcache itself, reproducing what iBoot hands over. Python builds a
boot bundle (`tools/fourscore_tools/kernelboot.py`, CLI `kernel-prep`), QEMU loads it
(`-M fourscore-n90,boot-bundle=<file>`, `qemu/hw/arm/s5l8930/fourscore-n90.c`).

## Handoff contract (verified against the kernel and by booting it)

- Kernel Mach-O is linked at virt 0x80001000. Physical = virtual - 0x80000000 + 0x40000000.
  Entry is LC_UNIXTHREAD pc 0x8007a058, entered at the physical address 0x4007a058, MMU off, SVC mode,
  IRQ and FIQ masked, `r0` = physical address of `boot_args`.
- `boot_args` (320 bytes): Revision u16 @0 (2), **Version u16 @2 must be 3** (the kernel's
  `pe_identify_machine` panics "Epoch Mismatch" otherwise), virtBase @4, physBase @8, memSize @12,
  topOfKernelData @16 (the entry stub builds its translation tables there, 16 KiB aligned, so the
  device tree and boot_args must sit below it), Boot_Video @20 (6 words), machineType @44,
  deviceTreeP @48, deviceTreeLength @52, CommandLine[256] @56, bootFlags @312, memSizeActual @316.
  The stub converts only `r0` to a virtual address. deviceTreeP is passed as a virtual address and the
  kernel accepted it.
- The top 16 MiB of DRAM is carved out: `/vram` (8 MiB) and `/pram` (1 MiB). The kernel maps `/pram`
  and scans it for a saved panic log, so a zero-sized `/pram` makes its first access fault.
  `memSize` and `/memory` report only the usable part below.
- DeviceTree properties iBoot fills (sizes are fixed by the tree): /chosen firmware-version,
  root-matching, chip-id, board-id, unique-chip-id, die-id, display-scale, display-rotation,
  debug-enabled (this is what `PE_i_can_has_debugger` reports), secure-boot, certs, system-trusted;
  /cpus/cpu0 frequencies; /arm-io clock-frequencies (64 words) and usbphy-frequency; root serial and
  model strings; plus a new /chosen/memory-map with Kernel, DeviceTree and BootArgs.
- The clock table was read from a running iBoot (table at 0x5ff3f020 + 12). iBoot copies it verbatim
  into `/arm-io/clock-frequencies`; the cpu properties are individual entries of it (timebase and fixed
  clock 24 MHz, bus and peripheral 100 MHz, apll 800 MHz).

## Debugging method that worked

- Console: boot-args `-v serial=3`, then `-serial file:uart0.log`; UART n is `-serial` number n.
- Panic text: stop the VM and `pmemsave 0x40000000 0x20000000 mem.bin` through the QEMU monitor, then
  grep `panic(cpu` in the dump (the kernel's debug buffer survives even when the console is silent).
- First fault: `-d int,exec,nochain -D log`, then read the blocks before the first "Taking exception".
  Most later exceptions are the panic handler itself crashing.
- Static: `objdump -D -b binary -m arm [-M force-thumb] --adjust-vma=0x80001000` on the kernel Mach-O
  works for any address below the __DATA segment (file offset = vaddr - 0x80001000 in __TEXT).

## State (2026-11-21)

The kernel boots through IOKit matching on the emulated SoC and prints about 55 lines (XIO, VIC, GPIO,
performance controller, SPI, I2C, I2S, PWM, USB PHY, video codecs, backlight, DisplayPort, watchdog,
UARTs, audio) before panicking in `AppleARM7M.cpp:170` "ARM7M not stopped for some reason": the
`iop` node (registers 0x86300000 and 0xbf300000, driver starts the secondary ARM7M core and expects
it to report stopped). That device is the next model to write.

## IOP (secondary core) findings

- The first panic after the platform setup was `AppleARM7M.cpp:170 ARM7M not stopped`. The driver writes 0x10
  to the control word at +0x100 of the window at 0x86300000 and needs bit 1 (stopped) to read back, then
  writes the firmware window words at +0x110, +0x114 and +0x118 (0x86300000) and releases the core with 1.
  `qemu/hw/arm/s5l8930/iop.c` models exactly that (core stopped or running, two register windows, qtests
  `iop/halt-and-run` and `iop/registers-store-values`). No firmware runs.
- The next panic is `EmbeddedIOP.cpp:210 IOP: startup ping failed`: the kernel sends the control command
  `nop ` (0x6e6f7020, 5000 ms timeout) and nothing answers.
- **The kernel's NAND path uses the IOP.** The kernelcache contains `AppleIOPFMI` (it sends channel and opcode
  commands to the IOP and logs "IOP timeout ... Sending NMI to the IOP") and the firmware kext
  `com.apple.driver.IOP_s5l8930x_firmware` (its firmware has `apps/EmbeddedIOP/function_fmi/iop_fmi.c`).
  Mounting the root filesystem therefore needs a working IOP: either the real ARM7M (Cortex-M) firmware
  executing on a second CPU, or a software model of the EmbeddedIOP control and AppleIOPFMI command protocol.

## IOP firmware running on a second core (session 3, later)

The IOP stub became a real second core. State: the kernel starts the embedded firmware, its NAND driver
(`AppleIOPFMI`) sees all four chips through the firmware driving our FMI model, and the kernel reads the `ndrG`
boot partition table. It then waits for its root device (`Partition ID 1`) while the NAND stack stays silent.

Contract measured and implemented (qemu/hw/arm/s5l8930/iop.c, s5l8930.c, fmi.c):

- Second core: `cortex-a8` model (the firmware only needs CP15 ids, no MMU), created by the iop device, powered
  off at reset. Writing 1 to the core window control word +0x100 (0x86300000) powers it on and resets it to
  address 0; writing 0x10 halts it. The machine declares two cpus so TCG sizes its thread contexts.
- Image: the kernel copies the firmware (kernelcache file offset 0x433000, about 0x19000 bytes, ARM state, linked
  at 0) to a 256 KiB DRAM window and programs +0x110 (dram base), +0x114 (size), +0x118 (0x86300000). The core
  sees that window at address 0 and otherwise the AP physical map. The kernel also fills a config block at +0x17000
  (magic `gfnc`, pairs of IOP-side buffer addresses).
- DRAM alias: the firmware is handed buffers at `dram + 0x80000000` (0xc157b000 is dram 0x4157b000), so DRAM
  appears a second time at physical 0xc0000000 in the shared system map (every bus master uses it).
- Doorbells are PL192 soft interrupts, line 3, in both directions: the kernel rings the IOP through softint of the
  IOP's own vic at 0xbf300000 (four banks, same line numbering as the AP vic), the firmware rings the kernel by
  writing softint of the AP vic (0xbf200018); each side clears with softintclear. Peripheral lines reach both vics
  (timers, fmi 0x22/0x23, cdma 0x30+n) through split irqs. Line 2 of the IOP vic is routed to fiq (nmi).
- The firmware reads its flash geometry from the kernel through `/arm-io/flash-controller0/disk`, which iBoot
  normally fills; `kernelboot.NAND_U32_PROPS` supplies it (zeros made the kernel report "No NAND chips attached").
- The firmware reads boot pages by dma (iBoot used pio): fmi.c now kicks the dma engine from the boot sector path.
- Debug aids: `-global s5l8930-iop.trace=on -d unimp -D log` logs core accesses with pcs (use
  `-accel tcg,one-insn-per-tb=on` for exact kernel pcs); `-trace memory_region_ops_write` through the monitor
  (`trace-event ... on`) shows every mmio write with its cpu index; the iop panic log appears in the kernel panic
  text (`IOP panic: ...`), for example `h2fmi_dma_wait: dma timeout`.

Next blocker: after `IOFlashPartitionScheme::readPartitionTable` nothing else reads the flash and the kernel waits
for the IOMedia matching `Partition ID 1`. Check what the flash scheme does with the table it read, and whether
the legacy FTL or YAFTL driver is supposed to start and issue VFL page reads (those would appear as FMI
transfers); the kernel prints nothing there, so use the IOP trace and the FMI debug log.

## Session 5: bsd_init hang and launchd start (2026-11-21)

Sessions 4 and 5 supersede the "Next blocker" paragraph above (the scheme/FTL start order is solved with the score
patch described in the memory notes; the kernel reaches `BSD root: disk0s1s1`).

- Symptom: after `BSD root` the kernel went silent, no launchd page-in. Method: stop the VM, `pmemsave` the DRAM,
  find stack frames by scanning for `[fp] = parent fp, [fp+4] = Thumb lr in kernel text` pairs and walk each chain
  with gdb stub memory reads; symbolize against the exported symbol table (text range only).
- Cause 1, the AES request: `bsd_init` calls `IOSecureBSDRoot`, which calls the platform function `SecureRootName`.
  The kernel handler (0x8043b9xx) sets a flag byte (+150) and sleeps until another byte (+151) is set. That byte is set
  only after `CDMAAES::start` has finished its `SecureRoot` callback, which performs one 16 byte AES operation per key
  slot through CDMA channels 1 and 2 and sleeps in `IOCommandGate::commandSleep` until the channel interrupt.
- Kernel CDMA memory to memory protocol (now modelled in `cdma.c`): the driver sets bits in the global activate
  register (+0x00 of channel 0), programs the aes context (`cfg` 0x00030100 for a hardware key, channel field 0x100),
  aborts each channel (ctrl 2, ctrl 0), writes the chain address (+0x14), a config word to ctrl (0x188 for the source
  channel, the aes context index lives in bits 15:8, 0x88 for the destination), the byte count (+0x0c), then writes 1 to
  ctrl of both channels. The pair runs once both are armed; both channels then report done (status bit 19), the chain
  register holds the address of the entry the engine stopped on, and the interrupt fires. The ISR acknowledges by
  writing the status back with bits 20:19 set. Hardware keys (uid and gid selectors) are synthetic in the model.
- Cause 2, the interrupt controller: the kernel's `AppleARMPL192VIC` handler reads only bank 0 `VICADDRESS`, relies on
  the daisy chain for lines of other banks, and writes `VICADDRESS` for banks n down to 0 to finish. The CDMA channel
  lines (49 and 50) are the first AP interrupts outside bank 0, so they caused an interrupt storm. `vic.c` now lets a
  bank 0 address read fall through to the first other bank with a deliverable line.
- Debug aids added: `-global s5l8930-cdma.debug=on` also logs channel register writes (and reads of channels below 5)
  and m2m chain entries (aes key words are never logged); `-global s5l8930-vic.debug=on` traces one bank
  (`debug-bank`, default 1) after the first cdma line raise, capped at 400 events.
- Result: `pid 1: launchd` is created. Next panic: `Yaftl_read error .mismatch between lpn and metadata at lpn
  0x00018ce0 meta 0xf0983662` while paging userland in, plus two `yaFTL::_readMultiPages read failure` lines before it
  (the same message appears four times, overcome, during FTL_Open). That is the NAND page and metadata read path
  (`yaftl.py` spare layout or the fmi multi page read), not the interrupt path.

## Session 6: FMI multi page read protocol, launchd runs (2026-11-21)

The yaFTL panic and the `_readMultiPages read failure` lines were both emulator bugs in `fmi.c`, not NAND image
content. The image, whitening and spare layout were correct (the stored metadata of lpn 0x18ce0 unwhitens to the
right lpn).

- Method: `-global s5l8930-fmi.trace-pages=on` logs every page the bus loads (chip, row, ten metadata bytes, or
  `erased`); combined with `-global s5l8930-fmi.debug=on` it gives the full register protocol. Unwhitening the logged
  metadata with the row address maps each load back to an lpn, which showed lpn 0x18ce0 (chip 5) was never loaded.
- Cause 1, per pin read state: the kernel driver sends the read command (00, address, 30) to the chip on pin 1,
  then to the chip on pin 0, and only afterwards selects each pin in turn (new ce mask, a bare 00 command to return
  to read mode, no address) to pull the data out. The model kept one latched row per bus, so the last command won and
  the first chip's data out was served from the wrong page. `fmi.c` now remembers the row of the last read command per
  pin (`pin_row`) and retargets the data out to the pin selected at transfer start.
- Cause 2, ecc release: the driver starts every page after the first with xfer control 0x83 (read plus ecc engine
  armed), reads the previous page's ecc status, then writes 0x03. The write of 0x03 only clears bit 7 (ecc engine
  idle, see section 1.6 of nand-a4.md). The model treated it as a second start, which reloaded the page, reset the
  fifo positions and kicked cdma a second time. A write that equals the old value with bit 7 removed no longer
  starts a transfer. This also removed the four overcome failures during FTL_Open: they were not erased page reads.
- Result with the score patched bundle and a rebuilt `nand-d.img`: zero read failures, launchd starts, runs
  `fsck_hfs` and `mount_hfs`, then begins a userspace shutdown.
- Next blocker (launchd): `fsck` reads `/dev/rdisk0s1`, which holds the protective MBR and LwVM header (quickcheck
  prints `NO HFS SIGNATURE FOUND`, the dump shows `MVwL` at 0x1b0), and `mount_hfs` fails with
  `Error 2 opening /dev/rdisk0s2`. launchd expects the system volume at `disk0s1` and the data volume at `disk0s2`
  (or the data volume is missing). Check the nand-build partition layout, whether a data partition (disk0s1s2) must
  exist, and how launchd derives its device names. Also still open: RTC, IOPMU resource, audio IIS device.

## Session 7 and 8: fstab names and the data volume (2026-11-21)

- Root cause of the old `disk0s1` and `disk0s2` errors: the shipped `/etc/fstab` uses ios 4 device names, this kernel
  names the LwVM children `disk0s1s1` (system) and `disk0s1s2` (data). `disk0s1` is the whole NAND media with the
  PMBR and LwVM header. A restore rewrites fstab, so nand-build does too (`hfsplus_patch.rewrite_fstab`, an in place
  edit of the inline `com.apple.decmpfs` attribute record in its attributes b-tree leaf, run on a copy of the rootfs).
- The data volume is formatted offline by `hfsplus_writer.py`, standing in for `newfs_hfs` plus the var copy that a
  restore performs. It writes a plain non journaled hfsx volume (4096 byte blocks and nodes), populated from the rootfs
  `/private/var` template with modes and owners (56 entries). Size defaults to 1 GiB (`nand-build --data-size`) at the
  start of the 13.4 GiB data partition; the rest stays unmapped, so no yaftl change was needed and the alternate
  volume header sits at the end of the formatted volume, not of the partition (the kernel and fsck accept that).
- Boot result: both volumes pass fsck (`QUICKCHECK ONLY; FILESYSTEM CLEAN` for the data volume), `/private/var` mounts
  `hfs, local, nodev, nosuid`, launchd creates `/var/db/mds` and starts securityd, imagent and aggregated.
- Next blocker: `FATAL KEYBAG ERROR: kb_load` then `REBOOTING INTO RECOVERY MODE`, followed by a userspace shutdown.
  The system keybag (`/private/var/keybags/systembag.kb`) is normally created by the restore. Next step is to find
  which daemon prints it, what it reads, and whether to provide a keybag offline or satisfy `AppleKeyStore` instead.

## Session 9: keybagd, the system keybag and effaceable storage (2026-11-21)

- Who prints the error: `/usr/libexec/keybagd` (MobileKeyBag-64.1, 43 KB). It connects to AppleKeyStore, and if the
  kernel has no system keybag it runs `KBLoadKeyBag("/private/var//keybags", "systembag")`. A NULL result prints
  `kb_load` and `fatality` (nvram `auto-boot=false`, reboot to recovery). Method: decmpfs aware search through
  `hfsplus.Volume.read_file`, then `llvm-objdump-21 --macho -d --triple=thumbv7-apple-ios` on the extracted binary
  (the first 0x30 bytes of `__text` are ARM, start at 0x24a8; string file offsets are 0x1000 below their vmaddr).
- `systembag.kb` format: bplist `{_MKBWIPEID: 0x42414731 ('BAG1'), _MKBIV: 16 B, _MKBPAYLOAD}`. keybagd asks
  AppleEffaceableStorage for the `BAG1` locker (0x34 bytes: id word, iv, aes 256 key), requires id and iv to match the
  file, decrypts the payload (AES-256-CBC PKCS7) to a bplist `{KeyBagKeys, OpaqueStuff}` and gives `KeyBagKeys` (DATA and
  SIGN TLVs) to the kernel (`kb_deserialize`, `kb_set`).
- Offline generation is implemented: `effaceable.py` (plog unit: xor header, crc chain, `kL` lockers), `keybag.py`
  (keybag blob with all class keys wrapped by the device key, systembag plist, synthetic key 0x835 derived like
  `cdma.c`), `nandimg.write_effaceable_unit` (plog block, page 16 of every ce, as openiboot reads it),
  `nand-build` options `--no-keybag`, `--keystore-seed`, `--uid-selector`, `--keybagd-console`. The uid selector value
  was a guess in this session (see session 10 for the measured value).
- Debug trick: `--keybagd-console` makes `/var/logs/keybagd.log` a symlink to `/dev/console`, so keybagd's messages
  reach uart0. It shows the real failure: `loadBlastableBytes: Can't find EffaceableStorage kext!`. The effaceable
  service does not exist, so the plog lockers are never read (no plog page load appears in the FMI page trace).
- Why: `AppleEffaceableNAND` matches an `IOFlashMedia` with `Content Hint = Effaceable`, which only the
  `IOFlashPartitionScheme` can publish (name to hint mapping: boot, plog, nvrm, firm, fsys ...). With the session 4 score
  patch the FTL wins the shared default match category and the scheme never starts. Giving the scheme its own
  `IOMatchCategory` instead of `IOProbeScore 4` (same length plist edit, scratchpad `kernel_cat.macho`) makes IOKit start
  both: the scheme runs after the FTL, reads the partition table (page 0 of chip 0), `waitForFBBTService` reports
  `AppleNANDFTL status :ready` and the boot still reaches `BSD root: disk0s1s1`. This also explains the old deadlock
  (the scheme waits for the FTL while the FTL could not start in the same category).
- Still open at the end of session 9: even with the scheme running, `AppleEffaceableNAND` does not start (solved in
  session 10 below).

## Session 10: scheme blocked on the factory BBT, keybag accepted (2026-11-21)

- Root cause of the missing effaceable service: `IOFlashPartitionScheme::createPartitionDevices` (0x80624a44) walks the
  32 ptab slots (16 bytes each at ptab+0x400, tag stored reversed: `plog` is `golp`), creates one
  `IOFlashStoragePartition` nub per entry, attaches and registers `boot`, `fbbt` and `fsys` nubs immediately, then calls
  `waitForFBBTService` (0x80623400). That waits for the `AppleNANDFTL` service and then loops on
  `waitForService(AppleNANDFactoryBBT)` with a 20 s timeout, logging `AppleNANDFTL status :ready` on every timeout.
  `AppleNANDFactoryBBT` matches the nub with `Content Hint = Bad Block Table`, which only an `fbbt` ptab entry
  produces. Our table had no such entry, so the scheme waited forever and never registered the `plog`, `nvrm` and
  `firm` nubs. Fix: `nandimg.DEFAULT_PARTITIONS` now includes `fbbt` (block 12, one block). Result:
  `AppleNANDFactoryBBT::start: ready`, `[effaceable:INIT] found current generation, 1, in group 0`, `started`.
- The scheme match category patch is now reproducible: `kernelpatch.py`, `fourscore-tools kernel-patch
  --scheme-match-category`, then `kernel-prep`. It needs the decrypted kernelcache, not the old score patched one.
- keybagd then loaded the BAG1 locker and the kernel answered `kb_deserialize=e00002c9` (kIOReturnInternalError) for a
  keybag built with uid selector 1. The cdma debug log (`-global s5l8930-cdma.debug=on`) shows every hardware key AES
  context the kernel programs (configs 0x00020100, 0x00030100, 0x00120102 around key 0x835) has selector bits 22:21
  equal to 0, so `keybag.DEFAULT_UID_SELECTOR` is now 0. With it: `AppleKeyStore:cp_key_store_action(1)` and
  `main: System Keybag loaded`, and launchd goes on to start SpringBoard, lockdownd, mediaserverd and the rest.
- Tracing method used (no ARM gdb on the host): `qemu-system-arm -s -S` plus a small python gdb remote client that
  sets `Z0` breakpoints on thumb addresses, logs registers and memory at each hit, steps over and continues. The kernel
  macho can be disassembled in place with GNU objdump (`-b binary -m arm -M force-thumb --adjust-vma=0x80043000`, which
  is the `__PRELINK_TEXT` vmaddr minus its file offset).
- Next failure: `AppleNANDLegacyFTL::readRegion: failed to read region 1` (`Failed to read syscfg region`), then after
  a display and system sleep transition `panic ... ARM7M failed to stop ... Danger to Manifold!`
  (AppleARM7M.cpp:247) and a write to the FTL after it was quiesced.

## Session 11: ARM7M stop on sleep, idle sleep disabled (2026-11-21)

- Cause of the sleep: userspace (the sleep assertion logic) calls `IOPMrootDomain::setAggressiveness(3, value)` with
  `0x7fffffff` and `0` in alternation while daemons start. A few seconds after the last `0x7fffffff` the root domain
  powers the system down (`AppleNANDFTL::setPowerState: going to sleep`). With `value` forced to 0 (sleep never) the
  system stayed up for 7 minutes with SpringBoard, lockdownd and the other daemons running. The traced hit address was the
  stub at 0x8023a86c, found with the new `fourscore-tools trace` command (`gdbtrace.py`).
- AppleARM7M stop path (`AppleARM7M.cpp:247`): the sleep path clears the run bit by writing 0 to the control word at
  `+0x100`, polls up to 1000 reads for bit 2 to clear, then polls up to 50 reads for bit 1 (stopped). The iop model only
  reacted to a halt (0x10) or run (bit 0) write, so a plain 0 write left the core running and the kernel panicked. The model
  now stops the core on any write without the run bit (`iop.c`, qtest `iop/halt-and-run`).
- With that fixed, the sleep goes on to a kernel NULL dereference in a driver power callback (pc 0x80736190, object
  `[this+96]` is NULL) after `AppleS5L8930XUSBArbitrator::setPowerState` times out after 11 s. There is no usb model, no
  rtc and the pmu is barely used, so a real sleep and wake cycle is out of reach for now.
- Static patch `kernelpatch.patch_disable_idle_sleep` (`kernel-patch --disable-idle-sleep`) replaces the 12 byte thumb stub
  of `setAggressiveness` (file offset 0x8023a86c - 0x80001000, kernel `__TEXT`) by `cmp r1,#3; it eq; moveq r2,#0;
  movs r3,#0; b.w` onto the real entry, so the sleep timer is always 0. Kernel `__TEXT` maps with
  `--adjust-vma=0x80001000` in objdump, `__PRELINK_TEXT` with `0x80043000`.
- `nand-build` now also writes `/var/mobile/Library/Preferences/com.apple.springboard.plist` with `SBAutoLockTime = -1`
  (`devprefs.py`, `--allow-autolock` disables it). It did not stop the sleep by itself, since the sleep comes from the
  kernel timer, but it keeps SpringBoard from locking the screen while there is no way to wake it.
- Still open: `AppleNANDLegacyFTL::readRegion: failed to read region 1` (`Failed to read syscfg region`). The path is
  `readRegion(region, buf, size)` at about 0x807875ec: region 0 calls the function pointer at offset 32 and region 1 the
  one at offset 28 of a global callback table at 0x80797960 + 0x44 (zero in the file, filled at runtime). A null pointer
  prints `unsupported region`, so the pointer is set and the callback returned 0, meaning the data it reads is missing or
  invalid on our flash. Also `mediaserverd` respawns in a loop, the RTC is missing and AppleRGBOUT cannot find a display
  driver (`could not locate TVOUT driver`).
- Reproduce the current boot: `kernel-patch --scheme-match-category --disable-idle-sleep --out ../firmware/kernel-cat-nosleep.macho`,
  `kernel-prep ... --out ../firmware/boot-nosleep.fsb`, `nand-build --out ../firmware/nand-h.img ...`.

## Session 12: syscfg region 1 (2026-11-21)

- `readRegion(1)` calls a callback (function pointer at +28 of the callback table, found with `fourscore-tools trace --addr
  80787632`, target 0x80774014). It is a thin wrapper around a special page reader at 0x80774780 that scans the last blocks
  of the flash for a 16 byte page name, the same search used for `NANDDRIVERSIGN` and `DEVICEINFOBBT`. The name for region 1
  is `DEVICEUNIQUEINFO` (literal at 0x8078cc4b). The buffer is 0x2000 bytes.
- The image builder now writes that special page (CE 0, block 4151, page 2, same layout as the other special pages) with a
  syscfg table from `syscfg.py`: header `gfCS`, size, version, 0, count, then 20 byte entries (reversed tag plus 16 bytes)
  for `SrNm`, `Mod#`, `Regn`, `WMac`, `BMac`. The header layout and the entry data formats are a best guess from the
  iPhone syscfg format, not yet checked against the MobileGestalt parser (strings `syscfg data isn't chicken`, `is too
  short`, `appears to be uninitialized` in the dyld shared cache, near `copySyscfgData`).
- Result: the `failed to read region 1` and `Failed to read syscfg region` messages are gone, the `mediaserverd` respawn
  loop that followed them is gone and the system stayed up for 5 minutes without a panic.
- `gdbtrace.RspClient.connect` now clears the socket timeout after connecting. Before, a breakpoint that took more than 30 s
  of guest boot to hit made the tracer exit with 0 hits.
- Boot recipe: unchanged, but build the image with the current tools (`nand-build --out ../firmware/nand-i.img ...`).

## Session 13: userspace visibility, display never touched (2026-11-21)

- Measured with `-monitor` and `xp`: after a 3 minute boot every register of the display pipe (0x89000000, 0x7000) and the
  clcd block (0x89200000) is still zero apart from the synthetic idle bit, and `-d unimp` shows no access at all to the rgbout
  blocks (0x89100000, 0x89600000) or displayport. Only the scaler (0x89300000) is touched. So AppleCLCD and AppleRGBOUT
  attach but never initialise their hardware, which they only do once userspace opens and powers a framebuffer.
- The `TVOUT` and `verify_swap failed` messages belong to the secondary RGBOUT controller, the panel is AppleCLCD, so they are
  probably not the blocker.
- `Loading syscfg.` is printed by the kernel (AppleDiagnosticData), it is not a hang marker. The uart log has no
  userspace output, so a new tool lists processes: `fourscore-tools ps` (qemu started with `-s`, the stub stops the guest while
  the client is attached, `detach` lets it run on). It walks the xnu allproc list from the `kernproc` pointer
  (0x802f44e8, symtab `_kernproc`), le_prev of an entry is the previous entry because p_list is the first member, and the
  p_comm offset is found by searching proc0 for `kernel_task`. Module `kernelps.py`, tests `test_kernelps.py`.
- Result at about 4 minutes: launchd, SpringBoard (pid 16, never respawned), configd, syslogd, notifyd, powerd, mediaserverd,
  locationd, apsd and about 30 other daemons run. `lockdownd` is not in the list. `securityd` and `assetsd` respawn in a loop
  (new pids every few seconds, each followed by `ReportCrash`).
- Dead end: mirroring syslog to the console through `/etc/asl.conf` (rules `file /dev/console` and `broadcast`) produced no
  output; this syslogd only knows the actions store, store_dir, access, ignore, broadcast and notify, and also reads
  /etc/syslog.conf, which the rootfs does not have (the rootfs has no free blocks to add one). The hook was removed.
- Reading crash logs back from the data volume is not possible yet (there is no FTL read side in the tools).

## Session 14: i2c completion bit, the PMU and the RTC (2026-11-22)

- `AppleARMPE::getGMTTimeOfDay` waits for the `IORTC` resource (`waitForService`, 30 s) and then calls `getGMTTimeOfDay` on
  it. The device tree has no `rtc` node and no `no-rtc` property, so `IORTC` can only come from the PMU children: the
  `AppleD1815PMURTC` nub (kext AppleDialogPMU, which derives from `AppleARMRTC`) is created by `AppleD1815PMU::start`.
- `AppleD1815PMU::start` (0x8073680c) never got past its first register read. `fourscore-tools trace` with one `--addr` per
  checkpoint showed the call into the iic nub transfer (0x80734832) never returning, although the model had seen the read of
  pmu reg 0 (`-d unimp` showed exactly one `d1815: read reg 0x00`).
- Cause: the iOS `AppleS5L8920XI2CController` interrupt handler (0x8069eb2c) reads status (reg 0x0c), treats bit 5 (0x20) as a
  nak and bit 4 (0x10) as the end of a transfer, then writes the status back to clear it. Only after that it reads the data
  fifo. The model set only bit 0 (the iBoot convention), so the handler logged a spurious interrupt and the transfer wait
  loop (0x8069e8e8, flag at +0x94) never ended. Before this, only naks (absent devices on i2c2) had ever happened, which is
  why the bug stayed hidden.
- Fix: `i2c.c` sets bit 4 on success next to bit 0 (a nak still sets bit 0 and bit 5 only). The qtest
  `i2c/pmu-write-read` and `i2c/nak-absent-address` check both, 46 qtests pass.
- Result: `AppleD1815PMU::start` completes (DOWN converter voltages, `AppleUSBCableDetect 1`, `USBHost`), the `RTC did not
  show up` message is gone and the system stays up (6+ minutes, no panic).
- New state at 4 to 10 minutes (`fourscore-tools ps`): only launchd, launchctl (pid 2, still alive), UserEventAgent, notifyd,
  configd, syslogd, SpringBoard (16), CommCenterClassic and DataMigrator (18, new). Session 13 reached about 35 daemons at
  4 minutes, so the boot now stalls earlier. `DataMigrator` is `OnDemand` (started when SpringBoard looks up
  `com.apple.datamigrator.dz`), `lockdownd` is not on demand but still absent, so launchd itself looks stalled. Samples of the
  guest pc are always in kernel mode (vm and lock code, plus the GPIO interrupt controller loop at 0x806a4448 and a status
  handler at 0x80764aec, about 5 hits per second), never in user mode.
- Open: `AppleD1815PMU::_readADCGated(n)` fails with `ADC read bad state: 1`. The driver writes reg 0x30 = 0x23, reg 0x33 =
  0x10, reg 0x30 = 0x33 (start bit 0x10 as modelled), and uses regs 0x14 (event, write to clear), 0x15 and 0x16 (masks) plus the
  pmu interrupt line, so it waits for an adc done event interrupt that the model never raises. Needs a pmu event register
  model and a gpio interrupt input for the pmu (device tree `interrupts` is 0x0d, 0x01).
- Open: why launchd stops spawning daemons now (candidates: a blocked launchctl, the missing pmu interrupts, the real clock).
  The tools have no thread level view; a kernel thread dump (task threads queue, wait event, saved context) would make this
  and the earlier securityd and assetsd crash loops tractable.
- Debug tips: kernel disassembly with `objdump -D -b binary -m arm -M force-thumb --adjust-vma=0x<start>` on a chunk cut from
  the macho at `vma - 0x80043000` (prelink text). Do not enable `-trace memory_region_ops_*`, it writes about 90 MB/s.

## Session 15: pmu interrupt, gpio interrupt controller (2026-11-22)

- Correction to session 14: the loop at 0x806a4448 (about 5 hits per second) is the main vic driver (vector register at
  0xf00, per pin config at 0x100 + 4 * pin), not the gpio interrupt controller. The gpio ic driver (`AppleS5L8930XGPIOIC`
  style, kext text at 0x809e8e00 to 0x809e9b80) accesses its registers through the raw helpers at 0x809e9084 (read) and
  0x809e908c (write); its virtual register read and write are vtable slots 0x370 and 0x374.
- gpio ic register map (offsets inside the gpio block, 6 groups of 32 pins, group stride 4):
  - `0x800 + 4g` mask set (write 1 to mask), `0x840 + 4g` unmask (write 1), `0x880 + 4g` status (read: pending and not
    masked, write 1 to clear a latched edge), `0xc00` one bit per group that has status.
  - Init (0x809e9a34) writes 0xffffffff to 0x800 + 4g and 0x880 + 4g for every group (mask all, clear all). Enabling a level
    pin (0x809e8ff8) first clears its status and then unmasks it. The handler (0x809e9828) reads 0xc00, then the status of
    the highest group, takes the highest pin, acknowledges edge pins before and level pins after the client handler.
  - The per pin word at 4 * pin holds the driver's shadow config; bits 3:2 equal to 1 mean level sensitive.
- pmu event registers (derived from the register traffic, no disassembly of the handler): the driver writes the masks
  0x0c to 0x11 as `ff 5f ff ff ff ff`, which leaves only bit 5 of 0x0d enabled. The matching status registers are 0x01 to
  0x06 (mask = status + 0x0b); status 2 bit 5 is the adc done event the openiboot sources already poll. The interrupt
  handler reads all six status registers and never writes them back, so they clear on read. The pmu line is gpio pin 13
  (device tree `interrupts` = 0x0d, 0x01).
- `_readADCGated` (0x80732b38) starts the conversion (reg 0x30 = mux, 0x33 = 0x10, 0x30 start) and sleeps on its command
  gate until the event handler at 0x8073251c moves its state word (+0x80) from 1 to 2. The old `ADC read bad state: 1`
  was that wait timing out.
- Model changes: `gpio.c` implements the interrupt controller above (the `pin` named inputs 0 to 191, the sysbus irq is
  raised while any group has status, `-d unimp` logs every ic access with the guest pc); `pmu-d1815.c` has the
  event and mask registers, clear on read events and an `irq` output; `s5l8930.c` wires pmu `irq` to gpio pin 13.
  Three new qtests under `/fourscore-n90/gpio-ic/` (49 pass in total).
- Result: no more `ADC read bad state`; the first version (events cleared only by write) made the level pin re-fire
  forever (1.5 million status reads in 2 minutes), clear on read fixed it. The boot now reaches `AppleRGBOUT` display
  init (`TVOUT SHUT DOWN PROBLEM`, `RGBOUT did not reset in 5 msecs`, `clk_down_ready is not set`), no panic.
- Still open: after 4 minutes only launchd, launchctl (pid 2, alive), UserEventAgent, notifyd, configd, SpringBoard and
  syslogd exist (no DataMigrator this time, no lockdownd). A thread level view in `kernelps.py` needs the xnu task and
  thread struct offsets (proc to task pointer, task threads queue, thread wait_event and saved pc); none are known
  because the kernel has no thread symbols, so they have to be found from the kernel's own code (for example the
  `thread_block` or `ps` style paths). Next candidates: that thread view, the AppleRGBOUT clock and reset registers
  (display), other devices that wait on interrupts the models never raise.

## Session 16: uart5 interrupt storm, cdma flush, thread view (2026-11-22)

- Finding: a vic status dump over the gdb stub (`Qqemu.PhyMemMode:1`, then plain `m` reads of 0xbf200000 + bank * 0x10000,
  registers +0x00 status, +0x08 raw, +0x10 enable) showed bank 0 line 27 (uart5, `S5L8930_UART_IRQ(5)`) asserted forever
  while the guest burned two host cores (about 25 percent of guest samples inside the vic handler at 0x806a4448 and the irq
  vector 0xffff0018). A register trace (`-trace 'exynos_uart_*'`) showed the iOS driver reading utrstat and writing 0 back
  1.5 million times in 20 seconds and never touching uintp.
- Cause: the stock `exynos4210.uart` model drives its irq from uintp/uintsp/uintm and keeps the tx threshold asserted
  whenever the tx fifo is empty. The Apple uart keeps the samsung layout but reports interrupts as sticky flag bits in utrstat
  (bit 4 rx threshold, bit 5 tx threshold, bit 9 rx timeout, write one to clear) gated by ucon enables (bit 12 rx threshold,
  bit 13 tx threshold, bit 9 rx timeout). With uintm written to 0 the exynos model raised the line once and nothing could
  clear it. This storm is also why session 14 and 15 saw only 7 to 10 processes at 4 minutes.
- Fix: new `hw/arm/s5l8930/uart.c` (`s5l8930-uart`, all 7 ports, same chardev wiring) with that flag scheme, a one byte rx
  threshold, an instantaneous transmitter (tx threshold raised per byte sent and when the driver enables it) and plain storage
  for the other registers. 4 new qtests (`uart/...`). Result: the vic is quiet, host cpu use drops, and the system reaches about
  35 processes in 3 minutes (CommCenter, mediaserverd, powerd, wifid, locationd, apsd and so on, same set as session 13 but
  now with a working pmu and rtc).
- Second spinner (kernel thread at 0x807c20f8, `AppleS5L8920XDMA` style code in the prelinked text): the driver stops a dma
  channel by writing ctrl | 0x4 and polling ctrl bit 21 (0x200000) forever, then writes ctrl | 0x2 (the abort, with the
  flushed bit it read still set), ors in 0x18 and reads +0x10 and +0x14. It was channel 17, the spi2 rx channel (peripheral
  fifo 0x82200020, channel 16 is the tx side at 0x82200010; spi2 is the baseband spi per the device tree), so some baseband spi
  transfer is being cancelled. `cdma.c` now models
  the flush request: ctrl write with bit 2 stops the channel and makes ctrl read bit 21, an abort (exact 0x2 or any value
  with bit 1 once the flushed bit is set) clears it. 2 new qtests (`cdma/...`, 55 pass in total). The read of +0x10
  (current memory address of the transfer) is still unmodelled and returns 0.
- Thread view: `fourscore-tools ps --threads [--pid N]` (kernelps.py `walk_threads`). Offsets were read from the kernel code
  and verified on a live guest: proc +12 task, task +0x28 thread queue head, thread +0x230 link holding the next thread's
  base address (the ring ends at the head), thread +0x0c wait queue, +0x10 wait event (64 bit), +0x18 state, +0x44
  continuation, +0x48 continuation argument, +0x6c priority, +0x4cc task, +0x5d0 thread id (64 bit). A thread with a wait queue
  is blocked in assert_wait; 0x8000f401 is the mach message receive continuation, 0x801ab695 the bsd msleep continuation.
  kernel_task has about 84 threads, a full dump of it takes a few seconds (one 1.5 KB read each). 7 new pytest cases (142 in
  total, mypy --strict clean).
- Tooling tips: read model registers of a running guest with `Qqemu.PhyMemMode:1` over the stub, sample the guest pc with
  repeated attach, `registers()`, detach (about 20 samples in 10 seconds), and identify a spinning kernel thread through the
  frame pointer chain (r7 is the thumb frame pointer, `[fp+4]` is the return address). The kernel symtab is too sparse to
  name continuations (nearest symbol is misleading), disassemble them instead; prelinked kext text is at file offset vma -
  0x80043000 and is mostly thumb2, while some kernel text (idle loop at 0x80072c50) is arm mode.
- Still open: `lockdownd` (OnDemand false in its plist) and `usbmuxd` never appear in the process list while `securityd`,
  `assetsd` and `ReportCrash` pids keep growing (about 40 pids per 3 minutes, so short lived children respawn). Find the
  crashing jobs (a breakpoint on the kernel's user exception or exit path, the thread view shows only survivors), spi2
  (baseband) dma transfers that never complete, the AppleRGBOUT clock and reset registers (display).

## Session 17: lockdownd crash was our syscfg header (2026-11-22)

- New tools: `fourscore-tools watch` (polls the process list through the gdb stub and prints starts and exits, found the
  flapping jobs by name), and `fourscore-tools exits --out FILE` which breaks on the kernel's `exit1` (the P_LEXIT store at
  0x8019ea4a, r4 = proc, r6 = wait status) and logs pid, name, exit code or signal. For a signal death it also decodes the
  crashing thread's saved user registers (thread +0x288 points at r0-r12, sp, lr, pc, cpsr, fsr, far), an r7 frame chain and
  the code bytes at pc. The current thread is TPIDRPRW, read over the stub as register 275 (the secure banked copy, 278 is
  the non secure one; the stub lists all cp15 registers in `system-registers.xml`). `RspClient.read_register` and the
  `annotate` hook of `gdbtrace.trace` were added for it. Start the tracer only after SpringBoard exists and never kill it
  mid run (a stale breakpoint stop packet then breaks the next client): reboot instead.
- Result of the first run: `lockdownd` died with SIGSEGV on every start, `securityd`, `assetsd` and `ReportCrash` exit with
  code 0 (they are on demand daemons that idle exit, not crashes). The pid growth of sessions 13 to 16 was lockdownd
  respawning.
- Root cause: the saved registers held the syscfg tags (r0 = 0x53724e6d "mNrS", the reversed `SrNm`). The lookup in the dyld
  cache (function at cache offset 0x13a8660, found by searching the cache for the code bytes at pc) reads the entry count
  from word +0x14 of the table, starts entries at +0x18 and compares tags 20 bytes apart. `syscfg.py` (session 12) put the
  count at +0x10 and entries at +0x14, so the first tag was read as an entry count and the loop ran off the end of the table
  (fault address 0x10800004). Fix: six word header (magic, size, version, 0, 0, count), `HEADER_BYTES = 0x18`, a test pins
  the layout. Image rebuild needed: `nand-build --out ../firmware/nand-k.img --rootfs ../firmware/rootfs/rootfs.hfs
  --keystore-seed 1 --keybagd-console` (4 seconds). Note the dyld cache is slid per boot (the same function showed up at
  0x315bd682 and 0x316d6682), so map crash addresses by code bytes, not by absolute address.
- Result with `firmware/nand-k.img`: `lockdownd` (pid 22) starts once and stays up, no ReportCrash loop, 15 minutes up with
  no panic. SpringBoard has launched `MobilePhone` and `Setup` (the first run assistant). The guest is idle about half of
  the time but qemu still uses 200 percent host cpu (suspect the iop second core).
- Remaining console noise, all missing hardware and judged harmless for now: `isBlockFactoryBad` uncached query warning
  (about 1500 lines), baseband spi `SRDY Timeout` and AppleSerialMultiplexer fatal error (no baseband), SDIO/wifi clock
  unstable (no wifi), `AppleCD3282Mikey`, `AppleMPU3100`, `AppleAP3GDL`, `AppleCT700` probe failures (sensors and audio
  codec), nvram CHRP header signature, JPEG reset, `RGBOUT did not reset in 5 msecs` (display, see below).

### High host cpu use while the guest idles (fixed in session 87)

- `top -H` on qemu shows the `CPU 1/TCG` thread (the iop, the ARM7M io firmware core) at 70 to 80 percent and `CPU 0` at
  25 to 40 percent while the guest is half idle, about 200 percent for the whole process.
- Cause: the iop firmware idle thread spins by design. Sampling the second core through the stub (`Hg2`, then `g`, reads and
  the r7 frame chain, thread 2 is the iop with its own address space) always gives the chain 0xe8ac, 0xb4c, 0xfcb4: the
  thread entry at 0xfc90 runs the idle function at 0xb40, which is `loop: bl 0xe898; b loop`. 0xe898 is the scheduler yield,
  and its only visible work is reading the pmgr timebase (0xbf102004 then 0xbf102000, twice) in the routine at 0xbb5c. The
  firmware has a wfi routine at 0x610 (`mcr p15, 0, r0, c7, c0, 4`) but the idle thread never calls it.
- Tried: nap 300 us with the big lock released after every 64 timebase reads by a secondary cpu (in `pmgr_read`). The iop
  thread dropped to 15 percent, but every boot then panicked on cpu 0 (`kernel abort type 4`, fault address 0xc0144004 or
  0xc0144010, pc 0x8007c340 in the idle path) while 8 unthrottled boots never did, so the change was reverted. A safer fix
  would be to halt the iop vcpu until its next interrupt when it enters the idle function (needs the cpu halted state, not a
  host sleep) or to ignore the cost. Interesting side finding: slowing the iop is enough to make the kernel fault, so there is a
  timing sensitive interaction between the kernel and the iop that may bite again.

## Direction after session 16: boot issues first, then commit, then display

- Order of work (user, 2026-11-22): first iron out the remaining boot issues over the next few sessions, then commit once
  (only when the user says so), and only then start display and graphics, whose goal is to see the Apple logo and iOS on
  screen for the first time.
- Boot issues, in priority order: (1) `lockdownd` (OnDemand false) and `usbmuxd` never appear while `securityd`, `assetsd` and
  `ReportCrash` respawn (a tracer for kernel signal and exit paths is the planned tool), (2) spi2 is the baseband spi per the
  device tree, its cdma channels 16 and 17 never complete and cdma +0x10 is unmodelled, (3) `isBlockFactoryBad` spam, nvram
  auto-boot error, SDIO clock, (4) a 15 minute boot without panic.
- Display notes for later: the boot args `Video` struct is empty (`kernelboot.py` `pack_boot_args`), 8 MB of VRAM is reserved at
  `VRAM_BASE`, `displaypipe.c` models an iBoot-style scanout (windows at 0x89000000 + 0x4000/0x5000, 640x960), the logo
  `applelogo@2x.s5l8930x.img3.dec` is an iBootIm (lzss), QuartzCore has a `CA_NO_ACCEL` switch and there is no SGX model.

## Session 18: boot framebuffer and the Apple logo (2026-11-22)

- Plan: milestone 1 boot framebuffer, milestone 2 let the iOS drivers initialise the display hardware, milestone 3 SpringBoard
  through the software renderer (`CA_NO_ACCEL`).
- Milestone 1 done. `kernel-prep --logo firmware/decrypted/applelogo@2x.s5l8930x.img3.dec` renders the logo into an xrgb8888
  640x960 framebuffer (`bootlogo.py`) and adds it to the bundle as a segment at `VRAM_BASE` (0x5f000000). `pack_boot_args` now
  fills the Video block (base `VRAM_BASE`, display 1, rowbytes 2560, 640, 960, depth 32); `--no-video` restores the empty block.
- iBootIm format: 8 byte magic `iBootIm\0`, adler32 at 8 (covers bytes 12 to the end), compression `lzss` and colorspace
  (`grey` is gray plus alpha per pixel, `argb` is four bytes), both byte reversed, then u16 width and height at 0x14, lzss data
  at 0x40 (same okumura variant as the kernelcache, `lzss.decompress_raw`). The apple logo is grey 132x164 and stores alpha
  inverted: the visible value over black is `gray * (255 - alpha) / 255`.
- The board parses the Video block of the bundle's boot_args and calls `s5l8930_displaypipe_set_boot_fb`, which the display pipe
  stores and reapplies in its own reset hold (programming it from a board reset hook was lost: the device reset ran later).
  Window a is enabled with xrgb8888 and the clcd scanout bit is set, which is the state iboot leaves behind.
- Result: a headless boot (`-display none`, monitor `screendump`) shows the logo centered on black from the first second and it
  was unchanged when checked again after 90 seconds (SpringBoard already running); the kernel does not draw its verbose text on the framebuffer (serial=3 sends it to uart0).
  The `ppm` to `png` conversion used for checking is a few lines of `zlib` and `struct`.
- New tests: `tests/tools/test_bootlogo.py`, three video tests in `test_kernelboot.py`, qtest `displaypipe/scanout` (memwrite into
  dram, program window a, `screendump` through the hmp, compare pixels). 56 qtests pass.
- Seen in the log during the new boot (input for milestone 2): `AppleRGBOUT verify_swap_gated ... failed mIsDPOut: 0 mDPDriver: 0
  fTVOUTDelegate: 0` (SpringBoard already submits swaps), `AppleRGBOUT: TVOUT device is detected`,
  `AppleM2ScalerCSCDriver: Added framebuffer device: AppleRGBOUT`.

### Session 18, milestone 2 findings so far (display drivers)

- `-d unimp` now also logs the display pipe and clcd models (`displaypipe:` and `clcd:` lines with the guest pc).
- The RGBOUT noise is the TV-out path, not the panel: the log says `isMainDisplay = 0` and `AppleM2ScalerCSCDriver` only
  registers RGBOUT. RGBOUT uses display pipe 1 at 0x89100000 and the block at 0x89600000 (writes seen from pc 0x80942xxx, reset
  handshake at 0x89600004 and 0x89600008 expects a status bit the model never gives). The panel is AppleCLCD plus display pipe 0
  (0x89000000), the clcd block (0x89200000) and the dsim at 0x89500000.
- AppleCLCD `start_hardware` (kext at 0x808a0000) reads CLCD+0x60 and CLCD+0x50 (pc 0x808a220a and 0x808a223e). If
  `(reg60 & 0x7ff)` and `(reg60 & 0x7ff0000)` are both non zero and `reg50 & 1` is set it adopts the display iboot left running
  (sets a flag at +0x61 and keeps going), otherwise it powers everything down. Before this session both read zero, so the panel
  path never initialised. `displaypipe.c` now sets CLCD+0x60 to `((640 - 1) << 16) | (960 - 1)` (openiboot VIDTCON2) together
  with the scanout enable, and the driver then writes pipe 0 +0x2064, +0x105c, +0x1054, +0x205c and clcd +0x00 = 4, then reads
  clcd +0x18 and goes quiet.
- Open: after that SpringBoard still only calls `IOMobileFramebufferUserClient::set_hotplug_notify` once (probably the RGBOUT
  client), nothing touches pipe 0 afterwards, so it is not yet known whether AppleCLCD publishes its framebuffer service or what
  SpringBoard is waiting for. Next: find the end of `AppleCLCD::start`/`start_hardware` (interrupt source creation, lines 41 and
  42, `Could not create the interrupt source`), then what CoreAnimation needs to open the main framebuffer (a gdb stub walk of
  SpringBoard threads with `fourscore-tools ps --threads --pid`), then model the RGBOUT reset handshake for the external path.

### Session 18, milestone 2 results (AppleCLCD now starts, vblank irq flows)

- Root cause of the dead panel path: `AppleCLCD::start_hardware` calls `function-lcd_enable` (phandle 0x59, the
  `/arm-io/mipi-dsim/lcd` node, `lcd,pinot`) and blocks until `ApplePinotLCD` publishes. `ApplePinotLCD::start` (kernel
  0x808817fc) returned false because the device tree `lcd-panel-id` is zero (iboot fills it from the panel over mipi).
  `kernelboot.py` now sets it (`LCD_PANEL_ID` 1, bits 5:3 select the panel class, 0 gives class 1). Result: the log shows
  `ApplePinotLCD: _lcdPanelID: 0x00000001 _lcdPanelClass: 1`, `AppleCLCD::start_hardware` completes (dither table setup,
  `AppleM2ScalerCSCDriver: Added framebuffer device: AppleCLCD`) and SpringBoard opens the CLCD framebuffer client.
- How it was found: the `trace` tool on checkpoints inside `start_hardware` (0x808a201c to 0x808a25a6) showed the call at
  0x808a2352 never returned; the callee is the AppleARMFunction lookup for `function-lcd_enable`.
- The pipe register file (kernel 0x8089xxxx): the iOS driver programs the windows through a command fifo, `+0x103c` takes a
  header word (`0xa0360009`) then address and value pairs (addresses like `0x1203c`, `0x14044`), `+0x1034 = 8` commits and
  `+0x1028 = 1` kicks it. The clcd block gets timing at `+0xa0..0xf4` and a dither/gamma lut through the indexed ports
  `+0x34` (index), `+0x38` (data), `+0x3c` (readback).
- Interrupts: the ios isr (0x80893ad0) reads the pipe status `+0x102c`, ands it with the enabled mask kept in the driver
  (`this+0x30c`, value 1 for the panel) and writes the handled bits back, so the status is write one to clear and bit 0 is
  the vertical blank. `displaypipe.c` now latches bit 0 at 60 Hz (properties `vblank-hz`, `vblank-lines`, defaults 60 and 3)
  and drives irq 42 and 41 from `status != 0` (since 2026-12-29 from `status & mask`, see session 15 in
  `docs/iphone5/kernel-boot.md`). A first pulse based attempt made the isr spin millions of times because it
  returns "not handled" while the status reads zero. qtest `displaypipe/vblank`, 57 qtests, 161 pytest.
- Still open: SpringBoard stays idle after the client setup calls (user client method table at 0x8088c034, 0x18 byte
  entries, selector `(addr - 0x8088c034) / 0x18`; set_hotplug_notify is 0x80884acc and forwards to the framebuffer vtable
  +0x3c8, which for AppleCLCD is a command gate wrapper at 0x808a4264). No swap method is ever called, nothing calls
  `IOMobileFramebuffer::hotPlug_notify` (0x80888a24), and `sendAsyncResult` (0x80885674) ran only three times around
  t=119 s. SpringBoard threads: main thread and workers all sit in mach_msg (user state via
  `kernelps.describe_user_state`, the dyld cache is not slid at 0x2fe00000). Next: find which event the client waits for
  (the vsync notify registration, selector 0x808849e0 got a callback address and a port), then deliver vsync messages from
  the isr path, then model the pipe command fifo so swaps reach the scanout. The RGBOUT reset handshake is still unmodelled.

## Session 19: SpringBoard was blocked in swap_wait (2026-11-22)

- Found with a user and kernel view of one SpringBoard thread. The main thread (tid 0x145) sat in `psynch_mutexwait` (bsd
  syscall 0x12d, arg r3 is the owner tid), the owner (tid 0x3a4) sat in a `mach_msg` that the kernel serves itself. Its kernel
  stack (thread +0x4b4 is the kernel stack pointer, scan the stack up to the 16 KB boundary for thumb return addresses
  and name them with the kernel symtab) showed `IOUserClient::externalMethod` -> `IOMobileFramebufferUserClient` selector 0
  (0x8088406d) -> `IOCommandGate::runAction` -> `commandSleep`.
- Selector 0 is the swap wait: it looks the swap id up in the framebuffer's swap list (fb +0x204 current swap, +0x208 queue)
  and sleeps on `fb + 0x208` until the swap completes. The wait event of the sleeping thread is that address, so
  `event - 0x208` is the framebuffer object (0xc829a000 for AppleCLCD in every boot so far). Method table note: the
  user client table at 0x8088c034 has 39 entries of 0x18 bytes, selector 15 (0x808849e0) is `set_hotplug_notify`
  (the earlier note that named 0x80884acc was off by one). Nothing in the kexts calls `hotPlug_notify` (vtable +0x3dc), it is
  only for external displays and the panel does not need it.
- How a swap finishes (AppleCLCD kext): the driver writes a command fifo packet through pipe +0x103c (header word
  `0xa0` in the top byte, word count in bits 23:16, sequence token in the low half, then address and value pairs), then
  `+0x1034 = 8` commits it. Completion is seen by the work handler at 0x80897530: it reads the live status `+0x102c`, needs
  bit 8 (0x100), acknowledges it, compares `+0x1048 & 0xffff` with the token it keeps at `this + 0x1b48` and then calls the
  completion at vtable +0x348 (0x80888064), which frees the swap and wakes the waiter. The isr (0x80893ad0) acknowledges
  only the bits in its enabled mask (1), so bit 8 must be set together with the vblank bit to survive until the handler reads it.
- `displaypipe.c` now models this: header latch, a commit that executes at the next blank, `+0x1048` = token and status bit 8.
  qtest `displaypipe/fifo` (58 qtests pass), 161 pytest, mypy clean.
- Result: with `-d unimp` a three minute boot shows 478 committed packets, each followed by a matching token read, and the
  swap wait no longer blocks. All packets are identical and write zeros to the window and layer registers (27 pairs, three
  values are 0x00ff0001 to 3), so SpringBoard only sends blank swaps so far and the screen still shows the logo (the
  model drops the packet words, it does not apply them yet).
- Open: why the swaps carry no surface. The swap object keeps its layer memory descriptors at swap +0x0c, +0x10, +0x14 and
  the layer flags in +0xc4 (0x80000007 on the stuck swap). After the first blank swaps SpringBoard goes idle again, so it
  is waiting for something else before it renders (candidates: other daemons, the lock state, the missing baseband). Next:
  look for the surface path (swap_set_layer selectors), apply packet words to the window registers, then see what
  SpringBoard draws.
- New tool: `fourscore-tools kstack --kernel firmware/kernel-cat-nosleep.macho --pid N [--tid HEX] [--raw]` (qemu with `-s`).
  It prints a kernel backtrace for every thread of the process that sleeps in the kernel without a continuation, or for one
  tid. Thread +0x4b4 holds the thread_kernel_state at the top of the 16 KB kernel stack. The saved sp is not known, so the live
  frames are rebuilt from the r7 frame chain (walking down from the stack top, a record is live when its previous r7 names a
  record already found) and each return address must follow a call instruction (checked against the kernelcache file), which
  drops function pointers and stale words. `--raw` lists every word that passes the call check, stale ones included. Names
  come from the kernel symtab, which is sparse: treat `sym+0xNNNN` with a large offset as "somewhere after sym", and kext
  addresses print as `kext+0xOFFSET` (the prelink text file offset, add 0x80043000 for the address). Modules:
  `kernelstack.py`, `MachO.symbols()` in `macho.py`, tests in `tests/tools/test_kernelstack.py` (171 pytest).
- The framebuffer and swap object dumps used this session were scratch scripts and are not part of the tools. The `trace`
  tool with many `--addr` flags (39) stalled the guest; four or fewer worked.

## Session 20: the swaps are empty by construction (2026-11-22)

- The framebuffer driver keeps a ring log of every user client call: the log object pointer is at `fb + 0x230` (fb = 0xc829a000),
  500 entries of 36 bytes from log + 12 (word 0 seconds, word 1 microseconds, word 2 value, byte 0x0c type, name at
  +0x0d, 23 chars), write index at log + 4, enable flag at log + 8 (already 1). It holds the names of the last calls (swap_start,
  swap_submit, swap_wait, swap_begin, swap_queue, swap_complete, swap_notify, display_size, set_vbl_notify,
  request_power_change, set_power_state_gated, ...), so the call history can be read from guest memory with the gdb stub.
- The user client method table starts at 0x8088bfa0, not 0x8088c034 (last session's numbering was off). Entries are 0x18
  bytes: object, function (thumb bit set), flags, count0, count1. Index 4 is `swap_start` (0x80883f20), index 5 is
  `swap_submit` (0x80883fb4, three scalars plus a variable struct), index 6 is `swap_wait` (0x8088406c).
  Handler calling convention: r0 this, r1 struct pointer (kernel copy), r2 struct size.
- `swap_submit` struct (0xd8 bytes): word 0 is the swap id. Words 1 to 45 are all zero, so there is no layer, then words
  46 and 47 (1, 1; the very first swap has 0x80000007) and word 48 `0xff000000` (opaque black background). SpringBoard
  submits one such empty swap per frame, at up to 60 Hz while its render server animates, and the same content arrives with
  and without `CA_NO_ACCEL=1`. The kernel side is fine (verify_swap passes, the fifo model completes every swap).
- So the missing piece is above the kernel: CoreAnimation never produces a layer for the display. Candidates: no GL path
  (no SGX model), the software renderer (`CA_NO_ACCEL`, cg-renderer.cpp, needs IOSurface create and lock to work),
  `DisplayPipeStrideRequirements` style IORegistry properties that QuartzCore reads from the LCD and arm-io nodes, or the
  `Setup` app (running here, the device is not activated) not having a context yet.
- The display is powered down late: a `request_power_change` then `set_power_state_gated` (state 3) reach the driver at about
  guest second 207 (also seen at 157 s in another boot), the uart then prints `ApplePinotLCD::_lcdEnable: enable: 0`
  and swaps stop. Not yet known who asks (SpringBoard lock screen timeout, powerd or backlight).
- SpringBoard exit: in one boot (no tracer) SpringBoard (pid 16) was gone at 9 min, in two traced boots (15 min with
  `exits`, nand-k and CA_NO_ACCEL images) it stayed up and `exits` showed no SpringBoard exit, so the disappearance depends on
  timing and is not explained yet. mediaserverd SIGSEGVs once (pc in the media daemon, fault address 8) and respawns.
- New tooling: `nand-build --springboard-env NAME=VALUE` (repeatable), `--springboard-console` (stdout and stderr to
  /dev/console) and `--springboard-root` (debug, run the job as root so it may write the console). They patch the inline
  binary plist `/System/Library/LaunchDaemons/com.apple.SpringBoard.plist` in the copied system volume
  (`hfsplus_patch.set_job_keys`, `set_job_environment`; 173 pytest, mypy clean). The patched plist was verified, but
  even with console redirect and root SpringBoard prints nothing on the uart, so NSLog does not reach the console this way.
- Tracing tips: a `trace` run killed by `timeout` leaves the stub unusable (restart qemu). Use an alarm that sends 0x03,
  clears the breakpoints and detaches. Never put `pkill -f` and its pattern in the same command.
- Next candidates: read SpringBoard and Setup user stacks (needs a software page table walk of the process pmap, the stub only
  reads the current context), count IOSurfaceRoot user client calls (is a surface ever created), find who requests the
  display power change, check what CA reads from the IORegistry for the display.

## Session 21: SpringBoard aborts while opening the AddressBook database (2026-11-22)

- New tool `fourscore-tools kcalls [--seconds N] [--out FILE]` (qemu `-s`, `kcalls.py`): breaks on `IOUserClient::externalMethod`
  (0x80234b50, r0 user client object, r1 selector) and prints a table of calls per process, user client class and selector.
  The class name is read from the live object: vtable slot `vptr + 28` is `getMetaClass`, a `ldr r0,[pc]; bx lr` stub whose
  literal is the OSMetaClass; metaclass `+0xc` is the className OSSymbol, laid out in this kernel as vtable, retain count,
  flags, length (includes the terminating nul), string pointer at `+0x10`. The calling process is the task of the current
  thread (TPIDRPRW) matched against the proc list. `RspClient` gained `set_timeout` and `stop_and_detach`.
- Result of a full boot (about 5 minutes, SpringBoard pid 16): SpringBoard opens `IOMobileFramebufferUserClient` (init
  sequence selectors 7, 15, 22, 8, 33, 27, 17, 19, 3, then the swap calls 4, 5, 6, 8, 9) and `IOSurfaceRootUserClient`, but
  only selectors 16 and 6 of the latter (3 calls in total). Selector 0 (surface create) is called once, by DataMigrator, and
  never by SpringBoard. No GPU accelerator user client is ever opened by any process. So the empty swaps of session 20 match a
  SpringBoard that never creates a drawing surface.
- SpringBoard does not stay alive: `fourscore-tools exits` shows `SpringBoard SIGABRT` at about 186 s (host time) in one boot
  and 433 s in another (the tracer slows the guest), a few seconds after DataMigrator exits 0. The earlier boots in which it
  stayed up for 15 minutes remain unexplained (timing).
- `kernelps.describe_user_state` now also lists strings that the crashing thread's stack points to (`scan_stack_strings`,
  direct c strings and constant CFString headers). The exits tracer runs in the dying process's context, so its user memory is
  readable. For the SpringBoard abort the strings are `/var/mobile/Library/AddressBook/AddressBook.sqlitedb`,
  `com.apple.AddressBook.ABCDBContextCreateWithPathAndAddressBook`, `has_sort_key_prefix`: SpringBoard aborts while creating
  the AddressBook database context. The abort frames are libsystem abort, then four frames in the 0x349xxxxx range (probably
  CoreFoundation) and the run loop, unsymbolicated. The data volume template (`/private/var`) has the directory
  `/mobile/Library/AddressBook` but no database, so the database is created at first use.
- Next: find why the AddressBook database creation fails (candidates: sqlite file locking or write path on our data volume,
  a missing template database in the rootfs, the custom sqlite function `has_sort_key_prefix` registration), for example by
  tracing the failing syscalls of SpringBoard before the abort or by pre-seeding a valid empty database in the data volume.
  Then check whether SpringBoard creates surfaces once it survives. The power down request (step 2 of the plan) is not
  investigated yet.
- Housekeeping note: `/tmp` is a 16 GB tmpfs and old `pytest-of-*` directories took 12 GB, which made tests fail with
  `Disk quota exceeded`. Run pytest with `--basetemp=/home/thisishp64/.cache/fourscore-pytest/run` (off the tmpfs).

## Session 22: the AddressBook abort is intermittent and is not what keeps the screen empty (2026-11-22)

- `kernelps.scan_error_strings` (new, 4 pytest) reads a wide window above the crashing thread's sp (2048 words, in
  chunks that shrink near the top of the stack) and keeps strings, direct or through a CFString header, that contain a
  sqlite or errno keyword. `describe_user_state` appends them as `sqlite=...` only when found, so the `exits` tool
  now reports the database error text if the failing frame still holds it. The keyword list is deliberately specific
  (`is locked`, `disk i/o`, `unable to open` ...): the first version matched `ScreenLocked` in mediaserverd.
- Static facts: the AddressBook framework creates its database itself. The dyld cache holds the whole schema and the
  message `error initializing AB database (_createABDatabaseTables): %s`, so the abort follows a failing sqlite call
  during table creation, not a missing template file. The var template directories are `0700 501:501`
  (AddressBook) and `0755 501:501` (Library), so permissions are fine.
- Boot with `boot-video2.fsb` and `nand-k.img` under `exits` for 1170 s: DataMigrator exited 0 at 680 s and
  SpringBoard (pid 16) did NOT abort, it was still alive at about 20 minutes. So the abort of session 21 is timing
  dependent (a race with DataMigrator, which also touches the AddressBook files, is the leading guess, unproven) and
  the error text was not captured this time.
- More important: with SpringBoard alive, `kcalls` over 60 s still shows only IOMobileFramebufferUserClient selectors
  4, 5, 6, 8, 9 (a few swaps every few seconds) and no IOSurfaceRoot calls from any process. `ps --threads --pid 16`
  shows 13 threads, all waiting (twelve in a mach_msg continuation 0x8000f401, one on a kernel event), main thread
  tid 0x145 idle in its run loop. So the empty swaps of session 20 are not caused by the AddressBook abort:
  SpringBoard never builds its UI layers even when it survives.
- Other observations in this boot: mediaserverd SIGSEGV every 160 s (pc 007d6c92 style, r0=63706172, far=8, a known
  respawn), configd SIGHUP once at 68 s, launchd exit 1 twice for pids 66 and 83 (helper launchd instances).
- Next: find what SpringBoard waits for before creating its window (candidates: Setup.app first run flow, a missing
  mach service or notification, CoreTelephony or lockdown state). Needs the main thread user stack or the mach port it
  blocks on, and SpringBoard disassembly from the rootfs (plain Mach-O, not encrypted).

## Session 23: SpringBoard waits on a chain of daemons that need missing hardware (2026-11-23)

- New tool: `fourscore-tools ps --threads --pid N [--tid HEX] --user` prints the saved user registers, r7 frame chain
  and stack strings of any thread, including processes that sleep. `userspace.py` walks the ARMv7 short descriptor
  tables of the process by hand over the stub's physical memory mode (`Qqemu.PhyMemMode:1`, `RspClient.read_physical`):
  task +0x18 vm_map, vm_map +0x2c pmap, pmap +0x4 physical table base. The user table is a 4 KB table (ttbcr.n = 2,
  user space is the low 1 GB, so the table base is only 4 KB aligned). `describe_user_state` takes a separate
  `user_read` and a `deep` flag. A full dump of 13 threads takes about 80 s, use `--tid` for one thread.
- Symbolizing user addresses: the dyld shared cache is slid per boot. Extract
  `/System/Library/Caches/com.apple.dyld/dyld_shared_cache_armv7` from the rootfs, find the slide from the bytes of the
  `mach_msg_trap` stub (`1ec0e0e3800000ef7001bde81eff2fe1`, live pc minus the cache address of the match) and look up
  exported symbols in the LC_SYMTAB of the image that holds the address (symoff and stroff are cache file offsets).
  Files in the rootfs are often HFS+ compressed, so search them with `hfsplus.Volume.walk` and `read_file`, not with
  a byte search of the raw image.
- Result 1: the session 22 "idle run loop" reading was wrong. The SpringBoard main thread was blocked in
  `+[AVSystemController sharedAVSystemController]` -> `FigSharedPlayerCreate` -> `FigSandboxReacquireServer` ->
  `FigSandboxSupportRemoteClient_Rendezvous` -> `mach_msg`, waiting for `mediaserverd`. `mediaserverd` itself takes a
  SIGSEGV 11 s after every start inside `/Library/Audio/Plug-Ins/HAL/VirtualAudio.plugin/VirtualAudio` (stripped C++
  plugin, loaded at 0x642000, crash at file offset 0x40c92): a std::map lookup through a NULL first argument of the
  function at offset 0x40a2c. The plugin selects a routing database from `hw.model` (`GetRoutingDatabase_N90_N92` and
  friends) and reads audio IORegistry data that the emulator does not provide. Root cause inside the plugin is not
  found yet.
- Result 2: SpringBoard's launch has more sequential waits. After `mediaserverd` is out of the way the main thread
  sits in `_mach_msg_server_once` while a second thread runs `DMPerformMigration` (SpringBoard waits for
  `DataMigrator`, which runs for many minutes of guest time), then it aborts with SIGABRT in AppSupport
  `CPSqliteDatabase _connectAndCheckVersion` -> `_checkResultWithStatement` with sqlite result 26 (SQLITE_NOTADB) on
  `/var/mobile/Library/AddressBook/AddressBook.sqlitedb`, while `DataMigrator` is still running (a race with the
  migration, the file is not a valid database at that moment). This is the intermittent abort of sessions 21 and 22.
- Result 3: with `DataMigrator` out of the way the SpringBoard main thread waits in `lockdown_copy_value`
  (`ActivationState`). `lockdownd` is blocked in `computeUniqueDeviceID` -> `CTServerConnectionCopyMobileEquipmentInfo`
  (IMEI from the baseband) waiting for CommCenter. CommCenter's main thread is stuck in
  `__SCNetworkInterfaceCopyAllWithPreferences` -> `__waitForInterfaces` (waiting for configd's `Plugin:InterfaceNamer`
  key, configd is idle), and another CommCenter thread waits on `lockdownd` (the single threaded lockdownd cannot
  answer), a cycle that never ends. Why InterfaceNamer never finishes (IOKit not quiet, or its timeout never fires)
  is not known yet.
- Experiment tooling: `nand-build --disable-daemon PLIST` (repeatable, plist name without `.plist`, sets `Disabled`
  in the job plist of the rootfs copy; `hfsplus_patch.disable_daemon`, 2 pytest). Images (all next to `nand-k.img`):
  `nand-p.img` (mediaserverd off), `nand-q.img` (plus datamigrator), `nand-r.img` (plus `com.apple.CommCenter` and
  `com.apple.CommCenterClassic`; p, q, s, t and the old debug nand-n were deleted afterwards, only nand-k and nand-r are kept). Build: `nand-build --out ../firmware/nand-r.img --rootfs ../firmware/rootfs/rootfs.hfs
  --keystore-seed 1 --keybagd-console --disable-daemon com.apple.mediaserverd --disable-daemon com.apple.datamigrator
  --disable-daemon com.apple.CommCenter --disable-daemon com.apple.CommCenterClassic`.
- With `nand-r.img` SpringBoard stays alive and its main thread is for the first time busy in UI code (ImageIO PNG
  decoding) and then parks in `UIApplicationMain` -> `GSEventRunModal`, a normal application run loop. `Setup`,
  `MobilePhone`, `MobileMail`, `installd`, `backupd` and about 40 other processes start and idle (Setup is in its own
  `UIApplicationMain`, WebThread present). `kcalls` shows 60 to 90 IOMobileFramebuffer swaps (selectors 4, 5, 6, 8, 9)
  per 300 s and still zero IOSurfaceRoot calls from any process, the screen stays on the Apple logo (monitor
  `screendump`, identical for 10 minutes), and the swap structs at `swap_submit` (0x80883fb4, r1 = struct, 0xd8 bytes)
  are still empty: only word 0 (a counter), words 46 and 47 (= 1) and the black background word 48 (0xff000000).
  `nand-t.img` (nand-r plus `--springboard-console --springboard-root` and `CA_PRINT_TREE=1 CA_ALWAYS_RENDER=1
  CA_NO_ACCEL=1`) prints nothing on the uart, the console redirect still does not work, and `CA_NO_ACCEL=1` alone
  (`nand-s.img`) changes nothing. The session 20 conclusion that "CoreAnimation produces no layers" was drawn while
  SpringBoard was still blocked before `UIApplicationMain`, so the question is open again with a launched SpringBoard.
- Open questions for the display: does the CoreAnimation render server get any commit (its thread 0x151 sits in
  `mach_msg`, the IOMFBServer thread in a run loop), is the display considered off or blanked on the SpringBoard side
  (the kernel gets a display power down request around 150 to 200 s), is a GPU accelerator (SGX) required to
  composite even with `CA_NO_ACCEL`. Other candidates: layers are only included once the first frame of the Setup or
  lock screen window is committed, the render server may need an IOSurface capable accelerator client first.
- Not fixed, only worked around for experiments (the disabled jobs are NOT a solution): the VirtualAudio plugin crash
  in mediaserverd, the DataMigrator race with SpringBoard's AddressBook open, the CommCenter / lockdownd / configd
  InterfaceNamer wait cycle. Each disabled job removes functionality the real device has.
- Gotchas: a second gdb client blocks while any tracer is attached, and an interrupted tracer leaves the stub broken
  (restart qemu); a tracer that must stop cleanly should poll a flag with a socket timeout and call
  `stop_and_detach`. `kcalls` and the exit tracer need the guest to run, `ps` stops it while attached.

## Session 24: why configd never releases CommCenter (2026-11-23)

- Root cause of the CommCenter wait (blocker 3 of session 23). `__waitForInterfaces` in SystemConfiguration polls the
  dynamic store key `Plugin:InterfaceNamer` until it holds `*QUIET*` or `*TIMEOUT*`. configd's built in InterfaceNamer
  (configd file, globals at vm 0x251a0: +0x18 interface list, +0x1c state dictionary, +0x24 IONetworkStack connection,
  +0x2c stack match iterator, +0x30 quiet timer, +0x34 notification port) does reach IOKit quiet in our boot (live
  values: connection 0x4103, iterator, quiet notifier and timer all released). Its quiet callback (vm 0x10134) then
  collects the MAC addresses of built in `Ethernet` type interfaces to set `IODeviceTree:/IOPlatformUUID`. With none it
  logs "no network interfaces, could not update platform UUID" (0x103f4) and branches to 0x104bc, past the only
  `updateStore` call of that path (0x104b8), so `*QUIET*` never reaches the store. The only interface we have is `en0`
  = the USB device mode ethernet (`.../usb-device@0/AppleSynopsysOTGDevice/IOUSBDeviceInterface...`) with
  `IOBuiltin = false` (checked against `kCFBooleanFalse` of the slid dyld cache). On the real phone `en0` is the
  BCM4329 Wi-Fi (SDIO through `AppleIOPSDIO`, `AppleBCMWLANCore`), which is built in. So the hang is a missing Wi-Fi
  device, not a configd timing problem.
- Experiment: rootfs patch `--patch-file /usr/libexec/configd:f3fa:5fe0:5de0` (the branch at vm 0x103fa goes to
  0x104b8, so the store is updated without a platform UUID; the configd `__TEXT` file offset is vm - 0x1000).
  With mediaserverd and datamigrator disabled but CommCenter enabled, CommCenterClassic gets past the configd wait and
  reaches the baseband: `BasebandSPIIFXProtocolVersion2::handleSRDYTimeoutAction`, `SRDY Timeout`, then
  `AppleSerialMultiplexer ... kASMFatalErrorSPI`, mux state Bypass -> Error (the unmodelled spi2 baseband of the
  session 16 list). But configd itself now dies every few minutes with SIGBUS on an instruction fetch at the start of
  the quiet callback (pc = far = slide + 0x10134), which is in the one 4 KB page the patch changed, while the rest of
  the same 64 KB compressed block runs fine: code signing page validation rejects the modified page. Guest binary
  patches need kernel code signing patches first (part of the planned offline jailbreak, none exist yet).
- New tooling: `hfsplus_patch.patch_file_bytes(image, path, offset, old, new)` patches plain, inline compressed and
  resource fork compressed files in place (only the touched 64 KB blocks are recompressed into their old stream space,
  raw storage as fallback, the old bytes must match), `nand-build --patch-file /PATH:OFFSET:OLDHEX:NEWHEX`
  (repeatable), `hfsplus.Volume.decmpfs_kind`. 3 new pytest (200 pass), mypy --strict clean.
- Method: `llvm-objdump-21 --macho -d --triple=thumbv7-apple-ios` on the extracted binary plus a script that resolves
  movw/movt + `add rX, pc` pairs to cfstrings, cstrings and stubs makes stripped daemons readable; user memory of a
  live process is read with `userspace.make_user_reader` (the scratch `peek` and CFDictionary walker of this session:
  CFBasicHash values pointer at +0x1c, keys at +0x20). The configd slide shows in the main thread frame chain
  (the return address after `start` calls `main`).
- Status of the three session 23 blockers: VirtualAudio crash (mediaserverd) unknown root cause, needs the audio
  hardware data the plugin reads; DataMigrator race not investigated yet; CommCenter wait = no built in Wi-Fi interface,
  and behind it lockdownd needs an IMEI from CommCenter, which needs a working baseband on spi2.
- DataMigrator (blocker 2) is the same chain. Boot with only mediaserverd disabled (`nand-p.img`): DataMigrator runs
  at priority 4, its main thread waits in `-[NSConditionLock lockWhenCondition:beforeDate:]` and the worker sits in
  `-[ATClientController _loadClientsForDataclasses:]` (AirTraffic migrator) -> MobileGestalt `copyRealAnswer` ->
  `computeUniqueDeviceID` -> `copyInternationalMobileEquipmentIdentity` -> `CTServerConnectionCopyMobileEquipmentInfo`
  -> `mach_msg` to CommCenter, exactly where lockdownd waits. So "DataMigrator runs for minutes" is a wait for the
  IMEI, and SpringBoard's AddressBook NOTADB abort follows from SpringBoard giving up on `DMPerformMigration` while
  the migration is still in progress. Fixing the CommCenter chain (Wi-Fi interface, then a baseband that answers the
  IMEI) should clear blockers 2 and 3 together. dyld cache slide of that boot was 0x5c000 (found from the
  `__psynch_cvwait` stub bytes `31c08ce3800000ef7001bde8`, any unique syscall stub works).
- Code signing without kernel patches: AMFI honours the boot-args `cs_enforcement_disable=1 amfi_get_out_of_my_way=1`
  because the device tree `/chosen` node has `debug-enabled = 1` (uart: `_initializeAppleMobileFileIntegrity():
  cs_enforcement disabled by boot-arg`). They are now `kernelboot.CODE_SIGNING_ARGS` and part of
  `DEFAULT_COMMAND_LINE`, so patched guest binaries run and no kernel code signing patch is needed for this.
  The configd experiment became `nand-build --configd-quiet-without-wifi` (`hfsplus_patch.CONFIGD_QUIET_PATCH`,
  `patch_configd_quiet_without_wifi`). 202 pytest pass, mypy --strict clean.
- End to end check with the defaults: `boot-video3.fsb` (default command line) plus `nand-w.img` (the session 23 base
  flags plus `--disable-daemon com.apple.mediaserverd --configd-quiet-without-wifi`). At 300 s: configd still
  the first instance (pid 14, no SIGBUS), CommCenterClassic past the configd wait (baseband SPI then fails as above),
  lockdownd idle past `computeUniqueDeviceID`, DataMigrator finished, SpringBoard, Setup, MobilePhone, wifid,
  locationd, apsd and the other usual daemons alive. Blockers 2 and 3 of session 23 are cleared by this workaround;
  the remaining real fixes are hardware models (VirtualAudio data for mediaserverd, BCM4329 Wi-Fi over SDIO, spi2
  baseband).

## Session 25: audio hardware, mediaserverd runs again (2026-11-24)

- Order agreed for the hardware models: audio, then Wi-Fi (BCM4329 over AppleIOPSDIO), then baseband (scope decided
  later; it no longer blocks boot, CommCenterClassic answers lockdownd with an error).
- New debug aid: `-global s5l8930-i2c.debug=on` logs every i2c transfer (`i2c0: read  addr 0x4a reg 0x05 nak`,
  written or received bytes appended) under plain `-D`, off by default.
- Finding 1: during boot only Mikey was touched (`write addr 0x39 reg 0x01 nak`, `AppleCD3282Mikey: could not reset
  Mikey: device error`) and the codec at 0x4a never was, also with mediaserverd running. The codec device tree node
  (`audio-control,cs42l61`) references Mikey by phandle; Mikey never published, so `AppleCS42L61Audio` never probed.
  The reset routine of the Mikey kext (0x80a87038) writes reg 0x01 = 0x80 then reg 0x04 = 0x21 and only fails on a
  nak; status reg 0x0c and button reg 0x0a read zero = no headset. Other naks on the same scan are sensors and are not
  modelled yet: i2c0 0x0c/0x0d, 0x1e (compass), 0x29 (light), i2c2 0x68 (gyro, `AppleMPU3100`), 0x19 (accelerometer).
- New models: `i2c-regfile.c` (abstract `fourscore-i2c-regfile`: 256 byte register file, auto incrementing pointer,
  `-d unimp` access log, class hooks `reset_regs` and `post_write`), `cd3282-mikey` (i2c0 0x39) and `cs42l61-codec`
  (i2c0 0x4a) as subclasses. Neither the codec kext (0x80ac3000) nor its `AppleEmbeddedAudio` base class compares a
  chip id; the first access reads reg 0x05 and caches it, then about 170 transfers program the codec.
- Finding 2: with the codec answering the boot stalled at fsck/mount: the cpu spun in `AppleSamsungI2S` (0x80a56c76),
  which writes the control register (offset 0) with 0x20/0x30/0x34 (and 0x300 to +0x410) and then polls control bit
  1 every 10 us forever. The iotrace catch all collapses repeated accesses, so the loop is invisible in `-d unimp`;
  sampling `info registers` in the monitor found it. New `i2s.c` (three controllers at 0x84500400 + n * 0x1000, size
  0xc00): a word register file whose control bit 1 reads set while any mode is programmed. No samples are moved.
- Result: `nand-x.img` = nand-w without the mediaserverd disable (`--keystore-seed 1 --keybagd-console
  --configd-quiet-without-wifi`). mediaserverd stays up (same pid over 10 minutes, no VirtualAudio SIGSEGV), the
  SpringBoard main thread is in `UIApplicationMain` -> `GSEventRunModal` -> `CFRunLoopRun` -> `mach_msg_trap` (past
  `AVSystemController`), DataMigrator finishes, MobilePhone and Setup are up. So the VirtualAudio crash of session 23
  was a missing codec device, not routing data.
- Open: SpringBoard died once (of 3 boots) about 95 s into boot with ReportCrash starting in the same poll and
  launchd did not respawn it; DataMigrator was still running then, so the session 21/22 AddressBook race is the first
  suspect. Not reproduced under the `exits` tracer. MobileMail SIGABRTs in `MailMessageLibrary setupWriterDB`.
- Tests: 6 new qtest cases (Mikey reset sequence, Mikey reads no headset, codec burst readback, audio parts only on
  i2c0, i2s running bit, i2s config readback), 64 pass.

## Session 26: Wi-Fi (SDIO host and BCM4329), configd quiet without the patch (2026-11-24)

- Scope agreed: the built in Wi-Fi interface only (enumeration, firmware download, `en0`), no scan results, no
  association and no data path (internet stays phase P6).
- Host: `/arm-io/sdio` at 0x80000000, irq 38, `dma-channels` channel 3 against fifo 0x80000020. The kernel kext
  `AppleIOPSDIO` only sends messages to the IOP; the IOP firmware (kernelcache 0x433000) has its own `sdiodrv_*`
  driver that polls a standard SDHCI 2.0 layout (command at 0x0e = index << 8 | 0x1a, cmd5 0x02, cmd53 adds data
  present 0x20; transfer mode 0x03 plus 0x10 read and 0x20 multi block; write one to clear status at 0x30/0x32; clock
  stable bit 1 of 0x2c; software reset 0x2f; card interrupt through 0x34/0x38 bit 8). "DMA enable" in the transfer
  mode means the buffer data port is drained or filled by CDMA channel 3. QEMU's own sdhci/sd code has no SDIO card
  side, so it is not reused.
- New models: `sdhci.c` (`s5l8930-sdhci`, synchronous commands, one data phase buffer, CDMA peripheral at the data
  port, `-global s5l8930-sdhci.debug=on` logs every command), the QOM interface `sdio-card.h` (command, read_data,
  write_data, gpio `card-irq`) and `bcm4329.c` (`bcm4329-sdio`, high level: the firmware download is stored but never
  run; `-global bcm4329-sdio.debug=on` logs backplane words, ioctls and the boot; `mac` property).
- What the Apple stack needs from the card, found by booting:
  - CIS: manufacturer tuple 0x02d0/0x4329. IOSDIOFamily reads the four VERS_1 strings as Manufacturer, Product,
    ProductInfo0 and ProductInfo1; the personality "N90 Bachelor - 4329b1 - Murata" wants `s=B1` in ProductInfo0 and
    `P=N90` plus `V=m` in ProductInfo1, otherwise the default `4329c0/uno.bin` personality matches. Its log line
    "Function count(1)" is a has-io-functions flag, not a count.
  - MAC: without `/arm-io/sdio/local-mac-address` (iBoot fills it from syscfg) `AppleBCMWLANProvisioningManager`
    stops with "unable to obtain MAC address". `kernelboot.BootConfig.wifi_mac` (CLI `kernel-prep --wifi-mac`) now
    fills it; default 02:46:53:43:00:01, the same as the model's default `mac`.
  - Chip id word at backplane 0x18000000: 0x4329 | rev << 16 | cores << 24. The Apple chip manager maps rev 2 = B0,
    3 = B1, 4 = C0 (RAM 0x48000 for B0/B1, 0x60000 for C0).
  - The driver addresses cores by fixed slot (0x18000000 + slot * 0x1000), not by enumeration: slot 3 is SOCRAM (reset,
    then core info read at +0), slot 2 is the ARM CM3 (disabled before and reset after the download; its release from
    reset is the model's boot trigger), slot 0x11 is the SDIO device core (intstatus +0x20, hostintmask +0x24,
    mailboxes +0x40..+0x4c, as the driver's own `logInterruptReg` dump prints).
  - After boot: function 2 ready (CCCR IORDY bit 2), HT clock available on request, SDPCM frames on function 2 with
    BCDC ioctls on channel 0, answered with the same request id; the frame indication (intstatus bit 6) under
    hostintmask raises the function 1 card interrupt.
- Boot sequence seen: `wifiFirmwareLoader` pushes `4329b1/bachelor.bin` plus a 509 byte nvram, `downloadFirmware()`
  finishes, then about 45 ioctls (`ver`, `cap`, `chanspec(s)`, `event_msgs`, `bus:txglom`, `mpc`, `roam_off`, pm2
  settings, WLC_UP, ...) all answer, `initFirmware(): successful initialization`, `AirPort: Enabled AppleBCMWLANCore`,
  configd powers `en0`. `cap` answers zeros, so the driver disables apsta ("Firmware does not support ap mode").
- New images: `firmware/boot-video4.fsb` (the boot-video3 recipe plus the MAC; with a zero MAC the recipe is byte
  identical to boot-video3) and `firmware/nand-y.img` = `nand-build --rootfs ../firmware/rootfs/rootfs.hfs
  --keystore-seed 1 --keybagd-console`, i.e. nand-x without `--configd-quiet-without-wifi` (the nand-x recipe was
  checked to reproduce nand-x byte for byte).
- Result on the unpatched nand-y: configd stays the first instance, CommCenterClassic passes the configd wait,
  DataMigrator finishes, lockdownd, wifid, Setup, MobilePhone and SpringBoard come up (checked with `ps` under the
  `exits` tracer). So the configd rootfs patch is no longer needed; the flag and `CONFIGD_QUIET_PATCH` stay as an
  option.
- Open: in 2 of 3 untraced boots of nand-y SpringBoard exits at about 95 s with ReportCrash starting in the same
  poll while DataMigrator is still running; the third boot kept it alive for 300 s (session 25 saw the exit once in
  three nand-x boots). It never happens under the
  slow `exits` tracer, so it is timing dependent; the AddressBook/DataMigrator race of sessions 21 and 22 is still the
  first suspect. BlueTool respawns about every 19 s (no Bluetooth chip on uart3).
- Tests: 7 qtests `/fourscore-n90/sdio/*` (reset and clock, cmd5 ocr, cis manufacturer tuple, backplane chip id by
  pio, the same by cdma channel 3, irq signal enable, a full firmware boot plus one BCDC ioctl round trip with the card
  interrupt), pytest `test_wifi_mac_must_be_six_bytes` and the device tree assertion.

## Session 27: the intermittent SpringBoard abort was a CDMA AES bug, not a race (2026-11-24)

- New tool: the QEMU plugin `tools/plugins/exitlog.c` logs every process exit from inside QEMU (a callback on the
  instruction at `kernelps.EXIT1_ADDR`), with the same decoding as `fourscore-tools exits` (pid, name, wait status;
  for a signal death the saved user registers, the r7 frame chain and the strings the stack points to, now including
  heap CFStrings with inline characters). It never stops the VM, so boot timing stays close to an untraced boot. Build:
  `gcc -O2 -Wall -Wextra -shared -fPIC $(pkg-config --cflags glib-2.0) -Iqemu/include/plugins tools/plugins/exitlog.c
  -o libexitlog.so`; run: `-plugin ./libexitlog.so,out=exits.txt[,stack=2048]`. Times are host seconds since start.
- Symbolizing with the dyld cache slide: the `__pthread_kill` stub (`mov r12, #0x148; svc 0x80`, bytes
  `52cfa0e3800000ef`) is unique and the abort pc is the svc address plus 8, so slide = pc - (stub address + 8).
- Findings across the 7 nand-y boots that ran past DataMigrator: every one had a sqlite abort about 1 to 7 s
  before DataMigrator exits.
  Either SpringBoard (`ABAddressBookCreate` -> `ABCDBContextCreateWithPathAndAddressBook` -> AppSupport
  `_connectAndCheckVersion` -> `_checkResultWithStatement` -> `_runIntegrityCheckAndAbort` -> abort) or, when SpringBoard
  survived, MobileMail (`-[MFMailMessageLibrary attachProtectedDatabase:]`, assertion
  `error %d attaching protected index: %s`). `DMPerformMigration` in SpringBoard has no timeout (a
  `CFRunLoopRunInMode(20 s)` loop until a done or error flag), and AppleKeyStore reported unlocked, so neither the
  migration wait nor data protection explained it.
- Root cause: `cdma_run_channel` encrypted a chunk (advancing the channel's CBC IV) before asking the peripheral
  to take it. When the kernel starts an encrypting NAND write before the FMI data phase is open, `push` returns 0, the
  ciphertext is dropped, and the retry encrypts the same plaintext from the advanced IV. With CBC only the first 16
  bytes of the chunk come out wrong on read back, which is exactly a sqlite file header (`SQLite format 3\0`), hence
  SQLITE_NOTADB / failed integrity checks. Whether the stall happens depends on timing, which is why the abort
  came and went (and why the gdb tracers changed how often it happened). Fix: rewind the CBC state to the last block
  the peripheral accepted (or to the IV before the chunk when it took nothing); a split inside a block is logged as a
  guest error.
- Result: 6 of 6 boots after the fix (3 with a gdb stub attached, 3 without, 200 s each) have no SpringBoard and no
  MobileMail abort; DataMigrator exits 0 at about 100 s. Remaining signal deaths are only BlueTool (SIGKILL every
  about 13 s, no Bluetooth chip).
- Test: qtest `/fourscore-n90/fmi/encrypted-write-survives-stall` programs one page with the channel started before
  the data phase and one with it started after, and requires identical ciphertext (fails on the old code).
- Next candidates: baseband on spi2 (IMEI for lockdownd/DataMigrator), BlueTool respawn (uart3 Bluetooth), then the
  display work once the user calls the boot done.

## Session 28: first SpringBoard frame on the panel (software rendering, dart2) (2026-11-24)

- New tools: `fourscore-tools ioreg` (walks the IORegistry over the gdb stub; slow, about 3 min) and
  `fourscore-tools dyld --cache C [--rootfs R] sym|dis|slide|find` (dyld cache symbolization, disassembly with string
  resolution, slide finding from a stub byte pattern). For a thread blocked in a mach trap use the `mach_msg_trap`
  stub `1ec0e0e3800000ef` with `--pc-offset 4`.
- Display pipe fifo: swap packets (header `0xa0` top byte, word count, token) carry pairs of `0x0001RRRR` and a
  value; the model now stores them at commit and applies them at the next vertical blank. `clcd-handoff` (default on)
  leaves the clcd scanning out as iBoot does; with it off AppleCLCD `start_hardware` hangs.
- Why the swaps were empty: CoreAnimation's display bounds came from `IOMobileFramebufferGetDisplaySize`
  (user client selector 8, AppleCLCD fb +0x64/+0x68), which was 0x0, so every update region was empty. AppleCLCD sets
  the size only when it adopts a running display (kernel 0x808980a0): it needs fb+0x2ea and pipe register 0x1038
  (layer enables: bit 8 window a at 0x4000, bit 9 window b at 0x5000), then reads that window's start (+0x50) and end
  (+0x60) corners, 11 bit `x << 16 | y` fields, size = end - start. The handoff now puts the boot framebuffer in
  window b with start 0 and end 640x960 and sets bit 9. Every later swap rewrites 0x1038 (0x100 or 0x300), so scanout
  draws a window only while its layer bit is set.
- With a real size CoreAnimation renders with OpenGL (`CA::WindowServer::EAGLServer`, always chosen by
  `H3Display::new_server`) and the kernel panics `SGX Hang - Poll Failure` from SpringBoard's vsync callback.
  `CA_NO_ACCEL` is not the switch (only `CA::CG::IOSurfaceQueue` reads it). The EAGLServer constructor reads
  `CA_ENABLE_OGL`; with 0 `EAGLServer::renderer()` returns null and `render_update` falls back to the CPU renderer
  (`Server::sw_renderer`). Image: `firmware/nand-z.img` = `nand-build --out ../firmware/nand-z.img --rootfs
  ../firmware/rootfs/rootfs.hfs --keystore-seed 1 --keybagd-console --springboard-env CA_ENABLE_OGL=0`.
- Swap addresses (triple buffers 0x1000, 0x25a000, 0x4b3000) are device addresses of dart2 stream 0
  (`/arm-io/dart2/mapper-clcd`). New model `qemu/hw/arm/s5l8930/dart.c` for dart1 (0x88d00000) and dart2
  (0x89d00000), from the driver's register writes (0x808ab000 region): +0x00 command (`dva[27:22] | sid << 8 | op`,
  op 5 stores +0x08 as the first level entry of that 4 MB slot, op 2 flushes; the busy poll reads 0), +0x08 data
  (second level table physical address | 1), +0x0c one enable byte per stream (bit 7; stream 0 stays in bypass while
  iBoot's framebuffer scans out, then 0x80808080). A second level table is 1024 words in dram holding the physical page
  (0 = unmapped). The boot framebuffer at 0x5f000000 is mapped at device address 0x0f000000. The display pipe has a
  `dart` link and reads each row page by page through it.
- Result: on nand-z the kernel Apple logo shows, then at about 88 s SpringBoard's Setup lock screen ("iPhone", slide to
  "configurer", status bar "Searching..."). About 6 s later the layers are switched off (0x1038 = 0, fb+0x2fe = 0) and
  the panel stays black. Watch it with `-display sdl` (this build has no gtk).
- Tests: qtests `displaypipe/scanout` (start/end corners, layer enable), `displaypipe/fifo-applies-window`,
  `displaypipe/fifo-bad-packets`, `dart/scanout-translates` (two pages mapped in reverse order, bypass first),
  `dart/unmapped-is-black`; 76 pass. pytest for the ioreg and dyldcache decoders.
- Next: why the display powers off about 6 s after the first frame (SpringBoard idle/backlight or the power state
  AppleCLCD reports), then touch input, then the activation check now that Setup is visible.

## Session 29: hardware buttons wake the locked phone (2026-11-24)

- The black panel about 6 s after the first frame is not a display bug. The kernel logs
  `ApplePinotLCD::_lcdEnable: enable: 0` when SpringBoard's lock screen idle timeout fires, as on a real iPhone, and
  nothing could wake it because no button input existed. The Setup slider text also cycles through languages on its
  own ("Konfigurieren", "indstil", ...), so the locale changes are normal.
- How iOS uses the buttons: `/device-tree/buttons` has `button-names` hold, menu, volup, voldown, ringerab on gpio
  port 0 pins 1, 0, 2, 3, 4, and `AppleM68Buttons` unmasks IC pins 0 to 4 (group 0). Every button pin word reads
  `0x20c` once configured, bits 3:2 = 3, treated as both edges. The handler defers the real work: after an edge it
  acknowledges `0x880` and only later reads all five pin words. A tap released before that read looks like no press at
  all (seen with `sendkey end` at its default 100 ms).
- `gpio.c`: `gpio_set_button` now calls `gpio_button_ic`. A press or a release latches an IC edge when the pin word
  has type 3, and the line level follows the button for level pins. A pin the driver has not configured yet latches
  nothing, so the boot hold release stays invisible.
- New `qemu/hw/arm/s5l8930/button-keys.c` (`fourscore-button-keys`, created and wired in `s5l8930.c`): a QEMU input
  handler that maps host keys to the gpio `button` inputs. Home = home, End = power (hold), PageUp / PageDown = volume
  up / down, R = ringer switch (toggles per press). Momentary buttons stay pressed for at least `min-hold-ms`
  (default 500, virtual clock) so a quick tap survives the deferred handler. (Session 67 replaced the key binds with
  clickable buttons on a device frame, see "Session 67: the window is an iPhone 4".)
- Result on nand-z: End and Home each wake the panel (`_lcdEnable: enable: 1`, lock screen back, off again about 6 s
  later). Volume does not wake it, as on a real locked iPhone. Monitor `sendkey end` works in `-display none` runs.
- Tests: 8 new qtests (`gpio-ic/button-edges-latch`, `button-masked-is-quiet`, `button-level-pin-holds`,
  `boot-hold-release-is-clean`, `button-keys/follow-host-keys`, `long-hold-releases-at-once`, `repress-extends-tap`,
  `ringer-toggles`); 84 pass.
- Next: touch input. The multitouch node is `/arm-io/spi1/multi-touch` (`multi-touch,n90`, driver
  `AppleMultitouchN1SPI`), interrupt gpio 21, reset gpio 20, chip select gpio 49. It matches and starts, then fails with
  `Could not detect HBPP. Response: 0xFF x16` because spi1 has no slave. Needs a new SSI slave that answers the HBPP
  handshake as "already bootloaded", then N1 finger frames (layout not in any reference; needs kernelcache
  disassembly), plus an absolute pointer input handler. Then the activation check.

## Session 30: touch input from the host mouse (2026-11-24)

- Result on nand-z: the multitouch driver starts, downloads firmware, and finger frames reach MultitouchSupport. A
  mouse drag across the Setup lock screen slider moves the knob and unlocks to the language list. Drive it headless
  with QMP `input-send-event` (absolute `x` and `y` over 0..32767 plus a `btn` left event); `-display sdl` works with
  the real mouse because the touch handler asks for absolute pointer events.
- `/arm-io/spi1/multi-touch` (`AppleMultitouchN1SPI`, class derived from the Z2 driver) needs a chip on spi1. New
  `qemu/hw/arm/s5l8930/multitouch-n1.c` is an SSI peripheral. The chip answers command N during transfer N+1 from a
  one slot latch, and a transfer is framed by chip select gpio 49 (the controller's own pin register stays low, so it
  is ignored). Reset is gpio 20: the driver pulls it low and releases it by making the pin a high z input, which the
  gpio block does not report as a level, so every low drive resets the chip to rom mode. Interrupt is gpio 21, an edge
  pin (config 0x20a); the model pulses it for every queued frame.
- Rom (HBPP) mode: probe `1a a1` plus `18 e1` fill reads back as the fill, data packets (`18 e1 30 01 ...`) and the
  attention ack `1a a1` give 0x4bc1, register writes `1e 33` give 0x4ad1, register reads `1c 73` give zero,
  `1d 53` (execute) switches to firmware mode. The firmware blob (53196 bytes) and a 272 byte calibration packet are
  accepted and dropped. `mtmergeprops` supplies the firmware ("Constructed Firmware Version" 0x0079.bin) and the driver
  re-bootloads after every lock/unlock (`ResetWhenExitingUILock`), so the chip must come back from reset in rom mode.
- Firmware mode (16 byte E packets with a byte sum at [14..15]): `e2` device info and `e3` report info are each asked
  twice and the second transfer collects the answer, `e6` is a two stage control read (`tx[2]` 0 then 1), `e4`/`e5`
  writes are answered by `e1`. Reports served: `d1` family id (0x50), `d3` rows 16 columns 11, `d9` surface 5000 x 7500,
  `d7` buttons, `d0`/`a1`/`bf` four zero bytes. `d0` and `a1` must read successfully or the driver kills the device
  ("Caching device properties failed"). Userspace later sets report `bf` (`e4 bf 04 9d 01 09`), accepted.
- Frames: `eb seq 00` returns a length packet (`ea`, LE16 L, sum), `eb seq 01` reads L + 5 bytes (`ea 00 L5 L5 chk`, L - 2
  payload bytes, LE16 payload sum). A stale answer left in the latch makes the driver's first read fail and it then
  polls for ever in its twice-per-read retry mode, so the latch must return to the length packet after every answer.
  Payload is a type 0x44 path report (MultitouchSupport `_MTParse_BinaryPathOrImage`): 0x18 byte header (type, frame
  counter, headerLen 0x18, version 2, ms timestamp, numFingers at 0x10, fingerDataLen 0x1c at 0x11), then a 0x1c byte
  record per finger (id, stage, x s16 at +4, y s16 at +6, axes, size and density). Stages 3 (make), 4 (touch), 5
  (break), then a frame without fingers. x and y are in 0.01 mm units and user space normalises them with bounds from
  the grid (x -83 to (cols-1)*5600/11+83, y -84 to (rows-1)*3600/7+84); y starts at the bottom edge of the screen, so
  the model flips it (without the flip touches landed on the wrong place, which looked like no response).
- `spi.c`: the driver writes the receive count (0x34) and the length (0x4c) before its tx bytes, so the model now
  captures the byte clocked in with every byte sent (duplex) when a slave is on the bus, stalls the shifter while the
  rx fifo is full, and clocks dummy bytes lazily (on status, rx data or count reads) only for transfers that sent
  nothing. Transfers over 255 bytes use dma: `s5l8930_spi_connect_cdma` registers a tx peripheral at base + 0x10 that
  is ready once setup bit 6 is set and counts bytes against the length register.
- `cdma.c`: the spi driver starts channels with control value 0x19 (no bits 20:18); it is accepted as a start with the
  done interrupt enabled, and the finished channel reports the stop entry in its chain register (`report_end`), as
  the driver reads it back after the interrupt.
- `gpio.c`: new `pin-out` outputs (ports 0 to 7) carry the level of pins in output mode; used for chip select and reset.
- Debugging recipe that found the userspace side: `fourscore-tools ps --threads --pid <SpringBoard> --user` gives a
  mach_msg_trap pc, `dyld slide --stub 1ec0e0e3800000ef --pc-offset 4` gives the slide (it changes every boot, mask to
  a page), then `fourscore-tools trace --addr <slid address>` on `_mt_HandleMultitouchFrame` (0x30055098),
  `_mt_ProcessPathFrame` (0x30059c4c) and `_mt_issuePathCallbacks` (0x30057b94) shows how far a frame gets.
- Tests: 6 new qtests (`multitouch/hbpp-detect`, `rom-download-acks`, `firmware-properties`, `touch-frames`,
  `reset-returns-to-rom`, `spi/duplex-longer-than-fifo`); 90 pass.
- Not done: multi finger, the real report ids 0xd0/0xa1/0xbf contents, edge cases at the screen border; activation
  check (does Setup reach the home screen) is next.

## Session 56: persistent storage and the windowed launcher (2026-11-25)

- `./fourscore` (repo root) runs `fourscore-tools run`: boots `firmware/boot-video4.fsb` in an SDL window with
  `-display sdl,show-cursor=on`. SDL hides the host cursor whenever the guest pointer is absolute (our touch panel), and
  the phone draws no cursor of its own; `show-cursor=on` turns `sdl_hide_cursor` into a no-op. Leaving the window at an
  edge still ends the absolute grab as upstream does.
- Persistence: `fmi.c` already writes guest programs and erases through to the backing file; earlier runs only lost
  them because every script used `snapshot=on`. The launcher keeps a private copy, `firmware/state/nand.img`, made once
  from the base image (`--base`, default `firmware/nand-ad.img`) with a hole preserving `SEEK_DATA`/`copy_file_range`
  copy (2.1 GB of a 34.9 GB sparse file, a few seconds) and attaches it without a snapshot. `--reset` starts again
  from the base, `--ephemeral` boots the base with `snapshot=on`, `--display none` and `--qmp SOCKET` serve scripts,
  extra qemu arguments go after `--`. Logs (`uart0.log`, `uart1.log`, `qemu.log`) land in the state directory.
  QEMU's raw image locking stops a second instance from opening the same state image.
- Closing the window stops the guest without an unmount, like a battery pull (the guest's own power off hangs at the
  spinner, see open items). Three image bugs made the next boot unmount-able; each was found by booting, quitting
  through QMP and booting again, then reading the flash offline (newest usn per lpn, journal replayed by hand):
  1. **Boot area wiped by the yaftl restore.** After an unclean stop yaftl logs `CXT is not valid . Performing full NAND
     R/O restore` and, like openiboot's `YAFTL_Restore` (`yaftl.c:1355-1388`), erases every virtual block in which it
     finds no readable page of its own. VSVFL maps virtual block `v` to physical `2v`, `2v+1` with no offset, so
     virtual blocks 0 to 15 are the boot area (partition table, effaceable `plog`, `nvrm`) and the VFL ring: the trace
     showed 13568 erases sweeping from row 0, the next boot logged `unable to read boot block` for every ce and the
     effaceable lockers were gone. Apple's driver does not treat those blocks as reserved (the open question in
     `nand-a4.md` 5.x). Fix: the VFL context retires physical blocks 0 to 31 on every ce through the bad block pool map
     (`vsvfl.reserved_pool_map`: even blocks in plane 0 slots 0 to 15, odd in plane 1 slots 176 to 191,
     `replaced_block_count` 16/16, `bad_block_count` 32), so `remap_block` sends ftl virtual blocks 0 to 15 to pool
     blocks 1900 to 1915 while the partition scheme and the ring keep using the physical blocks directly (ring writes
     never consult the bad block table, `vsvfl.c:374-410`). `vsvfl.virtual_to_physical` applies the same remap.
  2. **Non journaled /var.** A dirty plain HFSX data volume fails `mount_hfs` with `Invalid argument` (xnu refuses a
     read write mount of an unclean volume without a journal). `hfsplus_writer.VolumeBuilder(journal_bytes=...)` now
     journals it the way the 5.1.1 rootfs is journaled: `.journal_info_block` (cnid 17, `kJIJournalInFSMask`, offset and
     size) then `.journal` (cnid 16, 8 MiB), both mode 0, Finder info `jrnl`/`hfs+` flags 0x5000; little endian journal
     header (magic `JNLx`, start = end = 512, blhdr 32 KiB, jhdr 512, xnu `calc_checksum` over the first 44 bytes,
     checked against Apple's header); volume attributes add 0x2000, last mounted version `HFSJ`. The guest rewrites the
     empty journal to its own `jhdr_size` on first mount. `nand-build --data-journal-mib N` (default 8, 0 = no journal).
  3. **4 KiB blocks.** With 4 KiB allocation blocks the guest set `jhdr_size` 0x1000 and its replay of a non empty
     journal failed with a silent EINVAL (no `jnl:` message). Splits that settled it: the same flash with the journal
     replayed offline mounts both marked clean and left dirty, so data and content protection state were fine and only
     the in kernel replay failed. Apple's volumes use 8 KiB blocks and 8 KiB nodes in all b-trees (one ftl sector);
     `VolumeBuilder(block_bytes=...)` sets both and nand-build uses `DEVICE_BLOCK_BYTES` 8192. With that the replay
     works.
- `firmware/nand-ad.img` = the nand-ac recipe with all three fixes: `nand-build --out ../firmware/nand-ad.img --rootfs
  ../firmware/rootfs/rootfs.hfs --keystore-seed 1 --keybagd-console --patch-file
  /usr/libexec/lockdownd:b956:3ff471af:00bf00bf`. Verified: Setup walk to the home screen, QMP quit after 30 s, second
  boot runs the yaftl restore, reads the partition table, replays the journal, mounts `/private/var` and shows the lock
  screen; slide to unlock goes straight to the home screen.
- Tooling: `-global s5l8930-fmi.trace-pages=on` now also logs erase triggers (cmd, address registers, decoded row) and
  page programs (chip, row, first four data bytes), next to the existing page loads.
- Open: the guest's own power off (hold power, slide) stops at the spinner with baseband mux errors and never reaches
  `reboot`; the PMU RTC is not modelled, so the clock starts at 1969-12-31 16:00 every boot (done in session 57); qtest
  `sgx/render-empty-scene` already fails at eec5d311 (1 render error), the other 102 pass.

## Session 57: PMU RTC passes the host clock through (2026-11-25)

- Driver (`AppleD1815PMURTC`, kext AppleDialogPMU, code around 0x8073b9c8 to 0x8073bb68, ivars +0x88 pmu nub, +0x8c
  offset): `start` reads 4 bytes from pmu reg 0x84 into the offset; the counter read (0x8073ba68) reads 4 bytes from reg
  0x4c twice until both agree; `getGMTTimeOfDay` = counter + offset; `setGMTTimeOfDay` writes only the offset (time minus
  counter) back to 0x84 when it changed. The alarm path writes `time - offset` to 0x46 (4 bytes) and 0x41 to 0x4a; 0x4a =
  1 disables it. All values little endian.
- Model (`pmu-d1815.c`): regs 0x4c to 0x4f are a read only unix seconds counter from `rtc_clock` plus a `tick_offset`
  fixed at realize (the pl031 pattern), so `-rtc base=utc|localtime|<date>,clock=host|vm` works and the default is
  host UTC. The counter is latched at every read transaction start so a burst never tears. The offset regs stay plain
  scratch, zero at power on, so the guest clock equals the host clock each boot; a time set in the guest lasts until
  qemu exits. Alarms are stored but never fire. vmstate version 2 adds `tick_offset`.
- Tests: qtests `pmu/rtc-follows-host-clock` (count within 2 s of `time()`, offset 0) and `pmu/rtc-fixed-base-ticks`
  (`-rtc base=2020-01-02T03:04:05,clock=vm`: exact count, +3 s after a clock step, counter ignores writes, offset regs
  store, system reset keeps the clock and clears the offset). 104 pass, `sgx/render-empty-scene` still fails as before.
- Live: ephemeral boot of the state image, guest log `Wed Nov 25 18:54:50 2026` at host 02:54:50 UTC (guest time zone
  is the default US Pacific); the user confirmed the clock on screen.


## Session 58: Internet through an emulated access point and slirp (2026-11-25)

- Goal: the phone reaches the Internet over the host's connection. The only path is Wi-Fi, so the BCM4329 high level
  model now plays the dongle firmware for one open access point ("Fourscore", BSSID 02:46:53:43:00:fe, channel 6) and
  bridges its data channel to a qemu netdev; `./fourscore` attaches slirp user mode networking to it by default.
- Driver facts (AppleBCMWLANCore 91.25 at 0x80560000 in the kernelcache; the `_PrelinkExecutableLoadAddr` records in
  `__PRELINK_INFO` pair with the following bundle, so kexts were cut out by walking back to their mach-o header):
  - scan: `iscan` set_var (910 bytes), then it waits for event 26 (`WLC_E_SCAN_COMPLETE`) before one `iscanresults`
    get of 2048 bytes. The result handler (0x8057f77e) wants the bcdc length > 0x8b, `buflen` <= length - 4,
    `count * 124` <= length - 4, length - 4 > 0x87, and status 0 done, 1 partial (reissue), 2 pending, 3 aborted.
    Each bss (checks at 0x8057f230): >= 124 bytes, its `length` within the rest, `ie_offset` (u16 at +116) > 123,
    `ie_offset + ie_length` (+120) within `length`. Layout is wl_bss_info version 109, little endian.
  - events (parser at 0x8056fd9c): bdc header (data offset in words at byte 3), ethernet header, bcmeth header with
    OUI 00:10:18 at +5 and usr subtype 1 (big endian) at +8, then the 48 byte wl_event_msg, all big endian.
  - join of an open network: ioctls 45 x4, infra (20), auth (22), wpa_auth (165), wsec (134), then `WLC_SET_SSID` (26,
    wlc_ssid). Answered with events auth (3), assoc (7), link (16, flags 1), set_ssid (0), all status 0; the driver
    then reads `wme_ac_sta`, bss info (136), `counters`, programs `pfn_*`, `keep_alive`, multicast lists, and
    configd runs DHCP over the data channel.
  - data: channel 2 frames are bdc header plus ethernet; the host sends data offset 0 (no proptxstatus tlvs seen).
- Model: `bcm4329-fw.c` (new) holds the firmware: bcdc ioctl and iovar dispatch, scan and join state machines on
  virtual timers (150 ms, 50 ms), event builder honouring `event_msgs`, stored infra/auth/wsec/wpa_auth/pm, gets for
  bssid, ssid, channel, rssi (-45), rate, bss info, band list, `chanspec(s)` (channels 1 to 11), `iscanresults` and
  `WLC_SCAN_RESULTS`. A disassoc, empty ssid, `WLC_DOWN` or netdev link down drops the link with a link event.
  `bcm4329.c` keeps the sdio and sdpcm transport; `bcm4329-fw.h` is the interface between the two. Props `netdev`,
  `ap-ssid`, `ap-channel`. The nic exists only with a backend (no "has no peer" warning) and keeps the chip's `mac`,
  because the device tree already gave the driver that address. Receive is held back (`can_receive` false) while
  unlinked or with 64 frames queued; draining a frame schedules a bottom half that flushes the backend's queue.
  Backend frames over 2048 bytes are dropped (sdpcm lengths are 16 bit).
  vmstate version 2.
- `s5l8930.c` picks the `-nic` / `-net nic` configuration for `bcm4329-sdio` (or a model-less default) and passes
  only its netdev. Note: with no network option at all qemu adds its default `-net nic -net user`, so the chip gets
  slirp even without `-nic`; `-nic none` turns it off.
- Launcher: `--net user` (default, `-nic user,model=bcm4329-sdio`) or `--net none` (`-nic none`); `--hostfwd RULE`
  (repeatable, strict `[tcp|udp]:[hostaddr]:hostport-[guestaddr]:guestport`, empty host address becomes 127.0.0.1 so
  nothing is exposed to the LAN, commas rejected so nothing can be injected into the option). Also fixed: the state
  image copy fell over with EXDEV when the state dir is on another filesystem; `copy_file_range` refusals now fall
  back to pread/pwrite.
- Tests: qtests `sdio/bcm-scan-without-backend`, `sdio/bcm-scan-finds-ap`, `sdio/bcm-join-wrong-ssid`,
  `sdio/bcm-join-and-data` (socketpair netdev, both directions). 107 pass, `sgx/render-empty-scene` still fails as
  before. pytest 319, mypy strict clean.
- Live (ephemeral boot of the state image): Settings > Wi-Fi lists Fourscore (full signal, no lock), tap joins
  (check mark, status bar icon), details show DHCP 10.0.2.15 / 255.255.255.0 / router 10.0.2.2 / DNS 10.0.2.3, Safari
  loads http://example.com and http://www.google.com. Persistent run on a copy of the state image: join, quit,
  relaunch with no input, and wifid rejoins by itself (iscan, `WLC_SET_SSID`, link up).
- Open: some page elements do not draw (example.com's heading, Google's search box) while the GPU logs
  `no vdm stream or end of tile state` render errors, a renderer issue rather than a network one. `system_reset` does
  not reboot the guest (UART goes quiet); reboots are tested by quitting and relaunching (fixed since, see
  session 16 in `docs/iphone5/kernel-boot.md`). Modern https sites will
  likely fail on iOS 5's TLS stack.

## Session 65: boot without the hardware the machine does not emulate (2026-11-26)

A boot profile (console lines timestamped as they arrive, perf per QEMU thread, the SGX render counter as the
"UI up" mark) showed the user's persistent image reaching its UI at 86.6 s with the app core idle for about 44 s:
4 to 24 s flash translation layer recovery after the last unclean stop (IOP bound, see below), and 44 to 68 s
waiting on absent hardware: BTServer relaunching BlueTool every ~11 s (blocked in `read()` on the Bluetooth UART),
baseband `SRDY` timeouts on spi2, AppleH3CamIn ISP mailbox timeouts. A fresh nand-ad boot also had SpringBoard
waiting in `mach_msg_server_once` for DataMigrator, whose main thread waited in
`-[NSConditionLock lockWhenCondition:beforeDate:]` (it also polls 10 s for an `IODPController` service, dock video
out, on first boot only).

`kernel-prep` now removes the device tree nodes of hardware the machine does not emulate
(`kernelboot.ABSENT_HARDWARE`): `/arm-io/uart3/bluetooth`, `/baseband`, `/arm-io/spi2`, `/arm-io/i2s2/audio2`
(baseband audio), `/arm-io/isp` (camera), `/arm-io/i2c0/als`, `/arm-io/pwm/vibrator`. Without the nodes the drivers
never load, so nothing waits on them. The audio codec nodes stay (sound and the microphone path). `--keep-node PATH`
keeps one, `--keep-all-hardware` reproduces the old bundles (byte identical to boot-video4). The tree lives in the
boot bundle, so existing phone images need no change.

- `firmware/boot-video5.fsb` = `kernel-prep --kernel ../firmware/kernel-cat-nosleep.macho --devicetree
  ../firmware/decrypted/DeviceTree.n90ap.img3.dec --logo ../firmware/decrypted/applelogo@2x.s5l8930x.img3.dec
  --out ../firmware/boot-video5.fsb` (the boot-video4 recipe, now written out); the launcher's default bundle.
- Persistent image (a copy): UI at 51.8 s instead of 86.6 s; the only idle stretch left is the 20 s recovery.
  Fresh nand-ad: UI at 48 s instead of 74 s, the Setup walk renders as before. No panic, no BlueTool, SRDY or ISP
  lines, no "Restore Needed" (`DEAD_RADIO`) alert in 9 minutes, status bar "No Service", Wi-Fi scans and joins
  "Fourscore", Safari loads example.com. BTServer still starts but has no chip to bring up.
- The IOP runs only ~8.6 M guest instructions/s during recovery: its idle task reads the PMGR timebase by MMIO on
  every scheduler pass, and each read costs the BQL and a TB unwind (`cpu_io_recompile`). That turned out not to
  be what made recovery slow (next section).

## Session 65: flash recovery after an unclean stop takes 3 s, not 21 s (2026-11-26)

The recovery ("CXT is not valid . Performing full NAND R/O restore", until `FTL_Open [OK]`) was not bound by the
IOP: both vcpu threads were mostly asleep (app core 10%, IOP 32% of the 21 to 26 s span). QEMU's lock profiler
(HMP `sync-profile on`, `info sync-profile`) showed about 90,000 thread pool jobs a second, and counters in the
flash model showed why: after its read pass the FTL erases every free block, about 14,000 of them at roughly 600 a
second, and the model wrote each erase as 128 one byte flag writes. Every synchronous block request is a thread
pool round trip that the IOP's vcpu waits on while holding the BQL.

- An erase is now one `blk_pwrite_zeroes(..., BDRV_REQ_MAY_UNMAP)` over the block's 128 contiguous records (a zero
  flag reads as erased). A page load is one read of the whole 8208 byte record instead of three (flag, data, meta).
- The launcher adds `discard=unmap` to the nand drive, so an erased block becomes a hole. Without it QEMU writes
  real zeros and the sparse state image grows by about 1 MiB per erase (2.1 GB to 15 GB in one boot); with it the
  profile copy shrank from 2.1 GB to 1.2 GB.
- Persistent image copy, same frozen unclean state each run: recovery 26.2 s (old) -> 21.4 s (one read per page)
  -> 3.2 s (one request per erase), UI 56.6 -> 33.2 s. During the 3.2 s both vcpus are now busy (66% and 79%), so
  the timebase read cost is at most a second or two of the remaining boot. A second boot from the recovered image
  passes fsck and mounts both volumes.
- qtest `fmi/block-erase` checks that an erase clears exactly the 128 flags of its block.

## Session 66: cheaper timebase reads (2026-11-26)

Both cores read the PMGR timebase (0xbf102000/4) in their hottest loops: the kernel's `mach_absolute_time`
(0x8007c33c, reads hi, lo, hi) and the IOP firmware's scheduler on every pass. Each read took the BQL and, being a
device access in the middle of a translated block, a block unwind and a one instruction retranslation
(`cpu_io_recompile`). The IOP thread spent roughly 10 to 15% of its host time on BQL lock and unlock and 6 to 8% on
the unwind during recovery.

- The PMGR page 0x2000 to 0x2fff (timebase, both timers, watchdog) is now its own region with
  `memory_region_enable_lockless_io`. A timebase read is a pure clock computation and runs without the BQL; every
  other register in the page takes the BQL itself. The page granularity matters: a smaller subregion would make the
  TLB entry point at a subpage container instead of the lockless region.
- `accel/tcg/cputlb.c` (a local change to QEMU): device loads and stores skip the BQL for a lockless region, and
  without icount they also skip `cpu_io_recompile` for one. The retranslation exists to give a device exact guest
  state, which only icount and record/replay need, and a lockless region does not touch CPU state.
- Recovery 3.3 s -> 2.5 s, UI about 32.5 s -> 31.5 s on the unclean persistent copy; the IOP is 88% busy during
  recovery.

## Session 66: the phone powers off (2026-11-26)

"Slide to power off" used to stop at the spinner. SpringBoard's main thread was blocked in `mach_msg` under
`-[CAWindowServerDisplay invalidate]` -> `CA::WindowServer::H3RGBOutDisplay` -> `IOServiceClose` on the
framebuffer of `AppleRGBOUT`, the dock connector's video out, which never finishes its power state change ("RGBOUT
did not reset in 5 msecs", `swapBusy: 1`). Every other process was still alive, so `reboot2` was never reached.

- `/arm-io/rgbout` joined `kernelboot.ABSENT_HARDWARE`; `firmware/boot-video6.fsb` (the boot-video5 recipe with
  `--out ../firmware/boot-video6.fsb`) is the launcher's default bundle. With no video out, QuartzCore creates no
  second display and power down goes on through launchd to the kernel.
- The kernel's last act is the AppleDialogPMU restart routine (0x80734f98): scratch register 0x81 = 0xe0 for a
  restart or 0 for a power off, then 0x7b = 0x0b (bits 0 and 3, bit 2 too when a restart has an extra target), then
  a 1 ms delay loop until power drops. The PMU model now ends the machine on that write: a power off requests a
  guest shutdown, a restart a guest reset. Before it, the console shows `IOFlashNVRAM::sync: ...done`, "pmu
  restarting", "pmu restart".
- The launcher passes `-no-reboot`, so a guest restart (which this machine could not come back from until session 16 in
  `docs/iphone5/kernel-boot.md`) also ends the run instead of hanging the window.
- After a power off, the next boot of that image skips the flash recovery entirely (no "CXT is not valid",
  `FTL_Open` 1.5 s after start) and reaches its UI in 28 s. Closing the window still kills QEMU like pulling the
  battery, and the next boot then recovers in about 2.5 s.
- qtests `pmu/power-off` (a SHUTDOWN event with reason guest-shutdown, nothing on a write without bit 0) and
  `pmu/restart` (a RESET event with reason guest-reset).

## Session 67: the window is an iPhone 4 (2026-11-26)

The window shows the screen inside a picture of the phone, and a mouse press on one of the drawn buttons presses it
in the guest. This replaces the host key binds of session 29 (Home, End, PageUp, PageDown, R are gone).

- Skins live in `assets/skins/<name>/`: `frame.png` and `skin.json`. `black` is a straight-on iPhone 4 mock
  (758x1493, transparent outside the body; "IPhone 4 Mock No Shadow PSD.png" by Justin14 on Wikimedia Commons,
  CC BY-SA 3.0, attribution and changes in `assets/skins/LICENSE.md`, which the derived white frame shares),
  `white` is derived from it by `tools/skins/make_white.py` (system
  `python3 -I` with Pillow, numpy and scipy: white glass and gasket, white home button with a grey square, the steel
  band, camera and earpiece kept; the body mask is padded before the distance transform because the body touches
  the image's right and bottom edges, and dark pixels inside the band depth count as gasket since the band's width
  wavers in the corners). `./fourscore --skin black|white|none` picks one (default black, `none` = the bare
  640x960 panel with no buttons). The launcher passes `-M fourscore-n90,...,skin=<skin.json>`.
- `skin.json`: `frame` (png, relative to the json), `size` [w, h] (must match the png; required without one, then
  the frame is a solid `background`), `screen` [x, y] of the 640x960 panel, `background` "#rrggbb" that the png's
  transparency is flattened onto, `buttons` {home, power, volume-up, volume-down, ringer: [x, y, w, h]}. Unknown
  keys or buttons, rects outside the frame and a screen that does not fit are refused at startup with a `skin:`
  error. Hit rects are wider than the drawn side buttons, which are only about 6 px thick.
- Black and white layout: screen at (62, 267); home [304, 1285, 150, 150], power [500, 0, 140, 24] (top edge,
  right), ringer [0, 124, 24, 90], volume up [0, 290, 24, 72], volume down [0, 420, 24, 76] (left edge).
  Scripts that used `send-key end` now click instead: QMP `input-send-event` with abs x = px * 0x7fff / 758 and
  y = py * 0x7fff / 1493 plus a left `btn` event, e.g. power at (570, 10), home at (380, 1360). The panel itself
  starts at frame (62, 267), so panel coordinates from older notes need that offset.
- QEMU: `hw/arm/s5l8930/skin.c` (`fourscore-skin`, a SoC child with `layout`, `min-hold-ms`, link `touch`) is the
  only pointer handler. The input layer gives each event kind to one handler, so touch and buttons cannot listen
  separately. A left press is placed at the next sync and then drives one thing until it is let go: the finger when
  it lands on the panel (motion clamped to the panel edges, so a swipe may leave it), a button when it lands in a
  hit rect (momentary buttons keep the 500 ms minimum hold, the ringer toggles per press), nothing otherwise.
  `skin-layout.c` parses the json (`qobject_from_json`) and reads the png with libpng's simplified API.
  `multitouch-n1.c` lost its own input handler and exports `multitouch_n1_move/press/sync` (panel position as
  0..`INPUT_EVENT_ABS_MAX`). The machine property `skin` reaches the SoC as `skin-layout`.
- `displaypipe.c`: `s5l8930_displaypipe_set_frame` makes the console frame sized. The frame is copied into a new
  surface or after an invalidate only; each refresh clears and redraws just the panel rectangle.
- `ui/sdl2.c`: the window opens scaled down (aspect kept) when the surface is larger than 90% of the display's usable
  area (about 505x995 on 1080p); scaling is linear instead of nearest. With the 2D renderer SDL itself rewrites mouse
  event positions into the logical (surface) space set by `SDL_RenderSetLogicalSize`, letterbox included, so the
  handlers only clamp them; the grab edge tests use `SDL_GetMouseState` (window space). The first version scaled the
  already logical positions again, so every click was off whenever the window was not 1:1 (found in session 68).
- Tests: qtests `skin/click-presses-button`, `long-hold-releases-at-once`, `repress-extends-tap`, `ringer-toggles`,
  `bezel-click-does-nothing`, `screen-touch-maps-panel` (panel centre, clamped drag above the frame),
  `bad-layouts-refused` (replace the 4 `button-keys` tests; 118 pass); pytest `--skin` argv, comma refusal, missing
  layout, shipped skins exist (335 pass). Live on the persistent profile copy with Vulkan: power click wakes and
  sleeps, home wakes, drag unlocks, volume up shows the volume HUD, ringer shows the silent bell, a 3.5 s power hold
  shows slide to power off and sliding it ends QEMU in 2 s; `--skin white` boots.

## Session 68: window checks and a fresh Setup walk (2026-11-26)

- Window on GNOME Wayland (SDL2 2.32.10 over XWayland, 1920x1080): opens at 471x928 client area, the frame's aspect,
  within 90% of the usable area. SDL also creates a hidden window for console 1; it is never mapped.
- Pointer fix in `ui/sdl2.c` (see Session 67, `ui/sdl2.c`). Verified with real X pointer events (XTest, not QMP) at
  471x928, 1118x700 (bars left and right) and 360x928 (bars above and below): power click wakes, slider drag unlocks,
  a language row tap selects it; the grab ends when the pointer leaves the window.
- Fresh `nand-ad` (`--ephemeral`, Vulkan) with `boot-video6`: Setup slider at about 55 s, the full walk reaches the
  home screen with 0 skipped draws and 0 render errors. With the network present Setup shows more pages than the
  session 46 walk: Wi-Fi (join "Fourscore"), Set Up iPhone (new), Apple ID (Skip This Step, then Skip), Terms,
  Diagnostics, Thank You. Maps loads Google tiles afterwards.

## Session 69: audio out and screen rotation (2026-11-26)

Audio out:
- Path (devicetree `i2s0` `dma-channels`, AppleSamsungI2S 0x80a55000, AppleCDMA 0x807c0000): the CS42L61 speaker and
  headphone path is i2s0. CDMA channel 26 (VIC 0x4a, settings `0x000400a6`: 16 bit width, burst 4, to device,
  peripheral 4) writes 16 bit stereo into the i2s0 TX FIFO at `0x84500410`. The driver starts transmit by writing
  txcom (`+0x08`) = 6 (enable | DMA request) and stops it with 0. AUD10 reports 44100 Hz; the rate is not visible in
  the I2S registers, so `s5l8930-i2s.sample-rate` (default 44100) sets it.
- `i2s.c`: the FIFO (8 KiB) is a CDMA peripheral that accepts only what fits. The host voice (`audio_be_open_out`,
  i2s0 only, from the machine's `audiodev`) drains it and kicks the engine, so the guest is paced by the host audio
  clock. Without an audiodev a 10 ms virtual clock timer drains it at the sample rate. txcom 0 flushes the FIFO.
- `cdma.c`: AppleCDMA keeps a 128 entry ring, ends each command with an entry flagged `0x300` plus a terminator and
  appends the next command over that terminator, writing the start command (`0x19`) after every append, also while
  the channel runs. A running channel now ignores the rewind, raises its done interrupt at every command end and
  goes on while the next entry is not a terminator. Its chain register follows the entry being executed and `+0x10`
  reads the current memory address: on stop (flush, poll, abort) the driver checks that this address lies in that
  entry or at the end of the previous one, and panics "CDMA stop with MAR 0x00000000 ..." otherwise (seen live
  before the fix). A flush or abort written with the done bit still set now stops the channel too.
- `/arm-io/amc` (audio media coprocessor, the hardware AAC/MP3 decoder at 0x84100000, CDMA channel 23) joined
  `kernelboot.ABSENT_HARDWARE`: with it present every compressed sound logged 8 AppleAMC assertion failures and
  previews started late. Without it AudioToolbox decodes in software and previews start at once (checked by ear).
  Lock and unlock sounds are system sounds, muted while the ringer switch is on silent.
- Launcher: `--audio pipewire|pa|alsa|sdl|none` (default pipewire) adds `-audiodev <drv>,id=snd0` and
  `audiodev=snd0` to `-M`.
- Live (profile copy, Vulkan, `wavcapture` on snd0): Settings > Sounds > Ringtone previews play; the capture grows at
  exactly 176400 B/s, the marimba envelope has no silent 10 ms block inside it, and the engine stops without a panic.

Rotation:
- Accelerometer `/arm-io/i2c2/accelerometer` = ST LIS331DLH at i2c2 0x19, kext AppleEmbeddedAccelerometer
  (0x80a59000, personality AppleLIS331DLH). Its start failed ("Expected calibration data ... Failing driver") because
  `accel-sensitivity-calibration` is all zero in the restore device tree; `kernel-prep` now writes the 16.16 identity
  (words 0, 4, 8 = 0x10000; the driver subtracts offsets and multiplies by this matrix). `firmware/boot-video7.fsb`
  (boot-video5 recipe, `--out ../firmware/boot-video7.fsb`, also without `/arm-io/amc`) is the launcher's default bundle.
- `lis331dlh.c`: register address bit 7 = auto increment (the driver reads 6 bytes from `0xa8`), WHO_AM_I 0x32,
  ctrl_reg2 boot bit self clears (the driver polls it), status always has fresh data, samples are 1 g along the
  turned axis (12 bit left aligned, 1 mg per count). The driver maps out = (chip y, -chip x, -chip z), so 0 degrees
  is chip x = +1 g, 90 chip y = +1 g, 180 chip x = -1 g, 270 chip y = -1 g. It polls on a timer, so the INT lines
  (gpio 36, 38) stay unconnected.
- `skin.c`: `rotation` property (0/90/180/270, clockwise) on `/machine/soc/skin`, keys R (clockwise) and L (counter
  clockwise) without ctrl/alt/meta. Pointer positions are mapped from the turned window back to the upright frame
  before the existing hit tests. `displaypipe.c` composes a turned picture upright in a private surface and copies
  it turned into the console, which takes the turned size (the SDL window follows).
- Live: R in Safari turns the window and Safari goes landscape; a tap on the turned Wi-Fi alert joins "Fourscore";
  L twice gives the other landscape, R back to portrait.
- Note: QEMU's PPM screendump pads each row by 2 bytes at the 758 px width, so a naive reader shows a sheared
  picture; that is the dump format, not the display.
- Tests: qtests `i2s/cdma-paced-playback`, `i2s/stop-flushes-fifo`, `cdma/stop-reports-position`,
  `accel/identity-and-boot`, `accel/gravity-follows-rotation`, `skin/rotated-click-presses-button`,
  `skin/rotation-keys-and-bounds`, `skin/rotation-turns-console` (126 pass); pytest `--audio` argv and the
  calibration patch (336 pass).

Button presses (follow up):
- The skin's `min-hold-ms` (every click stretched to 500 ms) is gone: a momentary button follows the mouse button
  exactly. Instead `gpio.c` holds back a release only while the guest listens on that button (both edge pin,
  unmasked) and has not read the pin since the press; the release lands right after that read, as its own edge. A
  masked or reconfigured pin releases at once, so nothing can stick. No time constant is involved.
- Live: 30 ms clicks wake the phone, unlock, step the volume exactly once per click (9 to 7 bars for two clicks), and
  a home double click opens the multitasking bar.
- Tests: `skin/repress-extends-tap` (tested the stretch) became `skin/double-click-two-presses`;
  `skin/click-presses-button` now expects the release at once; new `gpio-ic/quick-click-waits-for-read` and
  `gpio-ic/unwatched-release-is-immediate` (128 pass).

## Session 70: Cydia, the offline jailbreak (2026-11-26)

g1lbertJB (placed at `g1lbertJB-main/`, untracked) supplies the bootstrap. Its exploit and untether are not used: the
emulator boots the kernel directly with code signing off (`kernelboot.CODE_SIGNING_ARGS`) and the debugger flag set
in the device tree, so only the file system half of what it installs is reproduced, offline, in `nand-build`.

What g1lbertJB installs on ios 5 (`src/jailbreak.c`, `untethers/common/pwn4.m`) and what the build does with it:
- `payload/common/Cydia.tar` over `/` (32 dpkg packages: cydia 1.1.30, apt7, dpkg, bash, coreutils, uikittools,
  ldid, the Melder terminal app, ...). No member overwrites a stock file. Members under `./private/var/` go to the
  data volume. Owners the guest does not know (gid 1000, uid 12270 from the packer's pc) become root/wheel, or
  mobile/mobile for uid 501. Absolute or `..` names, device nodes and paths through symlinks are refused.
- `/etc/fstab`: `/` read write, `nosuid,nodev` dropped. `Services.plist`: `com.apple.afc2` (afcd rooted at `/`).
- `MobileCydia` 06755: absent in cydia 1.1 (it runs apt through the setuid `cydo` the tar carries), skipped.
- AutoInstall: `1-openssl.deb`, `2-openssh.deb`, `substrate4g1lbert.deb` (mobilesubstrate 0.9.7114),
  `safemode4g1lbert.deb` into `/var/root/Media/Cydia/AutoInstall/`; cydia's own `com.saurik.Cydia.Startup` daemon
  runs `dpkg -i` on them at first boot (maintainer scripts included).
- The tar's `/var/mobile/Library/Preferences/com.apple.springboard.plist` (`SBShowNonDefaultSystemApps`, needed for
  the cydia icon) is merged with the build's own autolock key instead of replacing it.
- Not needed: `launchd.conf`, `amfi.dylib`, `dirhelper`, `jb`, truststore (untether glue); no uicache step either,
  since a fresh data volume has no installd cache and installd's first scan finds `/Applications/Cydia.app`.
- The kernel patches g1lbertJB applies at runtime (cs_enforcement, vm_map_enter, task_for_pid0,
  PE_i_can_has_debugger) are covered by the boot-args and the device tree; vm_map_enter (rwx mappings) is not, and
  has not been needed so far.

The stock root volume is full (975 MiB, 0 free), so the system volume is rebuilt: `hfsplus_writer.copy_volume`
replays the patched copy into a fresh journaled HFSX (8 KiB blocks, original label `Hoodoo9B208.N90OS`), files
decompressed (no attributes b-tree in the writer; that drops decmpfs and the two `com.apple.system.Security` acls on
the dyld cache folder and file), 241 file hard links (zoneinfo) stored as copies with the iNode's mode and owner, the
private metadata folders and old journal skipped. Then the bootstrap, then `--system-free-mib` (default 1024) of
room. The LwVM system partition grows to fit (`lwvm.system_chunks_for`, 16 MiB chunks, never below 64): 2534 MiB,
159 chunks. Full copy check: all 29905 files byte identical with owners and modes, 33 s, 2.1 GB RSS.

- Bug found live: `hfsplus.Volume.resolve("/")` returned a made up root entry with mode 040000, so the rebuilt `/` was
  mode 000. Root jobs ran; every launchd job with a `UserName` (SpringBoard, mediaserverd, apsd, ...) failed in the
  fork before exec (children named launchd exiting 1 several times a second, found with `exits` and `watch`, then
  by comparing the job plists of running and missing daemons), so the boot sat on the apple logo. `resolve("/")` now
  returns the real root folder record (`Volume.root()`, 1775 root:admin).
- New reader API: `Entry.link_inode`/`dir_link`, `Volume.link_target`, `volume_name`, `root`; `read_file` follows
  hard links. Writer: `set_size`, `required_bytes` (bitmap fixed point), `exists`, `is_dir`, `read`,
  `replace_file`, `copy_volume`. `devprefs.springboard_prefs(base=...)` merges. New module `jailbreak.py`.
- `nand-build --jailbreak PAYLOAD_DIR [--system-free-mib N] [--system-file HOST:/GUEST[:MODE]]` (the last is a
  debug aid for files on the rebuilt system volume, such as `/private/etc/syslog.conf`; with `ASL_DISABLE` set in
  syslogd's job a `*.* /dev/console` conf printed nothing here).
- `firmware/nand-ae.img` = `nand-build --out ../firmware/nand-ae.img --rootfs ../firmware/rootfs/rootfs.hfs
  --keystore-seed 1 --keybagd-console --patch-file /usr/libexec/lockdownd:b956:3ff471af:00bf00bf --jailbreak
  ../g1lbertJB-main/payload` (15 s). It is now the launcher's default base (`launch.DEFAULT_BASE`); an existing
  `firmware/state/nand.img` is not touched, `./fourscore --reset` starts from nand-ae.
- Live (`--state-dir firmware/state-jb`, vulkan): fsck clean, `/` mounts read write and journaled, Setup slider
  about 75 s after launch; full Setup walk with Wi-Fi; Cydia and Melder on home page 2. First Cydia launch shows
  "Preparing Filesystem" and resprings; the second refreshes sources over slirp (modmyi, zodttd and ultrasn0w repos
  are dead in 2026, the rest load) and offers an essential upgrade. Installed: Cydia Substrate, Substrate Safe Mode,
  OpenSSH, OpenSSL (from the AutoInstall), all bootstrap packages; Patcyh is red because it depends on firmware
  >= 8.3 (same on a real g1lbert device, tagged obsolete). Quit and relaunch without reset: Cydia still there.
- Unchecked: whether substrate actually injects into SpringBoard (MobileSafety loaded), and installing a package
  from a repo.
- Tests: `tests/tools/test_jailbreak.py` (16: hard link reads, copy keeps root mode and materializes links,
  required_bytes tight, overlay routing, owner mapping, escape and device node refusal, fstab, afc2, prefs merge,
  lwvm sizing, real rootfs links and label, real payload overlay); pytest 352 pass.

## Session 71: the phone boots ringing, an app menu launcher

- Ringer polarity, checked live before the change: the first ringer click after boot (pin pulled low) showed the
  plain bell HUD, the second (pin back high) the crossed bell. iOS reads the `ringerab` pin high as silent, so a pin
  that idled high like the other buttons booted the phone silent. (The session 67 note "ringer shows the silent bell"
  was a misread.)
- `gpio.c`: `GPIO_BUTTONS_ACTIVE_HIGH` (the ringer only) and `gpio_button_level`. The ringer's `button` input now
  means "switch at silent": its pin rests low after reset and reads high while the input is asserted; the other four
  stay active low. `skin.c`: `ringer_on` renamed `ringer_silent`, starts false (ring). Live: first click after boot
  shows the crossed bell, the next the plain bell.
- Launcher: `./fourscore install-launcher [-- RUN OPTIONS]` writes `~/.local/share/applications/fourscore.desktop`
  (XDG_DATA_HOME aware, `desktop.py`), default run options `--renderer vulkan`, plus `--notify`. Options are checked
  with the real `run` parser at install time. `--uninstall` removes it. The icon is `assets/icon.png`, made by
  `tools/skins/make_icon.py` from the black frame.
- `run --notify` also sends launch errors and a failed qemu exit to `notify-send`, since a menu launch has no
  terminal.
- `run` now takes an flock on `STATE_DIR/run.lock` before `ensure_state_image` (so `--reset` cannot delete an image
  in use), and qemu inherits the descriptor, so the lock lives exactly as long as qemu. A second launch on the same
  state fails with "already running".
- qemu gets `SDL_VIDEO_WAYLAND_WMCLASS` / `SDL_VIDEO_X11_WMCLASS` = `fourscore` (unless already set), matching the
  entry's `StartupWMClass`, so GNOME groups the window under the launcher icon.
- Live: `gtk-launch fourscore` boots in a window, qemu's environment has the class and its fd 3 is `run.lock`; a
  second `gtk-launch` printed the "already running" error and started nothing.
- Tests: qtest `skin/ringer-toggles` now starts at a low pin; `bezel-click-does-nothing` uses `button_pin_at_rest`;
  128 qtests pass. pytest: lock, notify, window class, desktop entry quoting (`tests/tools/test_desktop.py`); 368
  pass. Also fixed a strict mypy error in `hfsplus.read_file` (data fork re-checked after `link_target`).
- Cleanup (local, ignored files only): removed `build/session59`, `build/session60`, `firmware/boot-video2..6.fsb`,
  `firmware/kernel-cat-nosleep.macho`, `firmware/nand-ab/ac/ad.img` and the `firmware/state-jb` test phone.
  `g1lbertJB-main/` is trimmed to `payload/`, README and LICENSE and is now git ignored. Images the commands above
  name as `nand-ab` to `nand-ad` can be rebuilt with their recorded `nand-build` lines.
- `firmware/nand-ae.img` rebuilt with a full size user volume: the session 70 command plus `--data-size 11.96875`
  (exactly the 766 chunk data partition left after the 159 chunk system partition, 16 MiB chunks), 50 s. The builder
  maps every page of the volume in the FTL and the data pages are encrypted, so the image now allocates about 15 GB
  on the host instead of 3.6 GB. Live (ephemeral): fsck clean, `/` and `/private/var` mount journaled, no panic.
  `firmware/state/nand.img` reset from it.

## Session 72: Setup suggests the United States

- Setup.app (strings) picks its suggested country from telephony (`getCountryFromTelephony`, no SIM here) or from
  Wi-Fi scans (`countryScanUpdate`, `WiFiNetworkGet11dCountryCodeFromIe`), not from syscfg `Regn` or the device tree
  `region-info` (both already `LL/A`). The emulated access point sent no 802.11d element, so Setup had nothing to
  suggest and showed the whole list.
- `bcm4329-fw.c`: the scan result's bss now carries a Country element (id 7) after the DS channel: the code, an
  environment byte ' ' (any), and one triplet: channels 1 to max(11, ap channel) at 30 dBm. New property
  `ap-country` (default `US`, two upper case letters, refused otherwise), so another region is
  `./fourscore -- -global bcm4329-sdio.ap-country=GB`. `WL_BSS_MAX` grew to fixed part + 96 so a 32 byte SSID still
  fits.
- Live (ephemeral nand-ae): after the language screen, "Country or Region" shows United States checked plus
  "Show More...".
- Tests: `sdio/bcm/scan-finds-ap` checks the element bytes; 128 qtests pass.

## Session 73: one command setup for other people's machines

- `./fourscore setup --ipsw IPSW --keys KEYS [--jailbreak G1LBERTJB] [--force] [--keep-work]` (`setup.py`) runs
  the five development commands in process (`extract`, `rootfs-extract`, `kernel-patch --scheme-match-category
  --disable-idle-sleep`, `kernel-prep` with the logo, `nand-build --data-size 11.96875 --patch-file
  /usr/libexec/lockdownd:b956:3ff471af:00bf00bf [--jailbreak]`). Each step is an argv through the real parser, so
  the recipe is the documented command line. Unlike nand-ae, it uses no `--keystore-seed` (the keystore is random
  per phone) and no `--keybagd-console`.
- Inputs are checked before anything is written: existing outputs (needs `--force`), the key file (must hold
  Kernelcache, DeviceTree, AppleLogo and RootFS), the g1lbertJB checkout or its `payload/`, 20 GiB free, and the
  IPSW SHA1 `1209f57051f675d0328c08a894b073589f9eeb20`. Outputs are written as `.partial` and renamed at the end,
  the work dir is a fresh `setup-work-*` that is removed afterwards, and `setup.json` records the build.
- Built files live in `paths.data_home()`: `$FOURSCORE_HOME`, else `$XDG_DATA_HOME/fourscore`, else
  `~/.local/share/fourscore` (`boot.fsb`, `nand-base.img`, `state/`). `launch.DEFAULT_*` come from there, so the
  repo's `firmware/` is no longer a default.
- `keys.load` accepts today's api.ipsw.me v4 key lists: archive path filenames (matched by bare name), repeated
  entries, and an empty RootFS `iv`. The local `firmware/keys` file and a fresh download hold the same keys.
- Verified: the setup bundle is byte identical to `boot-video7.fsb`. The setup recipe with `--keystore-seed 1
  --keybagd-console` added gives a NAND byte identical to `nand-ae.img`. Setup took 51 s with Cydia. The random
  keystore phone boots ephemeral to the Setup welcome screen. 382 pytest, mypy strict clean.
- New top level `README.md` for users.

## Session 84: the microphone (2026-12-14)

- Path (devicetree `i2s0` `dma-channels`, second pair): CDMA channel 27 (VIC 0x4b) pulls 16 bit stereo from the
  i2s0 RX FIFO at `0x84500438`. AppleSamsungI2S (0x80a55000) stops receive by writing 0 to rxcom (`+0x34`) next to
  txcom, each behind its own direction flag, and rxcon is `+0x30`. Live, Voice Memos starts receive with rxcom = 6
  (enable | DMA request), the same value as transmit.
- Shared ring: AppleCDMA points channels 26 and 27 at the same 16 pages (one 64 KiB ring). IOKit clips output ahead
  of the transmit position, and received words land there only after they were sent, which holds on hardware
  because both directions share the word clock. A first version ran receive on the host microphone's own clock,
  receive overtook transmit, and the speaker played the microphone back live. `i2s.c` now clocks receive from
  transmit: every byte the TX DMA moves gives one RX byte, from a host microphone buffer (`mic`, 8 KiB, oldest
  dropped on overflow) or silence. The RX FIFO is 16 KiB, twice TX, so a full TX burst always fits before channel
  27 runs. With transmit idle the microphone (or, without an audiodev, a 10 ms silence timer) clocks receive.
- Privacy: the host capture voice is opened when rxcom starts and closed when it stops, so PipeWire shows a
  `qemu-system-arm` input stream only while the guest records. `--audio none` records silence.
- Tests: qtests `i2s/cdma-paced-capture`, `i2s/rx-stop-halts-capture`, `i2s/tx-and-rx-together`,
  `i2s/rx-trails-tx-on-shared-ring` (132 pass); pytest 414.
- Live (copy of the user's state, Vulkan, pipewire): Voice Memos records and plays back correctly (confirmed by ear);
  the guest speaker output (`wavcapture snd0`) stays silent while recording; the capture stream appears and
  disappears with rxcom.

## Session 85: the video decoder (2026-12-14)

- Videos showed nothing because the VXD375 hardware decoder (`/arm-io/vxd`, 0x85000000, irq 48) was missing and
  iOS 5 has no software H.264 decoder. `s5l8930-vxd375` now emulates its firmware's message protocol and decodes
  on the host with libavcodec (optional build dependency). Details in `docs/vxd375.md`.
- New kernel patch `kernel-patch --vxd-decoder-context` (one byte at file 0x414a9c), part of `fourscore setup`:
  RENDER messages carry the kernel's decoder object so the device can read the SPS / PPS.
- Decoded video reaches the screen through the display pipe's yuv plane (upright full screen video) or the new
  `s5l8930-m2scaler` (0x89300000, irq 11, dart2 stream 2) for landscape video and the YouTube app's inline
  player. Safari clips and YouTube play, upright and turned.
- Smooth playback: pictures leave the decoder in decode order (green frames and back jumps came from libavcodec's
  display order output), scaler jobs run on a worker thread, rotated GPU targets move in bulk (landscape went from
  17 to 30 frames a second), and the display pipe fifo holds the 546 word packets video sends.

## Session 86: smears at scene cuts (2026-12-15)

- Smears that lasted until the next keyframe were pictures the device dropped before decoding: their slice could
  not be found from the kernel's bitstream record, so every picture referring to them decoded against stand-ins.
  Two record shapes were missed. A slice of 64 KiB or more (keyframes at scene cuts) carries the clamped size
  0xffff, and some records point at the slice's first byte rather than past it. `vxd_recover_nal` handles both;
  details in `docs/vxd375.md`, "Step 4: host decoding".
- Live (user's phone, Vulkan, landscape YouTube): 9215 render messages, 9215 pictures, 0 decode errors, no gap
  frames. Host audio never ran short in any run (no PipeWire underrun, no empty transmit fifo, main loop under
  30 ms late); the occasional audio skips heard earlier did not line up with anything host side.

## Session 87: frame pacing (2026-12-15)

- The phone drew 60 frames a second but the window showed about 30: frames reached it on QEMU's GUI refresh
  timer (10 ms while SDL saw input, 30 ms otherwise, plus drift) rather than the display pipe's 60 Hz vertical
  blank, and host input was read on the same timer, so finger moves reached iOS at uneven 10 ms steps.
- The display pipe now presents at its vertical blank while a display listens (`vblank-present`, default on).
  It composes into a private panel buffer and hands the console only the rows that changed, so an unchanged
  frame costs no upload. Tiled windows are read one 16 row band per DMA read. Without a listener (qtests,
  `-display none`) and for screendump the refresh path still composes on demand.
- A blank composes only when the picture could have changed: a picture register write, the scanout moving to
  other pages (DART), or a write logged in dram (`memory_region_set_log(..., DIRTY_MEMORY_VGA)`). About half of
  all blanks are skipped during normal use.
- The touch controller scans on the vertical blank (`vblank` GPIO out of the pipe, `scan` in, `vblank-scan`):
  touch down and lift still go out at the host event, moves are sent once per frame with the latest position.
  SDL polls input every 4 ms while busy and every 16 ms when idle.
- Counters on the pipe: `composes`, `presents`, `compose-skips`, `compose-us`, `present-gaps` (host gaps between
  presents: under 12 ms, one frame, two frames, longer).
- Live (copy of the user's phone, 12 home screen swipes): before, 477 renders and 277 presents, every gap two
  frames; after, 459 renders and 459 presents, 439 one frame gaps.
- Tried and reverted: keeping global (nG clear) TLB entries across CONTEXTIDR writes. Correct, but walking the
  TLBs, which grew to 16k to 90k entries once nothing flushed them, cost about 290 us per switch at about 340
  switches a second, more than the kept kernel entries saved. Vsync was left out: the host compositor already
  prevents tearing and a blocking present would stall the main loop.
- The IOP core no longer spins. Its idle thread calls the scheduler yield (0xe898) in a loop; the yield reads
  the timebase for accounting (0xbb5c), then returns while the runnable count (0x1c2f4) is zero. Interrupt
  handlers (0xf098 -> 0xf9f4) only mark threads ready and return, so nothing else can change that count. The IOP
  model maps a window over the timebase in the core's own address space: on a read whose return address is
  the yield (lr 0xe8ac), called from the idle loop (saved lr 0xb4c on the IOP stack), with no runnable thread
  and no pending interrupt, it halts the vCPU as a wait for interrupt would. The next interrupt wakes it before
  the yield's runnable check. 17 words of the firmware are checked first; other firmware keeps spinning.
  `-global s5l8930-iop.idle-sleep=off` turns it off. Unlike the earlier
  nap (see "High host cpu use while the guest idles"), the core answers every interrupt at once, so the kernel fault seen then did not come back.
- Live (copy of the user's phone, same 12 swipes and 3 Settings launches): IOP thread 26.8 s of CPU before,
  0.12 s after; app core 7.6 s (unchanged range), Settings 0.53 to 0.78 s; Safari reload over Wi-Fi works.
- Voice Control played twice too fast: iOS sets the audio rate by writing the i2s0 bit clock to pmgr +0x104
  (64 clocks per stereo frame: 0x2b1100 = 44.1 kHz, Voice Control 0x158880 = 22.05 kHz; +0x100 = 0x80000c00 is
  its enable). The I2S model played everything at a fixed 44.1 kHz. `s5l8930-i2s` now has a `pmgr` link and
  `rate-reg` (0x104 for i2s0) and reopens its host voices at the programmed rate when a stream starts
  (qtest `i2s/follows-pmgr-bit-clock`). Measured on `jbl_begin.caf` (16 kHz, 550 Hz, 0.24 s): 1100 Hz for
  0.13 s before, 550 Hz for 0.24 s after.
- Grainy voice memos: iOS received the microphone samples byte for byte, yet its recording jumped between two
  alignments (about 78 frames apart) many times a second. iOS times its input reads from how far the transmit
  DMA has got, and the transmit fifo was refilled in host sized bursts (QEMU's 10 ms audio timer draining an
  8 KB fifo). The guest's transmit DMA is now paced by the virtual clock: one fifo of lead, then the
  programmed rate in 1 ms steps; the host drains a 16 KB buffer behind it and drops the oldest samples if it
  falls a whole buffer behind. Receive stays clocked by transmit. qtest
  `i2s/dma-moves-every-millisecond`. The microphone also waits for 46 ms of backlog before feeding receive
  so host bursts do not leave silent gaps. User confirmed memos sound clean.

## Session 88: USB removed, a location for the phone (2026-12-16)

- The early USB code is gone: the dwc2 OTG model (`otg.c`), its USB/IP server, the host client and the
  `usbip-probe`/`usbip-shell` commands. The OTG window at 0x86100000 now falls to the iotrace catch all. The
  kernel touches it 26 times at boot and never polls; `AppleSynopsysOTGDevice::doCoreInit` logs "AHB not idle
  afterwards" (GRSTCTL reads 0) and carries on. The boot is unaffected.
- Location: the iPhone 4's GPS is a Broadcom BCM4750 on uart4 (`/arm-io/uart4/gps`, `gps,bcm4750`), which
  speaks Broadcom's undocumented binary protocol, so it stays unmodelled. iOS 5.1.1 has Xcode's location
  simulation built in instead: CoreLocation's `CLSimulationManager` talks MIG to locationd's
  `com.apple.locationd.simulation` mach service (listed in locationd's launchd plist), and locationd's handlers
  (`CLSimulationDaemon*`, with the caller's audit token) require the caller's `com.apple.locationd.simulation`
  entitlement (`SecTaskCopyValueForEntitlement`).
- `tools/guestlocation/fslocate` is a boot job (the reused sharktrace slot) that reads `fs_location=LAT,LON`
  from `kern.bootargs` and calls `stopLocationSimulation`, `clearSimulatedLocations`,
  `appendSimulatedLocation:` (a `CLLocation` from `initWithLatitude:longitude:`) and `startLocationSimulation`.
  Without the argument it stops the simulation. It is ad-hoc signed with the entitlement by
  `fourscore-tools codesign` (code directory 0x20001, SHA1 pages, empty requirements; no ldid needed). With
  `amfi_get_out_of_my_way=1` the signature is not validated, but the kernel still loads the blob, so the
  entitlement reaches locationd.
- Found live: a location set while Location Services was off (during Setup Assistant on a new phone) was gone
  once Setup turned it on, and Maps showed no dot. After a reboot with the service already on, Maps showed the
  chosen place. locationd also restarted twice during the first boot. The helper therefore stays in a run
  loop and applies the location again on the Darwin notifications `com.apple.locationd.started` and
  `com.apple.locationd.status`.
- Host side: `location.py` keeps the choice in `location.json` in the data home. Each run writes
  `state/boot-located.fsb`, a copy of the boot bundle whose command line carries the location
  (`kernelboot.with_boot_arg`). Sources: typed, GeoClue (the system python's gi bindings, desktop id
  `fourscore`; on this machine it answered within 25 km), or ipinfo.io only when asked.

## Session 93: headphones in the jack (2026-12-17)

- Symptom: the same song sounded thin and flat on the phone. Recordings of the qemu PipeWire stream showed
  stereo intact (left/right correlation 0.72) but bass 80 to 200 Hz about 20 dB lower relative to 1 to 2 kHz
  than the host copy, a squashed level envelope, and the whole stream 20 dB quieter. Cause: Mikey read as
  "nothing plugged", so iOS used the built in speaker route with its speaker tuning. A guest probe calling
  `AudioSessionGetProperty('rout')` (AudioToolbox stub from `fourscore-tools dyld tbd`) printed `Speaker`.
- Mikey (`AppleCD3282Mikey`, kext 0x80a86000) registers, from the disassembly: 0x00 mode (the mode table at
  0x80a87470 writes 0x01 idle, 0x25 when a jack is seen, 0xbf to identify the plug); 0x08/0x09 inverted enables
  for events 0x0d (buttons) and 0x0e (bits 1:0 plug changes, bits 4:3 identify results); 0x0c status (bit 3 jack
  occupied, bit 0 headphones without a mic, bit 1 single button remote); 0x0a bits 6:4 remote tone type. Bit 7
  of the register address byte is the auto increment flag: the interrupt handler (0x80a872e0) reads 0x0a to 0x0c
  in one burst addressed as 0x8a.
- N90 has no `function-headset_switch`, so AppleEmbeddedAudio's headset present query (0x80a77ae8) asks Mikey's
  bit 3 getter (vtable 0x3cc). With bit 3 set at boot the driver moves Mikey to the identify mode and unmasks
  events 4:3; the identify result handler (0x80a7e8bc) turns status bit 0 into the `HeadphonesOnly` state (the
  state names are OSSymbols built at 0x80a7eed0: Detached, MikeyTone1 to 4, HeadphonesOnly, HeadphonesWaiting,
  SingleButton, WaitingForMic).
- Mikey's interrupt is pmu event 0x17 (status register 3 bit 7, mask 0x0e bit 7), numbered as gpio event
  15 + n for the device tree's `event_name-gpio8 mikey`; the PMU driver unmasks it once Mikey enables events.
- Model: `cd3282-mikey.headphones` reports status 0x09 and answers the identify mode once (event 0x0e bit 3) when
  the driver unmasks events 4:3, again after a reset command. The pmu has 48 `event` input lines that latch on a
  rising edge, and the soc wires Mikey's line to event 0x17. The register file base gained `addr_mask` and a
  `post_read` hook (events clear on read). With it the probe prints `Headphone`, the internal microphone stays
  available, and the same song recorded 15 dB louder with the dynamics and about 6 dB of bass back.
- Launcher: a Headphones switch under Sound, saved as `headphones` in launcher.json (default on, older files get
  the default), and `./fourscore run --headphones/--no-headphones`.
- Tests: qtests mikey-headphones (status, 0x8a burst, one identify result, reset), mikey-headset-event-pmu, and
  mikey-no-headset-no-event; tool tests for the argv, the flag and the saved switch.
