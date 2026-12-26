# iPhone 5 (N42, S5L8950X) hardware notes

Target: iPhone5,2 on iOS 7.0.6 (11B651), as a second machine beside the iPhone 4.

## Status

**Nothing here is confirmed against iOS 7.0.6 yet.** No iPhone 5 firmware has been read. Everything below comes from
the OrchardLinux port (`reference/orchard-linux`, branch `armv7`, commit 2cb40257), whose authors read it out of
iOS 8.4.1 (12H321) and 10.x firmware and, for some drivers, ran it on a real iPhone5,2. Treat it as leads. Each line
moves to "confirmed" once the 7.0.6 device tree or kernel agrees, with the address that shows it.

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

UART6 is the debug console on production boards. Which port the 7.0.6 kernel's `serial=` argument selects is open.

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
- A comment in `mtd-apple-h2fmi.h` cites an EmbeddedIOP firmware for "s5l8950xiop", found in the iPad 4's iOS 10.2.1.
  If 7.0.6 on the iPhone 5 also drives the flash through the IOP, the second core approach of `iop.c` carries over.

## Open questions for the 7.0.6 firmware

1. Do the published keys cover the kernelcache, device tree, logo, and root filesystem?
2. boot_args version and layout, load address, and whether a zero kernel slide is accepted.
3. Is there an `/arm-io/iop` node, and does the flash driver use it?
4. Which CP15 registers does the kernel touch on Swift?
5. Do `cs_enforcement_disable` and `amfi_get_out_of_my_way` still work with `debug-enabled` set?
6. The SGX kext's command protocol, against the iPhone 4's in `docs/sgx535.md`.
