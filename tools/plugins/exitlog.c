/*
 * exitlog: log every guest process exit from inside qemu, without the gdb
 * stub. the gdb based `fourscore-tools exits` stops the vm for each exit,
 * which changes boot timing enough to hide timing dependent crashes, so this
 * plugin does the same decoding in a callback on one instruction.
 *
 * usage: -plugin ./libexitlog.so[,exit1=0x8019ea4a][,kernproc=0x802f44e8]
 *        [,out=<file>][,stack=384]
 *
 * at exit1's p_lexit store r4 holds the proc and r6 the wait status. for a
 * signal death the current thread (tpidrprw) is the one that took the signal,
 * so its saved user state (thread +0x288) is the crash site; the plugin then
 * prints the user registers, the r7 frame chain and strings that the words
 * above the user sp point to (directly or through a constant cfstring).
 */
#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include <qemu-plugin.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

/* defaults match the 9b208 n90 kernelcache, see kernelps.py */
static uint64_t exit1_pc = 0x8019ea4a;
static uint64_t kernproc_addr = 0x802f44e8;
static unsigned int stack_words = 384;

enum {
    PROC_PID = 8,
    PROC_SCAN = 0x400,
    COMM_LEN = 17,
    THREAD_USER_STATE = 0x288,
    USER_STATE_WORDS = 20,
    MAX_FRAMES = 12,
    MIN_STRING_LEN = 8,
    STRING_READ = 96,
    MAX_STRINGS = 32,
    CFSTRING_PTR = 8,
};

static FILE *out;
static int name_off = -1;
static struct qemu_plugin_register *reg_r4, *reg_r6, *reg_tpidr_s, *reg_tpidr_ns;
static GMutex lock;
static gint64 start_us;

static bool read_mem(uint64_t addr, void *dst, size_t len)
{
    g_autoptr(GByteArray) buf = g_byte_array_new();

    if (!qemu_plugin_read_memory_vaddr(addr, buf, len) || buf->len != len) {
        return false;
    }
    memcpy(dst, buf->data, len);
    return true;
}

static uint32_t read_reg(struct qemu_plugin_register *reg)
{
    g_autoptr(GByteArray) buf = g_byte_array_new();
    uint32_t v = 0;

    if (reg && qemu_plugin_read_register(reg, buf) && buf->len >= 4) {
        memcpy(&v, buf->data, 4);
    }
    return v;
}

static bool read_u32(uint64_t addr, uint32_t *v)
{
    return read_mem(addr, v, 4);
}

/* reads a printable ascii run, retrying shorter when a long read crosses into an unmapped page */
static size_t read_text(uint64_t addr, char *dst, size_t cap)
{
    static const size_t sizes[] = { STRING_READ, 32, 16 };

    for (size_t s = 0; s < G_N_ELEMENTS(sizes); s++) {
        unsigned char raw[STRING_READ];
        size_t n = 0;

        if (!read_mem(addr, raw, sizes[s])) {
            continue;
        }
        while (n < sizes[s] && n + 1 < cap && raw[n] >= 32 && raw[n] < 127) {
            dst[n] = (char)raw[n];
            n++;
        }
        dst[n] = 0;
        return n;
    }
    dst[0] = 0;
    return 0;
}

static const unsigned int inline_offsets[] = { 9, 12 };

/* user pointers only: low pages and the kernel half are never user strings */
static size_t resolve_text(uint32_t word, char *dst, size_t cap)
{
    uint32_t cfptr;
    size_t n;

    if (word < 0x1000 || (word & 0x80000000u)) {
        return 0;
    }
    n = read_text(word, dst, cap);
    if (n < MIN_STRING_LEN && read_u32((uint64_t)word + CFSTRING_PTR, &cfptr) &&
        cfptr >= 0x1000 && !(cfptr & 0x80000000u)) {
        n = read_text(cfptr, dst, cap);
    }
    /*
     * a formatted message is a heap cfstring with its characters stored inline
     * after the isa and info words, behind a one byte (pascal) or four byte length
     */
    for (size_t k = 0; k < G_N_ELEMENTS(inline_offsets) && n < MIN_STRING_LEN; k++) {
        n = read_text((uint64_t)word + inline_offsets[k], dst, cap);
    }
    return n >= MIN_STRING_LEN ? n : 0;
}

static void print_stack_strings(uint32_t sp)
{
    g_autoptr(GPtrArray) seen = g_ptr_array_new_with_free_func(g_free);

    for (unsigned int i = 0; i < stack_words && seen->len < MAX_STRINGS; i++) {
        uint32_t word;
        char text[STRING_READ + 1];
        bool dup = false;

        if (!read_u32((uint64_t)sp + i * 4u, &word)) {
            break;
        }
        if (!resolve_text(word, text, sizeof(text))) {
            continue;
        }
        for (guint k = 0; k < seen->len; k++) {
            if (!strcmp(g_ptr_array_index(seen, k), text)) {
                dup = true;
                break;
            }
        }
        if (!dup) {
            g_ptr_array_add(seen, g_strdup(text));
            fprintf(out, "    str sp+0x%03x: %s\n", i * 4u, text);
        }
    }
}

static void print_user_state(uint32_t thread)
{
    static const char *const names[USER_STATE_WORDS] = {
        "r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10",
        "r11", "r12", "sp", "lr", "pc", "cpsr", "fsr", "far", "exc",
    };
    uint32_t ptr, w[USER_STATE_WORDS], fp;

    if (!thread || !read_u32((uint64_t)thread + THREAD_USER_STATE, &ptr) ||
        !read_mem(ptr, w, sizeof(w))) {
        fprintf(out, "    user state unreadable (thread 0x%08x)\n", thread);
        return;
    }
    fprintf(out, "   ");
    for (int i = 0; i < USER_STATE_WORDS; i++) {
        fprintf(out, " %s=%08x", names[i], w[i]);
    }
    fprintf(out, "\n    bt:");
    fp = w[7];
    for (int i = 0; i < MAX_FRAMES && fp && !(fp & 3); i++) {
        uint32_t pair[2];

        if (!read_mem(fp, pair, sizeof(pair))) {
            break;
        }
        fprintf(out, " %08x", pair[1]);
        /* the chain grows toward higher addresses, anything else is garbage */
        if (pair[0] <= fp) {
            break;
        }
        fp = pair[0];
    }
    fprintf(out, "\n");
    print_stack_strings(w[13]);
}

static const char *signal_name(unsigned int sig)
{
    static const char *const names[] = {
        NULL, "SIGHUP", "SIGINT", "SIGQUIT", "SIGILL", "SIGTRAP", "SIGABRT",
        "SIGEMT", "SIGFPE", "SIGKILL", "SIGBUS", "SIGSEGV", "SIGSYS",
        "SIGPIPE", "SIGALRM", "SIGTERM",
    };
    return sig < G_N_ELEMENTS(names) ? names[sig] : NULL;
}

/* p_comm moves between kernel builds, so it is found by the kernel_task name inside proc0 */
static bool learn_name_offset(void)
{
    uint32_t proc0;
    unsigned char blob[PROC_SCAN];

    if (!read_u32(kernproc_addr, &proc0) || !read_mem(proc0, blob, sizeof(blob))) {
        return false;
    }
    for (int i = 0; i + 12 <= PROC_SCAN; i++) {
        if (!memcmp(blob + i, "kernel_task", 12)) {
            name_off = i;
            return true;
        }
    }
    return false;
}

static void on_exit1(unsigned int vcpu_index G_GNUC_UNUSED, void *udata G_GNUC_UNUSED)
{
    uint32_t proc = read_reg(reg_r4);
    uint32_t status = read_reg(reg_r6);
    uint32_t pid = 0;
    char comm[COMM_LEN + 1] = "?";
    unsigned int sig = status & 0x7f;
    double t = (g_get_monotonic_time() - start_us) / 1e6;

    g_mutex_lock(&lock);
    if (name_off < 0) {
        learn_name_offset();
    }
    read_u32((uint64_t)proc + PROC_PID, &pid);
    if (name_off >= 0 && read_mem((uint64_t)proc + name_off, comm, COMM_LEN)) {
        comm[COMM_LEN] = 0;
    }
    fprintf(out, "%8.1fs exit pid %u %s ", t, pid, comm);
    if (sig) {
        const char *n = signal_name(sig);

        if (n) {
            fprintf(out, "%s%s\n", n, status & 0x80 ? " (core)" : "");
        } else {
            fprintf(out, "signal %u%s\n", sig, status & 0x80 ? " (core)" : "");
        }
        /* the secure banked copy holds xnu's current thread, the non secure one is the fallback */
        uint32_t thread = read_reg(reg_tpidr_s);
        print_user_state(thread ? thread : read_reg(reg_tpidr_ns));
    } else {
        fprintf(out, "exit %u\n", (status >> 8) & 0xff);
    }
    fflush(out);
    g_mutex_unlock(&lock);
}

static void vcpu_tb_trans(struct qemu_plugin_tb *tb, void *udata G_GNUC_UNUSED)
{
    size_t n = qemu_plugin_tb_n_insns(tb);

    for (size_t i = 0; i < n; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);

        if (qemu_plugin_insn_vaddr(insn) == exit1_pc) {
            qemu_plugin_register_vcpu_insn_exec_cb(insn, on_exit1,
                                                   QEMU_PLUGIN_CB_R_REGS, NULL);
        }
    }
}

/* register handles can only be looked up from a vcpu context */
static void vcpu_init(unsigned int vcpu_index G_GNUC_UNUSED, void *udata G_GNUC_UNUSED)
{
    g_autoptr(GArray) regs = qemu_plugin_get_registers();

    for (guint i = 0; i < regs->len; i++) {
        qemu_plugin_reg_descriptor *d = &g_array_index(regs, qemu_plugin_reg_descriptor, i);

        if (!g_strcmp0(d->name, "r4")) {
            reg_r4 = d->handle;
        } else if (!g_strcmp0(d->name, "r6")) {
            reg_r6 = d->handle;
        } else if (!g_strcmp0(d->name, "TPIDRPRW_S")) {
            reg_tpidr_s = d->handle;
        } else if (!g_strcmp0(d->name, "TPIDRPRW")) {
            reg_tpidr_ns = d->handle;
        }
    }
    if (!reg_r4 || !reg_r6 || (!reg_tpidr_s && !reg_tpidr_ns)) {
        fprintf(stderr, "exitlog: missing registers r4=%p r6=%p tpidrprw=%p/%p\n",
                (void *)reg_r4, (void *)reg_r6, (void *)reg_tpidr_s, (void *)reg_tpidr_ns);
    }
}

static void plugin_exit(void *udata G_GNUC_UNUSED)
{
    if (out && out != stderr) {
        fclose(out);
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                           const qemu_info_t *info G_GNUC_UNUSED,
                                           int argc, char **argv)
{
    const char *path = NULL;

    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) tok = g_strsplit(argv[i], "=", 2);

        if (!tok[0] || !tok[1]) {
            fprintf(stderr, "exitlog: bad option %s\n", argv[i]);
            return -1;
        }
        if (!g_strcmp0(tok[0], "exit1")) {
            exit1_pc = g_ascii_strtoull(tok[1], NULL, 0);
        } else if (!g_strcmp0(tok[0], "kernproc")) {
            kernproc_addr = g_ascii_strtoull(tok[1], NULL, 0);
        } else if (!g_strcmp0(tok[0], "stack")) {
            stack_words = (unsigned int)g_ascii_strtoull(tok[1], NULL, 0);
        } else if (!g_strcmp0(tok[0], "out")) {
            path = argv[i] + 4;
        } else {
            fprintf(stderr, "exitlog: unknown option %s\n", tok[0]);
            return -1;
        }
    }
    out = path ? fopen(path, "w") : stderr;
    if (!out) {
        fprintf(stderr, "exitlog: cannot open %s\n", path);
        return -1;
    }
    start_us = g_get_monotonic_time();
    qemu_plugin_register_vcpu_init_cb(id, vcpu_init, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, vcpu_tb_trans, NULL);
    qemu_plugin_register_atexit_cb(id, plugin_exit, NULL);
    return 0;
}
