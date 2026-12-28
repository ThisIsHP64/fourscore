/*
 * fslocate: gives the emulated phone the location the host chose.
 *
 * the phone has no gps, cell or real wi-fi to locate itself with, so this boot
 * job feeds locationd one fixed position through ios's own simulation service
 * (CLSimulationManager, the one xcode uses), which ios 5 and ios 7 both have. the host launcher puts the position
 * on the kernel command line as fs_location=LAT,LON; without it any earlier
 * simulation is stopped, so clearing the location on the host takes effect at
 * the next boot. locationd forgets the simulation when it restarts or when
 * location services is switched on (as setup assistant does on a new phone),
 * so the job stays alive and applies it again on either notification.
 */
#include "fslocate_sys.h"

#define BOOTARG_KEY "fs_location="
/* posted by locationd when it starts and when the location services switch changes */
static const char *const reapply_on[] = { "com.apple.locationd.started", "com.apple.locationd.status" };

static double g_lat;
static double g_lon;

static void say(const char *fmt, ...)
{
    char buf[256];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    if (n >= (int)sizeof buf) {
        n = sizeof buf - 1;
    }
    /* launchd revokes /dev/console late in boot, so a descriptor kept from start goes dead; reopen per line */
    int console = open("/dev/console", O_WRONLY);
    if (console >= 0) {
        write(console, buf, (size_t)n);
        close(console);
    }
}

static int valid(double lat, double lon)
{
    /* the comparisons are false for nan, so nan is rejected too */
    return lat >= -90.0 && lat <= 90.0 && lon >= -180.0 && lon <= 180.0;
}

/* finds fs_location=LAT,LON as a whole word of the command line; 1 when it is present and in range */
static int parse_bootargs(const char *args, double *lat, double *lon)
{
    const char *p = args;
    size_t keylen = strlen(BOOTARG_KEY);

    while ((p = strstr(p, BOOTARG_KEY)) != NULL) {
        if (p != args && p[-1] != ' ') {
            p += keylen;
            continue;
        }
        char *end;
        double a = strtod(p + keylen, &end);
        if (end == p + keylen || *end != ',') {
            return 0;
        }
        const char *second = end + 1;
        double b = strtod(second, &end);
        if (end == second || (*end != '\0' && *end != ' ')) {
            return 0;
        }
        if (!valid(a, b)) {
            return 0;
        }
        *lat = a;
        *lon = b;
        return 1;
    }
    return 0;
}

static id msg(id target, const char *selector)
{
    return ((id (*)(id, SEL))objc_msgSend)(target, sel_registerName(selector));
}

static id simulation_manager(void)
{
    id cls = objc_getClass("CLSimulationManager");
    if (cls == NULL) {
        say("fslocate: CLSimulationManager is missing from CoreLocation\n");
        return NULL;
    }
    return msg(msg(cls, "alloc"), "init");
}

static void apply(void)
{
    void *pool = objc_autoreleasePoolPush();
    id manager = simulation_manager();
    id cls = objc_getClass("CLLocation");

    if (manager != NULL && cls != NULL) {
        id location = ((id (*)(id, SEL, double, double))objc_msgSend)(
            msg(cls, "alloc"), sel_registerName("initWithLatitude:longitude:"), g_lat, g_lon);
        msg(manager, "stopLocationSimulation");
        msg(manager, "clearSimulatedLocations");
        ((void (*)(id, SEL, id))objc_msgSend)(manager, sel_registerName("appendSimulatedLocation:"), location);
        msg(manager, "startLocationSimulation");
        msg(location, "release");
        msg(manager, "release");
        say("fslocate: location set to %.6f, %.6f\n", g_lat, g_lon);
    }
    objc_autoreleasePoolPop(pool);
}

static void on_locationd_changed(CFNotificationCenterRef center, void *observer, CFStringRef name,
                                 const void *object, CFDictionaryRef info)
{
    (void)center;
    (void)observer;
    (void)name;
    (void)object;
    (void)info;
    apply();
}

int main(int argc, char **argv)
{
    (void)argc;
    (void)argv;
    char args[1024];
    size_t len = sizeof args - 1;

    if (sysctlbyname("kern.bootargs", args, &len, NULL, 0) != 0) {
        say("fslocate: cannot read the kernel command line\n");
        return 1;
    }
    args[len < sizeof args ? len : sizeof args - 1] = '\0';

    if (!parse_bootargs(args, &g_lat, &g_lon)) {
        void *pool = objc_autoreleasePoolPush();
        id manager = simulation_manager();
        if (manager != NULL) {
            msg(manager, "stopLocationSimulation");
            msg(manager, "clearSimulatedLocations");
            msg(manager, "release");
        }
        objc_autoreleasePoolPop(pool);
        say("fslocate: no location chosen, simulation stopped\n");
        return 0;
    }

    for (size_t i = 0; i < sizeof reapply_on / sizeof reapply_on[0]; i++) {
        CFNotificationCenterAddObserver(CFNotificationCenterGetDarwinNotifyCenter(), NULL, on_locationd_changed,
                                        CFStringCreateWithCString(NULL, reapply_on[i], kCFStringEncodingUTF8),
                                        NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
    }
    apply();
    CFRunLoopRun();
    return 0;
}
