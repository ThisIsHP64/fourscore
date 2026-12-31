# iPhone 5 (N42, S5L8950X) hardware notes

Target: iPhone5,2 on iOS 7.0.6 (11B651), as a second machine beside the iPhone 4.

## Status

Stage 0 is done: the 7.0.6 device tree and kernelcache (xnu-2423.3.12, RELEASE_ARM_S5L8950X) have been read. What they
show is under "Confirmed on 7.0.6" below. The sections after it come from the OrchardLinux port
(`reference/orchard-linux`, branch `armv7`, commit 2cb40257), whose authors read it out of iOS 8.4.1 (12H321) and 10.x
firmware and, for some drivers, ran it on a real iPhone5,2. Where a line there is not repeated in the confirmed section,
it is still a lead.

Stage 1 is done: the kernel boots in the emulator and launchd runs its daemons from a RAM disk (`kernel-boot.md`). What the
models were built from is under "Read for the models".

Stage 2 is done: the kernel boots unpatched from a 16 GB flash image with its own data volume and system keybag, and saved
files survive restarts (`kernel-boot.md`, session 3). The flash format is in `flash.md`.

Stage 3 is done: iOS draws Setup on the screen with the cpu (`kernel-boot.md`, session 4). See "Display" below.

Stage 4 is done: touch and the buttons work, and the phone gets through Setup to the home screen (`kernel-boot.md`, session
5). See "Touch and buttons" below.

Stage 5 is done: iOS draws with the GPU, on the cpu or on the host's graphics card (`sgx543.md`).

Stage 6 is done: "No Service", sound, Wi-Fi, and a chosen location work (`kernel-boot.md`, sessions 8 to 11). See "Audio" and
"Wi-Fi" below.

Stage 7 is done: speed, rotation, and video (`kernel-boot.md`, sessions 12 and 13). See "Video" below and `vxd390.md`.

Source files, relative to `reference/orchard-linux`:

| Topic | File |
|---|---|
| Addresses, irqs, power gates | `arch/arm/boot/dts/apple/s5l8950x.dtsi` |
| Board wiring (gpios, i2c devices) | `arch/arm/boot/dts/apple/s5l8950x-5.dtsi` |
| Interrupt controller | `drivers/irqchip/irq-apple-aic1.c` |
| Second core | `arch/arm/mach-apple/platsmp.c` |
| Cpu quirks | `arch/arm/mach-apple/apple.c`, `pmccntr.c` |
| Flash controller, flash format | `drivers/mtd/devices/mtd-apple-h2fmi.{c,h}`, `drivers/mtd/nand/apple/` |
| Gpu | `drivers/gpu/drm/apple-sgx/apple_sgx_hw.c` |
| Touch | `drivers/input/touchscreen/apple-z2.c` |

The drivers are GPL-2.0-only and the device trees GPL-2.0 or MIT. They are used to learn register behaviour; models
are written from that, not copied.

## Confirmed on 7.0.6

Addresses are in `kernelcache.release.n42`, unslid. Files are extracted with the same commands as the iPhone 4's:
`fourscore-tools extract` and `rootfs-extract`, with `--ipsw`, `--keys`, and `--out`. The key file may be in the ipsw.me
or The Apple Wiki layout.

### Device tree

- `peripheral-map.md` lists every `/arm-io` child with registers. All 50 children parse; the ones without registers are
  buses, or devices behind one.
- Every base address and interrupt in the port's soc file agrees with the tree, except that the port puts the display
  controller at 0x3a104000, inside the tree's `clcd` window (0x3a100000, irqs 43 and 42), and gives the camera irqs 7 and
  117, where the tree has 7 and 8 (117 is its DART).
- `/memory`, `/vram`, and `/pram` are zero, iBoot fills them. The dram base and size below stay leads until a boot.
- `boot-console` is on `/arm-io/uart6` (0x32b00000, irq 27), and `serial_init` (0x800a30fc) looks for that property first,
  so UART6 is the console.
- `/arm-io/iop` exists (0x3f300000, irq 2, `iop-version` 2), with its doorbell and nmi sent through the AIC as ipis.
- `disk` has `default-ftl-version` 1 and `ppn-ftl-ver` 2. The kernel carries `AppleSwissPPNFTL` and no legacy FTL.
- Touch is `multi-touch,n41` on SPI1, the panel is `lcd,pinot`, and the audio codec a CS42L65 on SPI3.

### Boot handoff

- The kernel is linked at 0x80001000 and enters at 0x8001e084 in arm mode with r0 = `boot_args`.
- `boot_args` offsets: virtBase +4, physBase +8, memSize +0xc, topOfKernelData +0x10 (the stub builds its page tables
  there), Boot_Video +0x14 to +0x2b, device tree pointer +0x30, command line +0x38. They match the iPhone 4's. Read at
  0x8001e0b4, 0x8001e184, `PE_init_platform` 0x802d1b90, and `PE_parse_boot_argn` 0x800a29d4.
- No reader of the version field was found, and the iOS 5 "Epoch Mismatch" panic string is gone. The iPhone 4's revision 2
  and version 3 boot.
- The slide is `virtBase ^ 0x80000000` (0x80016d46), so loading at 0x80000000 means no slide. The kernel only prints a
  slide when it is not zero (0x80118f1c).
- A RAM disk root is supported: `IOFindBSDRoot` (0x8009ec44) reads `RAMDisk` from `/chosen/memory-map` at 0x8009f05e, and
  `secure-root-prefix` is `md`.
- The root filesystem is 1.67 GB, more than the phone's dram, so it cannot be the RAM disk as it is. The largest file is
  the 310 MB shared cache. Stage 1 uses a trimmed copy, see `kernel-boot.md`.

### CP15 on Swift

- No access to the arm performance monitor (c9, c12 to c14) turned up. Counters are Apple's own, at CRn c9, CRm c15, op1 0 to 2, op2 0 to 7 (0x80015d5c, 0x80117278, 0x8011f57a).
- The entry stub sets bits, read then write, in (op1, CRn, CRm, op2): (1, c15, c0, 1 to 4), (3, c15, c0, 2 and 3),
  (4, c15, c0, 4), (1, c15, c2, 2), and (1, c15, c3, 6), and writes (1, c15, c2, 0). Which of them it touches depends on
  the revision in MIDR (0x8001e35c to 0x8001e44c). 0x613f0001 gives 0x31, which takes the shortest path.
- Error status is read from (2, c15, c0, 3 to 6), (4, c15, c0, 4 to 6), (3, c15, c0, 5), and (1, c15, c2, 5 to 7) around
  0x80021472 and 0x8002158c.
- L2 maintenance is CRn c15, CRm c10, c12, and c14, op1 0, op2 0 to 3 (0x80015846 to 0x80015b34, 0x80022a92).
- Storage that reads back what was written, with the error registers reading zero, should be enough for all of these.
- The list comes from a linear sweep, so code reached only through data mixed into text could be missing. It did miss the
  generic timer: the kernel uses it, see "Timer" below.

### Code signing switches

- `AppleMobileFileIntegrity` still reads `amfi_get_out_of_my_way` (0x8058061a), `cs_enforcement_disable` (0x8058064e),
  `amfi_allow_any_signature`, `amfi_unrestrict_task_for_pid`, and `cs_debug`. All of them are skipped unless
  `PE_i_can_has_debugger` is true (0x80580594), which comes from `/chosen/debug-enabled` (0x802d2010).
- The flags are used at 0x80580f1a (out of the way) and 0x805814c8, 0x805814f2, and 0x805818ba (enforcement).
- `cs_enforcement` in the kernel proper (0x800548f4) always returns 1, so whether the switches cover page validation too
  is for the first boot to show.

### Flash and the IOP

- `AppleIOPFMI` drives the flash through `EmbeddedIOP`, as on the iPhone 4, and `IOP_s5l8950xiop_firmware` (iBoot-1940.3.5)
  is in the kernelcache with `h2fmi_iop_read_multiple` and `h2fmi_iop_write_multiple`. Running that firmware on an
  emulated helper core, the way `iop.c` does, carries over.
- The core is started by `AppleA5IOP`, `startCPU` at 0x80e5693c, not by the A4's ARM7M driver: clock on, reset released,
  then in the 0x3f300000 window +0 = 0, +4 = firmware physical address, +0x34 = 0x01ff01ff (0x03ff01ff when
  `iop-version` is 1), and +0 = 1. Stopping writes +0 = 0.
- The firmware image is at file offset 0xb41000 of the kernelcache and is linked at 0. It turns on an mmu with 1 MiB sections:
  the first megabyte is itself, and dram appears again, uncached, at 0xc0000000. It sets the smp bit of the auxiliary
  control register. Nothing in it names the core, so the model is a Cortex-A9.
- The IOP is core 2 of the AIC and takes its timer and interrupts there. Software interrupt 3 rings the firmware, 2 rings
  the kernel. The nmi writes 1 to +0x1c of core 2's window; the kernel sends it only if the AIC reports more than two cores.
- The audio engine has a helper core of its own, with `IOP_s5l8950xae2_firmware`.

### GPU protocol

This is what the kernel driver shows. The commands, packets, and formats are in `sgx543.md`.

`SGXDriver543RC2` (0x809b4000) keeps the SGX535's scheme, so the approach of `sgx535.c` carries over:

- Bank 0 is broadcast, bank 1 at +0x4000 the master, and core n at +0x8000 + 0x4000 * n.
- `initSGX` (tail at 0x809b81ce): clear word 0 of the host control block (driver +0x444), bump the 8 bit counter in the
  kick page (+0x45c), write 1 to EVENT_KICK 0x8ac8, then poll bit 0 of host control and wait for bit 0 of +0x24 to clear.
- Submit (ends at 0x809bf2e0): ring at +0x44c with 256 entries of 32 bytes, `{handler, arg0, arg1, arg2, 0, 0, 0, 0}`,
  write and read indices at +0x454, then the same counter and kick.
- The root block (+0x43c, 0x1a4 bytes, built at 0x809bea58) starts with its own device address, then host control, then
  the ring indices, as on the 535. The later fields moved: the ring address is at +0xf4 here.
- The interrupt filter reads EVENT_STATUS 0x12c and EVENT_STATUS2 0x118 and acks through 0x134 and 0x114 (0x809b5e52).
  Interrupts enabled are 0x4000, as before.
- **New:** nine completion stamps instead of one (+0x35c, loop at 0x809bf16c), three cores, and duty cycle control.
- **Gap:** handler numbers and the render packet layout are left to the capture in Stage 5.

## Read for the models

Found in Stage 1 from the 7.0.6 kernel and its drivers, and exercised by booting it. Where this differs from the leads
further down, this is right.

### Timer

- The kernel uses the arm virtual timer: CNTVCT is read at 0x8001f894, CNTV_TVAL written at 0x8001f8f4, and the timer
  enabled at 0x8001f858. The AIC's own timer is unused, and the AIC driver panics on a timer event.
- The interrupt enters at the fiq vector (`fleh_decirq`, 0x8001cb18), but the handler takes the return state from the irq
  mode bank and relies on CPSR.I to mask it. So Swift takes this fiq in irq mode.
- CNTV_CVAL must be in the future when the kernel is entered.
- The counter runs at 24 MHz. QEMU used to give every tick 41 whole nanoseconds, which made the phone's clock 1.65% fast. Its clock
  then drifted from its own sound, and every video dropped pictures to keep up.

### AIC (driver at 0x80b4b000)

- 192 interrupts and 2 cores. The register layout is the one under "Interrupt controller" below, with raw input lines at
  +0x4200 as an addition. Ipi events are 0x40001 from the other core and 0x40002 from the core itself.
- The driver writes 1 to the local status at +0x18, though it never enables the local timer.
- The number of cores counts the helper cores: two application cores, the IOP, and the audio engine's core.
- The local timer, used by the IOP firmware: +0x10 bit 0 runs it, +0x14 counts down at 24 MHz, +0x18 bit 0 says it ended.
  +0x1c and +0x20 set and clear bit 0, a software event used as the nmi, and bit 1, the timer's mask. Bits 1 and 3 of +0x10
  send the timer and the software event to irq instead of fiq. The events are 0x70001 and 0x70004.

### PMGR (driver at 0x80c93000)

- PLLs are 0x18 bytes apart from +0: bit 31 enables, bit 29 says locked.
- Clocks are at +0x140 to +0x2ac. Bit 30 is busy, and drivers wait for it to clear.
- Power gates are at +0x1000 + 4n. The performance request is at +0x1700, and bits 31:24 clear once it is done.
- Watchdog: +0x3020 count at 24 MHz, +0x3024 reset compare, +0x302c control, where bit 2 enables the reset.

### I2C (`AppleS5L8940XI2C`)

- Three controllers at 0x33200000, 0x33300000, and 0x33400000, irqs 18, 19, and 20. The header of
  `qemu/hw/arm/s5l8950/i2c.c` describes the registers.
- Before its first transfer the driver checks that SDA and SCL read high as gpios.
- The driver queues a read before it writes the count at +0x2c (0x8094b028 and 0x8094b1ce), so writing the count can raise the
  "received" status too.

### PMU, Dialog D1972 (driver at 0x80bdb000)

I2C0, address 0x74, interrupt on gpio pin 6. Registers are read at 0x80bdc794 and written at 0x80bdc994.

| Register | Use |
|---|---|
| 0x01 to 0x09 | Events, cleared by reading. Event 2 bit 5 is the end of an adc conversion |
| 0x0a to 0x11 | Status. Bits 3 and 6 of 0x0a are usb power, see "System sleep" |
| 0x12 to 0x1a | Event masks |
| 0x1b | Bit 0 is standby or power off |
| 0x1e | Page, for registers from 0x5e up |
| 0x48 to 0x4a | Adc: bit 5 of 0x48 starts, 0x49 has the low four bits, 0x4a the high eight |
| 0x5a, 0x5b | Junction temperature trim |
| 0x5e to 0x62 | Alarm |
| 0x64 to 0x67 | Seconds counter |
| 0x68 to 0x73 | Gpios |
| 0x99 | Watchdog: bit 0 arms it, bit 2 has it fed by the keepact line, gpio pin 19 |
| 0xa5 to 0xa8 | Clock offset |
| 0xb0 | Boot flags, 0x90 for a restart |

### System sleep

iOS 7 puts a locked phone into system sleep about a minute after the start, a little later with Wi-Fi. The display, Wi-Fi, and
the flash go off (`AppleNANDFTL::setPowerState: sleep-drain complete`), and nothing in the machine wakes the kernel again.
`AppleD1972PMUPowerSource` decides whether that sleep is allowed (function at 0x80be39cc):

- Status register 0x0a: bit 3 is USB power, and a cable that was off counts as attached only once bit 6 is up as well. The
  model had bit 3 alone, so the phone ran from its battery.
- With power, sleep is allowed only while `charger-sleep-interval` is not 0. It is a device tree property, and a boot argument
  of the same name wins. The launcher passes 0 at each start (`launch_boot_args` in `devices.py`), and the driver then logs
  `disabling idle sleep`.
- The supply still reads `usb disabled`, because the port chip reports nothing in the port. So iOS shows a full battery that
  does not charge.
- Boot argument `pmu-debug=1` turns the driver's log on. `enable-acsleep=1` allows the sleep in spite of a cable.

A phone started without the launcher needs the boot argument in its bundle.

### Display

The pipe is at 0x3a100000 (irq 43), the CLCD at 0x39200000 (irq 42), and a third window at 0x39300000. The swap registers are the
A4's: FIFO 0x103c, commit 0x1034, done 0x1048, status 0x102c. The FIFO header iOS writes is 0xa0640009.

- **Handoff.** The driver loads only if CLCD +0x60 has the panel size and bit 0 of +0x50 is set (0x80e60020). It takes the size from
  the window that pipe register 0x1038 enables, bit 8 for A and bit 9 for B (0x80bb0c20).
- **Window.** Position +0x54 and size +0x58, 11 bit fields; origin in the surface +0x4c. The corners at +0x60 and +0x70 lie inside
  the surface. +0x88 and +0x8c are the scale, 0x100000 for none.
- **Pipe mmu**, one per window: +0x90 turns it on, and +0x98 starts a list of 64 table addresses for 4 MiB each. A table has 1024
  words with the page address in bits 31:12 and bit 0 for valid. The first entry is the page the surface address lies in, whatever that
  address is (0x80bb3cda). No DART is used.
- **Interrupts.** The pipe's mask is at 0x1028 (iOS uses 0x1fa42 and 0x1fa43), the CLCD's at 0x64 and 0x68.
- **MIPI**, 0x39500000 and 0x3f110000: the driver polls a few status bits, the rest is storage.
- **Backlight.** LM3534 on I2C0 at 0x63: bit 0 of register 0x10 is on or off. The levels go through DWI, 0x3f700000: word at
  +0x44, `0xa0000000 | level` with 11 bits, started at +0x40, where bit 0 reads as busy.
- **Guess: `lcd-panel-id`.** iBoot reads it from the panel. The driver refuses 0 (0x80d5a7ac), so `devices.py` sets 1. The value of a
  real panel is not known.

### Video

The decoder has its own file, `vxd390.md`.

- **Video plane**, pipe +0x3000. Three signed 10 bit offsets in quarters at +0x20, the 4.12 matrix at +0x2c, control +0x70 (bit 0),
  luma +0x7c, chroma +0x80, pitches +0x88 and +0x8c, source sizes +0x94 and +0x98, size +0x9c and corner +0xa0 on the panel.
- **Its mmu.** Luma and chroma have one each: on at 0x3d58 and 0x3d5c, 32 tables each at 0x3d70 and 0x3df0.
- **On or off** is bit 10 of 0x1038 (0x80bb4602). A surface address of 0 does not mean off.
- **Scalers**, 0x38300000 and 0x38400000 (kext 0x8048f000). The registers are the iPhone 4's, with these additions:
  - 0x58 turns the picture: 3 for 90 degrees clockwise, 2 for 180, 1 for 270. Bits 3:2 mirror it (0x80490a8c).
  - 0x04 bit 10 says that the source has video range, and bit 9 that the destination has (0x8049ae06, 0x8049ae1e).
  - 0x260 is the version. The driver takes its limits from a table at 0x804ada74, and does not turn video without a known version.
    **Guess:** 0x4000a, one of the eight in the table.
- **Their DART**, `dart-nrt` at 0x38b00000, is the iPhone 4's model. Both scalers are on stream 2.
- Mirrors, offsets, and a change of range are not modelled. Such a job completes without a picture and counts in `jobs-skipped`.

### UART, SPI, GPIO, and CDMA

- The iPhone 4 models fit. SPI n is at 0x32000000 + n * 0x100000 with irq 28 + n, UART n at 0x32500000 + n * 0x100000 with
  irq 21 + n.
- GPIO has eight groups of interrupt pins instead of the A4's six.
- CDMA has 45 channel windows. The channel registers and descriptors are the A4's (0x80a12d20, 0x80a13230), but a channel that
  has stopped reads 2 in bits 17 and 16 of its control register, for halted. The driver checks it at 0x80a12bf6.

### Audio

The registers are described in the headers of the models, under `qemu/hw/arm/s5l8950/`.

- **AE2** (`ae2.c`) decodes compressed audio on a core of its own. `AppleA5AE2` is at 0x80461000.
- **Ports.** `i2s0` is the A4's I2S and belongs to the codec: earpiece, headphones, microphone. `mca0` is new (`mca.c`) and
  belongs to the speaker's amplifier. While the phone records, `i2s0` only receives.
- **Codec.** CS42L65 on SPI3, chip select on gpio pin 87. Volume at 0x252 and 0x253; the top of the volume bar writes 0xee.
- **Amplifier.** CS35L19 on I2C0 at 0x40. Volume at 0x10; the top of the bar writes 0x08. It makes the clocks of `mca0`.
- **Volume**, both: half decibels, two's complement. 0x18 is 12 dB, 0x34 is -102 dB, and what lies between is mute.
- **Tristar**, the chip of the Lightning port: THS7383 on I2C0 at 0x1a.

### Wi-Fi

The boot loader's requests and the message headers are at the top of `qemu/hw/arm/s5l8950/bcm4334.c`.

- BCM4334 revision B2 on EHCI port 4 (HSIC), port register 0x36400060. The drivers are `AppleBCMWLANCore` and
  `AppleBCMWLANBusInterfaceHSIC`.
- Lines: host ready on gpio pin 54, device ready on 57, remote wake on 200, and the chip's reset on gpio 10 of the PMU
  (register 0x72, bit 1 is the level).
- The driver has remote wake interrupt on both edges, then reads the pin and only acts when it is high.

### Touch and buttons

- The chip is on SPI1: chip select on gpio pin 49, interrupt on 201, and reset on 231. The driver is
  `AppleMultitouchN1SPI`, as on the iPhone 4, and the protocol is the same. It adds command 0xee, which wakes the chip.
  A finger record also has a half word at +0x1c that marks a touch from an edge (`kernel-boot.md`, session 16).
- The firmware `C1F57,1` is 64,452 bytes in `N42.mtprops`, for family 0x57, version 0x0264.
- The sensor has 20 rows and 10 columns over 50.00 x 89.00 mm. User space has its own pitch for this family
  (`_mt_InitM68SurfaceSpecifics`, 0x32978fc8 in the shared cache): 409/92 mm for y and 749/150 mm for x. Positions run from
  the middle of the first cell to the middle of the last, plus 42/256 of a cell at each end (0x32978b88). That is -81 to
  4575 for x and -72 to 8518 for y, in 0.01 mm, with y running upwards.
- The buttons are gpio pins 0 to 4: home, power, volume up, volume down, and the ringer switch. All are active low, and the
  switch reads low at silent, the other way around than on the iPhone 4.
- `AppleSamsungSPI` (0x80548ff0) needs both clocks of its port. They are slots 43 and 59 for SPI1, and 43 and 61 for SPI3.
  Slots 58 to 62 come straight from the 24 MHz crystal.
- CLCD register 0x2c, bit 6, has new timings taken over and clears when that is done. The driver polls it at 0x80e5c75c.

### NVRAM

`/chosen` `nvram-proxy-data` holds the 0x2000 byte image. It must be formatted (partitions with a checksum each).

## Memory and cpu

- 1 GiB of dram at 0x80000000. The iPhone 4 has it at 0x40000000, so physical and virtual bases may coincide here.
- iBoot's framebuffer sat at 0xbf000000 (640x1136, stride 2560, xrgb8888) and its panic ram at 0xbfffc000 (16 KiB).
- Two Apple Swift cores, armv7s, MIDR 0x613f0001, MPIDR Aff0 0 and 1. L2 is part of the core: no PL310, no SCU.
- Swift has no arm performance monitor. Any CP15 c9 pmu access is an undefined instruction, so the cpu model must not
  offer one.
- Core 1 starts by writing its mask (2) to PMGR +0x1214 and then +0x1220; +0x1210 stops a core. It leaves reset at
  physical 0, where the first page of dram appears as an alias.
- On the A5, PMGR powers core 1 off in WFI and restarts it through the reset vector on its next interrupt. The port uses
  the same path for the A6. A model that keeps the core in WFI is simpler, but the kernel's idle path may depend on it.

## Memory map

| Base | Size | Block | Irq |
|---|---|---|---|
| 0x31200000 | 0x1000 | FMI0 (FMC0 +0x40000, ECC0 +0x80000) | 33 |
| 0x31300000 | 0x1000 | FMI1 (FMC1 +0x40000, ECC1 +0x80000) | 34 |
| 0x32100000 | 0x1000 | SPI1, touch | 29 |
| 0x32600000 + n * 0x100000 | 0x1000 | UART1 to UART6 (n = 0 to 5), there is no UART0 | 22 to 27 |
| 0x33200000, 0x33300000, 0x33400000 | 0x1000 | I2C0, I2C1, I2C2 | 18, 19, 20 |
| 0x33500000 | 0x1000 | PWM, channel 2 is the touch clock | |
| 0x34192000, 0x34196000 | 0x1000 | I2S2, MCA0 | |
| 0x35100000 | 0x18000 | SGX543MP3 | 49 |
| 0x36000000 | 0x1000 | OTG PHY | |
| 0x36100000 | 0x10000 | USB device (DWC2) | 11 |
| 0x36400000 | 0x10000 | EHCI, HSIC port 4 is Wi-Fi | 12 |
| 0x37000000 | 0x2d000 | CDMA, channel n interrupts on 50 + n | 51 and up |
| 0x38100000 | 0x100000 | VXD390 video decoder | 50 |
| 0x38300000, 0x38400000 | 0x1000 | Scalers | 9, 10 |
| 0x38b00000 | 0x1000 | DART of the scalers (`dart-nrt`) | 116 |
| 0x39200000, 0x3a100000 | | CLCD position window, display pipe | 42, 43 |
| 0x3a000000 | 0x100000 | Camera isp, its DART at 0x3a400000 | 7, 117 |
| 0x3f100000 | 0x7000 | PMGR, power states at +0x1000 | |
| 0x3f103020 | 0x10 | Watchdog, 24 MHz counter | 4 |
| 0x3f108000 | 0x1000 | USB complex | |
| 0x3f10c000 | 0x1000 | Die temperature | 170, 171 |
| 0x3f200000 | 0x10000 | AIC | |
| 0x3f700000 | 0x1000 | DWI, backlight levels | |
| 0x3f800000 | 0x1000 | AMC, memory controller | |
| 0x3fa00000 | 0x1000 | GPIO, 232 pins | 119 |

UART6 is the debug console on production boards.

## Interrupt controller (AIC, "aic,1")

This replaces the A4's PL192 and has no counterpart in Fourscore or in upstream QEMU.

- +0x04 info (irq count in bits 15:0), +0x10 config (bit 0 enables), +0x20 and +0x28 the 24 MHz timebase, low and high.
- Per irq: target cpu mask at +0x3000 + 4n. Per 32 irqs: software set +0x4000, software clear +0x4080, mask set
  +0x4100, mask clear +0x4180.
- Per core window at +0x5000 + (cpu << 7). The window at +0x2000 is an alias for the core that reads it.
  - +0x04 event: type in bits 31:16 (1 hardware, 4 ipi, 7 local), number in bits 15:0. Reading it acknowledges the
    event and masks its source; the handler unmasks it again.
  - +0x08 ipi send, +0x0c ipi acknowledge, +0x24 and +0x28 ipi mask set and clear. Bit 31 is an ipi to self and bit 0
    one from the other core. A send of BIT(cpu) aimed at the sender never arrives.
  - +0x10 timer config (bit 0 enables), +0x14 countdown, +0x18 status (write 1 to clear), +0x1c and +0x20 local mask
    set and clear, where the timer is bit 1. It arrives as event 0x00070001.

## Power states

A PMGR power state is a word at +0x1000 + 4 * index. The low four bits are the wanted state and bits 7:4 the actual
one; drivers write 0xf and wait for bits 7:4 to read 0xf. A model can report the actual state at once.

## Blocks against the iPhone 4's

| Block | First impression |
|---|---|
| SPI, GPIO, UART | Same families as the A4's, so the existing models are a starting point |
| CDMA | Same register layout idea, "cdma-version 5": check the attribute fields |
| I2C | **Different.** Derived from PASemi's controller, with a transmit fifo at +0 and a receive fifo at +4. The A4 model cannot be reused |
| FMI | The A4's H2FMI family, but it drives PPN packages, which have a controller of their own that does the ecc |
| SGX | 16 KiB register banks: broadcast, master, then one per core. The kext class is `SGXDriver543RC2` |

I2C0 holds the PMU (Dialog D1972, 0x74), the backlight (LM3534, 0x63), the speaker amplifier (CS35L19, 0x40), and the
gyroscope (0x6a). I2C1 holds the accelerometer (LIS3DSH, 0x1d) and the compass (0x0c).

## Flash

- One known 16 GB package (SanDisk, PPN 1.5.5): 2 buses, 2 CAUs each, 1056 blocks a CAU, 256 pages a block. A page is
  16448 bytes: 16384 of data and 64 of metadata.
- The FTL is Apple's "Swiss" FTL, not YAFTL. `sftl.h` and `sftl_format.c` describe the format as found on iOS 8.4.1
  media, and `sftl_write.c` writes it. Whether 7.0.6 uses the same version is open.
- The kernel takes the geometry from `/arm-io/flash-controller0/disk`, which iBoot fills from the package's parameter
  page (0xbff08e74 and 0xbff231cc in iBoot-1940.3.5) and `devices.py` fills here. `ce-bitmap` 0 means no flash.
  `#databus` counts the buses; on the iPhone 4 the same property holds the bus width.
- Each bus has the A4's FMI, FMC, and ECC blocks, and at +0xc0000 a sequencer that runs small programs. The IOP firmware
  loads it once and then queues commands. Its registers and instructions are listed at the top of `fmi-ppn.c`.
- A row address is the page in bits 0 to 7, the block in 8 to 18, the CAU in 19 to 22, and in bit 23 whether the block is
  used with one bit per cell (SLC), which leaves it 128 pages.
- Every operation ends with a status byte: 0x40 good, 0x41 failed, 0x49 erased page.
- Before the FTL there is a flash partition table (`IOFlashPartitionScheme`), read from page 0 and 1 of block 0 on both
  buses. `nand-part-log-level=5` makes the kernel print all it knows about it.
- A comment in `mtd-apple-h2fmi.h` cites an EmbeddedIOP firmware for "s5l8950xiop", found in the iPad 4's iOS 10.2.1.
  7.0.6 has that firmware too, see "Flash and the IOP" above.

## Still open

1. Whether the code signing switches also cover page validation.
2. The IOP core's exact type. The model needs no more than an armv7 core with an mmu.
3. The SGX's transfer packets, depth store, and multisampling. The rest is in `sgx543.md`.
