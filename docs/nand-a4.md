# Fourscore: Apple A4 (S5L8930) NAND subsystem reference

Target: iPhone 4 (iPhone3,1), iOS 5.1.1, iBoot 1219.62.16. Scope: (1) register-level behaviour of the H2FMI NAND controller as Apple's drivers use it, and (2) the on-flash structures (VSVFL, YAFTL, partition layers) that an offline builder must produce so that Apple's unmodified FTL drivers mount the image.

This document is research only. No Apple binary was available; everything below comes from two third-party reverse-engineering code bases. Where a statement is a deduction rather than something the sources say, it is tagged **(I)**. Statements without a tag are stated or directly evident in the cited code **(S)**.

## 0. Sources, conventions, caveats

All paths are under `/home/thisishp64/Projects/iphone-4-emulator/reference/`. Citations use `short-name:line`.

| Short name | File |
|---|---|
| `h2fmi.c` | `openiboot/plat-a4/h2fmi.c` |
| `h2fmi.h` (a4) | `openiboot/plat-a4/includes/h2fmi.h` |
| `hw/h2fmi.h` | `openiboot/plat-a4/includes/hardware/h2fmi.h` |
| `hw/h2fmi.h` (8920) | `openiboot/plat-s5l8920/includes/hardware/h2fmi.h` |
| `cdma.c`, `cdma.h`, `hw/dma.h` | `openiboot/plat-a4/cdma.c`, `.../includes/cdma.h`, `.../includes/hardware/dma.h` |
| `clock.c`, `hw/clock.h` | `openiboot/plat-a4/clock.c`, `.../includes/hardware/clock.h` |
| `nand.c`, `vfl.c`, `ftl.c`, `vfl.h` | `openiboot/nand.c`, `vfl.c`, `ftl.c`, `includes/vfl.h` |
| `vsvfl.c`, `vsvfl.h` | `openiboot/vfl-vsvfl/vsvfl.c`, `.../includes/vfl/vsvfl.h` |
| `yaftl.c`, `yaftl_common.c`, `yaftl_common.h`, `l2v.c` | `openiboot/ftl-yaftl/...` (headers in `includes/ftl/`) |
| `nand.py`, `structs.py`, `vsvfl.py`, `vfl.py`, `yaftl.py`, `partition_tables.py`, `IOFlashPartitionScheme.py`, `image.py` | `iphone-dataprotection/python_scripts/nand/...` |
| `bdev.py` | `iphone-dataprotection/python_scripts/util/bdev.py` |
| `ioflash.c`, `ioflash.h`, `IOFlashPartitionScheme.c/.h` | `iphone-dataprotection/ramdisk_tools/ioflash/...` |

Caveats that matter for how far to trust the material:

1. The A4 openiboot port of `h2fmi.c` is reverse-engineered from an Apple iBoot (the header comments reference "iPhone3,1_4.2.1_8C148 iBoot", `h2fmi.h` (a4):140). It is a polling driver. It never enables the controller interrupt (`h2fmi.c:762` is commented out, handlers at `h2fmi.c:400-429` are stubs). Apple's iOS 5.1.1 kernel driver is not covered by the sources and may use registers, interrupts and descriptor features that openiboot never touches **(I)**.
2. Register names in the source are placeholders (`UNKREG1`...). Meanings below are deduced from use and tagged **(I)** where not obvious.
3. The Python tools are Python 2 and were written against dumps of real devices (iPhone 3GS to iPhone 5 era). They are the best available evidence for on-flash formats. openiboot is the best evidence for controller behaviour. Where the two disagree this is called out.
4. All numeric examples were computed by re-implementing the quoted formulas in a scratch script. Nothing from the reference trees was executed.

---

## 1. H2FMI hardware as openiboot drives it on A4

### 1.1 Buses, base addresses, clocks, IRQs, DMA channels

| Item | FMI0 (bus 0) | FMI1 (bus 1) | Cite |
|---|---|---|---|
| Register base | `0x81200000` | `0x81300000` | `hw/h2fmi.h:4-5` |
| Clock gate index (PMGR) | `0x27` (and `0x28`) | `0x29` (and `0x2A`) | `hw/h2fmi.h:7-8`, `h2fmi.c:753-754` |
| Interrupt line | `0x22` | `0x23` | `hw/h2fmi.h:9-10` (unused by openiboot) |
| CDMA channel, data FIFO | 5 | 7 | `h2fmi.c:326, 336` |
| CDMA channel, metadata FIFO | 6 | 8 | `h2fmi.c:327, 337` |
| CDMA peripheral address, data | `0x81200014` | `0x81300014` | `cdma.c:56, 58` |
| CDMA peripheral address, meta | `0x81200018` | `0x81300018` | `cdma.c:57, 59` |
| CDMA peripheral id (bits 21:16 of channel settings) | 1 (data), 2 (meta) | 3 (data), 4 (meta) | `cdma.c:56-59, 131` |

Sub-blocks inside each bus window (offsets from the bus base) **(I, grouping by offsets actually used)**:

| Range | Role |
|---|---|
| `+0x00000` to `+0x0003F` | FMI core: page/ECC format, transfer start, event flags and enables, data FIFO, metadata FIFO, FIFO status |
| `+0x40000` to `+0x4004F` | NAND command engine: CE mask, command bytes, address bytes, start/done bits, timing, status-poll unit, last status byte |
| `+0x80000` to `+0x80017` | ECC engine: ECC config, per-sector ECC status FIFO, ECC summary |

The two windows are `0x100000` apart, and the highest offset used is `+0x80014`, so mapping a 1 MiB region per bus is sufficient **(I)**.

Clock gate registers: `CLOCK_GATE_BASE = PMGR0_BASE + 0x1010`, `PMGR0_BASE = 0xBF100000` (`hw/clock.h:9, 60`); gate `n` is the word at `0xBF101010 + 4*n`. `clock_gate_switch` sets or clears the low nibble (`|= 0xF` / `&= ~0xF`) then spins until bits 3:0 equal bits 7:4 (`clock.c:141-155`). So the PMGR model must mirror bits 3:0 into 7:4 immediately. `clock_gate_reset(gate)` (`clock.c:187-197`) pulses bit 31 of the gate word (set, `udelay(1)`, clear), and only acts on gates `0x16 + {0, 14, 17, 19}`, i.e. gates `0x16, 0x24, 0x27, 0x29`. The FMI gates `0x27` and `0x29` are therefore reset-capable; the reset is called at the start of every request (`h2fmi.c:476`).

NAND clock frequency (only used to compute the timing register value): `clock_get_frequency(FrequencyNand)` = `CalculatedFrequencyTable[33]` (`clock.c:216-217`, `h2fmi.c:3098`). The emulator can ignore the timing value (see `+0x40008`).

### 1.2 Register map (A4)

`H2FMI_REG(x, y) = base + y` (`hw/h2fmi.h:15`). Note that the S5L8920 header uses a different layout (`+0x400` family instead of `+0x40000`, data port `+0x448` instead of `+0x14`, ECC at `+0x808`; `hw/h2fmi.h` (8920):14-37). Do not mix the two.

| Offset | openiboot name | Observed values / use | Deduced meaning (I) |
|---|---|---|---|
| `+0x00000` | `PAGE_SIZE` | `((ecc_bits & 0x1F) << 3) \| 5` for page read/write (`h2fmi.c:1169, 3089`; for `ecc_bits=30` this is `0xF5`); `0xF0` for boot page (`h2fmi.c:566`) | ECC format: bits 7:3 = ECC strength, bits 2:0 = mode (5 = 1 KiB sectors, 0 = boot-page 512 B sectors) |
| `+0x00004` | `UNK4` | `6` at reset (`h2fmi.c:478`); `3` starts a data-out (NAND to host) transfer (`807, 1320, 1327`); `0x82` then `3` for page index > 0 (`1326-1327`); `5` starts a data-in (host to NAND) transfer (`675, 1670`); `&= ~0x80` after ECC readout (`1207`) | Transfer control: bit0 enable, bit1 read, bit2 write, bit7 ECC engine active |
| `+0x00008` | `UNK8` | Polled `& 4` in read state 4 (`1343`); reading while bit 2 is set means "not done", timeout `0x8000001F` (`1345-1348`) | Busy/ready: bit 2 = busy (R/B# or FIFO busy). Emulator may always return 0 |
| `+0x0000C` | `UNKC` | `0xF` written to clear (`1145`). Bit 1 (`0x2`) polled for "data transfer done" (`808, 1424-1426, 1829`). Bit 8 (`0x100`) polled for "status poll matched" (`1253`) | Event flags, write-1-to-clear. `wait_for_done` writes back the value it waited for (`453`) |
| `+0x00010` | `UNK10` | `0` (`1143`), `2` (`1316, 1669`), `0x100` (`629, 1272`), `0x100000` (`1413`) | Event enable / arm: bit1 arm transfer-done, bit8 arm status-poll-matched, bit20 arm ready wait. Polling-only emulation may ignore |
| `+0x00014` | `DATA` | PIO word read (`740`) and write (`518`); CDMA peripheral address for data (`cdma.c:56`) | Data FIFO port |
| `+0x00018` | `UNK18` | CDMA peripheral address for metadata (`h2fmi.c:1285-1287`, `cdma.c:57`) | Metadata (spare) FIFO port |
| `+0x0001C` | `UNKREG16` | `(GET_REG & 0x18)` must be non-zero before a PIO sector transfer (`460`) | FIFO status: bits 4:3 = FIFO ready |
| `+0x00034` | `UNKREG15` | `0x801` for chip-ID read (`806`); `0x20001` for boot page (`567`); `unk40` for page read/write (`1170, 3090`) | Sector/page config. For pages: `bytes_per_page>>10` (8) `\| 0x40000 \| ((valid_meta & 0x3F) << 25) \| ((valid_meta & 0x3F) << 19)`; with valid_meta=10 this is `0x14540008` for 8 KiB pages (`3090`) |
| `+0x40000` | `UNKREG2` | `1` at reset (`479`) | Command engine enable |
| `+0x40008` | `UNKREG1` | Timing word. `0xFFFF` at init (`756-757`); five 4-bit fields later (`3196-3203`). Bit 20 (`0x100000`) cleared during status poll (`583`); bit 21 (`0x200000`) set during program/erase/boot-page (`666, 1954, 2485`) | Bus timing; bit21 probably write-protect release. Emulator can store and ignore |
| `+0x4000C` | `CHIP_MASK` | `1 << (chip % 8)` to select a CE, `0` to deselect (`492, 748-749`; `497-499` clears one bit) | CE select, 8 CE pins per bus |
| `+0x40010` | `UNKREG5` | Engine trigger, see 1.3 | Start bits |
| `+0x40014` | `UNKREG4` | Command bytes, see 1.3 | cmd byte 0 = bits 7:0, byte 1 = bits 15:8 |
| `+0x40018` | `UNKREG9` | Address bytes 0 to 3, see 1.3 | |
| `+0x4001C` | `UNK41C` | Address byte 4 (`504`) | |
| `+0x40020` | `UNKREG10` | Address cycle count minus one (`0`, `2`, `4`) | |
| `+0x40024` | `UNKREG8` | `0` written before arming status poll (`620`) | Poll delay or similar |
| `+0x40040` | `UNK440` | `0x20` arming status poll (`628, 1271`), `0` at int init (`1142`) | Status-poll enable |
| `+0x40044` | `UNKREG6` | Polled `(v & mask) == mask`, then the mask is written back (`537-539, 1120-1121, 656-658`); `0x31FFFF` written to clear all (`1144`) | Command-engine done flags, write-1-to-clear. Bits 0, 1, 3 match UNKREG5 start bits |
| `+0x40048` | `UNK448` | Read after status poll: low byte is NAND status (`645, 1688, 1747, 1801-1807`) | Last NAND status byte |
| `+0x4004C` | `UNK44C` | `a \| (b << 8)`, always `0x40, 0x40` (`584, 1269`) | Status-poll compare: mask and expected value for status bit 6 (RDY) |
| `+0x80008` | `ECC_BITS` | `((n & 0x1F) << 8) \| 0x20000`, `n = 0xF` for reads (`1457`), `ecc_bits+1` for writes (`1460`) | ECC config |
| `+0x8000C` | `UNK80C` | Written `1` at request start (`1136`); then read once per 1 KiB sector, `bytes_per_page/1024` times (`1184-1186`) | ECC per-sector status FIFO. Write 1 = reset FIFO, read = pop |
| `+0x80010` | `UNK810` | Written `0x1A8` at request start (`1108`); after the transfer read, then written back (`1329-1330, 1357-1358`) | ECC summary (write-1-to-clear). Bits 20:16 = max corrected bit count (`1181`), bit 3 (`0x8`) = uncorrectable (`1215`) |
| `+0x80014` | `UNKREG3` | `0` at interrupt init (`1157`) | Unknown, write 0 |

### 1.3 The command engine (`+0x40010 .. +0x40020`)

The engine issues raw NAND bus cycles. This is the model the emulator needs to implement **(I, derived from every use in `h2fmi.c`)**:

| `UNKREG5` bit | Meaning | Done bit in `UNKREG6` |
|---|---|---|
| 0 (`0x01`) | Send command byte 0 (`UNKREG4[7:0]`) | bit 0 |
| 1 (`0x02`) | Send command byte 1 (`UNKREG4[15:8]`) | bit 1 |
| 3 (`0x08`) | Send address cycles: count = `UNKREG10 + 1`, bytes taken from `UNKREG9` (byte 0 in bits 7:0, byte 3 in bits 31:24) then `UNK41C` for the 5th byte | bit 3 |
| 4 and 6 (`0x50`) | Arm the status-poll unit (see below) | event bit 8 in `+0xC` |
| value 0 | Stop | |

Observed combinations: `0x01` (single command, `772, 614, 1311`), `0x09` (cmd0 then address, `802, 536, 1656`), `0x0B` (cmd0, address, cmd1, `1118, 2510`), `0x02` (second command byte only, `654`), `0x50` (`621`).

Done-flag protocol: the driver writes the trigger, spins until `(UNKREG6 & mask) == mask` where `mask` is the OR of the done bits it expects, then writes `mask` back to `UNKREG6` to acknowledge. The emulator can complete every command instantly. The engine does not wait for a chip: reset (`0xFF`) and chip-ID commands complete even for empty CE slots (`767-817`).

Status-poll unit: `inner_function(a, b)` (`h2fmi.c:581-622`): clear bit 20 of `UNKREG1`; `UNK44C = a | (b << 8)`; command `0x70` via `UNKREG4=0x70`, `UNKREG5=1`, wait `UNKREG6 & 1`, ack; then `hw_reg_int_init` (`UNK440=0, UNK10=0, UNKREG6=0x31FFFF, UNKC=0xF`); `UNKREG8=0`; `UNKREG5=0x50`. The callers then write `UNK440=0x20`, `UNK10=0x100` (`628-629, 1271-1272`) and wait for `UNKC & 0x100`. On completion, `UNK448` holds the status byte. The emulator should: when `UNKREG5` is written with `0x50` and `UNK440` is `0x20`, immediately latch `UNK448` and set `UNKC` bit 8. The status byte must have bit 7 set (not write protected; the write path panics otherwise, `1688-1689`, and erase panics on `!(status & 0x80)`, `2451-2455`), bit 6 set (ready), and bit 0 clear (pass; `2537`, `1747-1750`). `0xE0` is a faithful value **(I)**.

For write setting 2 the driver masks the status with `0x1F` instead of `0x01` (`1801-1803`); a status of `0xE0` has all those low bits clear, so it passes both checks.

### 1.4 Sequences

All "write X to reg" below are 32-bit MMIO writes at `base + offset`.

**Bus init** (`init_bus`, `h2fmi.c:751-765`, called for both buses at `3021-3022`): gate on `gate` and `gate+1`; timing cache = `0xFFFF`; `+0x40008 = 0xFFFF`; then `device_reset`.

**Device reset** (`h2fmi.c:474-481`): `clock_gate_reset(gate)`; `+0x04 = 6`; `+0x40000 = 1`; `+0x40008 = timing_cache`. Done at the start of every read and write request (`1534, 1953`).

**NAND reset, all slots** (`h2fmi.c:767-793`): for slot 0 to 15: `CHIP_MASK` select, `+0x40014 = 0xFF`, `+0x40010 = 1`, wait `+0x40044 & 1`, ack, deselect. Then 50 microsecond sleep. Called on each bus object (`3026-3027`).

**Chip ID read** (`h2fmi.c:795-817`), per slot, on each bus object:
1. select CE (`CHIP_MASK`, see 1.7).
2. `+0x40014 = 0x90`; `+0x40018 = 0` (address byte 0 = `0x00`); `+0x40020 = 0` (1 cycle); `+0x40010 = 9`; wait `+0x40044 & 9`, ack `9`.
3. `+0x34 = 0x801`; `+0x04 = 3`; wait `+0x0C & 2` (ack by writing `2`).
4. PIO: wait `+0x1C & 0x18`, then read 2 words from `+0x14` (8 ID bytes, little-endian words: word 0 = bytes 0 to 3).
5. re-run `init_bus`, deselect CE.

The emulator must return, for a populated slot, 8 ID bytes. For a slot with no chip, or when the engine's `CHIP_MASK` is 0 or selects a different bus's pin, return all `0xFF` (`h2fmi.c:838` treats `ff*6` and `00*6` as "no chip" silently). See 1.7 for why the reads through the "wrong" bus object occur.

**Page read** (single page, `h2fmi_read_multi` with `num_pages = 1`, `h2fmi.c:1517-1609`, state machine `1292-1515`; the same steps repeat per page for multi-page requests):
1. Device reset (above).
2. `+0x8000C = 1`; `+0x80010 = 0x1A8` (`1136-1137, 1543`).
3. ECC setup (`1167-1172`): `+0x00 = page_size_cfg`; `+0x34 = unk40`; `+0x80008 = (0xF << 8) | 0x20000 = 0x20F00`.
4. Select CE.
5. Address (`1111-1122`, `502-507`): `+0x4001C = (row >> 16) & 0xFF`; `+0x40018 = ((row & 0xFF) << 16) | ((row >> 8) << 24)`; `+0x40020 = 4` (5 cycles: two column bytes 0, then three row bytes); `+0x40014 = 0x3000` (cmd0 `0x00`, cmd1 `0x30`); `+0x40010 = 0xB`; wait `+0x40044 & 0xB`, ack `0xB`. `row` is the full NAND row address including bank address space (see 5.4).
6. `+0x10 = 0x100000`; poll `+0x08 & 4` until clear (`1413, 1343`).
7. Status poll as in 1.3 with mask `0x40`, value `0x40` (`1269-1273`); wait for `+0x0C & 0x100` (`1253`).
8. When ready (`1308-1321`): `hw_reg_int_init` (`+0x40040=0, +0x10=0, +0x40044=0x31FFFF, +0x0C=0xF`); `+0x40014 = 0`; `+0x40010 = 1`; wait `+0x40044 & 1`, ack (command `0x00` returns the NAND to read mode after status mode); `+0x10 = 2`; `+0x04 = 3`; configure and start both CDMA channels (`h2fmi_rw_large_page`, 1.5). For page index > 0 the sequence is `+0x04 = 0x82`, `+0x04 = 3`, then ECC status of the previous page is read (`1324-1331`).
9. Wait for `+0x0C & 2` (transfer done, both FIFOs drained); `+0x10 = 0` (`1424-1441`).
10. After the last page: read `+0x80010` (and write it back); read `+0x8000C` once per 1 KiB sector; clear `+0x04` bit 7; `hw_reg_int_init`; `CHIP_MASK = 0` (`1357-1371, 1160-1165`). Result decoding is in 1.6.

**Page write** (`h2fmi.c:1627-1991`, `2377-2442`, write state machine; single page):
1. Device reset; `+0x40008 |= 0x200000` (`1953-1954`).
2. ECC setup with write variant: `+0x00 = page_size_cfg`, `+0x34 = unk40`, `+0x80008 = (((ecc_bits+1) & 0x1F) << 8) | 0x20000`, `+0x80010 = 0x1A8` (`1456-1461`). CDMA channels are configured first, direction 1 (`h2fmi_write_idle_handler` `1883-1896`, `1275-1290`).
3. Select CE; address: same register writes as read step 5 for address, then `+0x40014 = 0x80` (`0x81` for the second plane of a two-plane pair, `1644-1654`); `+0x40010 = 9`; wait `+0x40044 & 9`, ack (`523-540, 1640-1660`). Page address is 5 cycles with column 0.
4. `+0x10 = 2`; `+0x04 = 5` (start data-in) (`1669-1670`).
5. Program-confirm command byte: `+0x40014 = 0x10 << 8` (or `0x11 << 8` for multi-plane non-final) (`542-562`).
6. Wait `+0x0C & 2` (all data and metadata consumed), `hw_reg_int_init`, then `+0x40010 = 2`, wait `+0x40044 & 2`, ack (`1829-1832, 652-659`).
7. Status poll as in 1.3, then check `UNK448 & 1` for failure (`1747-1754`).

**Block erase** (`h2fmi.c:2463-2593`), per block: select CE; `+0x40018 = rowpage` (3 bytes of `block * pages_per_block`); `+0x40020 = 2`; `+0x40014 = 0xD060` (cmd0 `0x60`, cmd1 `0xD0`); `+0x40010 = 0xB`; wait `+0x40044 & 0xB`, ack; then status poll (`wait_status(0x40, 0x40)`), checking `UNK448 & 0x80` and `& 1`.

**Boot-page write** (`h2fmi.c:661-728`): select CE; `+0x40008 |= 0x200000`; address and `0x80`, `+0x40010 = 9` as above; `+0x40014 = 0x1000`; `+0x00 = 0xF0`; `+0x34 = 0x20001`; then three times: `+0x10 = 2`, `+0x04 = 5`, PIO write of 0x200 bytes (128 words) to `+0x14` after waiting `+0x1C & 0x18`, wait for `+0x0C & 2`; then `+0x40010 = 2` confirm and status poll. Total 0x600 bytes. openiboot has no boot-page read routine. This is the only controller-level view of the raw boot area (see section 8).

### 1.5 Data and metadata transfer (CDMA)

Page data and spare metadata are transferred only by CDMA DMA on the normal read/write path (`h2fmi_rw_large_page`, `h2fmi.c:1275-1290`); PIO is used only for chip ID and boot pages.

Per page request, two CDMA channels are started with `dma_init_channel`:

| | Data channel | Metadata channel |
|---|---|---|
| Channel | `dma0` (5 or 7) | `dma1` (6 or 8) |
| Direction argument | `2` for read (peripheral to memory), `1` for write | same |
| Peripheral address | `base + 0x14` | `base + 0x18` |
| Size | `bytes_per_page * num_pages` (8192 per page) | `num_pages * ecc_bytes` (10 per page) |
| Setting1Index (word size) | 4 | 1 |
| Setting2Index (burst/block) | 8 | 1 |
| AES filter | page-dependent (section 2) | none |

CDMA channel registers (`cdma.c:99-205`, `hw/dma.h`): base `0x87000000`; channel `n` at `+ (n << 12)`:

| Offset | Meaning |
|---|---|
| `+0x00` | Control/status. `2` = reset/abort (`188, 411`). `0x1C0009 \| (aes_ctx << 8)` = load chain and start (`305-310`). Status field bits 17:16: `1` = running (`410, 546`); `0x30000` partial-completion test (`444`); `0x40000` error (`435`); `0x80000` written to ack an interrupt (`441`); `0x100000` spurious chain interrupt (`438`) |
| `+0x04` | Settings: `(peripheral_id << 16) \| (word_size_code << 2) \| (burst_code << 4) \| (direction_out << 1)`. word 1/2/4 maps to code 0/1/2; burst 1/2/4/8/16/32 to 0..5 (`150-196`) |
| `+0x08` | Peripheral address (`197`) |
| `+0x0C` | Remaining size in bytes (`198`, read at `443-446`) |
| `+0x14` | Physical address of the chain (`303`) |
| `DMA+0x00`, `DMA+0x08`, `DMA+0x10` (global, per 32 channels) | Write a channel bit mask to `+0x00` to activate (clock-enable) channels, to `+0x08` to deactivate; `+0x10` reads the active mask (`cdma.c:75-97`, `hw/dma.h:10-12`). These words sit at the base of the window, overlapping the channel 0 block; channel 0 is not used for NAND **(I)** |

Chain entry, 32 bytes (`cdma.c:14-20, 107-114, 225-286`): `+0x00` physical address of next entry; `+0x04` flags; `+0x08` memory address; `+0x0C` length; `+0x10..0x1F` AES IV. Flags: `3` = data segment, `| 0x100` = last segment of the transfer (raises the completion interrupt); with AES: `2` = IV load entry (IV in `+0x10`), `0x30003` = first data segment of an AES block chain, `0x10003` = continuation; `0` = terminator. CDMA channel IRQ = `0x30 + channel` (`hw/dma.h:13`, `cdma.c:120-122`). Segment lists are limited to 31 entries per chain; the driver reloads on the partial-completion interrupt (`449-463`).

The emulator can service the transfer at the moment the channel is started; completion must set the CDMA channel idle (status field bits 17:16 not `1`), raise the channel interrupt if enabled, and set bit 1 of the FMI `+0x0C`. The order "engine start (`+0x04 = 3`) before DMA start" in step 8 means the model must not assume DMA was armed first **(I)**.

Metadata semantics: 10 bytes (`ecc_bytes`, "valid-meta-per-logical-page") per page are moved by the meta channel. The driver's logical metadata buffer is 12 bytes (`meta_per_logical_page`); bytes 10 and 11 are filled with `0xFF` in software after a successful read (`h2fmi.c:2244-2252`), so only 10 bytes need to exist in the flash model.

### 1.6 ECC result reporting: clean vs empty vs uncorrectable

After the transfer, the driver reads `+0x80010` once and `+0x8000C` once per 1 KiB sector (`h2fmi_function_1`, `h2fmi.c:1174-1219`). Per-sector word `s` of `+0x8000C`:

| `s` condition | Per-sector result stored in the ECC output buffer | Counter |
|---|---|---|
| bit 1 (`0x2`) set | `0xFE` (empty/erased sector) | `num_empty++` |
| else bit 2 (`0x4`) set | `0xFF` (failed) | `num_failed++` |
| else bit 0 set | `0xFF` | none |
| else | `(s >> 16) & 0x1F` = number of corrected bits | none |

Page result (`1209-1218`): all sectors empty returns `2`; all sectors failed returns `0x80000025`; else if `+0x80010` bit 3 set returns `ENAND_ECC` (`0x80000024`); else `1` (good). `h2fmi_read_multi` maps these (`1575-1608`): any empty page gives overall `2` if all pages empty else `ENAND_EMPTY` (`0x80000023`); any failed page gives `0x80000025` or `ENAND_ECC`; otherwise `0`.

`h2fmi_read_single_page` (`h2fmi.c:2205-2266`) converts to the NAND-device API: empty (`ENAND_EMPTY` or `2`) returns `ENOENT`; `ENAND_ECC` (uncorrectable) also returns `ENOENT` (with a `UECC` log line, `2241`); `0` returns success; anything else (including `0x80000025`) returns `EIO`. VSVFL treats `ENOENT` as "empty page" when `empty_ok` and returns `1` with a spare filled with `0xFF` (`vsvfl.c:349-356, 368-370`).

Emulator behaviour to produce each outcome **(I)**:
* Erased/never-programmed page: on every one of the 8 reads of `+0x8000C` return `0x2`; `+0x80010 = 0`. Deliver `0xFF` bytes on the data and meta FIFOs.
* Programmed, clean page: `+0x8000C` returns `0` 8 times; `+0x80010 = 0`; deliver the stored (ciphertext) bytes.
* Uncorrectable page (only needed for fault injection): `+0x80010 = 0x8` and per-sector `0x4` for at least one sector but not all.

There is no ECC code stored in the image: the controller strips ECC. Raw ECC bytes are never visible through any register that openiboot uses, so the flash image needs only data plus 10 meta bytes per page **(I)**.

### 1.7 Chip-enable and bus mapping

* CE slot numbers run 0 to 15 (`H2FMI_CHIP_COUNT`, `hw/h2fmi.h:12`); each bus has 8 CE pins (`H2FMI_CE_PER_BUS`, `h2fmi.c:347`).
* `h2fmi_enable_chip(fmi, slot)` writes `1 << (slot % 8)` to the `CHIP_MASK` of **FMI0 if slot < 8, FMI1 otherwise** (`h2fmi.c:485-492`). Hence slot `s` lives on bus `s >> 3`, pin `s & 7`. Chips on FMI0 are slots 0 to 7, chips on FMI1 are slots 8 to 15 **(I, consistent with `h2fmi.c:2682-2713` and the iPhone 4 symmetry mask below)**.
* A side effect: chip-ID reads are issued by both bus objects for all 16 slots (`h2fmi.c:3026-3027`). When the bus object does not match the slot's bus, the CE mask is raised on the other FMI while commands run through this FMI's engine, so nothing answers and the ID read returns floating bus. The emulator must model "an engine only talks to chips whose pin is enabled in its own `CHIP_MASK`, otherwise idle bus (read data `0xFF`)".
* `check_chipid` matches every slot's first 6 ID bytes against the first 6 bytes of FMI0 slot 0's ID (`h2fmi.c:819-847, 3035-3036`). Therefore **slot 0 on FMI0 must be populated** and all other chips must share its ID bytes 0 to 5.
* Table lookup uses only ID bytes 0 to 3 (`memcmp(chipID, &ci->chipID, 4)`, `h2fmi.c:953`); all chips must agree on those four bytes (`903`).
* Symmetry mask for iPhone 4: `{0xF0F, 0, 0}` (`h2fmi.c:876`): CE pins 0 to 3 of each bus, so up to 4 chips per bus.
* Virtual CE numbering (`h2fmi_init_virtual_physical_map`, `h2fmi.c:2679-2716`): scan both buses in lockstep (bus0 slot, bus1 slot+8 ...) and assign virtual CE 0, 1, 2, ... alternately to bus 0 and bus 1. For 4 chips on 2 buses (slots 0,1 on FMI0 and 8,9 on FMI1) the result is: `CE0 = FMI0 pin 0`, `CE1 = FMI1 pin 0 (slot 8)`, `CE2 = FMI0 pin 1`, `CE3 = FMI1 pin 1 (slot 9)`. All page reads then go through `h2fmi_map[ce]` (`h2fmi.c:2207-2210`). Everything above this layer (VFL, FTL, special pages) addresses chips by virtual CE.
* Board entry matching requires `num_busses` equal to the number of buses that have chips (`h2fmi.c:895, 1055`). For the 4-chip 16 GB entry both buses must be populated (2 chips each); putting all 4 chips on one bus makes board lookup fail (`h2fmi.c:986-990`).

### 1.8 Interrupts

* Lines: FMI0 `0x22`, FMI1 `0x23` (`hw/h2fmi.h:9-10`). openiboot's registration code exists but is disabled (`h2fmi.c:1148-1158` is called only from commented code at `762`) and the handler stubs return without touching hardware (`400-429`).
* Everything openiboot waits for is also exposed as pollable status, so a polling guest works with: `+0x0C` bit 1 (transfer done), bit 8 (status poll matched), `+0x40044` done bits, and `+0x08` bit 2 (busy) **(S)**.
* The enable and ack interface is **(I)**: `+0x10` selects which events are enabled, `+0x0C` and `+0x40044` are write-1-to-clear, `+0x0C` low nibble cleared with `0xF` and `+0x40044` cleared with `0x31FFFF` (`1144-1145`). A kernel driver that uses interrupts likely raises the IRQ when an enabled event bit is set in `+0x0C`. Wire IRQ 0x22/0x23 to "any enabled event pending" and de-assert on W1C.
* CDMA channels raise their own IRQ (`0x30 + channel`) on chain completion (section 1.5).

### 1.9 Minimum behavioural summary for an emulator **(I)**

1. Two register windows at `0x81200000` and `0x81300000`, 1 MiB each, with the registers of 1.2; all other offsets read as 0 and ignore writes.
2. PMGR clock-gate words `0xBF1010AC, B0, B4, B8` (gates `0x27 to 0x2A`) with bits 3:0 mirrored to 7:4, and bit 31 pulse accepted.
3. Command engine: complete instantly, set the `UNKREG6` done bits for the corresponding start bits; latch cmd bytes, address, CE mask.
4. Opcode handling by `UNKREG4[7:0]` at trigger time: `0xFF` reset (no effect), `0x90` ID (load 8-byte ID for the selected chip), `0x00 + 0x30` page read open (latch row address), `0x80` program open, `0x60 + 0xD0` erase (do it), `0x70` status.
5. `UNK4 = 3`: begin read transfer for the latched row; set `UNKC` bit 1 when both CDMA channels are done (or immediately for PIO ID reads, with `+0x1C` bits 4:3 set).
6. `UNK4 = 5`: begin write transfer; on `UNKREG5 = 2` after data-in done, commit the page (data, 10 meta bytes), set `UNKC` bit 1.
7. Status poll (`UNKREG5 = 0x50` with `UNK440 = 0x20`): latch `UNK448 = 0xE0` (or `0xE1` if a fault is injected) and set `UNKC` bit 8.
8. ECC FIFO and summary registers as in 1.6.
9. CDMA: channels 5 to 8 with the register set of 1.5 including the AES filter if option 1 of section 2.4 is chosen.

---

## 2. Whitening, scrambling and encryption on A4

Two independent transforms exist. Both are applied in software or on the DMA path, never inside the NAND array model, so the flash image must store what the *chip* would hold.

### 2.1 Metadata whitening (the "data whitening" flag)

* The flag is called `h2fmi_data_whitening_enabled` (default 1, `h2fmi.c:372`); the VFL layer sets it from the NAND signature (`vfl.c:175-178`, flag bit `0x10000` in the signature flags word). The name is misleading: **it applies to the metadata only, not to page data.**
* Algorithm (software, `h2fmi.c:2228-2234` read, `2386-2402` write):
  `meta_word[i] ^= hash_table[(i + page) % 256]` for `i = 0, 1, 2`, with `meta_word` the first 12 bytes of the metadata buffer as three little-endian 32-bit words and `page` the **row address passed to the NAND layer** (the same `page` that is sent to the chip, including bank address space; `h2fmi_read_single_page(_ce, _page, ...)`).
* The hash table (`h2fmi.c:3216-3232`; Python copy at `structs.py:47-55`):
  `val = 0x50F4546A`; for `i` in 0..255: `val = 0x19660D*val + 0x3C6EF35F` (mod 2^32), then 762 more iterations of the same recurrence, `table[i] = val`.
  Verification vectors computed from this recurrence: `table[0] = 0xAC1F1D93`, `table[1] = 0x5D7600D0`, `table[2] = 0x27056531`, `table[3] = 0xB5E15D06`, `table[255] = 0xFB86536A`.
* Only 10 of the 12 bytes are stored on the NAND (meta DMA is 10 bytes). The 2 remaining logical bytes are forced to `0xFF` after the read (`h2fmi.c:2244-2252`), after whitening was already applied. On write the full 12-byte buffer is whitened and then 10 bytes are DMA'd (`2386-2411`). In the stored image, therefore, bytes 0 to 7 hold `plain ^ table words 0 and 1`, bytes 8 and 9 hold `plain ^ low 16 bits of table word 2`.
* The Python reader unwhitens exactly 12 bytes in the same way (`nand.py:189-195`, applied at `nand.py:238-239`; skipped if the 12 bytes are all zero).
* Whether whitening is on is chosen by the NAND signature special page flags (`vfl.c:154-178`, `nand.py:94-98`). When bit `0x10000` is clear, openiboot disables whitening (`vfl.c:175-178`), and the builder can skip the XOR. Both modes should be supported by the builder; the default that mimics real A4 devices is **whitening on (I)**, because the A4 file embeds the table and enables it by default.

### 2.2 Data encryption (AES-128-CBC on the DMA path)

* NAND page data is AES-128-CBC encrypted on the flash, decrypted by the CDMA AES filter attached to the data channel (`h2fmi.c:1281-1283` passes `aes_info`, `h2fmi.c:1060` calls `dma_set_aes`, `cdma.c:313-398`). The metadata is not encrypted. `h2fmi_aes_enabled` defaults to 1 (`h2fmi.c:2110`) and is bypassed when the caller passes `disable_aes` (`2218-2220`).
* Chunk size: `dataSize = bytes_per_page` (8192), i.e. one CBC chain per page (`h2fmi.c:2124, 2151`); the CDMA chain gets a fresh IV entry per chunk (`cdma.c:225-229`).
* **Key selection by page class** (`h2fmi.c:2116-2170`):

| Page class | Key (16 bytes) | IV tweak value `T` |
|---|---|---|
| YAFTL user data pages (destination buffer lies in the registered FTL region, `nand_device_set_ftl_region`, `yaftl.c:1899, 2239`) | `h2fmi_aes_key_1 = {0x95AE5DF6, 0x426C900E, 0x58CC54B2, 0xCEEE78FC}` as LE words, bytes `F6 5D AE 95 0E 90 6C 42 B2 54 CC 58 FC 78 EE CE` = `f65dae950e906c42b254cc58fc78eece` (Python `FILESYSTEM_KEY`, `structs.py:6`) | Logical page number (`h2fmi.c:1997`) |
| Everything else: VFL context pages, special pages, YAFTL context/TOC/BTOC pages | `h2fmi_aes_key_2 = {0xAB42A792, 0xBF69C908, 0x12946C00, 0xA579CCD3}` as LE words = `92a742ab08c969bf006c9412d3cc79a5` (Python `META_KEY`, `structs.py:5`) | The NAND row address of the page (`h2fmi.c:2028`) |

* IV derivation (`h2fmi.c:2030-2038`, `nand.py:28-36`): `val = T`; four times: `val = (val >> 1) ^ (0x80000061 if val & 1 else 0)`; each result is one little-endian 32-bit IV word (words 0 to 3). Vectors: `T=0` gives IV all zero; `T=1` gives words `80000061 C0000051 E0000049 F0000045`.
* openiboot has an additional "EMF" mode used for the data partition (`h2fmi.c:2068-2108, 2130-2146`): different key (from the effaceable storage lockers), 4 KiB chunks, optional SHA-1 IV tweak. It is used while reading partition index 1 under GPT/LwVM (`yaftl.c:2381-2389`). It is irrelevant to a freshly built system partition. See open questions.
* Python confirms the flash holds ciphertext: `decryptPage` uses `AESdecryptCBC(data, key, ivForPage(pageNum))` (`nand.py:248-251`), `readMetaPage` uses `META_KEY` (`nand.py:205-206`), `readLPN` is called with `FILESYSTEM_KEY` for partition 0 (`nand.py:338-342`).

### 2.3 What is whitened/encrypted for each structure

| Structure | Data AES key / tweak | Meta whitened |
|---|---|---|
| Special pages (`DEVICEINFOBBT`, `NANDDRIVERSIGN`) | META, row address (openiboot reads with AES on, `nand.c:125`; Python also accepts clear text, `nand.py:275-285`) | yes |
| VFL context pages | META, row address (`vsvfl.c:405, 418`) | yes |
| YAFTL context, BTOC, TOC pages | META, row address (read through VFL with the destination outside the FTL region) | yes |
| YAFTL user data pages | FILESYSTEM, LPN | yes |
| Boot area ("boot", "plog", "nvrm", "firm") | not AES, raw ECC format (section 8) | no (I) |

### 2.4 Two strategies for the emulator

1. **Faithful (recommended end state):** the image holds ciphertext and whitened metadata exactly as above. The emulated CDMA applies AES-128-CBC with the guest-programmed key and IV on the NAND data channel, decrypting on read and encrypting on write. Advantage: the image has the same content as a real dump and can be cross-checked with the Python tools. AES filter register encoding (`cdma.c:313-398`): config word at `0x87800000 + (aes_ctx << 12)`, bits 15:8 = DMA channel being filtered, bit 17 set and bit 16 clear = decrypt (reads), bits 17 and 16 set = encrypt (writes) (`345-348`; the memory-to-memory path agrees: bit 16 = encrypt, `cdma.c:564-575`), bits 19:18 key size (0 = 128, 1 = 192, 2 = 256, `350-361`), bit 20 = software key (words at `+0x20..+0x3C`, little-endian words, `367-384`), bit 21 = GID key, bit 22 = UID key (`385-390`). IV per chunk comes from chain entry `+0x10..+0x1F` of the `value=2` entry (`cdma.c:225-226`).
2. **Bring-up shortcut (I):** store plaintext and make the emulated NAND DMA path ignore the AES filter in both directions. This is self-consistent because the NAND data path is the only user of the filter on those channels (memory-to-memory crypto uses separate channels 1 and 2, `cdma.c:553-557`). It breaks the ability to use Python tools on the image.

---

## 3. NAND geometry for the iPhone 4

### 3.1 Tables recognised by openiboot for `CONFIG_IPHONE_4`

Chip table `nand_chip_info[]` (`h2fmi.c:85-106`, fields at `32-44`). Only the first 4 ID bytes are compared. "Maker" is deduced from the standard JEDEC byte 0 **(I)**. ECC bits come from `h2fmi_calculate_ecc_bits` (`h2fmi.c:2621-2636`): `val = (spare - 10) / (page_bytes >> 10)`, pick the first pair `(0x35,30) (0x33,29) (0x2C,25) (0x1C,16) (0x1B,15)` with `val >= threshold`. Format registers follow `h2fmi.c:3089-3090`.

| ID u32 | ID bytes 0..3 | Maker (I) | Blocks/CE | Pages/blk | Bytes/page | Spare bytes | Phys banks/CE | Size/chip | ECC bits | `+0x00` | `+0x34` |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `0x7A94D7EC` | EC D7 94 7A | Samsung | 4152 (0x1038) | 128 | 8192 | 640 | 1 | 4.05 GiB | 30 | 0xF5 | 0x14540008 |
| `0x7AD5DEEC` | EC DE D5 7A | Samsung | 8304 (0x2070) | 128 | 8192 | 640 | 2 | 8.11 GiB | 30 | 0xF5 | 0x14540008 |
| `0x7294D7EC` | EC D7 94 72 | Samsung | 4152 (0x1038) | 128 | 8192 | 436 | 1 | 4.05 GiB | 30 | 0xF5 | 0x14540008 |
| `0x72D5DEEC` | EC DE D5 72 | Samsung | 8304 (0x2070) | 128 | 8192 | 436 | 2 | 8.11 GiB | 30 | 0xF5 | 0x14540008 |
| `0x29D5D7EC` | EC D7 D5 29 | Samsung | 8192 | 128 | 4096 | 218 | 2 | 4.00 GiB | 29 | 0xED | 0x14540004 |
| `0x2594D7AD` | AD D7 94 25 | Hynix | 8192 | 128 | 4096 | 224 | 1 | 4.00 GiB | 30 | 0xF5 | 0x14540004 |
| `0x3294E798` | 98 E7 94 32 | Toshiba | 4100 (0x1004) | 128 | 8192 | 448 | 1 | 4.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x3294D798` | 98 D7 94 32 | Toshiba | 4148 (0x1034) | 128 | 8192 | 376 | 1 | 4.05 GiB | 25 | 0xCD | 0x14540008 |
| `0x3295DE98` | 98 DE 95 32 | Toshiba | 8296 (0x2068) | 128 | 8192 | 376 | 2 | 8.10 GiB | 25 | 0xCD | 0x14540008 |
| `0x3295EE98` | 98 EE 95 32 | Toshiba | 8200 (0x2008) | 128 | 8192 | 448 | 2 | 8.01 GiB | 30 | 0xF5 | 0x14540008 |
| `0x4604682C` | 2C 68 04 46 | Micron | 4096 | 256 | 4096 | 224 | 1 | 4.00 GiB | 30 | 0xF5 | 0x14540004 |
| `0xC605882C` | 2C 88 05 C6 | Micron | 8192 | 256 | 4096 | 224 | 2 | 8.00 GiB | 30 | 0xF5 | 0x14540004 |
| `0xCB05A82C` | 2C A8 05 CB | Micron | 8192 | 256 | 8192 | 448 | 2 | 16.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x4B04882C` | 2C 88 04 4B | Micron | 4096 | 256 | 8192 | 448 | 1 | 8.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x3295DE45` | 45 DE 95 32 | SanDisk | 8192 | 128 | 8192 | 376 | 2 | 8.00 GiB | 25 | 0xCD | 0x14540008 |
| `0x32944845` | 45 48 94 32 | SanDisk | 4096 | 128 | 8192 | 448 | 1 | 4.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x32956845` | 45 68 95 32 | SanDisk | 8192 | 128 | 8192 | 448 | 2 | 8.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x82942D45` | 45 2D 94 82 | SanDisk | 4096 | 256 | 8192 | 640 | 1 | 8.00 GiB | 30 | 0xF5 | 0x14540008 |
| `0x82944D45` | 45 4D 94 82 | SanDisk | 4096 | 256 | 8192 | 640 | 1 | 8.00 GiB | 30 | 0xF5 | 0x14540008 |

The trailing fields of each row are `unk5, unk6, unk7, banks_per_ce, unk9` (`h2fmi.c:32-44`). Only `unk7` (stored as `unk1C`, `h2fmi.c:3179`) and `banks_per_ce` are used by the A4 init; `unk5` (`0xC`, `0x10`, `8`, ...) and `unk6`/`unk9` are ignored. The Python copy labels `banks_per_ce` as index 7 (`structs.py:17-20`).

Board table `nand_board_info[]` (`h2fmi.c:137-163`; fields `46-60`): the entry is matched by the 20-byte `nand_board_id_t` = `{num_busses, num_symmetric, {id_u32, 0}, total_chip_count, {0,0}, 0}` built at `h2fmi.c:895-977`. A matching timing entry is also required (`nand_timing_info[]`, `h2fmi.c:210-237`). The vendor type feeds VSVFL.

| Line | Chip | Chips (total) | Vendor type | Raw capacity |
|---|---|---|---|---|
| 139 | 0x4604682C | 4 | 0x120014 | 16.0 GiB |
| 140 | 0xC605882C | 4 | 0x120014 | 32.0 GiB |
| 141 | 0xCB05A82C | 4 | 0x120014 | 64.0 GiB |
| 142 | 0x3295DE98 | 4 | 0x150011 | 32.4 GiB |
| 143 | 0x3294D798 | 4 | 0x150011 | 16.2 GiB |
| 144 | 0x3294E798 | 4 | 0x150011 | 16.0 GiB |
| 145 | 0x3295EE98 | 4 | 0x150011 | 32.0 GiB |
| 146 | 0x3295EE98 | 8 | 0x150011 | 64.1 GiB |
| 147 | 0x2594D7AD | 2 | 0x100014 | 8.0 GiB |
| 148 | 0x2594D7AD | 4 | 0x100014 | 16.0 GiB |
| 149 | 0x29D5D7EC | 4 | 0x100014 | 16.0 GiB |
| 150 | 0x7294D7EC | 4 | 0x100014 | 16.2 GiB |
| 151 | 0x7294D7EC | 2 | 0x100014 | 8.1 GiB |
| 152 | 0x72D5DEEC | 4 | 0x100014 | 32.4 GiB |
| 153 | 0x72D5DEEC | 8 | 0x100014 | 64.9 GiB |
| 154 | 0x7A94D7EC | 4 | 0x100014 | 16.2 GiB |
| 155 | 0x7AD5DEEC | 4 | 0x100014 | 32.4 GiB |
| 156 | 0x32944845 | 4 | 0x150011 | 16.0 GiB |
| 157 | 0x32956845 | 4 | 0x150011 | 32.0 GiB |
| 158 | 0x3295DE45 | 4 | 0x150011 | 32.0 GiB |
| 159 | 0x4B04882C | 2 | 0x120014 | 16.0 GiB |
| 160 | 0x4B04882C | 4 | 0x120014 | 32.0 GiB |
| 161 | 0x82942D45 | 2 | 0x150011 | 16.0 GiB |
| 162 | 0x82944D45 | 4 | 0x150011 | 32.0 GiB |

Every entry in the iPhone 4 table has `num_busses = 2`, `num_symmetric = 1` (`h2fmi.c:139-162`). Timing rows exist for all of these (`212-236`). The iPod touch 4G, iPad and Apple TV tables differ (`108-134, 165-207`) and are not relevant.

### 3.2 Derived geometry fields (A4 `h2fmi_init`, `h2fmi.c:3018-3244`)

* `bytes_per_page` = chip bytes/page; `bbt_format = bytes_per_page >> 10` (8 for 8 KiB pages); `diBytesPerPage` returns `bbt_format << 10` (`h2fmi.c:2777-2779`).
* `bytes_per_spare` = chip spare (raw spare including ECC); the VFL queries `diMetaPerLogicalPage` for its "bytes per spare", which is `meta_per_logical_page = 12` (`3184-3185, 2845-2847, vsvfl.c:762`). `num_ecc_bytes` = 10 (`nand_some_array = {0xC, 0xA, 0}`, `h2fmi.c:887, 3072-3073`).
* `num_ce` = total chips; `num_fmi` = number of buses populated (`3055-3057, 3126-3127`).
* `banks_per_ce` (physical) from the chip table; `blocks_per_bank = blocks_per_ce / banks_per_ce`; `bank_address_space = blocks_per_bank` if `blocks_per_ce` is a power of two, else `next_power_of_two(blocks_per_bank)`; `total_block_space = (banks_per_ce - 1) * bank_address_space + blocks_per_bank` (`3135-3155`).
* `pages_per_block_2 = next_power_of_two(pages_per_block)` (`3158`); `pages_per_ce = banks_per_ce_vfl * pages_per_block` (`3177-3178`); `vendor_type` from the board entry (`3180`).
* `banks_per_ce_vfl` starts at 1 (`3068`) and is later overwritten by VSVFL open (`vsvfl.c:1003-1005`).

### 3.3 Recommended geometry for a 16 GB iPhone 4

**Board entry:** `h2fmi.c:150`: chip `0x7294D7EC`, 4 chips total, 2 buses, vendor type `0x100014`. Timing row `h2fmi.c:215` (`{0x1E, 0xF, 0xA, 0x1E, 0xF, 0xA, 0x19, 0xF}`). Raw capacity 4 x 4152 blocks x 128 pages x 8192 B = 17,414,258,688 bytes (16.2 GiB). The `0x7A94D7EC` row (`h2fmi.c:154`) is the same geometry with a larger spare (640 bytes) and would also be accepted; `0x7294D7EC` is chosen because it has both the 2-chip and 4-chip rows and appears in the Python tool's table (`structs.py:21`). Which part Apple really shipped in 16 GB phones cannot be determined from the sources **(I)**; the choice only needs to satisfy iBoot's table lookup.

Report these values to the guest:

| Quantity | Value |
|---|---|
| Chips | 4, two on FMI0 pins 0,1 (slots 0,1) and two on FMI1 pins 0,1 (slots 8,9) |
| ID bytes 0 to 3 | `EC D7 94 72` (every chip) |
| ID bytes 4 to 7 | not constrained by openiboot beyond being identical across chips for bytes 4 and 5; use a fixed pattern such as `54 43 00 00` **(I, unverified against real hardware)** |
| Slots without a chip | all `0xFF` |
| Blocks per CE | 4152 (0x1038) |
| Pages per block | 128 |
| Bytes per page (data) | 8192 |
| Raw spare per page | 436 (0x1B4), not visible through any register used; 10 meta bytes are visible |
| Physical banks per CE | 1 (hence `bank_address_space = 8192`, `pages_per_block_2 = 128`, row address = `block * 128 + page`, max row `531455`, fits 3 row bytes) |
| Virtual CEs | 4 (mapping in 1.7) |
| ECC | 30 bits, `+0x00 = 0xF5`, `+0x34 = 0x14540008` |
| Vendor type | `0x100014` |
| VFL banks per CE (after VSVFL open) | 2 (even/odd block planes) |
| `banks_total` (VFL) | 8 |
| Pages per VFL super-block (`pages_per_sublk`) | 1024 |
| Super-block size | 8 MiB (8 physical blocks, 1 MiB each) |

Alternatives that fit the same driver: `0x2594D7AD` x 4 (`h2fmi.c:148`) and `0x29D5D7EC` x 4 (`149`) use 4 KiB pages; `0x4604682C` x 4 (`139`) uses 256-page blocks and vendor type `0x120014`. The recommended chip avoids the `%128` versus `&255` difference noted in 5.3 and uses the common 8 KiB page.

---

## 4. Page layout

For the recommended chip (all values as seen through the H2FMI interface, which is what the FTL drivers see):

| Region | Size | Notes |
|---|---|---|
| Data | 8192 B | 8 sectors of 1 KiB, AES-CBC ciphertext on flash (section 2.2) |
| Metadata visible to FTL | 12 B logical (`meta_per_logical_page`), 10 B actually stored/transferred (`valid_meta`) | Bytes 10 and 11 are `0xFF` after a successful read (`h2fmi.c:2244-2252`). The YAFTL init panics if the VFL metadata size is not 12 (`yaftl.c:109-117`) |
| ECC | `bytes_per_spare - 10 = 426` B total for 8 sectors (about 53 per sector), BCH with 30-bit strength | Not visible through registers. The controller verifies it internally, so an emulated image does not need real ECC bytes **(I)** |
| Raw spare | 436 B | 10 B meta + ECC (I) |

Metadata structure (YAFTL `SpareData`, `yaftl_common.h:51-57`; VSVFL `vfl_vsvfl_spare_data_t`, `vsvfl.c:37-60`; Python `structs.py:63-69`, `vsvfl.py`/`vfl.py:53-62`), all little-endian, 12 bytes:

| Offset | YAFTL meaning | VSVFL context pages |
|---|---|---|
| 0 | `lpn` (u32) | `usnDec` (u32) |
| 4 | `usn` (u32) | `idx` (u16), `field_6`, `field_7` |
| 8 | `field_8` (u8) | `type2` (u8) |
| 9 | `type` (u8), see 6.2 | `type1` (u8), `0x80` for VFL context |
| 10 | `field_A` low (u8) | `eccMark` (u8), not stored on NAND, reads back `0xFF` |
| 11 | `field_A` high (u8) | `field_B` (u8), not stored, reads back `0xFF` |

Empty page convention: a never-programmed page reads back, to the driver, as "empty" (ECC status bit 1 per sector, section 1.6); data and meta contents are `0xFF`. On the VFL API an empty page returns `1` with the spare memset to `0xFF` when `empty_ok` is set (`vsvfl.c:349-356`), or `EIO` otherwise. Pages that were not written by the builder must therefore be real "erased" pages in the emulated flash (not zero-filled): the cleanest representation is "page absent" in the image file.

Image file format suggestion **(I)**: reuse the per-CE format already understood by the Python tools (`image.py:138-173`, class `NANDImageSplitCEs`): file `ce_<n>.bin` per virtual CE; first 8 bytes = the chip ID; then one record per page index (page index = row address for the single-bank chip): 1 byte flag (`0x01` programmed, anything else empty), 8192 bytes data, 12 bytes metadata (10 stored plus 2 pad). Record size 8205; offset = `8 + page * 8205`. That lets `nand.py` read the image (after metadata whitening and AES as written to flash).

---

## 5. VSVFL

### 5.1 Detection and open order (what the drivers check)

`vfl_detect` (`vfl.c:121-201`):
1. Read special page `"NANDDRIVERSIGN\0\0"` from **CE 0** (`vfl.c:134`). Payload up to 264 bytes.
2. Accept if (`vfl.c:146-149`): `sig[3] == 'C'`, `sig[1] <= '1'`, `sig[2] <= '1'`, `sig[4] <= 6` (low byte of the flags word); `sig[0]` is unconstrained on A4 because `chipid_get_nand_epoch()` is never 0 (`openiboot/plat-a4/chipid.c:17-23` returns 1 when the power epoch is 0).
3. `sig[1] == '1'` selects VSVFL, `'0'` selects the older VFL (`vfl.c:163-190`). `flags = *(u32*)&sig[4]`; `flags & 0x10000` enables metadata whitening (`vfl.c:175-178`).
4. `ftl_detect` then always opens YAFTL (`ftl.c:199-214`); Python selects YAFTL for VSVFL (`nand.py:126-133`).

Recommended signature payload **(I)**: bytes `31 31 30 43 06 00 01 00` (`"110C"`, flags `0x00010006`, whitening on), with the remaining bytes zero. Python reads the same layout (`nand.py:94-98`: `<LL`, `vfltype = nandsig[1]`, whitening = `flags & 0x10000`).

### 5.2 Special pages

Search procedure (`nand.c:83-159`): for block from `blocks_per_ce - 1` down to `blocks_per_ce - blocks_per_ce/10`, for page 0 to `pages_per_block - 1`: read the page (AES on) and compare the first 16 bytes (openiboot only compares 4 because of a `sizeof(char[16] parameter)` bug, `nand.c:138`; Apple's code compares 16, as Python does, `nand.py:262`). Block mapping uses `physicalBlock = (block / blocks_per_bank) * bank_address_space + block % blocks_per_bank` (`nand.c:117`). Python limits the search to 1 percent of blocks (`nand.py:264`). The helper in `ioflash.c:171-243` scans the last 10 blocks of the last bank and also requires **meta byte 0 == 0xA5** (`ioflash.c:217`).

Special page layout:

| Offset | Content |
|---|---|
| `0x00` | 16-byte magic, NUL padded (`"DEVICEINFOBBT\0\0\0"` or `"NANDDRIVERSIGN\0\0"`) |
| `0x10` to `0x33` | unknown, zero them **(I)** |
| `0x34` | payload length (u32 LE) (`nand.c:142`, `nand.py:253-255`) |
| `0x38` | payload (`nand.c:146`) |

Metadata: byte 0 `0xA5` (`ioflash.c:217`), other bytes unspecified; set them `0xFF` **(I)**.

Needed pages:
* `DEVICEINFOBBT` on **every** CE (`vsvfl.c:833-838`). Payload = factory bad block table, `ceil(blocks_per_ce / 8)` = 519 bytes, one bit per physical block, LSB first, **bit set = good** (`vsvfl.c:156-158, 829`). A defect-free chip: 519 bytes of `0xFF`. VSVFL discards it later and rebuilds the table from the context (`vsvfl.c:1009-1037`) but the open fails if it cannot be found (`vsvfl.c:833-838`).
* `NANDDRIVERSIGN` on CE 0 only.

Placement recommendation: last block of each CE (physical block 4151), page 0 `NANDDRIVERSIGN` (CE 0 only), page 1 `DEVICEINFOBBT`. The search then terminates immediately (otherwise each miss costs a scan of 415 blocks of 128 pages per CE). Block 4151 lies in the VFL spare pool region (see 5.6).

### 5.3 Virtual to physical page mapping

Terms (`vsvfl.c:675-802, 999-1001`): `num_ce` = 4, `banks_per_ce` (VFL) = 2 (from the vendor type, see below), `banks_total = num_ce * banks_per_ce` = 8, `pages_per_block` = 128, `pages_per_sublk = pages_per_block * banks_per_ce * num_ce` = 1024, `blocks_per_bank_vfl = blocks_per_ce / banks_per_ce` = 2076, `blocks_per_bank` (physical) = 4152, `bank_address_space` = 8192, `pages_per_block_2` = 128.

Vendor type selection (`vsvfl.c:964-994`): `vendorType = contexts[0].vendor_type`, or the controller's board value if that field is 0.
* `0x10001`: 1 VFL bank per CE, identity mapping.
* `0x100010`, `0x100014`, `0x120014`: 2 VFL banks per CE, mapping function **A** below.
* `0x150011`: 2 VFL banks per CE, mapping function **B** below.
* anything else: open fails (`vsvfl.c:991-993`).

Mapping of a virtual page number `vpn` (`virtual_page_number_to_physical`, `vsvfl.c:197-217`; Python `vsvfl.py:179-188`):

```
vBank  = vpn % banks_total
ce     = vBank % num_ce
vBlock = vpn / pages_per_sublk
(pCE, pPage) = virtual_to_physical(vBank, pages_per_block * vBlock)   # function A or B
pBlock = pPage / pages_per_block
pBlock = remap_block(ce, pBlock)            # bad block remap, identity if good
bank_offset = bank_address_space * (pBlock / blocks_per_bank)
row = pages_per_block_2 * (bank_offset + pBlock % blocks_per_bank)
      + (vpn % pages_per_sublk) / banks_total
```

* Function A (`vsvfl.c:74-85`): `pBank = vBank / num_ce`; `pPage = ((ppb-1) & vPage) | (2 * (~(ppb-1) & vPage))`; if `pBank & 1` then `pPage |= ppb`; `pCE = vBank % num_ce`. For a block-start `vPage`, this is `pBlock = 2*vBlock + (pBank & 1)`.
* Function B (`vsvfl.c:99-109`): `pBlock = 2 * (vPage / ppb)`; if `vBank % (2*num_ce) >= num_ce` then `pBlock++`; `pPage = ppb*pBlock | (vPage % 128)`; `pCE = vBank % num_ce`. Same block mapping as A. A and B differ only for blocks with more than 128 pages (A masks with `ppb-1`, B with 127).
* Python swaps the two (`vsvfl.py:60-63` assigns `_100014` to vendor `0x150011` and `_150011` to the others). For 128-page chips (the recommended one) this has no effect. openiboot's assignment is used here.

Consequences for page order within a super-block (`pages_per_sublk = 1024`): consecutive virtual pages rotate over (bank 0 = plane A) CE0, CE1, CE2, CE3, then (bank 1 = plane B) CE0, CE1, CE2, CE3, then the row address advances by one. Computed examples for `vBlock = 0` (virtual to CE, physical block, row): vpn 0 = (CE0, blk 0, row 0), 1 = (CE1, 0, 0), 2 = (CE2, 0, 0), 3 = (CE3, 0, 0), 4 = (CE0, blk 1, row 128), 5 = (CE1, 1, 128), 7 = (CE3, 1, 128), 8 = (CE0, 0, 1), 1023 = (CE3, blk 1, row 255). For `vBlock = 1`: vpn 1024 = (CE0, blk 2, row 256), 1028 = (CE0, blk 3, row 384).

Virtual block `vb` therefore occupies physical blocks `2*vb` (plane A, banks 0 to 3) and `2*vb + 1` (plane B, banks 4 to 7) on all 4 CEs.

The VSVFL write path never erases or touches physical blocks outside of these formulas except the VFL context ring (physical per-CE blocks, 5.4) and the special pages.

### 5.4 VFL context (`vfl_vsvfl_context_t`)

One context per CE, 0x800 bytes (`vsvfl.c:5-35`, Python `vsvfl.py:10-39`). Verified offsets (packed):

| Offset | Size | Field | Meaning / recommended value |
|---|---|---|---|
| `0x000` | 4 | `usn_inc` | Version counter; open picks the CE with the highest `usn_inc` (`vsvfl.c:645-661, 928-930`). Use 1 on every CE |
| `0x004` | 4 | `usn_dec` | Decrementing sequence; copied into each ctx page's spare `usnDec` (`vsvfl.c:393, 400`). Use `0xFFFFFFFE` |
| `0x008` | 4 | `ftl_type` | Reported via `diFTLType`; unused in openiboot (`vsvfl.c:1062-1064`). **Measured:** iBoot 1219.62.16 requires 2 (YAFTL) and otherwise logs "Legacy FTL is not supported". Use 2 |
| `0x00C` | 2 | `usn_block` | Index (0 to 3) into `vfl_context_block[]` of the ring block currently written (`vsvfl.c:403, 463-483`). Use 0 |
| `0x00E` | 2 | `usn_page` | Next free page in that ring block, advances by 8 per context write (`vsvfl.c:391-392, 462`). Use 8 after writing 8 copies |
| `0x010` | 2 | `active_context_block` | Unused by openiboot. Use `vfl_context_block[0]` **(I)** |
| `0x012` | 2 | `write_failure_count` | 0 |
| `0x014` | 2 | `bad_block_count` | 0 |
| `0x016` | 4x u8 | `replaced_block_count[4]` | Replacements consumed per VFL bank; 0 |
| `0x01A` | 2 | `num_reserved_blocks` | Unused by VSVFL code; set to `banks * (blocks_per_bank_vfl - reserved_block_pool_start)` **(I)** |
| `0x01C` | 2 | `field_1C` | Unknown, 0 |
| `0x01E` | 2 | `total_reserved_blocks` | Same value as `num_reserved_blocks` **(I)** |
| `0x020` | 6 | `field_20` | Unknown, 0 |
| `0x026` | 820 x u16 | `reserved_block_pool_map` | Bad-block remap table (5.6). Defect-free: every entry `0xFFF0` |
| `0x68E` | 4 x u16 | `vfl_context_block[4]` | Physical per-CE block numbers of the context ring (`0xFFFF` = unused, skipped by openiboot `vsvfl.c:882-883`; Python does not skip, `vsvfl.py:89-91`). Use `{16, 17, 18, 19}` |
| `0x696` | 2 | `usable_blocks_per_bank` | FTL virtual block count (`diSomeThingFromVFLCXT`, `vsvfl.c:1058-1060`; YAFTL `numBlocks`, `yaftl.c:100-101`) |
| `0x698` | 2 | `reserved_block_pool_start` | First virtual block of the spare pool (5.6) |
| `0x69A` | 3 x u16 | `control_block[3]` | The three YAFTL control (context) virtual blocks, `0xFFFF` if none (`yaftl.c:1679-1685`). Copied across CEs at open (`vsvfl.c:947-959`) |
| `0x6A0` | 2 | `scrub_list_length` | 0 |
| `0x6A2` | 20 x u16 | `scrub_list` | zeros |
| `0x6CA` | 4 x u32 | `field_6CA` | Unknown, copied across CEs (`vsvfl.c:955`); 0 |
| `0x6DA` | 4 | `vendor_type` | `0x100014` for the recommended chip (board value, `h2fmi.c:150`) |
| `0x6DE` | 204 | `field_6DE` | Unknown, 0 |
| `0x7AA` | 2 | `remapping_schedule_start` | 0 |
| `0x7AC` | 0x48 | `unk3` | 0 |
| `0x7F4` | 4 | `version` | Not checked by openiboot; Python requires 2 (`vsvfl.py:109`). Use 2 |
| `0x7F8` | 4 | `checksum1` | See below |
| `0x7FC` | 4 | `checksum2` | See below |

Checksum (`vsvfl.c:219-260`; Python `vfl.py:64-74`): over the first `0x7F8` bytes as little-endian u32 words: `x = sum(words) mod 2^32`, `y = xor(words)`; `checksum1 = (x + 0xAABBCCDD) mod 2^32`, `checksum2 = y ^ 0xAABBCCDD`. openiboot's check is lenient (`vsvfl.c:252-258`: accepts if `checksum1` matches, or if `checksum2` does not match; rejects only when `checksum1` mismatches and `checksum2` matches), so write both exactly.

On-flash storage of a context (`vsvfl_write_vfl_cxt_to_flash`, `vsvfl.c:374-432`): the 0x800-byte context is placed at the start of a page whose remaining bytes are zero (`387, 396`); **8 identical copies** are written to 8 consecutive pages starting at `usn_page` of ring block `vfl_context_block[usn_block]` (physical block in that CE, row = `(bank_start + block_offset) * pages_per_block_2 + page`, `403-405`). Each copy's metadata: bytes 0 to 3 = `usn_dec`, byte 8 = `0`, byte 9 = `0x80`, all other bytes `0xFF` (`399-402`). All 8 are verified on write (`414-428`).

Open (`vsvfl.c:826-941`):
1. Per CE: read `DEVICEINFOBBT` (5.2).
2. Scan physical blocks `reserved_blocks` .. `fs_start_block - 1` (A4: `reserved_blocks = 16`, `vsvfl.c:1127-1131`; `fs_start_block = vfl_blocks + reserved_blocks` where `some_page_mask = 121 * (next_pow2(blocks_per_ce) >> 10)`, `some_crazy_val = blocks_per_ce - 27 - reserved_blocks - some_page_mask` (num_ce != 1), `vfl_blocks = some_crazy_val + 4`, `vsvfl.c:734-790`; for 4152 blocks: 968, 3141, 3145, 3161) taking the first block whose page 0 reads successfully **and** is marked good in the BBT; copy `vfl_context_block[]` from that page. Python scans a narrower range of 16 blocks starting at 16 (`vsvfl.py:70-84`). **The first readable block at or after block 16 must hold a context page.** With the ring at blocks 16 to 19, block 16 is it.
3. Of the 4 ring blocks, read page 0 of each; choose the one with the smallest nonzero `usnDec` (`vsvfl.c:878-901`).
4. In the chosen block read pages 8, 16, 24 ... until a read fails; remember the last readable; read that page; that is the context (`vsvfl.c:907-925`). With only one write (copies at pages 0 to 7), page 8 is empty and page 0 is used.
5. Verify checksum; set `current_version = max(usn_inc)` (`927-941`).
6. Copy `control_block`, `usable_blocks_per_bank`, `reserved_block_pool_start`, `ftl_type`, `field_6CA` from the latest context into the others (`947-959`).
7. Select mapping functions by vendor type (above); rebuild the BBT from `reserved_block_pool_map` (5.6).

### 5.5 Context ring behaviour (for the guest, not the builder)

Writes advance 8 pages per update; when `usn_page + 8 > pages_per_block` the next ring block is erased and used (`vsvfl.c:457-495`). `vfl_write_context` also updates `control_block` in every CE's context and writes one CE per call (`vsvfl.c:434-455`). The emulator needs real program and erase support for this to work.

### 5.6 Bad-block handling, reserved pool, remapping

* In memory each CE has a bitmap: bit set = good block (`vsvfl.c:156-158`), initialised from `DEVICEINFOBBT`, then discarded and rebuilt: all `0xFF`, then for `bank` in 0..banks_per_ce-1, `i` in 0..`num_non_reserved-1` where `num_reserved = reserved_block_pool_start`, `num_non_reserved = blocks_per_bank_vfl - num_reserved` (the number of spare blocks per bank, despite the name): `mapEntry = reserved_block_pool_map[bank * num_non_reserved + i]`; `0xFFF0` skips; `mapEntry < blocks_per_ce` marks physical block `mapEntry` bad; `mapEntry > 0xFFF0` marks the physical block behind virtual spare block `(reserved_block_pool_start + i)` bad (`vsvfl.c:1009-1037`).
* A bad block `B` on CE `c` is replaced by the spare virtual block recorded at the map slot whose value is `B` (`remap_block`, `vsvfl.c:160-195`).
* **Defect-free image:** set every one of the 820 map entries to `0xFFF0`. A zero-filled map would read as "physical block 0 is bad" and corrupt the open.
* Constraint: `banks_per_ce * (blocks_per_bank_vfl - reserved_block_pool_start) <= 820`, so `reserved_block_pool_start >= 1666` for the recommended geometry.
* The pool blocks `[reserved_block_pool_start, blocks_per_bank_vfl)` are virtual blocks and map to physical blocks `2*vb`, `2*vb + 1` as usual (physical 3800 to 4151 for a pool starting at 1900), covering the special-page block 4151.

### 5.7 Minimal set of structures for a defect-free NAND that VSVFL will open

Per CE (0 to 3): (a) `DEVICEINFOBBT` special page (519 x `0xFF`), (b) one VFL context block holding 8 identical context pages at physical block 16, pages 0 to 7, spare as specified, context fields as in 5.4 with all pool-map entries `0xFFF0` and valid checksums. On CE 0 only: (c) `NANDDRIVERSIGN` special page. Blocks 17 to 19 of each CE are listed in `vfl_context_block[]` but stay erased (read as empty, skipped at open, `vsvfl.c:885-886`).

---

## 6. YAFTL

### 6.1 Geometry as seen by YAFTL

From VFL (`yaftl.c:82-266`, `vsvfl.c:1044-1085`):
* `pagesPerSublk` = 1024; `numBlocks` = `usable_blocks_per_bank`; `bytesPerPage` = 8192; `total_banks_ftl` = 8; `spareDataSize` must be 12.
* One YAFTL "block" is one VFL virtual block (8 MiB). **YAFTL page number = VFL virtual page number**: `vpn = block * 1024 + page_in_block`.
* `tocPagesPerBlock = ceil(pagesPerSublk * 4 / bytesPerPage)` = 1; `tocEntriesPerPage = bytesPerPage / 4` = 2048 (`yaftl.c:128-135`).
* Data pages per block = `pagesPerSublk - tocPagesPerBlock` = 1023.
* `tocArrayLength = ceil(pagesPerSublk * numBlocks * 4 / bytesPerPage)` (number of index pages that cover the LPN space) (`yaftl.c:202-203`).
* Per-array page counts: `nPagesTocPageIndices = ceil(tocArrayLength*4/bytesPerPage)`, `nPagesBlockStatuses = ceil(numBlocks/bytesPerPage)`, `nPagesBlockReadCounts = ceil(numBlocks*2/bytesPerPage)`, same for valid-D and valid-I counts, `nPagesBlockEraseCounts = ceil(numBlocks*4/bytesPerPage)` (`yaftl.c:217-227`).
* `ctrlBlockPageOffset = nPagesTocPageIndices + nPagesBlockStatuses + nPagesBlockReadCounts + nPagesBlockEraseCounts + nPagesBlockValidD + nPagesBlockValidI + 2*tocPagesPerBlock + 2` (`yaftl.c:232-240`).
* `numIBlocks` (openiboot formula, `yaftl.c:191-194`): `ceil((P-1 - (numBlocks-8)) / ((P-1)*2048)) * 3` with `P = 1024`. For `numBlocks >= 1032` this evaluates to 0. The structure looks like a mistranscription (a product would give 3 for `numBlocks <= 2056`) **(I)**. The context stores `numIBlocks` and Open reads it back from the context (`yaftl.c:755`), so the builder chooses and writes the value; **use 3**.
* `totalPages` (exclusive upper bound on LPN): openiboot `(numBlocks - 8) * (P - 1) - numIBlocks * P` (`yaftl.c:198-200`); Python omits the `numIBlocks` term (`yaftl.py:80`); stored in the context and read back at open. Reads of `lpn + nPages >= totalPages` return `EINVAL` (`yaftl.c:1896`).

Recommended parameters: `usable_blocks_per_bank = reserved_block_pool_start = 1900`. Then `tocArrayLength = 950`, `nPagesTocPageIndices = 1`, statuses 1, readCounts 1, eraseCounts 1, validD 1, validI 1, `ctrlBlockPageOffset = 10`, `numIBlocks = 3`, `totalPages = 1900-8 = 1892 * 1023 - 3 * 1024 = 1,932,444` pages (14.74 GiB at 8 KiB). Spare pool = 176 virtual blocks per bank (352 map entries). Other values of `usable_blocks_per_bank` between 1666 and 2056 are valid; with 2056 the erase-count array needs 2 pages and `ctrlBlockPageOffset` becomes 11.

### 6.2 Page types and block status values

Page type bits in metadata byte 9 (`yaftl_common.h:16-22`, Python `structs.py:57-61`):

| Bit | Name | Use |
|---|---|---|
| `0x04` | `PAGETYPE_INDEX` | Index (TOC) page, or the BTOC of an index block when OR-ed with CLOSED |
| `0x08` | `PAGETYPE_CLOSED` | The BTOC page(s) that close a full block |
| `0x10` | `PAGETYPE_LBN` | User data page |
| `0x20` | `PAGETYPE_FTL_CLEAN` | FTL context slot page |
| `0x40` | `PAGETYPE_MAGIC` | Reading a user page with this bit set fails `verifyUserSpares` (`yaftl.c:1872-1873`). Never set it |
| `0x80` | `PAGETYPE_VFL` | VFL context page |

Block status values in the context's status array (`yaftl_common.h:24-33`): `0x01` ALLOCATED, `0x02` FTLCTRL, `0x04` GC (current user block), `0x08` CURRENT (written as ALLOCATED), `0x10` FTLCTRL_SEL (selected control block), `0x20` I_GC (current index block), `0x40` I_ALLOCATED, `0x80` I_CURRENT (written as I_ALLOCATED), `0xFF` FREE (`yaftl.c:423-426`).

### 6.3 Per-page metadata

| Page | `lpn` | `usn` | `type` |
|---|---|---|---|
| User data | logical page number | update sequence number of the user block (all pages in a block share it; incremented when a new block starts, `yaftl.c:2200-2214`) | `0x10` |
| Index (TOC) page | index page number `t` (covers LPNs `t*2048` to `t*2048+2047`) (`yaftl_common.c:30-41`) | `maxIndexUsn` at the time the index block was opened | `0x04` |
| BTOC page, closed user block | `0xFFFFFFFF` **(I)** | block's usn (`yaftl_common.c:340-347`) | `0x08` |
| BTOC page, closed index block | `0xFFFFFFFF` **(I)** | block's usn | `0x0C` |
| Context slot pages | `0xFFFFFFFF` **(I)** (`YAFTL_setupCleanSpare` leaves it as is, `yaftl_common.c:85-89`) | `++maxIndexUsn` once per slot; all pages of the slot carry the same value | `0x20` |

`field_8` and `field_A` are never set by openiboot; write `0` in both **(I)**.

### 6.4 Block structures

User block (`yaftl_common.c:331-370`, `yaftl.c:2217-2362`): pages `0..1022` are user pages in write order; page `1023` is the BTOC: 1024 u32 entries (4096 bytes of an 8192-byte page, the rest `0xFF`) where entry `k` = LPN stored in page `k` (`yaftl.c:2316-2319`). The BTOC is written only when the block is closed, i.e. when 1023 data pages were used (`yaftl_common.c:356-367`). A partially filled "latest" user block has no BTOC on flash; its BTOC lives in the context (6.5).

Index block: same shape: pages `0..1022` index pages, page `1023` BTOC (entry `k` = index number `t` of page `k`), spare type `0x0C` when closed. Index page content: 2048 u32 entries, entry `j` = VPN of LPN `t*2048 + j`, or `0xFFFFFFFF` if unmapped (`yaftl.c:1933`, Python `translateLPNtoVPN`, `yaftl.py:233-253`).

### 6.5 Context, control blocks, mount procedure

Finding the context (`YAFTL_Open`, `yaftl.c:1660-1858`; Python `yaftl.py:83-111`):
1. `control_block[0..2]` come from the VFL context of the CE with the highest `usn_inc` (`vsvfl.c:645-673`). If the first is `0xFFFF` YAFTL goes straight to restore (`yaftl.c:1682-1685`).
2. For each of the 3 control blocks, read its page 0 (`block * 1024`), `empty_ok = FALSE`; among the pages that read successfully with `usn != 0xFFFFFFFF`, the one with the highest `usn` (must be `> 0`) selects the current control block (`1702-1720`). `maxUsn == 0` means "no valid context" and triggers restore (`1724-1729`).
3. In the selected block, context slots are laid out with pitch `ctrlBlockPageOffset + 1` pages. For slot start `i` (0, 11, 22 ... for offset 10): if reading page `i` fails or is empty (`!= 0` with `empty_ok = TRUE`, i.e. also when empty returns 1) the previous slot is the last one and a restore is flagged (`1738-1753`). Otherwise read page `i + ctrlBlockPageOffset`. **If that page is empty (returns 1) the slot is clean and current**: `ftlCxtPage = i`, `YAFTL_readCxtInfo(extended = 1)` loads everything and no restore is needed (`1755-1770`). If that page is non-empty (it is written by `YAFTL_writeIndexTOC` as the "dirty" marker, `yaftl_common.c:512-547`), the loop advances to the next slot (`1772`). Python does the same walk (`yaftl.py:97-110`).
4. After the slot is chosen the three control blocks get `eraseCount` fixes from the usn when zero (`1788-1796`); caches are allocated; `initBlockStats` recomputes counters from the status array; `L2V_Open` reads index pages to prime the L2V tree (`1851-1853`, `l2v.c:51-93`). The in-memory L2V tree is not on flash.
5. If restore is flagged, openiboot panics with "no restore + write support" (`yaftl.c:1318`). Apple's drivers do restore by scanning blocks (the logic is visible in `yaftl.c:1312-1658` and Python `yaftl.py:126-171`) but this costs a full scan and rewrites state; the builder must produce a clean slot so the fast path is taken.

Context slot layout (`writeCxtInfo`, `yaftl.c:316-502`; read by `YAFTL_readCxtInfo`, `723-961`). Slot pages in order, every page with spare type `0x20` and the same usn:

| Page offset in slot | Content | Pages |
|---|---|---|
| 0 | Context header (below) | 1 |
| 1 | Latest user block BTOC (u32 per page index, `0xFFFFFFFF` for unused, `tocPagesPerBlock` pages) | 1 |
| 2 | Latest index block BTOC | 1 |
| 3 | Statistics page: `sStats` (128 B) at 0, VSVFL stats (96 B) at `0x200`, `sFTLStats` (`0x1C0` B) at `0x400`, remainder zero, `0x00010003` (u32 LE) in the last 4 bytes (`yaftl.c:386-399`). Read by `setStatisticsFromCxt` without validation (`708-721`); zeros plus the marker are fine **(I)** | 1 |
| 4 | `tocArray[i].indexPage` as u32, `tocArrayLength` entries, remainder `0xFF` | `nPagesTocPageIndices` |
| next | Block status array, u8 per block | `nPagesBlockStatuses` |
| next | Read counts, u16 per block | `nPagesBlockReadCounts` |
| next | Erase counts, u32 per block | `nPagesBlockEraseCounts` |
| next | `validPagesINo`, u16 per block | `nPagesBlockValidPagesINumbers` |
| next | `validPagesDNo`, u16 per block | `nPagesBlockValidPagesDNumbers` |

Total pages written = `ctrlBlockPageOffset` (10 for the recommended N); the page at offset `ctrlBlockPageOffset` stays empty (this is the clean marker), the next slot would begin at `+ ctrlBlockPageOffset + 1` (`yaftl.c:561`).

Context header, 0x96 bytes (`YAFTLCxt`, `yaftl_common.h:242-268`; Python `yaftl.py:10-33`), little-endian:

| Offset | Field | Recommended value |
|---|---|---|
| `0x00` | `version[4]` | `"CX01"` (`yaftl.c:335, 741`) |
| `0x04` | `numIBlocks` | 3 |
| `0x08` | `totalPages` | 1,932,444 for the recommended N |
| `0x0C` | `latestUserBlk` | block number of the open user block |
| `0x10` | `maxIndexUsn` | equals the context slot's usn |
| `0x14` | `latestIndexBlk` | block number of the open index block |
| `0x18` | `maxIndexUsn2` | same as `0x10` (`yaftl.c:768`: the max of the two is used) |
| `0x1C` | `numAvailableBlocks` | free blocks minus available index blocks (recomputed at open) |
| `0x20` | `numIAvailableBlocks` | `numIBlocks` minus allocated index blocks |
| `0x24` | `numAllocatedBlocks` | count of ALLOCATED and GC user blocks |
| `0x28` | `numIAllocatedBlocks` | count of I_ALLOCATED and I_GC blocks |
| `0x2C` | `numCaches` | 10 |
| `0x30` | `field_30` | 0 |
| `0x34` to `0x5B` | `cxt_unkn1[10]` | 0 |
| `0x5C` | `tocArrayLength` (u16) | 950 |
| `0x5E` | `tocPagesPerBlock` (u16) | 1 |
| `0x60` | `tocEntriesPerPage` (u16) | 2048 |
| `0x62` | `numFreeCaches` (u16) | 10 |
| `0x64` | `field_64` (u16) | 0 |
| `0x66` | `pagesUsedInLatestUserBlk` (u16) | see 6.6 |
| `0x68` | `pagesUsedInLatestIdxBlk` (u16) | number of index pages written |
| `0x6A` | `cxt_unkn2[10]` | 0 |
| `0x92` | `field_92` (u16) | 0 |
| `0x94` | `unk188_0x63` (u8) | `0x63` (used for `pagesAvailable = 0x63 * (totalPages - 1) / 100`, `yaftl.c:1645, 1833`) |
| `0x95` | `totalEraseCount` (u8) | 0 |

### 6.6 Minimal valid layout for N logical pages already written sequentially

Goal: present LPNs `0..N-1` holding the filesystem image (logical page = 8192 bytes). Constants for the recommended geometry: `P = 1024`, `U = 1023`, `E = 2048`.

Virtual block allocation (builder choice **(I)**; the only hard requirements are that none of these virtual blocks overlap physical blocks the boot area, VFL ring or special pages use):

| Virtual blocks | Use | Status in array |
|---|---|---|
| 0 to 15 | Overlap physical blocks 0 to 31 (boot area, blocks 0 to 15 reserved, VFL ring at 16 to 19). **Never used by YAFTL** | `0` (neither free nor allocated; openiboot's allocator only touches `0xFF` blocks, `yaftl_common.c:226-232`) |
| 16, 17, 18 | Control blocks; 16 = selected (`0x10`), 17 and 18 = `0x02` | as stated |
| 19 | Index block (open) | `0x20` (I_GC) |
| 20 to `20 + B - 1`, `B = ceil(N / U)` | User blocks, filled in order | all but the last `0x01` (ALLOCATED, closed with BTOC); the last `0x04` (GC, open) |
| remaining up to `numBlocks - 1` | Free, erased, never written | `0xFF` |

Why 0 to 15 must be avoided: virtual block `v` maps to physical blocks `2v` and `2v+1` on all CEs (5.3) and no offset is applied (`vsvfl.c:197-217`; Python `vsvfl.py:179-188`, working on real dumps). Apple's driver does **not** treat them as reserved (measured, session 56 in `kernel-boot.md`): after an unclean stop its restore erases every virtual block without a readable yaftl page, boot area and VFL ring included. Leaving them out of the FTL lists is not enough; the builder now also retires physical blocks 0 to 31 through the VFL bad block pool map (5.6), so the FTL's virtual blocks 0 to 15 resolve to spare pool blocks 1900 to 1915.

LPN to VPN: `vpn(i) = (20 + i / U) * P + (i % U)`. Page `i % U` of block `20 + i / U` carries `lpn = i`.

Writes, in this order of USNs:
1. Index block (virtual block 19): usn `1`. Pages `0 .. T-1`, `T = ceil(N / E)`: index page `t` contains 2048 u32 entries, entry `j` = `vpn(t*2048 + j)` if `< N` else `0xFFFFFFFF`; spare `{lpn = t, usn = 1, type = 0x04}`. Not closed unless `T == 1023`: no BTOC on flash for it (BTOC contents go in the context slot, `entry[k] = k` for `k < T`, `0xFFFFFFFF` after).
2. User blocks: block `20 + b` gets usn `2 + b`. Pages `0 .. U-1` in order; spare `{lpn = i, usn, type = 0x10}`. For each full block write page 1023 as BTOC (`entry[k] = lpn of page k`, 1024 u32, rest `0xFF`) with spare `{lpn = 0xFFFFFFFF, usn = block usn, type = 0x08}`. The last block (open) gets pages `0 .. R-1` where `R = N - (B-1)*U` (if `R == 0` treat the previous block as open, no BTOC page) and no BTOC page.
3. Context slot 0 in control block 16: pages `0 .. ctrlBlockPageOffset - 1` of virtual block 16 (= vpn `16*1024 + k`), usn `U_ctx = B + 2`, type `0x20`; page `ctrlBlockPageOffset` left empty. Context fields: `latestUserBlk = 20 + B - 1`, `pagesUsedInLatestUserBlk = R`, `latestIndexBlk = 19`, `pagesUsedInLatestIdxBlk = T`, `maxIndexUsn = maxIndexUsn2 = U_ctx`. The user BTOC page of the slot carries `entry[k]` for the open block (`k < R`), others `0xFFFFFFFF`.
4. `tocArray[t].indexPage = 19*1024 + t` for `t < T`, `0xFFFFFFFF` after. Status array as in the table. `validPagesDNo[b] = U` for full user blocks, `R` for the open block, 0 elsewhere. `validPagesINo[19] = T`, 0 elsewhere. `eraseCount[b] = 1` for written blocks, 0 otherwise. `readCount = 0`.
5. VFL context field `control_block = {16, 17, 18}`.

All other pages stay erased. LPNs not written read as "unmapped": `tocArray` entry `0xFFFFFFFF` (and `cacheNum 0xFFFF`) short-circuits the read in YAFTL (`yaftl.c:1912-1913`); partial index pages hold `0xFFFFFFFF` for unmapped LPNs.

Worked sizes for a 1 GiB system image (`N = 131072`): `B = 129` user blocks, `R = 128` pages in the last, `T = 64` index pages, context usn 131. For a full-capacity fill (`N = 1,932,444`): 1889 user blocks, 944 index pages (still one index block).

The builder must compute, for every page it writes, its VFL physical location via 5.3, the whitened metadata via 2.1 and the AES key/IV via 2.2 (key 1 with the LPN for `type 0x10` pages, key 2 with the row address for everything else).

### 6.7 Logical page size and the exposed block device

* The YAFTL logical page is `bytesPerPage` = 8192 bytes (`diBytesPerPageFTL`, `vsvfl.c:1066-1068`, `yaftl.c:2374`: the FTL `block_size = bytesPerPage`). openiboot's `logical-page-size` field is 0 (default to page size, `h2fmi.c:3186`); the Python and ramdisk tools default `logical_page_size` to the page size (`nand.py:149`, `ioflash.c:365`).
* The Python block device presents LBA = logical page (`bdev.py:38-68`, `FTLBlockDevice`): `lpn = lba_offset + block * (blockSize / pageSize)`.
* **(I)** The kernel's own `/dev/disk0` block size is not given in the sources; filesystem block size is 4096, so the LwVM and HFS+ layers address the FTL in 8 KiB logical pages with at most 2 filesystem blocks per page.

---

## 7. Partition layer above the FTL (iOS 5)

### 7.1 Detection order

`NAND.getPartitionTable` (`nand.py:306-330`) reads LPNs 0 to 9 and tries, in order, MBR (iOS 3), GPT (iOS 4), LwVM (iOS 5). **iOS 5 on A4 uses LwVM**, found at LPN 0 (`parse_lwvm`, `partition_tables.py:106-131`).

### 7.2 LwVM header (`LWVM_header`, `partition_tables.py:7-26`)

Located in the first 4096 bytes of LPN 0.

| Offset | Size | Field |
|---|---|---|
| `0x000` | 16 | `type` = `6a9088cf8afd630ae351e24887e0b98b` (`LWVM_MAGIC`, `partition_tables.py:16`) |
| `0x010` | 16 | `guid` |
| `0x020` | 8 | `mediaSize` (bytes) |
| `0x028` | 4 | `numPartitions` |
| `0x02C` | 4 | `crc32` (zlib CRC-32 of the first `0x1000` bytes with this field replaced by 4 zero bytes, `partition_tables.py:112-114`) |
| `0x030` | 464 | padding |
| `0x200` | 12 x 128 | partition records |
| `0x800` | 1024 x u16 | `chunks` |

Partition record (`partition_tables.py:7-14`): `type` 16, `guid` 16, `begin` u64, `end` u64, `attribute` u64, `name` 0x48 bytes UTF-16LE.

Chunk size: `rangeShift = 32 - clz32((mediaSize - 1) >> 10)`, chunk bytes = `1 << rangeShift` (`partition_tables.py:118`). For `mediaSize` about 15.8e9 this is 16 MiB (shift 24), giving about 943 chunks of the 1024 available. Chunk map entries: `0x0000` marks the first chunk of partition 0 (system) and `0x1000` the first chunk of partition 1 (data) (`partition_tables.py:120-128`); the Python code derives each partition's first LBA from the first matching chunk and its length from `(end - begin) / logical_page_size`, so it assumes a contiguous layout. The exact encoding of the other entries (probably `(partition_index << 12) | chunk_within_partition`) is **(I)**. Unassigned entries are likely `0xFFFF` **(I)**.

### 7.3 Partitions

* Partition 0 ("system"): an HFS-family volume; the Python dumper expects the HFSX volume header signature `HX` at byte `0x400` of the first LBA of a partition (`bdev.py:89`). Key: `FILESYSTEM_KEY` in the NAND layer (`nand.py:338-342`).
* Partition 1 ("data"): HFSX with per-file encryption (EMF / data protection). Pages are additionally encrypted with the EMF key from the effaceable storage lockers (`nand.py:340-342, 344-350`).
* Sizes are not recorded in the sources. For iOS 5.1.1 on an iPhone 4 the system partition is roughly 1 GiB and the data partition takes the rest of the logical space **(I, from general knowledge, unverified)**. The builder should size system as `rootfs_size` rounded up to a chunk plus headroom.
* Example for the recommended geometry: `mediaSize = 15,830,581,248` (or rounded down to 943 whole chunks), chunk 16 MiB, 943 chunks; system 64 chunks (1 GiB, LPN `chunk_start * 2048 ...` since 16 MiB = 2048 logical pages), data the remaining 879.

### 7.4 What the kernel sees

* The H2FMI/FMI driver exposes an `IOFlashStorageDevice` with properties (`ioflash.c:358-376`): `#ce`, `#ce-blocks`, `#block-pages`, `#page-bytes`, `#spare-bytes`, `#bootloader-bytes`, `logical-page-size`, `boot-from-nand`, `valid-meta-per-logical-page` (10), `meta-per-logical-page` (12; 12 is the default if 0, `ioflash.c:378-381`), plus `vendor-type`, `device-readid`, `banks-per-ce` and `metadata-whitening` read by `nand.py:136-176`. Not all of these keys are checked individually in the sources; their values are consistent with the geometry in 3.3.
* The FTL (YAFTL) presents a linear space of 8 KiB logical pages; LwVM carves it into two slices (system, data); the kernel mounts them as the root filesystem and `/private/var` **(I)**.
* The partition scheme (`ndrG` table, section 8) is a separate, lower layer: it describes the raw-boot-page partitions and sits outside the FTL.

---

## 8. Boot (firmware) area, separate from the FTL

openiboot has **no** code that reads boot images from NAND on A4 (`images.c` handles NOR IMG2/IMG3 only; there is no `nor-spi` module in the A4 platform, `plat-a4/SConscript`). What is known comes from the Python tools and `ioflash`.

* **Raw boot pages:** reads with option `kIOFlashStorageOptionBootPageIO = 0x100` return `bootloader_bytes` = 1536 (0x600) bytes of a page (`ioflash.h:41`, `ioflash.c:88-101`, `nand.py:148, 197-203`). openiboot writes these as 3 x 512-byte sectors with a different ECC mode (`PAGE_SIZE = 0xF0`, `UNKREG15 = 0x20001`), PIO, no AES, no whitening (`h2fmi.c:661-728`).
* **Partition table `ndrG`** at page 0 of CE 0 (`nand.py:68-72`) or the first page of any CE found by scanning pages `0..pages_per_block-1` (`ioflash.c:246-275`). Layout (`IOFlashPartitionScheme.py:198-231`, `IOFlashPartitionScheme.h:47-72`; four-character codes are stored byte-reversed, i.e. the little-endian image of the multi-character constant):

| Offset | Size | Field |
|---|---|---|
| `0x000` | 4 | magic bytes `"ndrG"` (constant `'Grdn'`) |
| `0x004` | 4 | zero |
| `0x008` | 4 | major version (0) |
| `0x00C` | 4 | minor version: 6 (iOS 4 and 5), 9 (iOS 6) |
| `0x010` | 4 | generation |
| `0x014` | 2 | checksum (not verified by the tools, `IOFlashPartitionScheme.c:37`) |
| `0x016` | 10 | unknown |
| `0x020` | 60 x 8 | factory bad block table: `{ce u32, block u32}`; first entry carries counts |
| `0x224` | 44 | cemetery: u32 `0xDEADCAFE`, 6 pad, 32-byte bad-boot-block bitmap (bit `block * nCE + ce`), u16 Fletcher-16 of the first 42 bytes (`IOFlashPartitionScheme.c:39-48`) |
| `0x250` | 0x10C | spares: `"rAps"` (`'spAr'`), u16 count, 4 pad, up to 64 x u32 (`ce << 24 \| block`), u16 Fletcher-16 of the first `0x10A` bytes |
| `0x35C` | 0x4C | subs: `"sbus"` (`'subs'`), u16 count, 4 pad, up to 64 bytes (original `block * nCE + ce`), u16 checksum |
| `0x400` | 32 x 16 | partitions: `{name u32 (byte-reversed ASCII), start_block u32, num_blocks u32, flags u32}`, name `"enon"` ("none") skipped (`IOFlashPartitionScheme.py:259-269`) |

  Partition names found in the sources: `boot`, `plog`, `nvrm`, `firm` (`IOFlashPartitionScheme.py:325, 340, 384`); on flash these are `"toob"`, `"golp"`, `"mrvn"`, `"mrif"`. Flags: pool `0x8`, SLC `0x100`, full pages `0x200` (`IOFlashPartitionScheme.h:3-5`).
  Fletcher-16 (`IOFlashPartitionScheme.py:9-27`): `sum1 = sum2 = 0xFF`, process in runs of up to 20 bytes with a mod-255-style fold after each run, final double fold.
  Pool partitions: `num_blocks = start_block * num_blocks / nCE`, `start_block = running offset` (`IOFlashPartitionScheme.c:75-83`).
* **boot partition:** starts at block 0 of CE 0. Page 0 = partition table (0x600 B), page 1 = copy, LLB image data begins at byte `0xC00` of the partition, i.e. page 2, 0x600 bytes per page (`IOFlashPartitionScheme.py:214-216`, `nand.py:391-393`: `extract_img3s(boot[0xC00:])`).
* **firm partition:** holds an `IMG2` container (header fields `images_block`, `block_size`, `images_offset`, `images_length`) containing IMG3 images (`nand.py:386-390`); flag `UseFullPages` (`0x200`): pages are read through the normal path and accepted if meta byte 0 == `0x40 | partition_index` (`IOFlashPartitionScheme.py:372-378`, `IOFlashPartitionScheme.c:266-281`). **iBoot caveat (measured, 2026-11-21):** with `0x200` set on `firm`, iBoot 1219.62.16 reads that partition through a wrapper that passes a NULL meta pointer yet copies 12 meta bytes to it, overwriting the reset vector at VA 0 and causing a panic and watchdog loop. The builder therefore leaves `firm` flags at 0. iBoot copies each ndrG record into a runtime table and tests bit 9 of the flags word per partition.
* **plog:** effaceable storage lockers; 128 raw pages of 0x600 bytes per block starting in blocks 0 to 3 of the partition (`nand.py:352-363`); openiboot reads `page = pages_per_block + 16` of each CE with AES disabled and looks for `PLog.locker.locker_magic == 'kL'` at offset `0x40` (`h2fmi.c:2895-2910`, `h2fmi.h` (a4):182-188).
* **nvrm:** NVRAM, not parsed in the sources (`nand.py:422-427` is a TODO).
* The bootrom and LLB read path (how the S5L8930 bootrom finds LLB) is not in any source. If the emulator boots iBoot directly (not through the bootrom), the boot area is needed only if the kernel's IOFlashPartitionScheme refuses to attach without a valid `ndrG` table; a minimal table with `boot`, `plog`, `nvrm`, `firm` entries and zero spares/subs is the safest content **(I)**.
* How iBoot 1219.62.16 obtains the kernel: nothing in the sources. Normal boot for NAND-boot iOS devices loads `DeviceTree`, logos and the kernel from the `firm` partition IMG2/IMG3 images and the root filesystem (`/System/Library/Caches/com.apple.kernelcaches/kernelcache`, referenced by Python `nand.py:411`) **(I)**.

---

## 9. Builder summary for the recommended geometry

Inputs: rootfs image (system partition), optional data image, chip `0x7294D7EC` x 4. Outputs: `ce_0.bin` to `ce_3.bin` (format in section 4).

1. Per CE: chip ID header; physical page store keyed by row address.
2. Per CE: `DEVICEINFOBBT` at block 4151 page 1 (AES META, tweak = row), CE 0 also `NANDDRIVERSIGN` at block 4151 page 0.
3. Per CE: VFL context page (0x800 bytes + zero fill) at block 16, pages 0 to 7 (AES META, tweak = row); spare as in 5.4.
4. FTL layout as in 6.6; every page placed through the 5.3 mapping; user pages AES key 1 / LPN, others key 2 / row; metadata whitened per 2.1 if the signature flag says so.
5. LwVM header in LPN 0 (4096 bytes, rest zero), system image from the first chunk boundary, optional data image.
6. Optional: `ndrG` boot area at block 0 (raw boot page format, not AES, not whitened).

Cross-check procedure: parse the result with the Python tools (`nand.py` with `device_infos["nand"]` set to `{"#ce": 4, "#ce-blocks": 4152, "#block-pages": 128, "#page-bytes": 8192, "#spare-bytes": 436, "meta-per-logical-page": 12, "vendor-type": 0x100014, "banks-per-ce": 1, "device-readid": 0x7294D7EC, "metadata-whitening": ...}`; they need `NANDImageSplitCEs`) and confirm `YAFTL` opens without restore and `readLPN(0)` returns the LwVM header.

---

## 10. Open questions and risks

1. **Apple's own drivers.** All controller behaviour is from openiboot's polling driver derived from iOS 4.2.1 iBoot (`h2fmi.h` (a4):140). iBoot 1219.62.16 and the iOS 5.1.1 kernel driver may use interrupts (`+0x10` enables, IRQ `0x22/0x23`), descriptor features of CDMA, multi-page reads, and registers openiboot never touches. Expect to refine the model with traces from the real binaries.
2. **ftl_type and other unknown VFL context fields** (`ftl_type` `0x008`, `0x010`, `0x01A`, `0x01C`, `0x01E`, `0x020`, `0x6CA`, `0x6DE`, `0x7AA`, `0x7AC`). openiboot never validates them. Apple's driver might use `ftl_type` to choose an FTL; a real dump would settle it.
3. **FTL block range versus boot blocks.** Virtual block 0 maps to physical blocks 0 and 1; the sources give no offset. The recommendation (virtual blocks 0 to 15 left out of use with status `0`) is conservative but unverified against Apple's allocator and restore code.
4. **YAFTL derived constants.** `numIBlocks` (openiboot's formula likely mistranscribed), `totalPages`, `numCaches`, the statistics page contents and the `0x00010003` marker are inferred. If Apple's init recomputes and compares them with the stored values, mismatch could force a restore.
5. **Chip ID bytes 4 to 7** and which part Apple used for 16 GB iPhone 4 units. Only bytes 0 to 3 are checked by openiboot's tables; Apple's 5.1.1 table may check more.
6. **NANDDRIVERSIGN content** (bytes `31 31 30 43 06 00 01 00` is a guess within the constraints at `vfl.c:146-149`) and whether real A4 devices have whitening on. The builder should support both and the emulator test should try both.
7. **Special page header** bytes `0x10` to `0x33` and the metadata of special pages (`0xA5` marker seen only in a dump helper, `ioflash.c:217`). openiboot ignores both.
8. **Whether the A4 boot area is needed at all** when the emulator loads iBoot directly, and the raw boot-page read path (bootrom/LLB) which is absent from the sources. If needed, controller-level behaviour for `PAGE_SIZE = 0xF0` and 512-byte sectors must be modelled.
9. **Logical page size / block size** exposed to the kernel (4096 versus 8192) and the `logical-page-size` IORegistry value.
10. **LwVM details**: chunk entry encoding, partition type GUIDs (the GPT GUIDs `005346480000aa11aa1100306543ecac` for HFS+ and `00464d450000aa11aa1100306543ecac` for the data volume are present in `partition_tables.py:4-5` but not shown to be used by LwVM), guid and attribute values, whether the kernel checks `mediaSize` against the FTL size.
11. **Data partition**: page-level EMF encryption (`h2fmi.c:2068-2108`) and the effaceable storage lockers needed to unwrap it. A freshly booted iOS 5 expects an existing formatted data partition and valid effaceable storage; the sources do not say whether the kernel tolerates a blank `plog`/data partition. The builder may need to create a minimal data volume.
12. **Unmapped LPN read behaviour** in Apple's FTL (zeros versus untouched buffer); openiboot returns without writing the buffer (`yaftl.c:1912-1925`).
13. **Python vs openiboot disagreement** on which vendor types use mapping A or B (`vsvfl.py:60-63` vs `vsvfl.c:970-989`); irrelevant for 128-page blocks, relevant for Micron 256-page parts.
14. **openiboot defects that Apple's code will not share:** 4-byte special-page magic compare (`nand.c:138`), literal `numIBlocks` formula, constant `ivParameter` for multi-page AES reads (`h2fmi.c:1997` with `h2fmi.c:2152`), and the `wait_for_done` write-back address masking (`h2fmi.c:453`, harmless). Do not reproduce them in the emulator.
15. **AES filter bit semantics** (bit 16 encrypt versus decrypt) were inferred from two code paths that agree (`cdma.c:345-348` and `564-575`) but never exercised against real silicon here.
16. **Timing and R/B behaviour**: the model completes everything instantly; Apple code with real timeouts (10 ms for engine waits, 2 s for pages, `h2fmi.c:446, 1453`) will not time out, but code that expects a measurable delay between command and ready was not found.

---

## 11. Measured against iBoot 1219.62.16 (2026-11-21)

The image written by `tools/fourscore_tools` (vsvfl.py, yaftl.py, lwvm.py, rootfs.py) is accepted in stages, read from iBoot's own console:

1. Boot area only: `NAD format invalid ... boolSignatureFound false`.
2. Plus `NANDDRIVERSIGN` (`110C`, flags `0x00010006`), `DEVICEINFOBBT`, VFL context ring: `VSVFL Register`, `Metadata whitening is set in NAND signature`, `VFL_Open [OK]`. The AES keys 1 and 2 and the whitening table of sections 2.1 and 2.2 are correct for this iBoot.
3. VFL `ftl_type` (context offset 0x008) must be 2, else `Legacy FTL is not supported - init fail` (iBoot queries VFL selector 0x71 at 0x5ff2e0fa and compares with 2).
4. Plus the YAFTL layout of section 6.6 (control block 16, index block 19, user blocks from 20, clean slot): `YAFTL_Open` takes the fast path, no `CXT is not valid`. Virtual blocks 0 to 15 with status 0 draw one harmless `SetupFreeAndAllocd: Unknown block type: 0x0` line each.
5. Plus the LwVM header at LPN 0 (chunk 0 reserved, system from chunk 1, chunk map entries `(partition << 12) | index`, begin 0 and end = size per record) and the HFSX root filesystem: `HFSInitPartition`, then iBoot loads `/System/Library/Caches/com.apple.kernelcaches/kernelcache` and reports `Kernelcache image not valid` (the IMG3 is not personalized for the virtual ECID; the signature check is the next patch point).

So LwVM encoding guesses in section 7.2 are good enough for iBoot to find the system partition. The `firm` partition content has not been needed yet (no logo or device tree load seen before the kernelcache step).
