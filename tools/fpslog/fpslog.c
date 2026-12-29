/*
 * fpslog: a mobilesubstrate tweak that counts the frames an opengl es app
 * shows, by wrapping -[EAGLContext presentRenderbuffer:]. once a second it
 * updates a small counter in the top left corner of the screen (frames per
 * second and the worst frame time) and appends a line to tmp/fpslog.txt in
 * the app's home folder:
 *
 *     seconds  fps  average ms  worst ms
 *
 * worst ms is the longest gap between two frames in that second, so stutter
 * shows even when the average looks fine. a gap over a second (a paused or
 * backgrounded app) starts a new window rather than dragging the rate down.
 * the counter is a uikit window above the app rather than gl drawing, so the
 * game's own gl state is never touched.
 * built freestanding (no ios sdk on the host), so the few symbols it needs are
 * declared here with the ios 5 armv7 abi.
 */
typedef unsigned int size_t;
typedef int ssize_t;
typedef unsigned int uint32_t;
typedef unsigned long long uint64_t;
typedef signed char BOOL;
typedef unsigned int NSUInteger;

#define O_WRONLY 0x0001
#define O_APPEND 0x0008
#define O_CREAT 0x0200

int open(const char *path, int flags, ...);
ssize_t write(int fd, const void *buf, size_t n);
int snprintf(char *buf, size_t n, const char *fmt, ...);
void *malloc(size_t n);
void free(void *p);
char *getenv(const char *name);
const char *getprogname(void);
long time(long *t);

struct tm {
    int tm_sec, tm_min, tm_hour, tm_mday, tm_mon, tm_year, tm_wday, tm_yday, tm_isdst;
    long tm_gmtoff;
    char *tm_zone;
};
struct tm *localtime_r(const long *t, struct tm *out);
size_t strftime(char *buf, size_t n, const char *fmt, const struct tm *tm);

struct mach_timebase_info {
    uint32_t numer, denom;
};
int mach_timebase_info(struct mach_timebase_info *info);
uint64_t mach_absolute_time(void);

typedef struct objc_object *id;
typedef struct objc_selector *SEL;
typedef struct objc_class *Class;
typedef struct objc_method *Method;
typedef void (*IMP)(void);
Class objc_getClass(const char *name);
SEL sel_registerName(const char *name);
Method class_getInstanceMethod(Class cls, SEL sel);
IMP method_setImplementation(Method m, IMP imp);
void objc_msgSend(void);
void *objc_autoreleasePoolPush(void);
void objc_autoreleasePoolPop(void *pool);

/* libdispatch: the counter is changed on the main thread, which uikit requires */
struct dispatch_queue_s;
extern struct dispatch_queue_s _dispatch_main_q;
void dispatch_async_f(struct dispatch_queue_s *queue, void *context, void (*work)(void *));

typedef struct {
    float x, y, width, height;
} CGRect;

/* objc_msgSend cast to each exact signature used (floats are cgfloat on 32 bit) */
typedef id (*msg_id)(id, SEL);
typedef id (*msg_id_rect)(id, SEL, CGRect);
typedef id (*msg_id_float)(id, SEL, float);
typedef id (*msg_id_float2)(id, SEL, float, float);
typedef id (*msg_id_cstr)(id, SEL, const char *);
typedef void (*msg_void_id)(id, SEL, id);
typedef void (*msg_void_float)(id, SEL, float);
typedef void (*msg_void_bool)(id, SEL, BOOL);
typedef void (*msg_void_int)(id, SEL, int);

#define MSG(type) ((type)objc_msgSend)
#define CLS(name) ((id)objc_getClass(name))
#define SELN(name) sel_registerName(name)

/* above the status bar (1000) and alerts (1996), so the counter stays visible */
#define COUNTER_LEVEL 2100.0f
#define UITEXT_ALIGN_CENTER 1

typedef BOOL (*present_fn)(id self, SEL cmd, NSUInteger target);

static present_fn real_present;
static struct mach_timebase_info timebase;
static int log_fd = -1;
static int log_failed;
static uint64_t log_start, window_start, last_frame, worst_gap;
static uint32_t window_frames;

static uint64_t to_ns(uint64_t ticks)
{
    return ticks * timebase.numer / timebase.denom;
}

static void put(const char *line, int n)
{
    if (n > 0 && log_fd >= 0) {
        write(log_fd, line, (size_t)n);
    }
}

/* opened on the first frame, so only processes that draw with gl get a log */
static int open_log(void)
{
    char path[1024], stamp[32], line[256];
    const char *home = getenv("HOME");
    struct tm tm;
    long now = time(0);

    if (log_fd >= 0 || log_failed) {
        return log_fd >= 0;
    }
    if (!home || snprintf(path, sizeof(path), "%s/tmp/fpslog.txt", home) >= (int)sizeof(path) ||
        (log_fd = open(path, O_WRONLY | O_APPEND | O_CREAT, 0644)) < 0) {
        log_failed = 1;
        return 0;
    }
    localtime_r(&now, &tm);
    strftime(stamp, sizeof(stamp), "%Y-%m-%d %H:%M:%S", &tm);
    put(line, snprintf(line, sizeof(line), "# %s started %s\n# seconds fps avg_ms worst_ms\n",
                       getprogname(), stamp));
    return 1;
}

static id counter_label;
static int counter_failed;

/* builds the counter window on first use; runs on the main thread */
static int make_counter(void)
{
    CGRect frame = { 4.0f, 4.0f, 112.0f, 18.0f };
    CGRect inside = { 0.0f, 0.0f, frame.width, frame.height };
    id window, label;

    if (counter_label || counter_failed) {
        return counter_label != 0;
    }
    if (!CLS("UIWindow") || !CLS("UILabel") || !CLS("NSString")) {
        counter_failed = 1;
        return 0;
    }
    window = MSG(msg_id)(CLS("UIWindow"), SELN("alloc"));
    window = MSG(msg_id_rect)(window, SELN("initWithFrame:"), frame);
    MSG(msg_void_float)(window, SELN("setWindowLevel:"), COUNTER_LEVEL);
    MSG(msg_void_bool)(window, SELN("setUserInteractionEnabled:"), 0);
    MSG(msg_void_id)(window, SELN("setBackgroundColor:"), MSG(msg_id)(CLS("UIColor"), SELN("clearColor")));

    label = MSG(msg_id)(CLS("UILabel"), SELN("alloc"));
    label = MSG(msg_id_rect)(label, SELN("initWithFrame:"), inside);
    MSG(msg_void_id)(label, SELN("setBackgroundColor:"),
                     MSG(msg_id_float2)(CLS("UIColor"), SELN("colorWithWhite:alpha:"), 0.0f, 0.6f));
    MSG(msg_void_id)(label, SELN("setTextColor:"), MSG(msg_id)(CLS("UIColor"), SELN("greenColor")));
    MSG(msg_void_id)(label, SELN("setFont:"), MSG(msg_id_float)(CLS("UIFont"), SELN("boldSystemFontOfSize:"), 12.0f));
    MSG(msg_void_int)(label, SELN("setTextAlignment:"), UITEXT_ALIGN_CENTER);
    MSG(msg_void_id)(window, SELN("addSubview:"), label);
    /* shown without becoming the key window, so the app keeps its input and focus */
    MSG(msg_void_bool)(window, SELN("setHidden:"), 0);
    counter_label = label;
    return 1;
}

/* main queue work: context is a malloc'd string, freed here */
static void show_counter(void *context)
{
    void *pool = objc_autoreleasePoolPush();

    if (make_counter()) {
        MSG(msg_void_id)(counter_label, SELN("setText:"),
                         MSG(msg_id_cstr)(CLS("NSString"), SELN("stringWithUTF8String:"), (const char *)context));
    }
    objc_autoreleasePoolPop(pool);
    free(context);
}

static void post_counter(uint32_t fps10, uint32_t worst100)
{
    char *text = malloc(32);

    if (!text) {
        return;
    }
    snprintf(text, 32, "%u.%u fps  %u ms", fps10 / 10, fps10 % 10, (worst100 + 50) / 100);
    dispatch_async_f(&_dispatch_main_q, text, show_counter);
}

static void count_frame(void)
{
    uint64_t now = mach_absolute_time();
    uint64_t gap = last_frame ? to_ns(now - last_frame) : 0;
    char line[128];

    last_frame = now;
    open_log();
    if (!window_start || gap >= 1000000000ull) {
        /* first frame, or the app was paused: the window starts here */
        if (!log_start) {
            log_start = now;
        }
        window_start = now;
        window_frames = 0;
        worst_gap = 0;
        return;
    }
    window_frames++;
    if (gap > worst_gap) {
        worst_gap = gap;
    }

    uint64_t span = to_ns(now - window_start);
    if (span >= 1000000000ull) {
        /* tenths and hundredths in integers, so no float formatting is needed */
        uint32_t fps10 = (uint32_t)((uint64_t)window_frames * 10000000000ull / span);
        uint32_t avg100 = (uint32_t)(span / 10000ull / window_frames);
        uint32_t worst100 = (uint32_t)(worst_gap / 10000ull);
        uint32_t secs = (uint32_t)(to_ns(now - log_start) / 1000000000ull);

        post_counter(fps10, worst100);
        put(line, snprintf(line, sizeof(line), "%u %u.%u %u.%02u %u.%02u\n", secs, fps10 / 10,
                           fps10 % 10, avg100 / 100, avg100 % 100, worst100 / 100,
                           worst100 % 100));
        window_start = now;
        window_frames = 0;
        worst_gap = 0;
    }
}

static BOOL hooked_present(id self, SEL cmd, NSUInteger target)
{
    BOOL shown = real_present(self, cmd, target);

    if (shown) {
        count_frame();
    }
    return shown;
}

__attribute__((constructor)) static void fpslog_init(void)
{
    Class eagl = objc_getClass("EAGLContext");
    Method present;

    if (!eagl) {
        return;
    }
    present = class_getInstanceMethod(eagl, sel_registerName("presentRenderbuffer:"));
    if (!present) {
        return;
    }
    mach_timebase_info(&timebase);
    real_present = (present_fn)method_setImplementation(present, (IMP)hooked_present);
}
