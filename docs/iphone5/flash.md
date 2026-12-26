# iPhone 5 flash format

How iOS 7.0.6 lays out the 16 GB package that the emulator models. Everything here was read from images that Apple's own
driver wrote inside the emulator, unless a line says otherwise. The code is `tools/fourscore_tools/ppnimg.py` (records,
boot pages, partition table) and `sftl.py` (VFL and FTL). The controller and the package commands are in `hardware.md`.

## How the reference images were made

1. A blank flash is attached to the RAM disk system from Stage 1.
2. A small guest program opens `IOFlashPartitionScheme` and calls method 0x636f7079 with no arguments, as a restore does. The
   kernel needs the boot argument `nand-enable-reformat=1`, and writes the partition table, the VFL, and an empty FTL.
   The boot argument alone does nothing on a blank flash, because there is no partition table yet to publish the FTL.
3. Two more guest programs write numbered blocks through `/dev/rdisk0`, 40 MB and 3.6 GB. The larger one makes the driver
   write a second context.

The programs and images are in `firmware/n42/`, which is not in git. `nand-part-log-level=5` makes the kernel print each
field of the partition table.

## Geometry

| Item | Value |
|---|---|
| Buses, CAUs per bus | 2, 2 |
| Banks | 4. Bank n is on bus `n & 1`, CAU `n >> 1` |
| Blocks per CAU | 1056 |
| Pages per block | 256 as MLC, 128 as SLC |
| Page | 16384 data bytes, 64 metadata bytes |
| Logical block (LBA) | 4096 data bytes, 16 metadata bytes, 4 per page |
| Exported | 3,906,250 LBAs, which is 16,000,000,000 bytes |

## Boot page and partition table

Block 0 on CAU 0 of both buses holds the table in pages 0 and 1. A boot page is 1536 raw bytes. The package takes bytes
1024 to 1039 of that stream as metadata, so in an image the table is split there: a table entry, not a tag, is what shows
up in the metadata.

| Offset | Content |
|---|---|
| 0x000 | `ndrG`, 0, major 1, minor 9, generation, 12 random bytes |
| 0x020 | Counts 30 and 59, then 59 pairs of chip enable and block where boot blocks may go |
| 0x200 | 0, 0, 1, 2, 2112, 256, 32, 64, 6 |
| 0x224 | Cemetery: gate 0xDEADCAFE, flags, 32 bytes of bad boot blocks, Fletcher-16 |
| 0x250 | `rAps`: count, then at +0xa up to 64 words `chip enable << 24 | CAU << 11 | block`, Fletcher-16 at +0x10a |
| 0x35C | `sbus`: count, flags 2, then at +0xa up to 64 bytes, each a spare's index plus 2, Fletcher-16 at +0x4a |
| 0x3A8 | Random bytes |
| 0x400 | 32 entries: name backwards, start, depth, flags |

The checksums are the same Fletcher-16 as on the iPhone 4. Partitions with flag 8 are pools: their start field is a width,
and their blocks are spares taken in the order of the substitution list.

| Partition | Kind | Blocks as (bank, block) |
|---|---|---|
| boot | slice | block 0 |
| plog | pool, 4 by 1 | (3,1052) (0,1052) (1,1052) (2,1051) |
| nvrm | pool, 2 by 3 | (3,1051) (1,1051) (3,1050), and (0,1051) (2,1050) (0,1050) |
| firm | pool, 2 by 1 | (1,1050) (2,1049) |
| fsys | slice from block 1 | the VFL |
| scfg, diag, fbbt | listed only | inside the VFL's special blocks |

On an empty nvrm the NVRAM driver first fills the pages up to its own first generation with copies of the partition table.

## VFL

Blocks 1055 and 1054 of every bank take turns as a log in SLC mode, and all banks hold the same pages. The first page of a
block must be a header, or the kernel does not search the block at all; it then finds the newest page by halving.

- Metadata: `0x20`, u16 section, u8 0, u32 complement of the log position, 8 zero bytes, then 0xff.
- Section 0 to 3: the usage of each block of that bank, 1056 u16.
- Section 0xffff: the header. 0xffffffff, exported LBAs, 0x100000, the superblock count twice (1048), the places of the log at
  0x100, and at 0x200 + 32 n the log position of usage table n.

| Usage | Meaning |
|---|---|
| 0 | belongs to its superblock |
| 0xb002 | boot block |
| 0xb003 | lent to the partition table (the spares) |
| 0xbff0 | reserved |
| 0xbff1 | VFL log |
| 0xc101, 0xc104, 0xc105 | special blocks |

A superblock is one block number across all banks whose usage is 0. Superblock 0 has none because of the boot block, and
superblock 1047 has only bank 3.

The special blocks repeat one page 128 times: the block's own copies as (bank, block) pairs, 1, the payload length, and the
payload at 0x80. Metadata is `30 00` and the type, for each LBA. 0xc101 is a signature with the format's version; the other two
are still empty (all 0xff).

## FTL

A virtual address is `superblock * 4096 + offset`. Offsets go page by page over the superblock's banks.

LBA metadata: u8 type, u8 flag, 48-bit weave, u32, u32. The weave is a counter that rises with every LBA written.

| Type | Content |
|---|---|
| 1 | user data: LBA, user sequence (the weave's upper bits, weave >> 16, when it was written) |
| 2 | the driver's own data. LBA 3906265 fills up a page on a cache flush |
| 0x1c | superblock summary |
| 0x1f | context |

A full superblock has 4092 LBAs of data and a 4 LBA summary: entries of weave offset, user sequence, LBA, and count, ended by
zeros. All four LBAs carry the same metadata: flag 8, the superblock's first weave, the number of weaves used, and
0xffff0004. LBA 0xffff0000 is padding, and 0xffff0001 a trim whose data lists runs of LBA and count (both from OrchardLinux,
not seen on 7.0.6 yet).

A context takes a superblock of its own. The flag byte names the section:

| Section | LBAs | Content |
|---|---|---|
| 1 | 4 | 1, own superblock, and the superblock count in the last word |
| 2 | 4 | 45 counters as id, length, words, and the superblock count in the last word |
| 3 | 4 | per superblock: u8 state, u8 summary flag, u16 valid LBAs, u16, u16 erases |
| 5 | 8 | per superblock: lowest, highest, and mean user sequence, and the number of summary entries |
| 6 | 4 | per superblock: u32 reads |
| 4 | 16 or more | the map |

States: 1 free, 3 closed, 4 or 5 open, 7 context, 8 not usable.

The map is a list of LBAs, each starting with its first logical block and 0xfffffff0, then up to 511 pairs of virtual address
and length, ended by 0xffffffff. Unmapped runs have address 0x7fffff and are at most 32768 long. Unused LBAs of the
map start with 0xffffffff twice.

**Mounting:** take the context with the highest weave, then apply every superblock written after it in weave order. A
superblock that was open when the context was written may have been closed since. Its later part counts too, and has to be read
from the LBA metadata, since one summary entry can cover both sides. The driver does not write a context when the phone halts,
and wrote one after about 100 superblocks, so replay is the normal case.

## Volumes

The exported disk carries the same LwVM header as the iPhone 4's, with a second copy in the last LBA of the first chunk. A
chunk is 16 MiB. `nand-build --device iphone5` gives the system volume the chunks it needs and the data volume all the others
but the last 8, which the kernel keeps free on the iPhone 4. With the stock system volume that is a data volume of
14,159,970,304 bytes on a disk of 16,000,000,000.

The kernel needs no patch: with `rd=disk0s1` and the same `root-matching` as on the iPhone 4 it mounts `disk0s1s1` read only,
and launchd mounts `disk0s1s2` at `/private/var`.

## Effaceable storage and the system keybag

The effaceable unit is the iPhone 4's (`effaceable.py`), stored as an SLC boot page. The driver scans pages 16 to 111 of the four
plog blocks and takes the newest generation; `nand-build` writes generation 1 to page 16 of each. The image carries the BAG1
locker only. The kernel adds the data volume's key locker (Dkey) itself on the first boot.

`/keybags/systembag.kb` has the iPhone 4's layout as well, with one difference: the keybag version is 4. From version 4 on
the SIGN hmac takes its key and message in their places (the check at 0x80bc918e), while up to version 3 AppleKeyStore
passes them swapped. A version 3 keybag signed the plain way fails with `kb_deserialize=e00002ce`. The device key comes from the
emulator's made-up uid key, 128 bits, selector 0, as on the iPhone 4.

## Differences from the leads

OrchardLinux describes iOS 8.4.1 media from an iPad mini. On 7.0.6 and this package:

- there are 1048 superblocks and not 1047, the last one with a single bank;
- a fresh superblock array uses state 1 for free, never 9;
- unmapped runs in the map are cut at 32768;
- a flushed page is filled up with LBA 3906265 and type 2, not with padding.
