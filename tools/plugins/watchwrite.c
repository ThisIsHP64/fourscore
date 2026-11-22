/*
 * watchwrite: report the pc of guest stores that land in a virtual
 * address window. used to find which instruction writes through a null
 * pointer. usage: -plugin ./libwatchwrite.so,lo=0,hi=0x10,max=16
 * the window is [lo, hi) and max limits how many hits are printed.
 * with phys=on the window is matched against the physical address, which
 * catches every virtual alias of the same memory. with regs=on the core
 * registers are printed for each hit, which shows the caller through lr.
 * frames=<n> also walks up to n frames of the r7 frame pointer chain used by
 * iboot's thumb code and prints each return address, which shows the call chain.
 * tracelist=<file> loads one hex pc per line as extra trace points, for logging
 * every function entry of a firmware image without listing them on the command
 * line. trace points print only the pc unless regs=on.
 * trace=<pc> (repeatable) prints the registers each time that instruction
 * executes, which acts as a logging breakpoint.
 */
#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <qemu-plugin.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

static uint64_t win_lo;
static uint64_t win_hi = 0x10;
static unsigned int max_hits = 16;
static unsigned int hits;
static bool use_phys;
static bool dump_regs;
static GArray *reg_list;
static GHashTable *trace_set;
static unsigned int trace_hits;
static unsigned int max_frames;

/* print the general purpose registers of the vcpu that took the hit */
static void print_regs(void)
{
    GByteArray *buf = g_byte_array_new();
    uint32_t fp = 0;

    if (!reg_list) {
        reg_list = qemu_plugin_get_registers();
    }
    for (guint i = 0; i < reg_list->len; i++) {
        qemu_plugin_reg_descriptor *d =
            &g_array_index(reg_list, qemu_plugin_reg_descriptor, i);
        uint32_t v;

        /* only r0-r12, sp and lr matter for finding a caller */
        if (!(d->name[0] == 'r' || !g_strcmp0(d->name, "sp") ||
              !g_strcmp0(d->name, "lr"))) {
            continue;
        }
        g_byte_array_set_size(buf, 0);
        if (qemu_plugin_read_register(d->handle, buf) && buf->len == 4) {
            memcpy(&v, buf->data, 4);
            fprintf(stderr, "  %s=0x%08x", d->name, v);
            if (!g_strcmp0(d->name, "r7")) {
                fp = v;
            }
        }
    }
    fprintf(stderr, "\n");
    if (max_frames) {
        fprintf(stderr, "  frames:");
        for (unsigned int i = 0; i < max_frames && fp; i++) {
            uint32_t pair[2];

            g_byte_array_set_size(buf, 0);
            if (!qemu_plugin_read_memory_vaddr(fp, buf, 8) || buf->len != 8) {
                break;
            }
            memcpy(pair, buf->data, 8);
            fprintf(stderr, " 0x%08x", pair[1]);
            if (pair[0] <= fp) {
                break;
            }
            fp = pair[0];
        }
        fprintf(stderr, "\n");
    }
    g_byte_array_free(buf, TRUE);
}

/* the faulting pc is passed as userdata because the mem callback has no pc */
static void vcpu_mem(unsigned int vcpu_index, qemu_plugin_meminfo_t info,
                     uint64_t vaddr, void *udata)
{
    uint64_t pc = (uint64_t)(uintptr_t)udata;
    qemu_plugin_mem_value val;
    unsigned int size = 1u << qemu_plugin_mem_size_shift(info);
    uint64_t v = 0;

    uint64_t match = vaddr;

    if (use_phys) {
        struct qemu_plugin_hwaddr *hw = qemu_plugin_get_hwaddr(info, vaddr);

        /* device or unmapped accesses have no ram address to compare */
        if (!hw || qemu_plugin_hwaddr_is_io(hw)) {
            return;
        }
        match = qemu_plugin_hwaddr_phys_addr(hw);
    }
    if (match < win_lo || match >= win_hi) {
        return;
    }
    if (__atomic_fetch_add(&hits, 1, __ATOMIC_RELAXED) >= max_hits) {
        return;
    }

    val = qemu_plugin_mem_get_value(info);
    switch (val.type) {
    case QEMU_PLUGIN_MEM_VALUE_U8:
        v = val.data.u8;
        break;
    case QEMU_PLUGIN_MEM_VALUE_U16:
        v = val.data.u16;
        break;
    case QEMU_PLUGIN_MEM_VALUE_U32:
        v = val.data.u32;
        break;
    case QEMU_PLUGIN_MEM_VALUE_U64:
        v = val.data.u64;
        break;
    default:
        break;
    }
    fprintf(stderr, "watchwrite: pc=0x%08" PRIx64 " vaddr=0x%08" PRIx64
            " match=0x%08" PRIx64 " size=%u val=0x%" PRIx64 "\n",
            pc, vaddr, match, size, v);
    if (dump_regs) {
        print_regs();
    }
    fflush(stderr);
}

static void vcpu_trace_exec(unsigned int vcpu_index, void *udata)
{
    if (__atomic_fetch_add(&trace_hits, 1, __ATOMIC_RELAXED) >= max_hits) {
        return;
    }
    fprintf(stderr, "watchwrite: trace pc=0x%08" PRIx64 "\n",
            (uint64_t)(uintptr_t)udata);
    if (dump_regs) {
        print_regs();
    }
    fflush(stderr);
}

static void vcpu_tb_trans(struct qemu_plugin_tb *tb, void *udata)
{
    size_t n = qemu_plugin_tb_n_insns(tb);

    for (size_t i = 0; i < n; i++) {
        struct qemu_plugin_insn *insn = qemu_plugin_tb_get_insn(tb, i);
        void *pc = (void *)(uintptr_t)qemu_plugin_insn_vaddr(insn);

        if (trace_set && g_hash_table_contains(trace_set, pc)) {
            qemu_plugin_register_vcpu_insn_exec_cb(
                insn, vcpu_trace_exec,
                dump_regs ? QEMU_PLUGIN_CB_R_REGS : QEMU_PLUGIN_CB_NO_REGS, pc);
        }

        qemu_plugin_register_vcpu_mem_cb(insn, vcpu_mem,
                                         dump_regs ? QEMU_PLUGIN_CB_R_REGS
                                                   : QEMU_PLUGIN_CB_NO_REGS,
                                         QEMU_PLUGIN_MEM_W, pc);
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id,
                                           const qemu_info_t *info,
                                           int argc, char **argv)
{
    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) tok = g_strsplit(argv[i], "=", 2);

        if (!tok[0] || !tok[1]) {
            fprintf(stderr, "watchwrite: bad option %s\n", argv[i]);
            return -1;
        }
        if (g_strcmp0(tok[0], "lo") == 0) {
            win_lo = g_ascii_strtoull(tok[1], NULL, 0);
        } else if (g_strcmp0(tok[0], "hi") == 0) {
            win_hi = g_ascii_strtoull(tok[1], NULL, 0);
        } else if (g_strcmp0(tok[0], "phys") == 0) {
            if (!qemu_plugin_bool_parse(tok[0], tok[1], &use_phys)) {
                fprintf(stderr, "watchwrite: bad phys value %s\n", tok[1]);
                return -1;
            }
        } else if (g_strcmp0(tok[0], "regs") == 0) {
            if (!qemu_plugin_bool_parse(tok[0], tok[1], &dump_regs)) {
                fprintf(stderr, "watchwrite: bad regs value %s\n", tok[1]);
                return -1;
            }
        } else if (g_strcmp0(tok[0], "trace") == 0) {
            uint64_t t = g_ascii_strtoull(tok[1], NULL, 0);

            if (!trace_set) {
                trace_set = g_hash_table_new(g_direct_hash, g_direct_equal);
            }
            g_hash_table_add(trace_set, (gpointer)(uintptr_t)t);
        } else if (g_strcmp0(tok[0], "tracelist") == 0) {
            g_autofree char *text = NULL;
            g_auto(GStrv) lines = NULL;

            if (!g_file_get_contents(tok[1], &text, NULL, NULL)) {
                fprintf(stderr, "watchwrite: cannot read %s\n", tok[1]);
                return -1;
            }
            if (!trace_set) {
                trace_set = g_hash_table_new(g_direct_hash, g_direct_equal);
            }
            lines = g_strsplit(text, "\n", -1);
            for (int k = 0; lines[k]; k++) {
                uint64_t t = g_ascii_strtoull(lines[k], NULL, 16);

                if (t) {
                    g_hash_table_add(trace_set, (gpointer)(uintptr_t)t);
                }
            }
        } else if (g_strcmp0(tok[0], "frames") == 0) {
            max_frames = (unsigned int)g_ascii_strtoull(tok[1], NULL, 0);
        } else if (g_strcmp0(tok[0], "max") == 0) {
            max_hits = (unsigned int)g_ascii_strtoull(tok[1], NULL, 0);
        } else {
            fprintf(stderr, "watchwrite: unknown option %s\n", tok[0]);
            return -1;
        }
    }
    qemu_plugin_register_vcpu_tb_trans_cb(id, vcpu_tb_trans, NULL);
    return 0;
}
