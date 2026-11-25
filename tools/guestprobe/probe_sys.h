/*
 * minimal declarations for the guest probe. there is no ios sdk on the host,
 * so the few libSystem, objc and gles symbols the probe uses are declared here
 * with the ios 5 armv7 abi (32 bit long and pointers, unsigned NSUInteger).
 */
#ifndef PROBE_SYS_H
#define PROBE_SYS_H

typedef unsigned int size_t;
typedef int ssize_t;
typedef __builtin_va_list va_list;
#define va_start(ap, last) __builtin_va_start(ap, last)
#define va_end(ap) __builtin_va_end(ap)

#define O_WRONLY 0x0001
#define O_APPEND 0x0008
#define O_CREAT 0x0200

int open(const char *path, int flags, ...);
ssize_t write(int fd, const void *buf, size_t n);
int close(int fd);
int fsync(int fd);
int vsnprintf(char *buf, size_t n, const char *fmt, va_list ap);
size_t strlen(const char *s);
int strcmp(const char *a, const char *b);
void *memset(void *p, int c, size_t n);
int usleep(unsigned int usec);
int getpid(void);
void exit(int status) __attribute__((noreturn));

/* objc runtime: messages are sent through objc_msgSend cast to the exact signature */
typedef struct objc_object *id;
typedef struct objc_selector *SEL;
typedef unsigned int NSUInteger;
typedef signed char BOOL;
id objc_getClass(const char *name);
SEL sel_registerName(const char *name);
void objc_msgSend(void);
void *objc_autoreleasePoolPush(void);
void objc_autoreleasePoolPop(void *pool);

/* opengl es 2.0 plus the apple multisample extension */
typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef float GLfloat;
typedef unsigned char GLboolean;
typedef unsigned int GLbitfield;
typedef char GLchar;

#define GL_DEPTH_BUFFER_BIT 0x0100
#define GL_STENCIL_BUFFER_BIT 0x0400
#define GL_COLOR_BUFFER_BIT 0x4000
#define GL_TRIANGLES 0x0004
#define GL_TRIANGLE_STRIP 0x0005
#define GL_LESS 0x0201
#define GL_LEQUAL 0x0203
#define GL_ALWAYS 0x0207
#define GL_SRC_ALPHA 0x0302
#define GL_ONE_MINUS_SRC_ALPHA 0x0303
#define GL_DEPTH_TEST 0x0B71
#define GL_BLEND 0x0BE2
#define GL_TEXTURE_2D 0x0DE1
#define GL_UNSIGNED_BYTE 0x1401
#define GL_FLOAT 0x1406
#define GL_RGBA 0x1908
#define GL_NEAREST 0x2600
#define GL_LINEAR 0x2601
#define GL_TEXTURE_MAG_FILTER 0x2800
#define GL_TEXTURE_MIN_FILTER 0x2801
#define GL_TEXTURE_WRAP_S 0x2802
#define GL_TEXTURE_WRAP_T 0x2803
#define GL_CLAMP_TO_EDGE 0x812F
#define GL_POLYGON_OFFSET_FILL 0x8037
#define GL_RGBA8_OES 0x8058
#define GL_DEPTH_COMPONENT16 0x81A5
#define GL_TEXTURE0 0x84C0
#define GL_DEPTH24_STENCIL8_OES 0x88F0
#define GL_FRAGMENT_SHADER 0x8B30
#define GL_VERTEX_SHADER 0x8B31
#define GL_COMPILE_STATUS 0x8B81
#define GL_LINK_STATUS 0x8B82
#define GL_READ_FRAMEBUFFER_APPLE 0x8CA8
#define GL_DRAW_FRAMEBUFFER_APPLE 0x8CA9
#define GL_FRAMEBUFFER_COMPLETE 0x8CD5
#define GL_COLOR_ATTACHMENT0 0x8CE0
#define GL_DEPTH_ATTACHMENT 0x8D00
#define GL_STENCIL_ATTACHMENT 0x8D20
#define GL_FRAMEBUFFER 0x8D40
#define GL_RENDERBUFFER 0x8D41

GLenum glGetError(void);
void glViewport(GLint x, GLint y, GLsizei w, GLsizei h);
void glClearColor(GLfloat r, GLfloat g, GLfloat b, GLfloat a);
void glClearDepthf(GLfloat d);
void glClear(GLbitfield mask);
void glEnable(GLenum cap);
void glDisable(GLenum cap);
void glDepthFunc(GLenum func);
void glBlendFunc(GLenum s, GLenum d);
void glPolygonOffset(GLfloat factor, GLfloat units);
void glFlush(void);
void glFinish(void);
void glGenFramebuffers(GLsizei n, GLuint *ids);
void glBindFramebuffer(GLenum target, GLuint id);
void glGenRenderbuffers(GLsizei n, GLuint *ids);
void glBindRenderbuffer(GLenum target, GLuint id);
void glRenderbufferStorage(GLenum target, GLenum fmt, GLsizei w, GLsizei h);
void glFramebufferRenderbuffer(GLenum target, GLenum att, GLenum rbtarget, GLuint rb);
void glFramebufferTexture2D(GLenum target, GLenum att, GLenum textarget, GLuint tex, GLint level);
GLenum glCheckFramebufferStatus(GLenum target);
void glGenTextures(GLsizei n, GLuint *ids);
void glBindTexture(GLenum target, GLuint id);
void glActiveTexture(GLenum unit);
void glTexParameteri(GLenum target, GLenum pname, GLint v);
void glTexImage2D(GLenum target, GLint level, GLint ifmt, GLsizei w, GLsizei h, GLint border, GLenum fmt,
                  GLenum type, const void *pixels);
void glCopyTexImage2D(GLenum target, GLint level, GLenum ifmt, GLint x, GLint y, GLsizei w, GLsizei h,
                      GLint border);
void glCopyTexSubImage2D(GLenum target, GLint level, GLint xo, GLint yo, GLint x, GLint y, GLsizei w,
                         GLsizei h);
void glReadPixels(GLint x, GLint y, GLsizei w, GLsizei h, GLenum fmt, GLenum type, void *pixels);
GLuint glCreateShader(GLenum type);
void glShaderSource(GLuint sh, GLsizei n, const GLchar *const *src, const GLint *len);
void glCompileShader(GLuint sh);
void glGetShaderiv(GLuint sh, GLenum pname, GLint *v);
void glGetShaderInfoLog(GLuint sh, GLsizei n, GLsizei *len, GLchar *log);
GLuint glCreateProgram(void);
void glAttachShader(GLuint prog, GLuint sh);
void glBindAttribLocation(GLuint prog, GLuint index, const GLchar *name);
void glLinkProgram(GLuint prog);
void glGetProgramiv(GLuint prog, GLenum pname, GLint *v);
void glUseProgram(GLuint prog);
GLint glGetUniformLocation(GLuint prog, const GLchar *name);
void glUniform1i(GLint loc, GLint v);
void glUniform4f(GLint loc, GLfloat a, GLfloat b, GLfloat c, GLfloat d);
void glEnableVertexAttribArray(GLuint index);
void glVertexAttribPointer(GLuint index, GLint size, GLenum type, GLboolean norm, GLsizei stride, const void *p);
void glDrawArrays(GLenum mode, GLint first, GLsizei count);
void glRenderbufferStorageMultisampleAPPLE(GLenum target, GLsizei samples, GLenum fmt, GLsizei w, GLsizei h);
void glResolveMultisampleFramebufferAPPLE(void);

#endif
