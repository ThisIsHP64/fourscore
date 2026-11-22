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

### High host cpu use while the guest idles (investigated, not fixed)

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
