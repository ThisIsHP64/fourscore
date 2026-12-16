# Per ASID jump cache

iOS switches the address space id (CONTEXTIDR) hundreds of times a second.
QEMU's softmmu TLB is not tagged by ASID, so each switch has to flush it, and
upstream that flush also wiped the TB jump cache (the virtual pc to
translation block cache in front of the global `qht` lookup). Every switch
then refilled the jump cache through `helper_lookup_tb_ptr` and
`qht_lookup_custom`, about 20% of the vCPU thread in Subway Surfers.

## What changed

- `accel/tcg/tb-jmp-cache.h`: each vCPU owns a `CPUJumpCacheSet`, up to 16
  jump caches tagged by ASID with LRU eviction. `cpu->tb_jmp_cache` still
  points at the active one, so the lookup fast path is unchanged.
- `tcg_switch_jmp_cache` (translate-all.c) swaps the active member: O(1),
  no clearing unless the member is new or stale.
- `tlb_flush_asid_switch` (cputlb.c) flushes the softmmu TLB like
  `tlb_flush` but switches the jump cache instead of clearing it.
- `contextidr_write` (target/arm/helper.c) uses it on plain AArch32 PL1&0:
  no EL2, not v8, and with EL3 only for the secure bank while SCR.NS is
  clear (where the phone's kernel is expected to run; the `asid-switches`
  counter below shows whether it does). Anything else keeps the old flush.

The CPU property `asid-jmp-cache` (default on) turns it off at runtime, for
example `qom-set` on `/machine/unattached/device[0]`; `asid-switches` counts
the CONTEXTIDR writes that took the fast path.

## Invalidation rules

A jump cache entry stays valid for its own ASID exactly as long as a tagged
hardware TLB entry would, so every real invalidation reaches every member:

- Any full flush (`tcg_flush_jmp_cache`: TLBIALL, TLBIASID, DACR, SCR.NS,
  tb_flush, TB invalidation under CF_PCREL, reset) clears the active member
  now and bumps `flush_gen`; the others are cleared when next switched to.
  That keeps a full flush as cheap as before.
- Page flushes (TLBIMVA, TLBIMVAA) and single TB invalidations clear the
  matching entries in every member.
- `tcg_flush_jmp_cache` may run on any thread. It bumps the generation
  before reading the active pointer, and a switch publishes the new pointer
  before reading the generation, so one of the two always clears the member
  that becomes active.

## Test

`tests/baremetal/asid_jmp_cache` (run by `tests/tools/test_asid_jmp_cache.py`)
boots on the `virt` board from flash, once without security extensions and
once in secure SVC with EL3. Each process maps one virtual address to its own
`mov r0, #k; bx lr`, and the test checks round robin over 24 ASIDs (more than
the 16 kept), remaps under TLBIMVA, TLBIASID, and TLBIALL done while another
ASID runs, code rewritten while its ASID is inactive, and ASID reuse. The
called function sits in a jump cache hash block no test code uses, so a stale
entry cannot be evicted by a collision and hide a bug. Mutation checked: no
lazy clear on switch, page clear of the active member only, and no swap at
all each fail it.

## Softmmu TLBs per ASID

The softmmu TLB is untagged too, so every switch used to empty it: in Subway
Surfers that is 1,200 to 4,600 switches a second and about 220 refills after
each, around 21% of the guest CPU. `accel/tcg/cputlb.c` now keeps up to 8 TLBs
(`CPUTLBSet`), one per ASID, for the MMU indices the ASID tags.
`tlb_flush_asid_switch` takes those indices from the target. On ARM they are
PL1 and PL0 of the security state the switch is in: E3, E30_0 and E30_3_PAN
with an AArch32 EL3 (how the phone's kernel runs in secure SVC), else E10_1,
E10_0 and E10_1_PAN. The other indices are still flushed. The CPU property
`asid-tlb` (default on) turns it off.

- A switch saves the live descriptors of those indices in the outgoing slot
  and restores the incoming one, or starts empty, reusing the least recently
  used slot. A measured 99.5% of switches land on one of the last 8 ASIDs.
- Every invalidation reaches the saved slots: page and range flushes are
  applied to each (the locked helpers work on a descriptor pair), a full
  flush (TLBIALL, TLBIASID, memory map changes) marks them stale so they are
  flushed when restored, and `tlb_reset_dirty` walks them, so a write through
  a saved entry to a page that has translated code still invalidates it.
- Slot state is guarded by `tlb_c.lock`, since `tlb_reset_dirty` runs on
  other threads.

Session 87 kept only the global entries and walked the whole TLB on every
switch, which cost more than it saved; swapping descriptors is O(1).

**Measured** (in game, toggled every 15 s on one boot): TLB fill and flush
fell from 21.4% to 14.3% of guest CPU, JIT code went from 57-62% to 66%, and
frames rose about 8% (24.8 vs 23.0 a second, noisy). Emulator RSS 1.4 GB.

**Test:** `tests/baremetal/asid_tlb` (run by `tests/tools/test_asid_tlb.py`,
sharing the jump cache test's reset code and link script) loads through a
per ASID mapping on the `virt` board, with and without EL3 and with
`asid-tlb` on and off: round robin over 20 ASIDs, TLBIMVA and TLBIMVAA (a
global page) while the ASID concerned is saved, TLBIASID and TLBIALL, and a
code page written through a saved ASID's cached write entry after another
ASID translated it. Mutation checked: page flushes skipping saved slots, full
flushes not marking them stale, dirty resets skipping them, and a reused slot
not flushed each fail it.
