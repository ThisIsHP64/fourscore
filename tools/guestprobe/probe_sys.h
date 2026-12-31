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
int snprintf(char *buf, size_t n, const char *fmt, ...);
size_t strlen(const char *s);
int strcmp(const char *a, const char *b);
char *strstr(const char *s, const char *needle);
void *memset(void *p, int c, size_t n);
int usleep(unsigned int usec);
int getpid(void);
void exit(int status) __attribute__((noreturn));
void _exit(int status) __attribute__((noreturn));

/* darwin signals, the 32 bit user layouts of sigaction, siginfo and the arm machine context */
#define SIGHUP 1
#define SIGINT 2
#define SIGQUIT 3
#define SIGILL 4
#define SIGTRAP 5
#define SIGABRT 6
#define SIGEMT 7
#define SIGFPE 8
#define SIGBUS 10
#define SIGSEGV 11
#define SIGSYS 12
#define SIGPIPE 13
#define SIGALRM 14
#define SIGTERM 15
#define SIGXCPU 24
#define SA_SIGINFO 0x0040
#define SA_RESETHAND 0x0004

typedef unsigned int sigset_t;
/* the catcher is declared with raw words: the probe reads the delivered frame itself (see on_signal) */
struct sigaction {
    void (*sa_sigaction)(unsigned, unsigned, unsigned, unsigned);
    sigset_t sa_mask;
    int sa_flags;
};
int sigaction(int sig, const struct sigaction *act, struct sigaction *old);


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

#define GL_ZERO 0
#define GL_RENDERER 0x1F01
#define GL_VERSION 0x1F02
#define GL_EXTENSIONS 0x1F03
#define GL_NUM_SHADER_BINARY_FORMATS 0x8DF9
#define GL_NUM_PROGRAM_BINARY_FORMATS_OES 0x87FE
#define GL_ONE 1
#define GL_POINTS 0x0000
#define GL_LINES 0x0001
#define GL_DEPTH_BUFFER_BIT 0x0100
#define GL_STENCIL_BUFFER_BIT 0x0400
#define GL_COLOR_BUFFER_BIT 0x4000
#define GL_TRIANGLES 0x0004
#define GL_TRIANGLE_STRIP 0x0005
#define GL_LESS 0x0201
#define GL_EQUAL 0x0202
#define GL_NOTEQUAL 0x0205
#define GL_LEQUAL 0x0203
#define GL_ALWAYS 0x0207
#define GL_SRC_ALPHA 0x0302
#define GL_ONE_MINUS_SRC_ALPHA 0x0303
#define GL_FRONT 0x0404
#define GL_BACK 0x0405
#define GL_CW 0x0900
#define GL_CCW 0x0901
#define GL_CULL_FACE 0x0B44
#define GL_STENCIL_TEST 0x0B90
#define GL_SCISSOR_TEST 0x0C11
#define GL_DEPTH_TEST 0x0B71
#define GL_BLEND 0x0BE2
#define GL_TEXTURE_2D 0x0DE1
#define GL_UNSIGNED_BYTE 0x1401
#define GL_UNSIGNED_SHORT 0x1403
#define GL_KEEP 0x1E00
#define GL_REPLACE 0x1E01
#define GL_ALPHA 0x1906
#define GL_RGB 0x1907
#define GL_LUMINANCE 0x1909
#define GL_LUMINANCE_ALPHA 0x190A
#define GL_FLOAT 0x1406
#define GL_RGBA 0x1908
#define GL_FUNC_REVERSE_SUBTRACT 0x800B
#define GL_UNSIGNED_SHORT_4_4_4_4 0x8033
#define GL_UNSIGNED_SHORT_5_5_5_1 0x8034
#define GL_UNSIGNED_SHORT_5_6_5 0x8363
#define GL_UNSIGNED_SHORT_8_8_APPLE 0x85BA
#define GL_UNSIGNED_SHORT_8_8_REV_APPLE 0x85BB
#define GL_RGB_422_APPLE 0x8A1F
#define GL_HALF_FLOAT_OES 0x8D61
#define GL_NEAREST_MIPMAP_NEAREST 0x2700
#define GL_REPEAT 0x2901
#define GL_TEXTURE_CUBE_MAP 0x8513
#define GL_TEXTURE_CUBE_MAP_POSITIVE_X 0x8515
#define GL_ARRAY_BUFFER 0x8892
#define GL_ELEMENT_ARRAY_BUFFER 0x8893
#define GL_STATIC_DRAW 0x88E4
#define GL_COMPRESSED_RGB_PVRTC_4BPPV1_IMG 0x8C00
#define GL_RGB565 0x8D62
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
/* private: despite the name the exec reads the value through a pointer (glengine
 * _glFramebufferParameteriAPPLE_Exec); quartzcore sets a window surface's orientation this way */
void glFramebufferParameteriAPPLE(GLenum target, GLenum pname, const GLint *value);
#define GL_FRAMEBUFFER_ORIENTATION_APPLE 0x8A79
#define GL_ORIENTATION_0_APPLE 0x8A7A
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
void glGetIntegerv(GLenum pname, GLint *v);
const unsigned char *glGetString(GLenum name);
void glGetShaderInfoLog(GLuint sh, GLsizei n, GLsizei *len, GLchar *log);
GLuint glCreateProgram(void);
void glAttachShader(GLuint prog, GLuint sh);
void glBindAttribLocation(GLuint prog, GLuint index, const GLchar *name);
GLint glGetAttribLocation(GLuint prog, const GLchar *name);
void glGenerateMipmap(GLenum target);
void glDiscardFramebufferEXT(GLenum target, GLsizei count, const GLenum *attachments);
void glLinkProgram(GLuint prog);
void glGetProgramiv(GLuint prog, GLenum pname, GLint *v);
void glUseProgram(GLuint prog);
GLint glGetUniformLocation(GLuint prog, const GLchar *name);
void glUniform1i(GLint loc, GLint v);
void glUniform4f(GLint loc, GLfloat a, GLfloat b, GLfloat c, GLfloat d);
void glEnableVertexAttribArray(GLuint index);
void glDisableVertexAttribArray(GLuint index);
void glVertexAttribPointer(GLuint index, GLint size, GLenum type, GLboolean norm, GLsizei stride, const void *p);
void glDrawArrays(GLenum mode, GLint first, GLsizei count);
void glDrawElements(GLenum mode, GLsizei count, GLenum type, const void *indices);
void glBlendEquation(GLenum mode);
void glScissor(GLint x, GLint y, GLsizei w, GLsizei h);
void glColorMask(GLboolean r, GLboolean g, GLboolean b, GLboolean a);
void glStencilFunc(GLenum func, GLint ref, GLuint mask);
void glStencilOp(GLenum sfail, GLenum zfail, GLenum zpass);
void glClearStencil(GLint s);
void glCullFace(GLenum mode);
void glFrontFace(GLenum mode);
void glLineWidth(GLfloat w);
void glDepthRangef(GLfloat n, GLfloat f);
void glGenBuffers(GLsizei n, GLuint *ids);
void glBindBuffer(GLenum target, GLuint id);
void glBufferData(GLenum target, int size, const void *data, GLenum usage);
void glCompressedTexImage2D(GLenum target, GLint level, GLenum ifmt, GLsizei w, GLsizei h, GLint border,
                            GLsizei size, const void *data);
void glUniform1fv(GLint loc, GLsizei n, const GLfloat *v);
void glUniform3f(GLint loc, GLfloat a, GLfloat b, GLfloat c);
void glUniformMatrix4fv(GLint loc, GLsizei n, GLboolean transpose, const GLfloat *v);
void glRenderbufferStorageMultisampleAPPLE(GLenum target, GLsizei samples, GLenum fmt, GLsizei w, GLsizei h);
void glResolveMultisampleFramebufferAPPLE(void);

#endif
