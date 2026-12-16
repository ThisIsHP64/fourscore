/*
 * minimal declarations for fslocate. there is no ios sdk on the host, so the few
 * libSystem, objc and corefoundation symbols it uses are declared here with the
 * ios 5 armv7 abi (32 bit long and pointers).
 */
#ifndef FSLOCATE_SYS_H
#define FSLOCATE_SYS_H

typedef unsigned int size_t;
typedef int ssize_t;
typedef __builtin_va_list va_list;
#define va_start(ap, last) __builtin_va_start(ap, last)
#define va_end(ap) __builtin_va_end(ap)
#define NULL ((void *)0)

#define O_WRONLY 0x0001

int open(const char *path, int flags, ...);
ssize_t write(int fd, const void *buf, size_t n);
int close(int fd);
int vsnprintf(char *buf, size_t n, const char *fmt, va_list ap);
size_t strlen(const char *s);
char *strstr(const char *s, const char *needle);
double strtod(const char *s, char **end);
int sysctlbyname(const char *name, void *old, size_t *oldlen, void *new_value, size_t newlen);
void exit(int status) __attribute__((noreturn));
void _exit(int status) __attribute__((noreturn));

/* objc runtime: messages are sent through objc_msgSend cast to the exact signature */
typedef struct objc_object *id;
typedef struct objc_selector *SEL;
id objc_getClass(const char *name);
SEL sel_registerName(const char *name);
void objc_msgSend(void);
void *objc_autoreleasePoolPush(void);
void objc_autoreleasePoolPop(void *pool);

/* corefoundation: darwin notifications delivered on the main run loop */
typedef const struct __CFString *CFStringRef;
typedef const struct __CFAllocator *CFAllocatorRef;
typedef const struct __CFDictionary *CFDictionaryRef;
typedef struct __CFNotificationCenter *CFNotificationCenterRef;
typedef unsigned int CFStringEncoding;
typedef long CFIndex;
#define kCFStringEncodingUTF8 0x08000100u
#define CFNotificationSuspensionBehaviorDeliverImmediately 4
typedef void (*CFNotificationCallback)(CFNotificationCenterRef center, void *observer, CFStringRef name,
                                       const void *object, CFDictionaryRef info);
CFStringRef CFStringCreateWithCString(CFAllocatorRef alloc, const char *s, CFStringEncoding encoding);
CFNotificationCenterRef CFNotificationCenterGetDarwinNotifyCenter(void);
void CFNotificationCenterAddObserver(CFNotificationCenterRef center, const void *observer,
                                     CFNotificationCallback callback, CFStringRef name, const void *object,
                                     CFIndex suspension);
void CFRunLoopRun(void);

#endif
