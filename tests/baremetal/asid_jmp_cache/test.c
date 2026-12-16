/*
 * bare metal check that tcg's per asid jump caches never run code that is
 * stale for the asid in use.  every process maps the same virtual address
 * (FN_VA) to its own physical section holding "mov r0, #k; bx lr", so a
 * call there returns which mapping, and which code, actually ran.
 *
 * FN_VA sits in jump cache hash block 5 while this code runs from flash
 * pages 0 to 4 (blocks 0 to 4), so no kernel tb can evict a stale entry by
 * hash collision and hide a missed invalidation.
 */
#include <stdint.h>

#define UART_DR ((volatile uint32_t *)0x09000000)

#define FN_VA 0x10005100u
#define FN_SECTION 0x10000000u
#define FN_OFFSET (FN_VA - FN_SECTION)
#define CODE_PHYS(k) (0x50000000u + (uint32_t)(k) * 0x100000u)

#define NPROC 40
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

static void sync_icache(uint32_t addr)
{
    /* clean the line to the point of unification, then drop stale fetches */
    __asm__ volatile("mcr p15, 0, %0, c7, c11, 1" ::"r"(addr) : "memory");
    dsb();
    __asm__ volatile("mcr p15, 0, %0, c7, c5, 0" ::"r"(0) : "memory");
    __asm__ volatile("mcr p15, 0, %0, c7, c5, 6" ::"r"(0) : "memory");
    dsb();
    isb();
}

/* writes "mov r0, #value; bx lr" into a code section through its identity map */
static void write_fn(int section, uint32_t value)
{
    volatile uint32_t *p = (volatile uint32_t *)(CODE_PHYS(section) + FN_OFFSET);

    p[0] = 0xe3a00000u | (value & 0xff);
    p[1] = 0xe12fff1eu;
    sync_icache((uint32_t)p);
}

static void map_fn(int table, int section)
{
    tables[table][FN_SECTION >> 20] = CODE_PHYS(section) | SECT | SECT_AP_RW | SECT_NG;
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

static uint32_t call_fn(void)
{
    uint32_t (*fn)(void) = (uint32_t (*)(void))FN_VA;

    return fn();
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
    }
    /* table k maps FN_VA to section k, which returns k; table 0 maps nothing there */
    for (int k = 1; k < NTABLE; k++) {
        write_fn(k, (uint32_t)k);
        map_fn(k, k);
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
    dsb();
    isb();
    __asm__ volatile("mrc p15, 0, %0, c1, c0, 0" : "=r"(sctlr));
    sctlr |= 1u;                                                      /* m */
    sctlr &= ~(1u << 13);                                             /* low vectors via vbar */
    __asm__ volatile("mcr p15, 0, %0, c1, c0, 0" ::"r"(sctlr) : "memory");
    isb();
}

/* many asids, more than the jump cache keeps, each must see its own code */
static void check_round_robin(void)
{
    for (int round = 0; round < 4; round++) {
        for (int k = 1; k <= 2; k++) {
            for (int rep = 0; rep < 8; rep++) {
                switch_to(k, (uint32_t)k);
                expect("alternate", call_fn(), (uint32_t)k);
            }
        }
        for (int k = 1; k <= 24; k++) {
            switch_to(k, (uint32_t)k);
            expect("round robin", call_fn(), (uint32_t)k);
        }
        for (int k = 24; k >= 1; k--) {
            switch_to(k, (uint32_t)k);
            expect("reverse", call_fn(), (uint32_t)k);
        }
    }
}

/* a remap invalidated by mva while another asid runs must reach the cached asid */
static void check_tlbimva_inactive(void)
{
    switch_to(3, 3);
    expect("mva warm", call_fn(), 3);
    switch_to(4, 4);
    expect("mva other", call_fn(), 4);
    map_fn(3, 30);
    tlbimva(FN_VA | 3);
    dsb();
    isb();
    switch_to(3, 3);
    expect("mva remapped", call_fn(), 30);
}

/* the same with an asid invalidate, which is a full flush in qemu */
static void check_tlbiasid_inactive(void)
{
    switch_to(5, 5);
    expect("asid warm", call_fn(), 5);
    switch_to(6, 6);
    expect("asid other", call_fn(), 6);
    map_fn(5, 31);
    tlbiasid(5);
    dsb();
    isb();
    switch_to(5, 5);
    expect("asid remapped", call_fn(), 31);
    /* the active one at flush time must not keep stale code either */
    switch_to(6, 6);
    expect("asid other again", call_fn(), 6);
}

/* a full invalidate must reach every cached asid, not only the active one */
static void check_tlbiall_inactive(void)
{
    for (int k = 7; k <= 10; k++) {
        switch_to(k, (uint32_t)k);
        expect("all warm", call_fn(), (uint32_t)k);
    }
    for (int k = 7; k <= 9; k++) {
        map_fn(k, 32 + (k - 7));
    }
    tlbiall();
    dsb();
    isb();
    for (int k = 7; k <= 9; k++) {
        switch_to(k, (uint32_t)k);
        expect("all remapped", call_fn(), (uint32_t)(32 + (k - 7)));
    }
}

/* code rewritten in place while its asid is not running */
static void check_rewrite_inactive(void)
{
    switch_to(11, 11);
    expect("rewrite warm", call_fn(), 11);
    switch_to(12, 12);
    expect("rewrite other", call_fn(), 12);
    write_fn(11, 111);
    switch_to(11, 11);
    expect("rewritten", call_fn(), 111);
    write_fn(11, 11);
}

/* an asid handed to a new process after an asid invalidate, as on rollover */
static void check_asid_reuse(void)
{
    switch_to(13, 13);
    expect("reuse warm", call_fn(), 13);
    switch_to(14, 14);
    tlbiasid(13);
    dsb();
    isb();
    switch_to(35, 13);
    expect("reused asid", call_fn(), 35);
}

/* the asid alone changing while the table stays must still hit the same code */
static void check_same_table_new_asid(void)
{
    switch_to(15, 15);
    expect("table warm", call_fn(), 15);
    switch_to(15, 200);
    expect("table new asid", call_fn(), 15);
    switch_to(15, 15);
    expect("table back", call_fn(), 15);
}

/*
 * puts every table back to its own section; the asids whose mapping
 * changed need an invalidate first, as on hardware
 */
static void restore_tables(void)
{
    switch_to(0, 0);
    for (int k = 1; k < NTABLE; k++) {
        map_fn(k, k);
    }
    tlbiall();
    dsb();
    isb();
}

int main(void)
{
    uint32_t id_pfr1, scr = 0;

    put_str("asid jump cache test\n");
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
    check_tlbimva_inactive();
    check_tlbiasid_inactive();
    check_tlbiall_inactive();
    check_rewrite_inactive();
    check_asid_reuse();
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
