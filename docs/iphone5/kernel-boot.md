# iPhone 5 (N42): direct kernel boot

The iOS 7.0.6 kernel is started the way the iPhone 4's is (`docs/kernel-boot.md`): the tools build a boot bundle and
QEMU enters the kernel directly. Register findings are in `hardware.md`; this file covers how to run it and the log of
what each session found.

## Running it

```
fourscore-tools kernel-prep --device iphone5 ...
qemu-system-arm -M fourscore-n42,boot-bundle=<file> -display none -serial file:uart.log -d guest_errors,unimp
```

With a root filesystem in memory, which is how launchd runs until the flash is emulated:

```
fourscore-tools ramdisk-build --rootfs rootfs.hfs --out ramdisk.hfs
fourscore-tools kernel-patch --kernel <kernelcache> --out kernel-md0.macho --root-remount-rw
fourscore-tools kernel-prep --device iphone5 --kernel kernel-md0.macho --ramdisk ramdisk.hfs ...
fourscore-tools ps --kernproc 0x8038e1d8
```

The last one lists the processes of a running phone, when qemu was started with `-s`.

The console is UART6, which the board connects to the first `-serial`. `-d unimp` lists every access to a block that has
no model, with the pc that made it.

## Code

| Part | File, under `qemu/` |
|---|---|
| Board, PMU wiring | `hw/arm/s5l8950/fourscore-n42.c` |
| SoC | `hw/arm/s5l8950/s5l8950.c` |
| Interrupt controller, power manager and watchdog, I2C, PMU | `aic.c`, `pmgr.c`, `i2c.c`, `pmu-d1972.c` there |
| Boot bundle loader, both phones | `hw/arm/fourscore-bundle.c` |
| UART, SPI, GPIO, CDMA, both phones | `hw/arm/s5l8930/`; `ic-groups`, `pull-ups`, and `channels` are what differs |
| Cpu `apple-swift` | `target/arm/tcg/cpu32.c`, with its timer interrupt in `cpu-irq.c` and `helper.c` |
| Tests | `tests/qtest/fourscore-n42-test.c` |

## Session 2, 2026-12-26: launchd and its daemons, from a RAM disk

Stage 1 step 6. The kernel mounts `/dev/md0` as its root, launchd starts, and more than 50 processes run, SpringBoard,
backboardd, and lockdownd among them. SpringBoard has no display to draw on yet.

### The RAM disk

- `ramdisk-build` copies the system volume and leaves out what the profile names (`ramdisk_empty_folders`,
  `ramdisk_missing_files` in `devices.py`) and every language but English. That is 586 MiB with 32 MiB free, of 1 GiB of
  dram. The copy is larger than its share of the original because it is not compressed.
- The bundle places it between the kernel and the device tree and names its physical address in `/chosen/memory-map`
  `RAMDisk`. The kernel converts the address itself (0x8009f084) and needs whole pages.
- It holds `/private/var` too, since the kernel takes one RAM disk only. Everything written is lost at the end of a run.

### What stopped the boot, in order

1. **Read-only root.** `mount_common` refuses any mount over the root volume that is not read-only (0x80132e98 to
   0x80132ebc), and launchctl shuts the phone down when `mount_hfs` fails. `--root-remount-rw` removes the branch. The
   flash image will have a separate data volume and does not need it.
2. **Keybag.** `keybagd` cannot load the system keybag, prints `FATAL KEYBAG ERROR: kb_load`, and reboots into recovery
   mode. The keybag needs the flash's effaceable storage, so its job is left out until Stage 2.
3. **Baseband.** CommCenter opens the baseband driver, which reads through a null pointer at 0x80afd130 and panics. The
   nodes of the baseband, Bluetooth, and the camera are now removed from the tree, as on the iPhone 4.

### Checked

- Three boots of 120 s: each had the root mounted, launchd started, and 59 processes at 108 s, with no panic or restart.
- In a fourth boot, both cores were idling at 0x8001f1b0 at 45 s.
- The iPhone 4: its bundle is byte identical, all device and unit tests pass, and the base image boots to its lock screen.

### Known noise

- `GetMasterBlock: Error 16 opening /dev/md0`: fsck finds the root already mounted, and the boot goes on.
- `AppleKeyStore: operation failed (... sel: 7 ret: e00002bc)`: daemons asking for keys without a keybag.

## Session 1, 2026-12-26: from entry to "Still waiting for root device"

Stage 1 steps 1 to 5 of the plan. Three boots of 100 s each ended the same way: both cores online and idling at
0x8001f1b0, every driver of the modelled blocks started, no panic, and `Still waiting for root device`. That is the
expected end without a root filesystem, which is step 6.

What stopped the boot on the way, in order:

1. **The timer.** Nothing advanced after the first idle. The kernel uses the arm virtual timer, and Swift delivers it
   through the fiq vector but in irq mode, masked by CPSR.I. See "Timer" in `hardware.md`.
2. **NVRAM.** A zeroed `nvram-proxy-data` makes the parser at 0x802c43a0 loop forever, since a partition of length zero
   never ends. The tools now write an empty, formatted image.
3. **I2C bus check.** The driver reads the SDA and SCL pins before its first transfer and panics in `_unjamBus` when they
   are low, so the board pulls pins 58 to 61, 88, and 89 up.
4. **`rd=md0`.** With this argument and no RAM disk, `IOFindBSDRoot` panics. It must stay out of the boot arguments until
   the bundle carries a RAM disk.

### Checked

- `fourscore-n42-test`: 24 cases, at least one for each model.
- The iPhone 4 after the shared changes: bundles byte identical, `fourscore-n90-test`, the SGX, VXD, and remote unit
  tests, and a boot to the home screen, whose picture is identical to one from the QEMU before the changes.

### Not modelled yet

The kernel gets past all of these; they are listed because they show up in the logs.

| Block | What the log shows |
|---|---|
| Die temperature, 0x3f10c000 | `ApplePMGRTempSensor: Sensor off`, repeated |
| Performance trace, 0x3f80020c and 0x3f800438 | Writes on every performance change |
| GPIO second page, 0x3fa01000 | 21 writes at start, never read back |
| Chip id, 0x3f500000 | The scaler prints `SOC 0x0` |
| Video decoder, 0x38200000 | One wait of 10001 polls at 0x8061ff80, then it gives up |
| Tristar, motion sensors, light sensor, backlight | Their I2C addresses do not answer, and the drivers fail their probe |
| Flash, display | Not started: Stages 2 and 3 |

### Guesses to revisit

- The PMU's keepact watchdog resets after 8 s. The kernel feeds it every 500 ms; no source gives the real time.
- PMU sleep and power off share register 0x1b. Only power off is modelled.
- Id registers of the cpu that no source documents follow the Cortex-A15's.
