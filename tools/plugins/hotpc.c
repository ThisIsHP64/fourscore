/*
 * hotpc: where one vcpu spends its guest instructions over a window of time,
 * without stopping the vm. every translated block adds its instruction count
 * to an inline per vcpu counter; a control thread polls a file, and writing
 * "start" to it snapshots the counters while "stop" writes the difference to
 * the report file and goes idle again, so boot and setup stay out of the
 * profile.
 *
 * usage: -plugin ./libhotpc.so,ctl=<file>,out=<file>[,cpu=0][,top=200]
 *
 * the report has the blocks with the most instructions in the window (pc,
 * instructions per execution, executions, instructions, translations) and
 * the totals of every 1 mb region of the address space, which separates the
 * kernel, the shared cache libraries and the app. a pc can belong to several
 * processes; blocks are keyed by pc and size only, which merges them.
 */
#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <qemu-plugin.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

typedef struct Block {
    uint64_t pc;
    uint64_t insns;
    uint64_t translations;
    struct qemu_plugin_scoreboard *count;  /* instructions executed, per vcpu */
    uint64_t base;                         /* the watched vcpu's count at "start" */
} Block;

typedef struct Delta {
    const Block *b;
    uint64_t insns;
} Delta;

static GMutex lock;
static GHashTable *blocks;
static char *ctl_path, *out_path;
static unsigned int watch_cpu;
static unsigned int top = 200;
static GThread *control;
static volatile bool quitting;
static bool running;

static guint block_hash(gconstpointer v)
{
    const Block *b = v;

    return (guint)(b->pc ^ (b->pc >> 32) ^ (b->insns << 24));
}

static gboolean block_equal(gconstpointer a, gconstpointer b)
{
    const Block *x = a, *y = b;

    return x->pc == y->pc && x->insns == y->insns;
}

static uint64_t block_now(const Block *b)
{
    return qemu_plugin_u64_get(qemu_plugin_scoreboard_u64(b->count), watch_cpu);
}

static void snapshot(void)
{
    GHashTableIter it;
    gpointer key;

    g_mutex_lock(&lock);
    g_hash_table_iter_init(&it, blocks);
    while (g_hash_table_iter_next(&it, &key, NULL)) {
        Block *b = key;

        b->base = block_now(b);
    }
    g_mutex_unlock(&lock);
}

static gint delta_cmp(gconstpointer a, gconstpointer b)
{
    const Delta *x = a, *y = b;

    return x->insns < y->insns ? 1 : (x->insns > y->insns ? -1 : 0);
}

static gint region_cmp(gconstpointer a, gconstpointer b, gpointer data)
{
    GHashTable *regions = data;
    uint64_t x = *(const uint64_t *)g_hash_table_lookup(regions, a);
    uint64_t y = *(const uint64_t *)g_hash_table_lookup(regions, b);

    return x < y ? 1 : (x > y ? -1 : 0);
}

static void report(void)
{
    GArray *deltas = g_array_new(false, false, sizeof(Delta));
    GHashTable *regions = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, g_free);
    GHashTableIter it;
    gpointer key;
    uint64_t total = 0;
    FILE *f;

    g_mutex_lock(&lock);
    g_hash_table_iter_init(&it, blocks);
    while (g_hash_table_iter_next(&it, &key, NULL)) {
        const Block *b = key;
        uint64_t now = block_now(b);
        Delta d = { .b = b, .insns = now >= b->base ? now - b->base : 0 };
        uint64_t region = b->pc >> 20;
        uint64_t *sum = g_hash_table_lookup(regions, &region);

        if (!d.insns) {
            continue;
        }
        g_array_append_val(deltas, d);
        total += d.insns;
        if (!sum) {
            uint64_t *k = g_new(uint64_t, 1);

            *k = region;
            sum = g_new0(uint64_t, 1);
            g_hash_table_insert(regions, k, sum);
        }
        *sum += d.insns;
    }
    g_array_sort(deltas, delta_cmp);
    f = fopen(out_path, "w");
    if (!f) {
        g_mutex_unlock(&lock);
        g_array_free(deltas, true);
        g_hash_table_destroy(regions);
        return;
    }
    fprintf(f, "vcpu %u: %" PRIu64 " guest instructions in %u blocks\n", watch_cpu, total, deltas->len);
    fprintf(f, "\nregions (1 mb)\n");
    {
        GList *keys = g_hash_table_get_keys(regions), *l;

        keys = g_list_sort_with_data(keys, region_cmp, regions);
        for (l = keys; l; l = l->next) {
            uint64_t r = *(uint64_t *)l->data, n = *(uint64_t *)g_hash_table_lookup(regions, l->data);

            if (n * 1000 < total) {
                break;
            }
            fprintf(f, "%08" PRIx64 " %6.2f%%\n", r << 20, 100.0 * n / total);
        }
        g_list_free(keys);
    }
    fprintf(f, "\nblocks: pc insns/exec execs insns %% translations\n");
    for (guint i = 0; i < deltas->len && i < top; i++) {
        const Delta *d = &g_array_index(deltas, Delta, i);

        fprintf(f, "%08" PRIx64 " %3" PRIu64 " %10" PRIu64 " %12" PRIu64 " %6.2f%% %" PRIu64 "\n", d->b->pc,
                d->b->insns, d->insns / d->b->insns, d->insns, 100.0 * d->insns / total, d->b->translations);
    }
    fclose(f);
    g_mutex_unlock(&lock);
    g_array_free(deltas, true);
    g_hash_table_destroy(regions);
}

/* polls the control file; the command is consumed by rewriting the file */
static gpointer control_loop(gpointer data G_GNUC_UNUSED)
{
    while (!quitting) {
        char cmd[16] = "";
        FILE *f = fopen(ctl_path, "r");

        if (f) {
            if (!fgets(cmd, sizeof(cmd), f)) {
                cmd[0] = 0;
            }
            fclose(f);
        }
        if (!strncmp(cmd, "start", 5) && !running) {
            snapshot();
            running = true;
            g_file_set_contents(ctl_path, "started\n", -1, NULL);
        } else if (!strncmp(cmd, "stop", 4) && running) {
            report();
            running = false;
            g_file_set_contents(ctl_path, "stopped\n", -1, NULL);
        }
        g_usleep(20000);
    }
    return NULL;
}

static void tb_trans(struct qemu_plugin_tb *tb, void *data G_GNUC_UNUSED)
{
    Block key = { .pc = qemu_plugin_tb_vaddr(tb), .insns = qemu_plugin_tb_n_insns(tb) };
    Block *b;

    g_mutex_lock(&lock);
    b = g_hash_table_lookup(blocks, &key);
    if (!b) {
        b = g_new0(Block, 1);
        *b = key;
        b->count = qemu_plugin_scoreboard_new(sizeof(uint64_t));
        g_hash_table_add(blocks, b);
    }
    b->translations++;
    g_mutex_unlock(&lock);
    qemu_plugin_register_vcpu_tb_exec_inline_per_vcpu(tb, QEMU_PLUGIN_INLINE_ADD_U64,
                                                      qemu_plugin_scoreboard_u64(b->count), b->insns);
}

static void plugin_exit(void *p G_GNUC_UNUSED)
{
    quitting = true;
    if (control) {
        g_thread_join(control);
    }
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(qemu_plugin_id_t id, const qemu_info_t *info G_GNUC_UNUSED, int argc,
                                           char **argv)
{
    for (int i = 0; i < argc; i++) {
        g_auto(GStrv) kv = g_strsplit(argv[i], "=", 2);

        if (!kv[0] || !kv[1]) {
            fprintf(stderr, "hotpc: bad option %s\n", argv[i]);
            return -1;
        }
        if (!strcmp(kv[0], "ctl")) {
            ctl_path = g_strdup(kv[1]);
        } else if (!strcmp(kv[0], "out")) {
            out_path = g_strdup(kv[1]);
        } else if (!strcmp(kv[0], "cpu")) {
            watch_cpu = (unsigned int)g_ascii_strtoull(kv[1], NULL, 0);
        } else if (!strcmp(kv[0], "top")) {
            top = (unsigned int)g_ascii_strtoull(kv[1], NULL, 0);
        } else {
            fprintf(stderr, "hotpc: unknown option %s\n", kv[0]);
            return -1;
        }
    }
    if (!ctl_path || !out_path) {
        fprintf(stderr, "hotpc: ctl= and out= are required\n");
        return -1;
    }
    blocks = g_hash_table_new(block_hash, block_equal);
    control = g_thread_new("hotpc", control_loop, NULL);
    qemu_plugin_register_vcpu_tb_trans_cb(id, tb_trans, NULL);
    qemu_plugin_register_atexit_cb(id, plugin_exit, NULL);
    return 0;
}
