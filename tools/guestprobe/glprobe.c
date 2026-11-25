/*
 * glprobe: a headless opengl es 2.0 program for the emulated iphone 4.
 *
 * each case renders offscreen with one driver feature the renderer has not
 * seen in captures yet (msaa resolve, depth load/store between renders, depth
 * bias, framebuffer copies into textures, packed depth stencil). the cases run
 * with pauses between them and clear to a colour whose red channel is the case
 * number, so the jobs in an sgx dump can be matched to cases. every case reads
 * pixels back and logs them next to the expected values, which turns the log
 * into a direct check of the emulator's renderer.
 */
#include "probe_sys.h"

#define W 64
#define H 64
#define LOG_PATH "/var/mobile/Media/glprobe.log"

static int log_fd = -1;
static int failures;

static void plog(const char *fmt, ...)
{
    char buf[512];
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
    if (log_fd >= 0) {
        write(log_fd, buf, (size_t)n);
        fsync(log_fd);
    }
    /* launchd revokes /dev/console late in boot, so a descriptor kept from start goes dead; reopen per line */
    int console = open("/dev/console", O_WRONLY);
    if (console >= 0) {
        write(console, buf, (size_t)n);
        close(console);
    }
}

static int check_gl(const char *where)
{
    GLenum err = glGetError();
    if (err != 0) {
        plog("glprobe: gl error 0x%x at %s\n", err, where);
        failures++;
        return -1;
    }
    return 0;
}

/* objc sends through casts of objc_msgSend, the documented way without the compiler's objc support */
static id msg_id(id recv, const char *sel)
{
    return ((id (*)(id, SEL))objc_msgSend)(recv, sel_registerName(sel));
}

static id msg_id_uint(id recv, const char *sel, NSUInteger arg)
{
    return ((id (*)(id, SEL, NSUInteger))objc_msgSend)(recv, sel_registerName(sel), arg);
}

static BOOL msg_bool_id(id recv, const char *sel, id arg)
{
    return ((BOOL (*)(id, SEL, id))objc_msgSend)(recv, sel_registerName(sel), arg);
}

static const char *const VS_FLAT =
    "attribute vec4 pos;\n"
    "void main() { gl_Position = pos; }\n";
static const char *const FS_FLAT =
    "precision mediump float;\n"
    "uniform vec4 col;\n"
    "void main() { gl_FragColor = col; }\n";
static const char *const VS_TEX =
    "attribute vec4 pos;\n"
    "attribute vec2 uv;\n"
    "varying vec2 v_uv;\n"
    "void main() { gl_Position = pos; v_uv = uv; }\n";
static const char *const FS_TEX =
    "precision mediump float;\n"
    "uniform sampler2D tex;\n"
    "varying vec2 v_uv;\n"
    "void main() { gl_FragColor = texture2D(tex, v_uv); }\n";

static GLuint compile(GLenum type, const char *src)
{
    GLuint sh = glCreateShader(type);
    glShaderSource(sh, 1, &src, 0);
    glCompileShader(sh);
    GLint ok = 0;
    glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[256];
        GLsizei len = 0;
        glGetShaderInfoLog(sh, sizeof log - 1, &len, log);
        log[len > 0 ? len : 0] = 0;
        plog("glprobe: shader compile failed: %s\n", log);
        failures++;
    }
    return sh;
}

static GLuint link_prog(const char *vs, const char *fs, int textured)
{
    GLuint prog = glCreateProgram();
    glAttachShader(prog, compile(GL_VERTEX_SHADER, vs));
    glAttachShader(prog, compile(GL_FRAGMENT_SHADER, fs));
    glBindAttribLocation(prog, 0, "pos");
    if (textured) {
        glBindAttribLocation(prog, 1, "uv");
    }
    glLinkProgram(prog);
    GLint ok = 0;
    glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) {
        plog("glprobe: program link failed\n");
        failures++;
    }
    return prog;
}

static GLuint flat_prog;
static GLint flat_col;
static GLuint tex_prog;

/* a quad as a strip covering [x0,x1]x[y0,y1] in clip space at depth z */
static void quad(float x0, float y0, float x1, float y1, float z)
{
    const GLfloat v[] = {x0, y0, z, 1, x1, y0, z, 1, x0, y1, z, 1, x1, y1, z, 1};
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, v);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
}

static void flat(float r, float g, float b, float a)
{
    glUseProgram(flat_prog);
    glUniform4f(flat_col, r, g, b, a);
}

/* a colour framebuffer with optional depth or packed depth stencil, all as renderbuffers */
static GLuint make_fbo(GLenum depth_fmt, GLsizei samples)
{
    GLuint fbo = 0;
    GLuint rb[2] = {0, 0};
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glGenRenderbuffers(2, rb);
    glBindRenderbuffer(GL_RENDERBUFFER, rb[0]);
    if (samples > 1) {
        glRenderbufferStorageMultisampleAPPLE(GL_RENDERBUFFER, samples, GL_RGBA8_OES, W, H);
    } else {
        glRenderbufferStorage(GL_RENDERBUFFER, GL_RGBA8_OES, W, H);
    }
    glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_RENDERBUFFER, rb[0]);
    if (depth_fmt != 0) {
        glBindRenderbuffer(GL_RENDERBUFFER, rb[1]);
        if (samples > 1) {
            glRenderbufferStorageMultisampleAPPLE(GL_RENDERBUFFER, samples, depth_fmt, W, H);
        } else {
            glRenderbufferStorage(GL_RENDERBUFFER, depth_fmt, W, H);
        }
        glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_DEPTH_ATTACHMENT, GL_RENDERBUFFER, rb[1]);
        if (depth_fmt == GL_DEPTH24_STENCIL8_OES) {
            glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_STENCIL_ATTACHMENT, GL_RENDERBUFFER, rb[1]);
        }
    }
    GLenum status = glCheckFramebufferStatus(GL_FRAMEBUFFER);
    if (status != GL_FRAMEBUFFER_COMPLETE) {
        plog("glprobe: framebuffer incomplete 0x%x (depth 0x%x samples %d)\n", status, depth_fmt, samples);
        failures++;
    }
    glViewport(0, 0, W, H);
    return fbo;
}

/* the red channel of the clear names the case in the dump */
static void begin(int number, const char *name, GLbitfield extra)
{
    plog("glprobe: case %d %s\n", number, name);
    glClearColor((float)number / 255.0f, 0.0f, 0.0f, 1.0f);
    glClearDepthf(1.0f);
    glClear(GL_COLOR_BUFFER_BIT | extra);
}

static unsigned char pixels[W * H * 4];

static unsigned pixel(int x, int y)
{
    const unsigned char *p = &pixels[(y * W + x) * 4];
    return (unsigned)p[0] << 24 | (unsigned)p[1] << 16 | (unsigned)p[2] << 8 | p[3];
}

/* reads the bound framebuffer and compares one pixel with a tolerance per channel */
static void expect(const char *label, int x, int y, unsigned want, int tol)
{
    unsigned got = pixel(x, y);
    int bad = 0;
    for (int s = 0; s < 32; s += 8) {
        int a = (int)(got >> s & 0xff);
        int b = (int)(want >> s & 0xff);
        if (a - b > tol || b - a > tol) {
            bad = 1;
        }
    }
    plog("glprobe:   %-14s (%2d,%2d) got %08x want %08x %s\n", label, x, y, got, want, bad ? "FAIL" : "ok");
    failures += bad;
}

static void read_back(void)
{
    memset(pixels, 0, sizeof pixels);
    glReadPixels(0, 0, W, H, GL_RGBA, GL_UNSIGNED_BYTE, pixels);
    check_gl("glReadPixels");
}

/* case 1: plain draw and read back, the baseline every other case builds on */
static void case_basic(void)
{
    make_fbo(0, 1);
    begin(1, "basic", 0);
    flat(0, 1, 0, 1);
    quad(-0.5f, -0.5f, 0.5f, 0.5f, 0);
    read_back();
    expect("centre green", 32, 32, 0x00ff00ff, 2);
    expect("corner clear", 2, 2, 0x010000ff, 2);
}

/*
 * case 2: depth kept across two renders. the first render writes a near quad
 * and ends with a finish, so its depth must be stored; the second render does
 * not clear depth, so the driver has to load it again (zls) for the far quad
 * to stay hidden behind the near one.
 */
static void case_depth_reload(void)
{
    make_fbo(GL_DEPTH_COMPONENT16, 1);
    begin(2, "depth-reload", GL_DEPTH_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    flat(0, 0, 1, 1);
    quad(-1, -1, 0, 1, -0.5f);
    glFinish();
    flat(1, 1, 0, 1);
    quad(-1, -1, 1, 1, 0.5f);
    glDisable(GL_DEPTH_TEST);
    read_back();
    expect("near kept blue", 16, 32, 0x0000ffff, 2);
    expect("far yellow", 48, 32, 0xffff00ff, 2);
}

/* case 3: packed depth stencil kept across renders, the same reload with the d24s8 layout */
static void case_depth_stencil_reload(void)
{
    make_fbo(GL_DEPTH24_STENCIL8_OES, 1);
    begin(3, "d24s8-reload", GL_DEPTH_BUFFER_BIT | GL_STENCIL_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    flat(1, 0, 1, 1);
    quad(-1, -1, 1, 0, -0.5f);
    glFinish();
    flat(0, 1, 1, 1);
    quad(-1, -1, 1, 1, 0.5f);
    glDisable(GL_DEPTH_TEST);
    read_back();
    expect("near kept mag", 32, 16, 0xff00ffff, 2);
    expect("far cyan", 32, 48, 0x00ffffff, 2);
}

/*
 * case 4: depth bias. two coplanar quads at the same depth with GL_LESS: the
 * second only passes where polygon offset pulls it towards the viewer.
 */
static void case_depth_bias(void)
{
    make_fbo(GL_DEPTH_COMPONENT16, 1);
    begin(4, "depth-bias", GL_DEPTH_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    flat(1, 0, 0, 1);
    quad(-1, -1, 1, 1, 0.25f);
    glEnable(GL_POLYGON_OFFSET_FILL);
    glPolygonOffset(0.0f, -64.0f);
    flat(0, 1, 0, 1);
    quad(-1, -1, 0, 1, 0.25f);
    glPolygonOffset(0.0f, 64.0f);
    flat(0, 0, 1, 1);
    quad(0, -1, 1, 1, 0.25f);
    glDisable(GL_POLYGON_OFFSET_FILL);
    glDisable(GL_DEPTH_TEST);
    read_back();
    expect("pulled green", 16, 32, 0x00ff00ff, 2);
    expect("pushed red", 48, 32, 0xff0000ff, 2);
}

/*
 * case 5: 4x msaa with a resolve into a single sample framebuffer. a triangle
 * edge crosses the read row, so resolved edge pixels must hold blends.
 */
static void case_msaa(void)
{
    GLuint ms = make_fbo(GL_DEPTH_COMPONENT16, 4);
    begin(5, "msaa", GL_DEPTH_BUFFER_BIT);
    flat(1, 1, 1, 1);
    const GLfloat tri[] = {-1, -1, 0, 1, 1, -1, 0, 1, -1, 1, 0, 1};
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, tri);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    GLuint resolved = make_fbo(0, 1);
    glBindFramebuffer(GL_READ_FRAMEBUFFER_APPLE, ms);
    glBindFramebuffer(GL_DRAW_FRAMEBUFFER_APPLE, resolved);
    glResolveMultisampleFramebufferAPPLE();
    check_gl("glResolveMultisampleFramebufferAPPLE");
    glBindFramebuffer(GL_FRAMEBUFFER, resolved);
    read_back();
    expect("inside white", 8, 8, 0xffffffff, 2);
    expect("outside clear", 56, 56, 0x050000ff, 2);
    /* along the diagonal x + y = 63 the coverage is partial; log a run of them */
    for (int x = 28; x < 36; x++) {
        plog("glprobe:   edge (%d,%d) %08x\n", x, 63 - x, pixel(x, 63 - x));
    }
}

/*
 * case 6: copy the framebuffer into a texture, then draw with that texture.
 * the copy is either a transfer packet or a render, the dump tells which.
 */
static void case_copy_tex(void)
{
    make_fbo(0, 1);
    begin(6, "copy-tex", 0);
    flat(1, 0.5f, 0, 1);
    quad(-1, -1, 0, 0, 0);
    flat(0, 0.5f, 1, 1);
    quad(0, 0, 1, 1, 0);
    GLuint tex = 0;
    glGenTextures(1, &tex);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glCopyTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 0, 0, W, H, 0);
    check_gl("glCopyTexImage2D");
    /* draw the texture flipped left to right into a fresh target */
    make_fbo(0, 1);
    begin(7, "copy-tex-draw", 0);
    glUseProgram(tex_prog);
    glUniform1i(glGetUniformLocation(tex_prog, "tex"), 0);
    const GLfloat pos[] = {-1, -1, 0, 1, 1, -1, 0, 1, -1, 1, 0, 1, 1, 1, 0, 1};
    const GLfloat uv[] = {1, 0, 0, 0, 1, 1, 0, 1};
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, pos);
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 2, GL_FLOAT, 0, 0, uv);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    read_back();
    expect("orange moved", 48, 16, 0xff8000ff, 2);
    expect("azure moved", 16, 48, 0x0080ffff, 2);
    expect("clear moved", 16, 16, 0x060000ff, 2);
}

/* case 8: a sub copy into an existing texture at an offset */
static void case_copy_sub(void)
{
    make_fbo(0, 1);
    begin(8, "copy-sub", 0);
    flat(0.25f, 0.75f, 0.5f, 1);
    quad(-1, -1, 1, 1, 0);
    static unsigned char grey[W * H * 4];
    memset(grey, 0x40, sizeof grey);
    GLuint tex = 0;
    glGenTextures(1, &tex);
    glBindTexture(GL_TEXTURE_2D, tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, W, H, 0, GL_RGBA, GL_UNSIGNED_BYTE, grey);
    glCopyTexSubImage2D(GL_TEXTURE_2D, 0, 16, 16, 0, 0, 32, 32);
    check_gl("glCopyTexSubImage2D");
    make_fbo(0, 1);
    begin(9, "copy-sub-draw", 0);
    glUseProgram(tex_prog);
    glUniform1i(glGetUniformLocation(tex_prog, "tex"), 0);
    const GLfloat pos[] = {-1, -1, 0, 1, 1, -1, 0, 1, -1, 1, 0, 1, 1, 1, 0, 1};
    const GLfloat uv[] = {0, 0, 1, 0, 0, 1, 1, 1};
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, pos);
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 2, GL_FLOAT, 0, 0, uv);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    read_back();
    expect("copied", 32, 32, 0x40bf80ff, 2);
    expect("untouched", 4, 4, 0x40404040, 2);
}

struct probe_case {
    const char *name;
    void (*run)(void);
};

static const struct probe_case CASES[] = {
    {"basic", case_basic},
    {"depth-reload", case_depth_reload},
    {"d24s8-reload", case_depth_stencil_reload},
    {"depth-bias", case_depth_bias},
    {"msaa", case_msaa},
    {"copy-tex", case_copy_tex},
    {"copy-sub", case_copy_sub},
};

int main(int argc, char **argv)
{
    log_fd = open(LOG_PATH, O_WRONLY | O_CREAT | O_APPEND, 0644);
    plog("glprobe: start pid %d\n", getpid());

    /* give springboard time to settle so the probe's jobs are not interleaved with boot animations */
    unsigned delay = 0;
    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], "--delay") == 0) {
            delay = 0;
            for (const char *p = argv[i + 1]; *p >= '0' && *p <= '9'; p++) {
                delay = delay * 10 + (unsigned)(*p - '0');
            }
        }
    }
    for (unsigned s = 0; s < delay; s++) {
        usleep(1000000);
    }

    void *pool = objc_autoreleasePoolPush();
    id cls = objc_getClass("EAGLContext");
    if (!cls) {
        plog("glprobe: EAGLContext class missing\n");
        return 2;
    }
    /* kEAGLRenderingAPIOpenGLES2 is 2 */
    id ctx = msg_id_uint(msg_id(cls, "alloc"), "initWithAPI:", 2);
    if (!ctx || !msg_bool_id(cls, "setCurrentContext:", ctx)) {
        plog("glprobe: no es2 context\n");
        return 3;
    }
    flat_prog = link_prog(VS_FLAT, FS_FLAT, 0);
    flat_col = glGetUniformLocation(flat_prog, "col");
    tex_prog = link_prog(VS_TEX, FS_TEX, 1);
    check_gl("setup");

    const char *only = 0;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--case") == 0 && i + 1 < argc) {
            only = argv[i + 1];
        }
    }
    for (unsigned i = 0; i < sizeof CASES / sizeof CASES[0]; i++) {
        if (only && strcmp(only, CASES[i].name) != 0) {
            continue;
        }
        CASES[i].run();
        check_gl(CASES[i].name);
        glFinish();
        /* a quiet second between cases separates their jobs in the dump timeline */
        usleep(1000000);
    }
    plog("glprobe: done, %d failures\n", failures);
    objc_autoreleasePoolPop(pool);
    if (log_fd >= 0) {
        close(log_fd);
    }
    return failures ? 1 : 0;
}
