/*
 * bare metal check that the softmmu tlbs tcg keeps per asid never hand out a
 * translation the guest has invalidated.  every process maps the same virtual
 * address (DATA_VA) to its own physical section whose first word is the
 * process number, so a load there shows which mapping the tlb used.  the
 * checks switch between more asids than the tlb set holds and invalidate
 * while the asid concerned is not running, which is when only a saved tlb
 * still has the entry.
 */
#include <stdint.h>

#define UART_DR ((volatile uint32_t *)0x09000000)

#define DATA_VA 0x20000100u
#define DATA_SECTION 0x20000000u
#define GLOBAL_VA 0x30000040u
#define GLOBAL_SECTION 0x30000000u
#define DATA_PHYS(k) (0x48000000u + (uint32_t)(k) * 0x100000u)

/* code for the dirty tracking check: executed at FN_VA, written through WR_VA */
#define FN_VA 0x10000200u
#define FN_SECTION 0x10000000u
#define WR_VA 0x11000200u
#define WR_SECTION 0x11000000u
#define CODE_PHYS 0x5f000000u

#define NPROC 24
#define NTABLE (NPROC + 1)

/* short descriptor sections: ap full access, domain 0 */
#define SECT 0x00002u
#define SECT_AP_RW (3u << 10)
#define SECT_NG (1u << 17)

void semihost_exit(int code) __attribute__((noreturn));

static uint32_t tables[NTABLE][4096] __attribute__((aligned(16384)));
static int failures;

static void put_char(char c)
{
    *UART_DR = (uint32_t)c;
}

static void put_str(const char *s)
{
    while (*s) {
        put_char(*s++);
    }
}

static void put_hex(uint32_t v)
{
    put_str("0x");
    for (int i = 28; i >= 0; i -= 4) {
        put_char("0123456789abcdef"[(v >> i) & 0xf]);
    }
}

void report_exception(void)
{
    put_str("FAIL unexpected exception\n");
}

static inline void isb(void)
{
    __asm__ volatile("isb" ::: "memory");
}

static inline void dsb(void)
{
    __asm__ volatile("dsb" ::: "memory");
}

static void set_ttbr0(uint32_t v)
{
    __asm__ volatile("mcr p15, 0, %0, c2, c0, 0" ::"r"(v) : "memory");
}

static void set_contextidr(uint32_t v)
{
    __asm__ volatile("mcr p15, 0, %0, c13, c0, 1" ::"r"(v) : "memory");
}

static void tlbiall(void)
{
    __asm__ volatile("mcr p15, 0, %0, c8, c7, 0" ::"r"(0) : "memory");
}

static void tlbimva(uint32_t va_asid)
{
    __asm__ volatile("mcr p15, 0, %0, c8, c7, 1" ::"r"(va_asid) : "memory");
}

static void tlbiasid(uint32_t asid)
{
    __asm__ volatile("mcr p15, 0, %0, c8, c7, 2" ::"r"(asid) : "memory");
}

static void tlbimvaa(uint32_t va)
{
    __asm__ volatile("mcr p15, 0, %0, c8, c7, 3" ::"r"(va) : "memory");
}

static void barrier(void)
{
    dsb();
    isb();
}

static void sync_icache(uint32_t addr)
{
    /* clean the line to the point of unification, then drop stale fetches */
    __asm__ volatile("mcr p15, 0, %0, c7, c11, 1" ::"r"(addr) : "memory");
    dsb();
    __asm__ volatile("mcr p15, 0, %0, c7, c5, 0" ::"r"(0) : "memory");
    __asm__ volatile("mcr p15, 0, %0, c7, c5, 6" ::"r"(0) : "memory");
    barrier();
}

/* the word a section starts its test data with, written through the identity map */
static void set_data(uint32_t section_phys, uint32_t value)
{
    *(volatile uint32_t *)(section_phys + (DATA_VA - DATA_SECTION)) = value;
    *(volatile uint32_t *)(section_phys + (GLOBAL_VA - GLOBAL_SECTION)) = value;
    dsb();
}

static void map(int table, uint32_t va_section, uint32_t phys, uint32_t flags)
{
    tables[table][va_section >> 20] = phys | SECT | SECT_AP_RW | flags;
    dsb();
}

/* the switch an os does: new table, then the asid, both under global kernel maps */
static void switch_to(int table, uint32_t asid)
{
    set_ttbr0((uint32_t)(uintptr_t)tables[table]);
    isb();
    set_contextidr(asid);
    isb();
}

static uint32_t load(uint32_t va)
{
    return *(volatile uint32_t *)va;
}

static void expect(const char *what, uint32_t got, uint32_t want)
{
    if (got != want) {
        put_str("FAIL ");
        put_str(what);
        put_str(" got ");
        put_hex(got);
        put_str(" want ");
        put_hex(want);
        put_char('\n');
        failures++;
    }
}

static void build_tables(void)
{
    for (int t = 0; t < NTABLE; t++) {
        for (uint32_t i = 0; i < 4096; i++) {
            tables[t][i] = 0;
        }
        /* flash, uart and all ram are identity mapped and global */
        tables[t][0x000] = 0x00000000u | SECT | SECT_AP_RW;
        tables[t][0x090] = 0x09000000u | SECT | SECT_AP_RW;
        for (uint32_t mb = 0x400; mb < 0x600; mb++) {
            tables[t][mb] = (mb << 20) | SECT | SECT_AP_RW;
        }
        /* a global (kernel style) page every table shares */
        tables[t][GLOBAL_SECTION >> 20] = DATA_PHYS(0) | SECT | SECT_AP_RW;
    }
    set_data(DATA_PHYS(0), 0);
    /* table k maps DATA_VA to section k, which holds k */
    for (int k = 1; k < NTABLE; k++) {
        set_data(DATA_PHYS(k), (uint32_t)k);
        map(k, DATA_SECTION, DATA_PHYS(k), SECT_NG);
    }
}

static void enable_mmu(void)
{
    uint32_t sctlr;

    __asm__ volatile("mcr p15, 0, %0, c2, c0, 2" ::"r"(0));          /* ttbcr: ttbr0 only */
    __asm__ volatile("mcr p15, 0, %0, c3, c0, 0" ::"r"(1));          /* domain 0 client */
    set_ttbr0((uint32_t)(uintptr_t)tables[0]);
    set_contextidr(0);
    tlbiall();
    barrier();
    __asm__ volatile("mrc p15, 0, %0, c1, c0, 0" : "=r"(sctlr));
    sctlr |= 1u;                                                      /* m */
    sctlr &= ~(1u << 13);                                             /* low vectors via vbar */
    __asm__ volatile("mcr p15, 0, %0, c1, c0, 0" ::"r"(sctlr) : "memory");
    isb();
}

/* two asids back and forth, then more asids than the set holds, so slots are reused */
static void check_round_robin(void)
{
    for (int round = 0; round < 4; round++) {
        for (int rep = 0; rep < 8; rep++) {
            for (int k = 1; k <= 2; k++) {
                switch_to(k, (uint32_t)k);
                expect("alternate", load(DATA_VA), (uint32_t)k);
            }
        }
        for (int k = 1; k <= 20; k++) {
            switch_to(k, (uint32_t)k);
            expect("round robin", load(DATA_VA), (uint32_t)k);
        }
        for (int k = 20; k >= 1; k--) {
            switch_to(k, (uint32_t)k);
            expect("reverse", load(DATA_VA), (uint32_t)k);
        }
    }
}

/* a page invalidated by mva and asid while that asid is saved */
static void check_tlbimva_saved(void)
{
    switch_to(3, 3);
    expect("mva warm", load(DATA_VA), 3);
    switch_to(4, 4);
    expect("mva other", load(DATA_VA), 4);
    map(3, DATA_SECTION, DATA_PHYS(21), SECT_NG);
    tlbimva(DATA_VA | 3);
    barrier();
    switch_to(3, 3);
    expect("mva remapped", load(DATA_VA), 21);
}

/* a global page invalidated for all asids while the asid that cached it is saved */
static void check_tlbimvaa_global(void)
{
    switch_to(5, 5);
    expect("global warm", load(GLOBAL_VA), 0);
    switch_to(6, 6);
    expect("global other", load(GLOBAL_VA), 0);
    for (int t = 0; t < NTABLE; t++) {
        map(t, GLOBAL_SECTION, DATA_PHYS(22), 0);
    }
    tlbimvaa(GLOBAL_VA);
    barrier();
    expect("global active", load(GLOBAL_VA), 22);
    switch_to(5, 5);
    expect("global saved", load(GLOBAL_VA), 22);
}

/* an asid invalidate (a full flush in qemu) and an invalidate all reach saved asids */
static void check_full_invalidates(void)
{
    switch_to(7, 7);
    expect("asid warm", load(DATA_VA), 7);
    switch_to(8, 8);
    map(7, DATA_SECTION, DATA_PHYS(23), SECT_NG);
    tlbiasid(7);
    barrier();
    switch_to(7, 7);
    expect("asid remapped", load(DATA_VA), 23);

    for (int k = 9; k <= 12; k++) {
        switch_to(k, (uint32_t)k);
        expect("all warm", load(DATA_VA), (uint32_t)k);
    }
    for (int k = 9; k <= 11; k++) {
        map(k, DATA_SECTION, DATA_PHYS(k + 4), SECT_NG);
    }
    tlbiall();
    barrier();
    for (int k = 9; k <= 11; k++) {
        switch_to(k, (uint32_t)k);
        expect("all remapped", load(DATA_VA), (uint32_t)(k + 4));
    }
}

/*
 * dirty tracking reaches saved tlbs: asid 2 caches a write mapping of a code
 * page before any translated code exists there, then asid 1 runs that code.
 * asid 2's next write through its saved entry must still be seen as a code
 * change, or asid 1 keeps running the old translation
 */
static void check_code_write_saved(void)
{
    volatile uint32_t *code = (volatile uint32_t *)(CODE_PHYS + (FN_VA - FN_SECTION));
    uint32_t (*fn)(void) = (uint32_t (*)(void))FN_VA;

    code[0] = 0xe3a00000u | 41;                                       /* mov r0, #41 */
    code[1] = 0xe12fff1eu;                                            /* bx lr */
    sync_icache((uint32_t)code);
    map(1, FN_SECTION, CODE_PHYS, SECT_NG);
    map(2, WR_SECTION, CODE_PHYS, SECT_NG);

    switch_to(2, 2);
    *(volatile uint32_t *)WR_VA = 0xe3a00000u | 41;
    dsb();
    switch_to(1, 1);
    sync_icache(FN_VA);
    expect("code first", fn(), 41);
    switch_to(2, 2);
    *(volatile uint32_t *)WR_VA = 0xe3a00000u | 42;
    sync_icache(WR_VA);
    switch_to(1, 1);
    sync_icache(FN_VA);
    expect("code written by a saved asid", fn(), 42);
}

/* the asid alone changing while the table stays reads the same data */
static void check_same_table_new_asid(void)
{
    switch_to(15, 15);
    expect("table warm", load(DATA_VA), 15);
    switch_to(15, 200);
    expect("table new asid", load(DATA_VA), 15);
    switch_to(15, 15);
    expect("table back", load(DATA_VA), 15);
}

/* puts every table back to its own section, with the invalidate hardware needs */
static void restore_tables(void)
{
    switch_to(0, 0);
    for (int k = 1; k < NTABLE; k++) {
        map(k, DATA_SECTION, DATA_PHYS(k), SECT_NG);
    }
    tlbiall();
    barrier();
}

int main(void)
{
    uint32_t id_pfr1, scr = 0;

    put_str("asid tlb test\n");
    build_tables();
    enable_mmu();

    /* report the security state so a run shows which contextidr path it hit */
    __asm__ volatile("mrc p15, 0, %0, c0, c1, 1" : "=r"(id_pfr1));
    if (id_pfr1 & 0xf0) {
        __asm__ volatile("mrc p15, 0, %0, c1, c1, 0" : "=r"(scr));
        put_str("security extensions, scr ");
        put_hex(scr);
        put_char('\n');
    } else {
        put_str("no security extensions\n");
    }

    check_round_robin();
    check_tlbimva_saved();
    check_tlbimvaa_global();
    check_full_invalidates();
    check_code_write_saved();
    check_same_table_new_asid();
    restore_tables();
    check_round_robin();

    if (failures) {
        put_str("FAIL\n");
        return 1;
    }
    put_str("PASS\n");
    return 0;
}
