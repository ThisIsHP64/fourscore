/*
 * glprobe: a headless opengl es 2.0 program for the emulated iphone 4 and iphone 5.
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

/* what the probe is doing, so a fatal signal names the case and step it hit */
static const char *stage = "startup";
static int stage_case;

/*
 * a probe that dies says nothing on the console otherwise: launchd does not log a one shot job's exit, so
 * every catchable fatal or terminating signal is reported before exiting. ios 5's _sigtramp does not hand the
 * catcher the posix (sig, siginfo, ucontext) triple reliably, so nothing is dereferenced except a word range
 * that lies inside this thread's stack, where the kernel builds the siginfo and machine context it delivers.
 * plog is not async signal safe, which is acceptable for a process that is about to exit anyway.
 */
static void on_signal(unsigned a0, unsigned a1, unsigned a2, unsigned a3)
{
    unsigned here = (unsigned)__builtin_frame_address(0);
    plog("glprobe: pid %d signal args %08x %08x %08x %08x in case %d (%s)\n", getpid(), a0, a1, a2, a3,
         stage_case, stage);
    /* the delivered frame sits just above the handler's own frame, a few kb at most */
    if (a3 > here && a3 - here < 0x4000 && (a3 & 3) == 0) {
        const unsigned *w = (const unsigned *)a3;
        for (int i = 0; i < 48; i += 8) {
            plog("glprobe:   +%03x %08x %08x %08x %08x %08x %08x %08x %08x\n", i * 4, w[i], w[i + 1], w[i + 2],
                 w[i + 3], w[i + 4], w[i + 5], w[i + 6], w[i + 7]);
        }
    }
    _exit(128 + (int)(a0 & 0x7f));
}

static void catch_signals(void)
{
    static const int sigs[] = {SIGHUP, SIGINT, SIGQUIT, SIGILL, SIGTRAP, SIGABRT, SIGEMT, SIGFPE,
                               SIGBUS, SIGSEGV, SIGSYS, SIGPIPE, SIGALRM, SIGTERM, SIGXCPU};
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_signal;
    sa.sa_flags = SA_SIGINFO | SA_RESETHAND;
    for (unsigned i = 0; i < sizeof sigs / sizeof sigs[0]; i++) {
        if (sigaction(sigs[i], &sa, 0) != 0) {
            plog("glprobe: sigaction %d failed\n", sigs[i]);
        }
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

/* a gradient whose red and green name the pixel: (x + 0.5) / 64 and (y + 0.5) / 64 */
static const char *const VS_GRAD =
    "attribute vec4 pos;\n"
    "varying vec2 v_xy;\n"
    "void main() { gl_Position = pos; v_xy = pos.xy * 0.5 + 0.5; }\n";
static const char *const FS_GRAD =
    "precision highp float;\n"
    "varying vec2 v_xy;\n"
    "void main() { gl_FragColor = vec4(v_xy, 0.0, 1.0); }\n";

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

/* links vs and fs with pos at attribute 0 and, when attr1 is set, that attribute at 1 */
static GLuint link_named(const char *vs, const char *fs, const char *attr1)
{
    GLuint prog = glCreateProgram();
    glAttachShader(prog, compile(GL_VERTEX_SHADER, vs));
    glAttachShader(prog, compile(GL_FRAGMENT_SHADER, fs));
    glBindAttribLocation(prog, 0, "pos");
    if (attr1) {
        glBindAttribLocation(prog, 1, attr1);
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

static GLuint link_prog(const char *vs, const char *fs, int textured)
{
    return link_named(vs, fs, textured ? "uv" : 0);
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

static GLenum fbo_colour_fmt = GL_RGBA8_OES;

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
        glRenderbufferStorageMultisampleAPPLE(GL_RENDERBUFFER, samples, fbo_colour_fmt, W, H);
    } else {
        glRenderbufferStorage(GL_RENDERBUFFER, fbo_colour_fmt, W, H);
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
    stage_case = number;
    stage = "draw";
    plog("glprobe: case %d %s (pid %d)\n", number, name, getpid());
    glClearColor((float)number / 255.0f, 0.0f, 0.0f, 1.0f);
    glClearDepthf(1.0f);
    glClear(GL_COLOR_BUFFER_BIT | extra);
}

/*
 * every buffer handed to gl is 16 byte aligned: the driver copies pixels and texels with stores that fault on
 * unaligned addresses (a byte array may land on any address, and an odd one raises SIGBUS in glReadPixels)
 */
#define GL_DATA __attribute__((aligned(16)))

static GL_DATA unsigned char pixels[W * H * 4];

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
    stage = "glReadPixels";
    glReadPixels(0, 0, W, H, GL_RGBA, GL_UNSIGNED_BYTE, pixels);
    stage = "compare";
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
    static GL_DATA unsigned char grey[W * H * 4];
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

/* the pixel a gradient channel names: c = round((x + 0.5) * 255 / 64) gives back x as floor(c * 64 / 255) */
static int grad_coord(unsigned c)
{
    int x = (int)(c * 64u / 255u);
    return x > 63 ? 63 : x;
}

/* logs where each read pixel came from, one line per row of the read image: four hex digits per pixel, the
 * x and y the gradient names (ffff for a pixel that is not part of the gradient) */
static void log_layout(const char *tag)
{
    static const char hex[] = "0123456789abcdef";
    for (int y = 0; y < H; y++) {
        char line[W * 4 + 1];
        for (int x = 0; x < W; x++) {
            unsigned p = pixel(x, y);
            unsigned r = p >> 24 & 0xff, g = p >> 16 & 0xff, b = p >> 8 & 0xff;
            unsigned cx = b == 0 ? (unsigned)grad_coord(r) : 0xff, cy = b == 0 ? (unsigned)grad_coord(g) : 0xff;
            line[x * 4 + 0] = hex[cx >> 4 & 0xf];
            line[x * 4 + 1] = hex[cx & 0xf];
            line[x * 4 + 2] = hex[cy >> 4 & 0xf];
            line[x * 4 + 3] = hex[cy & 0xf];
        }
        line[W * 4] = 0;
        plog("glprobe: %s %02d %s\n", tag, y, line);
    }
    int wrong = 0;
    for (int y = 0; y < H; y++) {
        for (int x = 0; x < W; x++) {
            unsigned p = pixel(x, y);
            if (grad_coord(p >> 24 & 0xff) != x || grad_coord(p >> 16 & 0xff) != y) {
                wrong++;
            }
        }
    }
    plog("glprobe:   %s: %d of %d pixels away from their place %s\n", tag, wrong, W * H, wrong ? "FAIL" : "ok");
    failures += wrong != 0;
}

/*
 * case 10/11: the layout of a framebuffer as the driver reads it back. a gradient names every pixel, the read
 * back image says where each one came from; then the framebuffer is copied into a texture and drawn 1:1, so
 * the dump holds the texture the driver's copy wrote and the read back checks the whole path
 */
static void case_layout(void)
{
    GLuint grad = link_prog(VS_GRAD, FS_GRAD, 0);
    make_fbo(0, 1);
    begin(10, "layout", 0);
    glUseProgram(grad);
    quad(-1, -1, 1, 1, 0);
    read_back();
    log_layout("layout");
    GLuint tex = 0;
    glGenTextures(1, &tex);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(GL_TEXTURE_2D, tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glCopyTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 0, 0, W, H, 0);
    check_gl("glCopyTexImage2D");
    make_fbo(0, 1);
    begin(11, "layout-copy", 0);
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
    log_layout("layout-copy");
}


/* ---- feature sweep (cases 12 and up): one gl feature per case, each against values gl defines ---- */

/* a full screen quad textured 1:1 with the bound texture unit 0 */
static void draw_textured(GLuint prog)
{
    const GLfloat pos[] = {-1, -1, 0, 1, 1, -1, 0, 1, -1, 1, 0, 1, 1, 1, 0, 1};
    const GLfloat uv[] = {0, 0, 1, 0, 0, 1, 1, 1};
    glUseProgram(prog);
    glUniform1i(glGetUniformLocation(prog, "tex"), 0);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, pos);
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 2, GL_FLOAT, 0, 0, uv);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
}

static GLuint new_texture(GLenum target, GLenum filter)
{
    GLuint tex = 0;
    glGenTextures(1, &tex);
    glActiveTexture(GL_TEXTURE0);
    glBindTexture(target, tex);
    glTexParameteri(target, GL_TEXTURE_MIN_FILTER, (GLint)filter);
    glTexParameteri(target, GL_TEXTURE_MAG_FILTER, filter == GL_NEAREST_MIPMAP_NEAREST ? GL_NEAREST : (GLint)filter);
    glTexParameteri(target, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(target, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    return tex;
}

static GLuint prog_from(const char *fs, int textured)
{
    return link_prog(textured ? VS_TEX : VS_FLAT, fs, textured);
}

/* case 12: source alpha blending over an opaque red */
static void case_blend_alpha(void)
{
    make_fbo(0, 1);
    begin(12, "blend-alpha", 0);
    flat(1, 0, 0, 1);
    quad(-1, -1, 1, 1, 0);
    glEnable(GL_BLEND);
    glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA);
    flat(0, 0, 1, 0.5f);
    quad(-1, -1, 0, 1, 0);
    glDisable(GL_BLEND);
    read_back();
    expect("half blue", 16, 32, 0x800080bf, 3);
    expect("red kept", 48, 32, 0xff0000ff, 2);
}

/* case 13: additive blending and the reverse subtract equation */
static void case_blend_add(void)
{
    make_fbo(0, 1);
    begin(13, "blend-add", 0);
    flat(0.25f, 0.5f, 0, 1);
    quad(-1, -1, 0, 1, 0);
    flat(0.75f, 0.5f, 0.25f, 1);
    quad(0, -1, 1, 1, 0);
    glEnable(GL_BLEND);
    glBlendFunc(GL_ONE, GL_ONE);
    flat(0.5f, 0.25f, 0.25f, 0);
    quad(-1, -1, 0, 1, 0);
    glBlendEquation(GL_FUNC_REVERSE_SUBTRACT);
    flat(0.25f, 0.25f, 0.25f, 0);
    quad(0, -1, 1, 1, 0);
    glBlendEquation(0x8006);
    glDisable(GL_BLEND);
    read_back();
    expect("added", 16, 32, 0xbfbf40ff, 3);
    expect("rev-subtracted", 48, 32, 0x804000ff, 3);
}

static const char *const FS_DISCARD =
    "precision mediump float;\n"
    "varying vec2 v_uv;\n"
    "void main() { if (v_uv.x > 0.5) discard; gl_FragColor = vec4(0.0, 1.0, 0.0, 1.0); }\n";

/* case 14: discard keeps the target where the shader drops fragments */
static void case_discard(void)
{
    GLuint prog = prog_from(FS_DISCARD, 1);
    make_fbo(0, 1);
    begin(14, "discard", 0);
    draw_textured(prog);
    read_back();
    expect("kept green", 16, 32, 0x00ff00ff, 2);
    expect("discarded", 48, 32, 0x0e0000ff, 2);
}

/* case 15: the scissor bounds clears and draws */
static void case_scissor(void)
{
    make_fbo(0, 1);
    begin(15, "scissor", 0);
    glEnable(GL_SCISSOR_TEST);
    glScissor(16, 16, 32, 32);
    glClearColor(0, 0, 1, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    glScissor(40, 0, 24, 32);
    flat(0, 1, 0, 1);
    quad(-1, -1, 1, 1, 0);
    glDisable(GL_SCISSOR_TEST);
    read_back();
    expect("outside", 8, 8, 0x0f0000ff, 2);
    expect("scissored clear", 32, 32, 0x0000ffff, 2);
    expect("scissored draw", 50, 8, 0x00ff00ff, 2);
    expect("above the draw", 50, 40, 0x0f0000ff, 2);
}

/* case 16: the colour mask keeps the masked channels */
static void case_colormask(void)
{
    make_fbo(0, 1);
    begin(16, "colormask", 0);
    glColorMask(0, 1, 0, 1);
    flat(0, 1, 1, 1);
    quad(-1, -1, 1, 1, 0);
    glColorMask(1, 1, 1, 1);
    read_back();
    expect("green only", 32, 32, 0x10ff00ff, 2);
}

/* case 17: stencil write then equal / notequal tests */
static void case_stencil(void)
{
    make_fbo(GL_DEPTH24_STENCIL8_OES, 1);
    glClearStencil(0);
    begin(17, "stencil", GL_DEPTH_BUFFER_BIT | GL_STENCIL_BUFFER_BIT);
    glEnable(GL_STENCIL_TEST);
    glStencilFunc(GL_ALWAYS, 1, 0xff);
    glStencilOp(GL_KEEP, GL_KEEP, GL_REPLACE);
    glColorMask(0, 0, 0, 0);
    flat(1, 1, 1, 1);
    quad(-1, -1, 0, 1, 0);
    glColorMask(1, 1, 1, 1);
    glStencilOp(GL_KEEP, GL_KEEP, GL_KEEP);
    glStencilFunc(GL_EQUAL, 1, 0xff);
    flat(0, 1, 0, 1);
    quad(-1, -1, 1, 1, 0);
    glStencilFunc(GL_NOTEQUAL, 1, 0xff);
    flat(0, 0, 1, 1);
    quad(-1, -1, 1, 1, 0);
    glDisable(GL_STENCIL_TEST);
    read_back();
    expect("stencil 1", 16, 32, 0x00ff00ff, 2);
    expect("stencil 0", 48, 32, 0x0000ffff, 2);
}

/* two triangles: the left one counter clockwise on screen (gl's front), the right one clockwise */
static void two_windings(void)
{
    const GLfloat v[] = {-1, -1, 0, 1, 0, -1, 0, 1, -1, 1, 0, 1,
                         0.1f, -1, 0, 1, 0.1f, 1, 0, 1, 1, -1, 0, 1};
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, v);
    glDrawArrays(GL_TRIANGLES, 0, 6);
}

/* case 18: back face culling */
static void case_cull(void)
{
    make_fbo(0, 1);
    begin(18, "cull", 0);
    glEnable(GL_CULL_FACE);
    glCullFace(GL_BACK);
    glFrontFace(GL_CCW);
    flat(1, 0, 0, 1);
    two_windings();
    glDisable(GL_CULL_FACE);
    read_back();
    expect("front kept", 8, 8, 0xff0000ff, 2);
    expect("back culled", 56, 8, 0x120000ff, 2);
}

static const char *const FS_FACING =
    "precision mediump float;\n"
    "void main() { gl_FragColor = gl_FrontFacing ? vec4(0.0, 1.0, 0.0, 1.0) : vec4(0.0, 0.0, 1.0, 1.0); }\n";

/* case 19: gl_FrontFacing */
static void case_facing(void)
{
    GLuint prog = prog_from(FS_FACING, 0);
    make_fbo(0, 1);
    begin(19, "frontfacing", 0);
    glUseProgram(prog);
    two_windings();
    read_back();
    expect("front green", 8, 8, 0x00ff00ff, 2);
    expect("back blue", 56, 8, 0x0000ffff, 2);
}

static const char *const FS_FRAGCOORD =
    "precision highp float;\n"
    "void main() { gl_FragColor = vec4(floor(gl_FragCoord.xy) / 255.0, gl_FragCoord.z, 1.0); }\n";

/* case 20: gl_FragCoord names the window pixel and the depth */
static void case_fragcoord(void)
{
    GLuint prog = prog_from(FS_FRAGCOORD, 0);
    make_fbo(0, 1);
    begin(20, "fragcoord", 0);
    glUseProgram(prog);
    quad(-1, -1, 1, 1, 0.5f);
    read_back();
    expect("pixel 5,9", 5, 9, 0x0509bfff, 2);
    expect("pixel 40,60", 40, 60, 0x283cbfff, 2);
}

static const char *const VS_POINT =
    "attribute vec4 pos;\n"
    "void main() { gl_Position = pos; gl_PointSize = 8.0; }\n";
static const char *const FS_POINT =
    "precision mediump float;\n"
    "void main() { gl_FragColor = vec4(gl_PointCoord, 0.0, 1.0); }\n";

/* case 21: point sprites: an 8 pixel point with gl_PointCoord (t runs down the window) */
static void case_points(void)
{
    GLuint prog = link_prog(VS_POINT, FS_POINT, 0);
    const GLfloat v[] = {0, 0, 0, 1};
    make_fbo(0, 1);
    begin(21, "points", 0);
    glUseProgram(prog);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, v);
    glDrawArrays(GL_POINTS, 0, 1);
    read_back();
    expect("top left", 28, 35, 0x101000ff, 4);
    expect("bottom right", 35, 28, 0xf0f000ff, 4);
    expect("outside", 26, 32, 0x150000ff, 2);
}

/* case 22: a 3 pixel wide line */
static void case_lines(void)
{
    const GLfloat v[] = {-0.75f, 0.015625f, 0, 1, 0.75f, 0.015625f, 0, 1};
    make_fbo(0, 1);
    begin(22, "lines", 0);
    flat(0, 1, 0, 1);
    glLineWidth(3);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, v);
    glDrawArrays(GL_LINES, 0, 2);
    glLineWidth(1);
    read_back();
    expect("on the line", 32, 32, 0x00ff00ff, 2);
    expect("upper edge", 32, 33, 0x00ff00ff, 2);
    expect("lower edge", 32, 31, 0x00ff00ff, 2);
    expect("above", 32, 35, 0x160000ff, 2);
}

/* case 23: the texture formats glTexImage2D accepts, a 4 x 4 texture of one value each in its own column */
static void case_tex_formats(void)
{
    static const struct {
        GLenum fmt, type;
        unsigned value, bytes, want;
        const char *label;
    } F[] = {
        {GL_RGBA, GL_UNSIGNED_BYTE, 0x80ff4020, 4, 0x2040ff80, "rgba8888"},
        {GL_RGB, GL_UNSIGNED_SHORT_5_6_5, 0xf800, 2, 0xff0000ff, "rgb565"},
        {GL_RGBA, GL_UNSIGNED_SHORT_4_4_4_4, 0x0f0f, 2, 0x00ff00ff, "rgba4444"},
        {GL_RGBA, GL_UNSIGNED_SHORT_5_5_5_1, 0x003f, 2, 0x0000ffff, "rgba5551"},
        {GL_LUMINANCE, GL_UNSIGNED_BYTE, 0x80, 1, 0x808080ff, "l8"},
        {GL_LUMINANCE_ALPHA, GL_UNSIGNED_BYTE, 0x8040, 2, 0x40404080, "la88"},
        {GL_ALPHA, GL_UNSIGNED_BYTE, 0x80, 1, 0x00000080, "a8"},
        {GL_RGB, GL_UNSIGNED_BYTE, 0x0080ff, 3, 0xff8000ff, "rgb888"},
    };
    static GL_DATA unsigned char data[4 * 4 * 4];
    GLuint prog = prog_from(FS_TEX, 1);
    make_fbo(0, 1);
    begin(23, "tex-formats", 0);
    for (unsigned i = 0; i < sizeof F / sizeof F[0]; i++) {
        for (unsigned t = 0; t < 16; t++) {
            for (unsigned b = 0; b < F[i].bytes; b++) {
                data[t * F[i].bytes + b] = (unsigned char)(F[i].value >> (8 * b));
            }
        }
        new_texture(GL_TEXTURE_2D, GL_NEAREST);
        glTexImage2D(GL_TEXTURE_2D, 0, (GLint)F[i].fmt, 4, 4, 0, F[i].fmt, F[i].type, data);
        glViewport((GLint)i * 8, 0, 8, H);
        draw_textured(prog);
    }
    glViewport(0, 0, W, H);
    read_back();
    for (unsigned i = 0; i < sizeof F / sizeof F[0]; i++) {
        expect(F[i].label, (int)i * 8 + 4, 32, F[i].want, 3);
    }
}

/* case 24: mipmap selection: a 16 x 16 texture whose levels are red, green, blue, yellow, white */
static void case_mipmap(void)
{
    static const unsigned colours[5] = {0xff0000ff, 0xff00ff00, 0xffff0000, 0xff00ffff, 0xffffffff};
    static GL_DATA unsigned level[16 * 16];
    GLuint prog = prog_from(FS_TEX, 1);
    make_fbo(0, 1);
    begin(24, "mipmap", 0);
    new_texture(GL_TEXTURE_2D, GL_NEAREST_MIPMAP_NEAREST);
    for (int l = 0, n = 16; l < 5; l++, n /= 2) {
        for (int i = 0; i < n * n; i++) {
            level[i] = colours[l];
        }
        glTexImage2D(GL_TEXTURE_2D, l, GL_RGBA, n, n, 0, GL_RGBA, GL_UNSIGNED_BYTE, level);
    }
    glViewport(0, 0, 16, 16);
    draw_textured(prog);
    glViewport(32, 0, 4, 4);
    draw_textured(prog);
    glViewport(48, 0, 2, 2);
    draw_textured(prog);
    glViewport(0, 0, W, H);
    read_back();
    expect("level 0", 8, 8, 0xff0000ff, 2);
    expect("level 2", 33, 1, 0x0000ffff, 2);
    expect("level 3", 48, 0, 0xffff00ff, 2);
}

static const char *const FS_CUBE =
    "precision mediump float;\n"
    "uniform samplerCube tex;\n"
    "uniform vec3 dir;\n"
    "void main() { gl_FragColor = textureCube(tex, dir); }\n";

/* case 25: a cube map with a colour per face, each face looked up along its axis in its own column */
static void case_cube(void)
{
    static const unsigned colours[6] = {0xff0000ff, 0xff00ff00, 0xffff0000, 0xff00ffff, 0xffff00ff, 0xffffff00};
    static const unsigned want[6] = {0xff0000ff, 0x00ff00ff, 0x0000ffff, 0xffff00ff, 0xff00ffff, 0x00ffffff};
    static const float dirs[6][3] = {{1, 0.1f, 0.2f}, {-1, 0.1f, 0.2f}, {0.1f, 1, 0.2f},
                                     {0.1f, -1, 0.2f}, {0.1f, 0.2f, 1}, {0.1f, 0.2f, -1}};
    static GL_DATA unsigned face[4 * 4];
    GLuint prog = link_prog(VS_FLAT, FS_CUBE, 0);
    make_fbo(0, 1);
    begin(25, "cube", 0);
    new_texture(GL_TEXTURE_CUBE_MAP, GL_NEAREST);
    for (int f = 0; f < 6; f++) {
        for (int i = 0; i < 16; i++) {
            face[i] = colours[f];
        }
        glTexImage2D(GL_TEXTURE_CUBE_MAP_POSITIVE_X + (GLenum)f, 0, GL_RGBA, 4, 4, 0, GL_RGBA, GL_UNSIGNED_BYTE, face);
    }
    glUseProgram(prog);
    glUniform1i(glGetUniformLocation(prog, "tex"), 0);
    for (int f = 0; f < 6; f++) {
        glUniform3f(glGetUniformLocation(prog, "dir"), dirs[f][0], dirs[f][1], dirs[f][2]);
        glViewport(f * 10, 0, 10, H);
        quad(-1, -1, 1, 1, 0);
    }
    glViewport(0, 0, W, H);
    read_back();
    static const char *const names[6] = {"+x", "-x", "+y", "-y", "+z", "-z"};
    for (int f = 0; f < 6; f++) {
        expect(names[f], f * 10 + 5, 32, want[f], 2);
    }
}

/* case 26: a 60 x 30 (non power of two) texture, left half red, right half green */
static void case_npot(void)
{
    static GL_DATA unsigned tex[60 * 30];
    GLuint prog = prog_from(FS_TEX, 1);
    for (int y = 0; y < 30; y++) {
        for (int x = 0; x < 60; x++) {
            tex[y * 60 + x] = x < 30 ? 0xff0000ff : 0xff00ff00;
        }
    }
    make_fbo(0, 1);
    begin(26, "npot", 0);
    new_texture(GL_TEXTURE_2D, GL_NEAREST);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 60, 30, 0, GL_RGBA, GL_UNSIGNED_BYTE, tex);
    draw_textured(prog);
    read_back();
    expect("left red", 16, 32, 0xff0000ff, 2);
    expect("right green", 48, 32, 0x00ff00ff, 2);
}

/* case 27: buffer objects and an indexed draw */
static void case_vbo(void)
{
    static GL_DATA const GLfloat v[] = {-1, -1, 0, 1, 1, -1, 0, 1, 1, 1, 0, 1, -1, 1, 0, 1};
    static GL_DATA const unsigned short idx[] = {0, 1, 2, 0, 2, 3};
    GLuint b[2];
    make_fbo(0, 1);
    begin(27, "vbo-elements", 0);
    glGenBuffers(2, b);
    glBindBuffer(GL_ARRAY_BUFFER, b[0]);
    glBufferData(GL_ARRAY_BUFFER, sizeof v, v, GL_STATIC_DRAW);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, b[1]);
    glBufferData(GL_ELEMENT_ARRAY_BUFFER, sizeof idx, idx, GL_STATIC_DRAW);
    flat(1, 0, 1, 1);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, 0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, 0);
    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    read_back();
    expect("magenta", 32, 32, 0xff00ffff, 2);
    expect("corner", 1, 62, 0xff00ffff, 2);
}

/* case 28/29: render to a texture attachment, then sample it in a second render */
static void case_rtt(void)
{
    GLuint prog = prog_from(FS_TEX, 1);
    GLuint fbo = 0;
    GLuint tex = new_texture(GL_TEXTURE_2D, GL_NEAREST);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, W, H, 0, GL_RGBA, GL_UNSIGNED_BYTE, 0);
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) {
        plog("glprobe: texture framebuffer incomplete\n");
        failures++;
    }
    glViewport(0, 0, W, H);
    begin(28, "rtt", 0);
    flat(1, 1, 0, 1);
    quad(-1, -1, 0, 0, 0);
    flat(0, 1, 1, 1);
    quad(0, 0, 1, 1, 0);
    read_back();
    expect("target yellow", 16, 16, 0xffff00ff, 2);
    expect("target cyan", 48, 48, 0x00ffffff, 2);
    make_fbo(0, 1);
    begin(29, "rtt-sample", 0);
    glBindTexture(GL_TEXTURE_2D, tex);
    draw_textured(prog);
    read_back();
    expect("sampled yellow", 16, 16, 0xffff00ff, 2);
    expect("sampled cyan", 48, 48, 0x00ffffff, 2);
    expect("sampled clear", 48, 16, 0x1c0000ff, 2);
}

/* case 30: a 565 renderbuffer */
static void case_rgb565(void)
{
    fbo_colour_fmt = GL_RGB565;
    make_fbo(0, 1);
    fbo_colour_fmt = GL_RGBA8_OES;
    begin(30, "rgb565", 0);
    flat(1, 0.5f, 0.25f, 1);
    quad(-1, -1, 1, 1, 0);
    read_back();
    expect("565 colour", 32, 32, 0xff8242ff, 4);
}

/* case 31: depth range moves window depth: 0.5 written, an equal depth fails less, a nearer one passes */
static void case_depth_range(void)
{
    make_fbo(GL_DEPTH_COMPONENT16, 1);
    begin(31, "depth-range", GL_DEPTH_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    glDepthRangef(0.5f, 1.0f);
    flat(1, 0, 0, 1);
    quad(-1, -1, 1, 1, -1);
    glDepthRangef(0.0f, 0.5f);
    flat(0, 1, 0, 1);
    quad(-1, -1, 0, 1, 1);
    quad(0, -1, 1, 1, 0.9f);
    glDepthRangef(0.0f, 1.0f);
    glDisable(GL_DEPTH_TEST);
    read_back();
    expect("equal fails", 16, 32, 0xff0000ff, 2);
    expect("nearer passes", 48, 32, 0x00ff00ff, 2);
}

static const char *const VS_PERSP =
    "attribute vec4 pos;\n"
    "attribute vec2 uv;\n"
    "varying vec2 v_uv;\n"
    "void main() { gl_Position = pos; v_uv = uv; }\n";
static const char *const FS_UV =
    "precision highp float;\n"
    "varying vec2 v_uv;\n"
    "void main() { gl_FragColor = vec4(v_uv.x, 0.0, 0.0, 1.0); }\n";

/* case 32: perspective correct varyings: u runs 0 to 1 across a quad whose right edge has w = 3 */
static void case_perspective(void)
{
    GLuint prog = link_prog(VS_PERSP, FS_UV, 1);
    const GLfloat pos[] = {-1, -1, 0, 1, 3, -3, 0, 3, -1, 1, 0, 1, 3, 3, 0, 3};
    const GLfloat uv[] = {0, 0, 1, 0, 0, 1, 1, 1};
    make_fbo(0, 1);
    begin(32, "perspective", 0);
    glUseProgram(prog);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, pos);
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 2, GL_FLOAT, 0, 0, uv);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    read_back();
    /* at window x 32.5 the screen fraction is s = 0.5078 and u = (s / 3) / ((1 - s) + s / 3) = 0.2559 */
    expect("u at the middle", 32, 32, 0x410000ff, 3);
}

static const char *const FS_MATH =
    "precision highp float;\n"
    "uniform float u[4];\n"
    "void main() {\n"
    "  float acc = 0.0;\n"
    "  for (int i = 0; i < 4; i++) acc += u[i];\n"
    "  gl_FragColor = vec4(acc, exp2(-1.0), length(vec2(0.3, 0.4)), clamp(sin(1.5707963), 0.0, 1.0));\n"
    "}\n";

/* case 33: a uniform array loop and built in functions */
static void case_math(void)
{
    static GL_DATA const GLfloat u[4] = {0.1f, 0.2f, 0.3f, 0.15f};
    GLuint prog = prog_from(FS_MATH, 0);
    make_fbo(0, 1);
    begin(33, "math", 0);
    glUseProgram(prog);
    glUniform1fv(glGetUniformLocation(prog, "u"), 4, u);
    quad(-1, -1, 1, 1, 0);
    read_back();
    expect("loop and builtins", 32, 32, 0xbf8080ff, 3);
}

/* case 34: a pvrtc 4 bpp texture: every block's two colours pure red, so every texel decodes red */
static void case_pvrtc(void)
{
    static GL_DATA unsigned blocks[2 * 2 * 2];
    GLuint prog = prog_from(FS_TEX, 1);
    for (int i = 0; i < 4; i++) {
        blocks[2 * i] = 0;                 /* modulation: colour a everywhere */
        blocks[2 * i + 1] = 0xfc00fc00u;   /* colour b and a opaque, rgb 31, 0, 0 */
    }
    make_fbo(0, 1);
    begin(34, "pvrtc", 0);
    new_texture(GL_TEXTURE_2D, GL_NEAREST);
    glCompressedTexImage2D(GL_TEXTURE_2D, 0, GL_COMPRESSED_RGB_PVRTC_4BPPV1_IMG, 8, 8, 0, sizeof blocks, blocks);
    check_gl("glCompressedTexImage2D");
    draw_textured(prog);
    read_back();
    expect("pvrtc red", 32, 32, 0xff0000ff, 3);
}

/*
 * the varying is constant but the fragment compiler cannot know it, so the math stays in the primary program;
 * mediump and lowp vector multiply adds are what the compiler lowers to fmad16 (two f16 lanes per register)
 */
static const char *const VS_HALF =
    "attribute vec4 pos;\n"
    "varying mediump vec4 v;\n"
    "void main() { gl_Position = pos; v = vec4(0.5, 0.25, 0.75, 1.0); }\n";
static const char *const FS_HALF_MAD =
    "precision mediump float;\n"
    "uniform vec4 b, c;\n"
    "varying vec4 v;\n"
    "void main() { gl_FragColor = v * b + c; }\n";
static const char *const FS_HALF_SWZ =
    "precision lowp float;\n"
    "uniform vec4 b, c;\n"
    "varying vec4 v;\n"
    "void main() { gl_FragColor = v.wzyx * b.yxwz * 0.5 + c.zwxy; }\n";
static const char *const FS_HALF_VEC3 =
    "precision mediump float;\n"
    "uniform vec4 b, c;\n"
    "varying vec4 v;\n"
    "void main() { gl_FragColor = vec4(v.xyz * v.www + c.xyz, b.x * c.w + v.y); }\n";

/* draws one third of the target with a half precision program and the shared b, c uniforms */
static void half_strip(const char *fs, float x0, float x1)
{
    GLuint prog = link_prog(VS_HALF, fs, 0);
    glUseProgram(prog);
    glUniform4f(glGetUniformLocation(prog, "b"), 0.5f, 2.0f, 0.5f, 0.5f);
    glUniform4f(glGetUniformLocation(prog, "c"), 0.0f, 0.25f, 0.125f, 0.5f);
    quad(x0, -1, x1, 1, 0);
}

/* case 35: half precision vector math, three strips with vec4, swizzled lowp and vec3 forms */
static void case_half(void)
{
    make_fbo(0, 1);
    begin(35, "half", 0);
    half_strip(FS_HALF_MAD, -1.0f, -1.0f / 3);
    half_strip(FS_HALF_SWZ, -1.0f / 3, 1.0f / 3);
    half_strip(FS_HALF_VEC3, 1.0f / 3, 1.0f);
    read_back();
    expect("vec4 mad", 10, 32, 0x40bf80ff, 3);
    expect("lowp swizzle", 32, 32, 0xffaf1060, 3);
    expect("vec3 and scalar", 54, 32, 0x8080df80, 3);
}

/* mediump forms that exercise fmad16's source selects, modifiers and repeats, one 8 pixel strip each */
static const struct {
    const char *label;
    const char *expr;
    unsigned want;
} HALF_FORMS[] = {
    {"src1 swizzle", "v * b.yxwz + c", 0xff6080ffu},
    {"src0 swizzle", "v.yxwz * b + c", 0x20ff9fdfu},
    {"src2 swizzle", "v * b + c.yxwz", 0x8080df9fu},
    {"src0 lo lo", "v.xxzz * b + c", 0x40ff80dfu},
    {"negated c", "v * b - c", 0x40404000u},
    {"negated v", "-v * b + c + 0.5", 0x40404080u},
    {"chain", "(v * b + c) * v + c", 0x207080ffu},
    {"two products", "v * v + b * c", 0x408f9fffu},
};

/* case 36: one program per form, each in its own strip */
static void case_half_forms(void)
{
    static char src[256];
    make_fbo(0, 1);
    begin(36, "half-forms", 0);
    for (unsigned k = 0; k < sizeof HALF_FORMS / sizeof HALF_FORMS[0]; k++) {
        snprintf(src, sizeof src,
                 "precision mediump float;\nuniform vec4 b, c;\nvarying vec4 v;\n"
                 "void main() { gl_FragColor = %s; }\n", HALF_FORMS[k].expr);
        half_strip(src, -1.0f + (float)k / 4, -1.0f + (float)(k + 1) / 4);
    }
    read_back();
    for (unsigned k = 0; k < sizeof HALF_FORMS / sizeof HALF_FORMS[0]; k++) {
        expect(HALF_FORMS[k].label, (int)(8 * k + 4), 32, HALF_FORMS[k].want, 3);
    }
}

/*
 * case 37: the four framebuffer orientations quartzcore gives a rotated full screen layer. the pbe stores
 * the render turned by 90 degree steps and glReadPixels turns it back, so every orientation reads back the
 * same unrotated pattern only when the renderer's rotated store matches the driver's
 */
static void case_rotation(void)
{
    for (int k = 0; k < 4; k++) {
        static GL_DATA GLint orientation;
        char label[32];
        make_fbo(0, 1);
        orientation = GL_ORIENTATION_0_APPLE + k;
        glFramebufferParameteriAPPLE(GL_FRAMEBUFFER, GL_FRAMEBUFFER_ORIENTATION_APPLE, &orientation);
        check_gl("glFramebufferParameteriAPPLE");
        begin(37, "rotation", 0);
        flat(0, 1, 0, 1);
        quad(-1, 0, 0, 1, 0);           /* top left quarter green */
        flat(0, 0, 1, 1);
        quad(0, -1, 0.5f, -0.5f, 0);    /* a blue block in the bottom row, right of centre */
        read_back();
        snprintf(label, sizeof label, "rot%d green", k);
        expect(label, 8, 48, 0x00ff00ff, 2);
        snprintf(label, sizeof label, "rot%d blue", k);
        expect(label, 40, 8, 0x0000ffff, 2);
        snprintf(label, sizeof label, "rot%d clear", k);
        expect(label, 56, 56, 0x250000ff, 2);
        snprintf(label, sizeof label, "rot%d clear 2", k);
        expect(label, 8, 8, 0x250000ff, 2);
        glFinish();
    }
}

/* clamp, min and max over a varying and a uniform: the compiler's fmaxmin / fminmax operand orders */
static const struct {
    const char *label;
    const char *expr;
    unsigned want;
} MINMAX_FORMS[] = {
    {"clamps", "vec4(clamp(v.xyz, u.x, u.y), min(max(v.w, u.z), u.w))", 0x804d99e6u},
    {"min max", "vec4(min(v.x, u.x), max(v.y, u.y), max(min(v.z, u.w), u.y), min(v.w, u.w))", 0x4d99bfe6u},
    {"bounds varying", "vec4(max(v.x, u.z), min(v.y, u.z), clamp(u.w, v.x, v.z), 1.0)", 0x801abfffu},
};

/* case 38: one highp program per form, each in a third of the target */
static void case_minmax(void)
{
    static char src[320];
    make_fbo(0, 1);
    begin(38, "minmax", 0);
    for (unsigned k = 0; k < sizeof MINMAX_FORMS / sizeof MINMAX_FORMS[0]; k++) {
        snprintf(src, sizeof src,
                 "precision highp float;\nuniform vec4 u;\nvarying vec4 v;\n"
                 "void main() { gl_FragColor = %s; }\n", MINMAX_FORMS[k].expr);
        GLuint prog = link_prog(VS_HALF, src, 0);
        glUseProgram(prog);
        glUniform4f(glGetUniformLocation(prog, "u"), 0.3f, 0.6f, 0.1f, 0.9f);
        quad(-1.0f + (float)k * 2 / 3, -1, -1.0f + (float)(k + 1) * 2 / 3, 1, 0);
    }
    read_back();
    for (unsigned k = 0; k < sizeof MINMAX_FORMS / sizeof MINMAX_FORMS[0]; k++) {
        expect(MINMAX_FORMS[k].label, (int)(21 * k + 10), 32, MINMAX_FORMS[k].want, 3);
    }
}

/* one expression per 8 pixel strip over the constant varying v, with uniforms b and c */
struct strip_form {
    const char *label;
    const char *expr;
    unsigned want;
};

static const struct strip_form LOWP_FORMS[] = {
    {"complement", "(1.0 - v) * b + c", 0x80af50bfu},
    {"alpha bcast b", "v * b.a + c", 0x809f80ffu},
    {"alpha bcast c", "v * b + c.a", 0xffcfffffu},
    {"alpha bcast v", "v.a * b + c", 0xbfbfdfffu},
    {"rgb and alpha", "vec4(v.rgb * b.rgb + c.rgb, v.a * b.a - c.a)", 0x808faf00u},
    {"mix", "mix(b, c, v)", 0x605048bfu},
    {"one minus b", "v * (1.0 - b) + c * b", 0x605048dfu},
    {"negated", "c - v * b", 0x00700040u},
};

static const struct strip_form HALF_SWIZZLE_FORMS[] = {
    {"yyww", "v.yyww * b + c", 0x608fdfffu},
    {"xxxx", "v.xxxx * b + c", 0x809f80ffu},
    {"xy reused", "vec4(v.xy * b.xy + c.xy, v.xy * b.zw + c.zw)", 0x808f80dfu},
    {"hi lo split", "vec4(v.zw * b.xy + c.xy, v.zw * b.zw + c.zw)", 0x9fbfafffu},
    {"b swizzle", "v * b.wzyx + c.xxyy", 0x8070afffu},
};

/* draws each form in its own strip with b = (0.5, 0.25, 0.75, 0.5) and c = (0.25, 0.5, 0.125, 0.75) */
static void form_strips(int number, const char *name, const char *precision, const struct strip_form *forms,
                        unsigned n)
{
    static char src[320];
    make_fbo(0, 1);
    begin(number, name, 0);
    for (unsigned k = 0; k < n; k++) {
        snprintf(src, sizeof src,
                 "precision %s float;\nuniform vec4 b, c;\nvarying vec4 v;\n"
                 "void main() { gl_FragColor = %s; }\n", precision, forms[k].expr);
        GLuint prog = link_prog(VS_HALF, src, 0);
        glUseProgram(prog);
        glUniform4f(glGetUniformLocation(prog, "b"), 0.5f, 0.25f, 0.75f, 0.5f);
        glUniform4f(glGetUniformLocation(prog, "c"), 0.25f, 0.5f, 0.125f, 0.75f);
        quad(-1.0f + (float)k / 4, -1, -1.0f + (float)(k + 1) / 4, 1, 0);
    }
    read_back();
    for (unsigned k = 0; k < n; k++) {
        expect(forms[k].label, (int)(8 * k + 4), 32, forms[k].want, 3);
    }
}

/* case 39: lowp forms whose fpma selects pick complements, alpha broadcasts and negations */
static void case_lowp_forms(void)
{
    form_strips(39, "lowp-forms", "lowp", LOWP_FORMS, sizeof LOWP_FORMS / sizeof LOWP_FORMS[0]);
}

/* case 40: mediump forms that could give an fmad16 a source swizzle */
static void case_half_swizzle(void)
{
    form_strips(40, "half-swizzle", "mediump", HALF_SWIZZLE_FORMS,
                sizeof HALF_SWIZZLE_FORMS / sizeof HALF_SWIZZLE_FORMS[0]);
}

static const struct strip_form FPMA_FORMS[] = {
    {"c alpha bcast", "(v.wzyx * b.yxwz) * 0.5 + c.aaaa", 0xdfefcfefu},
    {"t alpha bcast", "(v.wzyx * b.yxwz).aaaa * 0.5 + c", 0x70af50efu},
    {"mul by c.a", "(v.wzyx * b.yxwz) * c.a + c", 0x70c738ffu},
    {"complement t", "(1.0 - (v.wzyx * b.yxwz)) * 0.5 + c", 0x9fcf8fffu},
    {"complement mul", "(v.wzyx * b.yxwz) * (1.0 - c) + c", 0x70af3cd7u},
    {"complement add", "(v.wzyx * b.yxwz) * 0.5 + (1.0 - c)", 0xdfafef70u},
    {"split alpha", "vec4((v.wzyx * b.yxwz).rgb * 0.5 + c.rgb, (v.wzyx * b.yxwz).a * c.r + c.a)", 0x60af30d7u},
    {"lowp sin", "sin((v.wzyx * b.yxwz)) * 0.5 + c", 0x5fae30eeu},
};

/* case 41: lowp mads over a computed c10 product (case 35's shape), with alpha broadcasts, complements, a split
 * alpha and a lowp sin on each operand: the forms the compiler may give fpma selects other than zero */
static void case_fpma_forms(void)
{
    form_strips(41, "fpma-forms", "lowp", FPMA_FORMS, sizeof FPMA_FORMS / sizeof FPMA_FORMS[0]);
}

/* a check on a queried value rather than a pixel, logged in expect's format */
static void expect_int(const char *label, int got, int want)
{
    int bad = got != want;
    plog("glprobe:   %-14s got %d want %d %s\n", label, got, want, bad ? "FAIL" : "ok");
    failures += bad;
}

/*
 * case 42: the driver takes no precompiled shaders, so every usse program it runs comes from its own compiler.
 * that compiler never emits ima8 (docs/sgx535.md), so an app cannot reach the operand order the interpreter
 * could not verify. no draw: the case only queries
 */
static void case_binary_formats(void)
{
    GLint n = -1;
    stage_case = 42;
    stage = "query";
    plog("glprobe: case 42 binary-formats (pid %d)\n", getpid());
    glGetIntegerv(GL_NUM_SHADER_BINARY_FORMATS, &n);
    expect_int("shader bins", n, 0);
    const char *ext = (const char *)glGetString(GL_EXTENSIONS);
    int has_program_binary = ext && strstr(ext, "GL_OES_get_program_binary") != 0;
    plog("glprobe:   GL_OES_get_program_binary %s\n", has_program_binary ? "listed" : "not listed");
    n = 0;
    if (has_program_binary) {
        n = -1;
        glGetIntegerv(GL_NUM_PROGRAM_BINARY_FORMATS_OES, &n);
    }
    expect_int("program bins", n, 0);
}

/* a quad whose four vertices all carry the colour attribute at location 1 in the given type */
static void colour_quad(float x0, float x1, GLenum type, const void *one_colour)
{
    static GL_DATA unsigned char ub[16];
    static GL_DATA GLfloat fl[16];
    const void *ptr = ub;
    for (int i = 0; i < 4; i++) {
        if (type == GL_FLOAT) {
            for (int c = 0; c < 4; c++) {
                fl[i * 4 + c] = ((const GLfloat *)one_colour)[c];
            }
            ptr = fl;
        } else {
            for (int c = 0; c < 4; c++) {
                ub[i * 4 + c] = ((const unsigned char *)one_colour)[c];
            }
        }
    }
    glEnableVertexAttribArray(1);
    glVertexAttribPointer(1, 4, type, type != GL_FLOAT, 0, ptr);
    quad(x0, -1, x1, 1, 0);
    glDisableVertexAttribArray(1);
}

/*
 * case 43: a vertex colour in its gl order (r g b a) through a lowp or mediump varying straight to the output,
 * as webkit's text colour arrives: each channel distinct, so a renderer that swaps r and b anywhere on the way
 * (attribute fetch, iteration, output pack) fails
 */
static void case_vertex_colour(void)
{
    static const char *const vs_fmt =
        "attribute vec4 pos;\nattribute vec4 col;\nvarying %s vec4 v;\n"
        "void main() { gl_Position = pos; v = col; }\n";
    static const char *const fs_fmt =
        "precision %s float;\nvarying %s vec4 v;\nvoid main() { gl_FragColor = v; }\n";
    static const unsigned char ub_a[4] = {0x20, 0x60, 0xc0, 0xff};
    static const unsigned char ub_b[4] = {0xc0, 0x40, 0x10, 0x80};
    static const GLfloat fl[4] = {0.125f, 0.375f, 0.875f, 1.0f};
    static const struct {
        const char *precision;
        GLenum type;
        const void *colour;
        unsigned want;
        const char *label;
    } strips[] = {
        {"lowp", GL_UNSIGNED_BYTE, ub_a, 0x2060c0ffu, "lowp ubyte"},
        {"mediump", GL_UNSIGNED_BYTE, ub_a, 0x2060c0ffu, "mediump ubyte"},
        {"lowp", GL_FLOAT, fl, 0x2060dfffu, "lowp float"},
        {"lowp", GL_UNSIGNED_BYTE, ub_b, 0xc0401080u, "lowp alpha"},
    };
    static char vs[200], fs[160];
    make_fbo(0, 1);
    begin(43, "vertex-colour", 0);
    for (unsigned k = 0; k < sizeof strips / sizeof strips[0]; k++) {
        snprintf(vs, sizeof vs, vs_fmt, strips[k].precision);
        snprintf(fs, sizeof fs, fs_fmt, strips[k].precision, strips[k].precision);
        glUseProgram(link_named(vs, fs, "col"));
        colour_quad(-1.0f + (float)k / 2, -1.0f + (float)(k + 1) / 2, strips[k].type, strips[k].colour);
    }
    read_back();
    for (unsigned k = 0; k < sizeof strips / sizeof strips[0]; k++) {
        expect(strips[k].label, (int)(16 * k + 8), 32, strips[k].want, 3);
    }
}

#define HEAP_PROGRAMS 256
#define HEAP_STEPS 24

/* the per program constants of case 44: distinct, in [0, 0.3] so every step stays inside [0, 1) */
static float heap_k(unsigned prog, unsigned step, unsigned chan)
{
    return (float)((prog * 7 + step * 13 + chan * 29) % 61) / 200.0f;
}

/*
 * case 44: enough linked programs that the guest's usse code heap passes 64 kb, so doutu task words need the
 * offset's top bits (w0 b4-7) and the vertex tasks' second phase (the colour attribute's conversion) sits past
 * 32 kb. each program has its own vertex shader (a per program offset on the colour) and a 24 step fragment
 * chain, keeps its code alive and draws one 4 x 4 cell; the cpu evaluates the same arithmetic
 */
static void case_code_heap(void)
{
    static const unsigned char col[4] = {0x40, 0x80, 0xc0, 0xff};
    static char vs[256], fs[2048];
    static GL_DATA unsigned char ub[16];
    int bad = 0;
    make_fbo(0, 1);
    begin(44, "code-heap", 0);
    for (int i = 0; i < 4; i++) {
        for (int c = 0; c < 4; c++) {
            ub[i * 4 + c] = col[c];
        }
    }
    for (unsigned p = 0; p < HEAP_PROGRAMS; p++) {
        snprintf(vs, sizeof vs,
                 "attribute vec4 pos;\nattribute vec4 col;\nvarying mediump vec4 v;\n"
                 "void main() { gl_Position = pos; v = col * 0.5 + vec4(%d.0, %d.0, %d.0, 0.0) / 200.0; }\n",
                 (int)(heap_k(p, HEAP_STEPS, 0) * 200.0f + 0.5f), (int)(heap_k(p, HEAP_STEPS, 1) * 200.0f + 0.5f),
                 (int)(heap_k(p, HEAP_STEPS, 2) * 200.0f + 0.5f));
        int n = snprintf(fs, sizeof fs, "precision mediump float;\nvarying vec4 v;\nvoid main() {\n vec4 t = v;\n");
        for (unsigned s = 0; s < HEAP_STEPS && n > 0 && (size_t)n < sizeof fs; s++) {
            n += snprintf(fs + n, sizeof fs - (size_t)n, " t = t * t * 0.5 + vec4(%d.0, %d.0, %d.0, 0.0) / 200.0;\n",
                          (int)(heap_k(p, s, 0) * 200.0f + 0.5f), (int)(heap_k(p, s, 1) * 200.0f + 0.5f),
                          (int)(heap_k(p, s, 2) * 200.0f + 0.5f));
        }
        if (n > 0 && (size_t)n < sizeof fs) {
            snprintf(fs + n, sizeof fs - (size_t)n, " gl_FragColor = vec4(t.rgb, 1.0);\n}\n");
        }
        glUseProgram(link_named(vs, fs, "col"));
        glEnableVertexAttribArray(1);
        glVertexAttribPointer(1, 4, GL_UNSIGNED_BYTE, 1, 0, ub);
        float x0 = -1.0f + (float)(p % 16) / 8, y0 = -1.0f + (float)(p / 16) / 8;
        quad(x0, y0, x0 + 0.125f, y0 + 0.125f, 0);
        glDisableVertexAttribArray(1);
    }
    read_back();
    for (unsigned p = 0; p < HEAP_PROGRAMS; p++) {
        float t[3];
        unsigned want = 0xff;
        for (int c = 0; c < 3; c++) {
            t[c] = (float)col[c] / 255.0f * 0.5f + heap_k(p, HEAP_STEPS, (unsigned)c);
            for (unsigned s = 0; s < HEAP_STEPS; s++) {
                t[c] = t[c] * t[c] * 0.5f + heap_k(p, s, (unsigned)c);
            }
            want |= (unsigned)(t[c] * 255.0f + 0.5f) << (24 - 8 * c);
        }
        int x = (int)(p % 16) * 4 + 2, y = (int)(p / 16) * 4 + 2;
        unsigned got = pixel(x, y);
        int off = 0;
        for (int sft = 0; sft < 32; sft += 8) {
            int a = (int)(got >> sft & 0xff), b = (int)(want >> sft & 0xff);
            off |= a - b > 3 || b - a > 3;
        }
        if (off && bad < 8) {
            plog("glprobe:   program %3u      (%2d,%2d) got %08x want %08x FAIL\n", p, x, y, got, want);
        }
        bad += off;
    }
    plog("glprobe:   %-14s %d of %d cells match %s\n", "programs", HEAP_PROGRAMS - bad, HEAP_PROGRAMS,
         bad ? "FAIL" : "ok");
    failures += bad != 0;
}

/*
 * case 45: linear fog the way unity games write it, a vertex distance subtracted from a uniform end and scaled
 * (the compiler makes it an efo add with a negated source), then a lowp mix by that factor's alpha (a sop3).
 * the clip w comes out of a matrix as in a real vertex shader; four distances, each in its own column. top
 * half: the factors (fog ramps 700 to 200, fade 1000 to 700); bottom half: mix(c, b, fog)
 */
static void case_fog(void)
{
    static const char *const vs_fmt =
        "attribute vec4 pos;\nuniform mat4 m;\nuniform vec4 u;\nvarying %s vec4 v;\n"
        "void main() {\n"
        " vec4 p = m * pos;\n"
        " gl_Position = p;\n"
        " float fog = clamp((u.y - p.w) * u.z, 0.0, 1.0);\n"
        " float fade = clamp((u.x - p.w) * u.w, 0.0, 1.0);\n"
        " v = vec4(fog, fade, 0.0, fog);\n"
        "}\n";
    static const char *const fs_factors =
        "precision mediump float;\nvarying mediump vec4 v;\n"
        "void main() { gl_FragColor = vec4(v.x, v.y, 0.0, 1.0); }\n";
    static const char *const fs_mix =
        "precision lowp float;\nuniform vec4 b, c;\nvarying lowp vec4 v;\n"
        "void main() { gl_FragColor = vec4(mix(c.rgb, b.rgb, v.a), 1.0); }\n";
    static const float dist[4] = {100.0f, 450.0f, 650.0f, 900.0f};
    /* fog = clamp((700 - d) / 500), fade = clamp((1000 - d) / 300); mix of c = (0, 1, 0.25) to b = (1, 0, 0.5) */
    static const unsigned want_factors[4] = {0xffff00ffu, 0x80ff00ffu, 0x1aff00ffu, 0x005500ffu};
    static const unsigned want_mix[4] = {0xff0080ffu, 0x808060ffu, 0x1ae646ffu, 0x00ff40ffu};
    static char vs[320];
    GLuint progs[2];

    make_fbo(0, 1);
    begin(45, "fog", 0);
    snprintf(vs, sizeof vs, vs_fmt, "mediump");
    progs[0] = link_prog(vs, fs_factors, 0);
    snprintf(vs, sizeof vs, vs_fmt, "lowp");
    progs[1] = link_prog(vs, fs_mix, 0);
    for (int half = 0; half < 2; half++) {
        GLuint prog = progs[half];

        glUseProgram(prog);
        glUniform4f(glGetUniformLocation(prog, "u"), 1000.0f, 700.0f, 1.0f / 500.0f, 1.0f / 300.0f);
        if (half) {
            glUniform4f(glGetUniformLocation(prog, "b"), 1.0f, 0.0f, 0.5f, 1.0f);
            glUniform4f(glGetUniformLocation(prog, "c"), 0.0f, 1.0f, 0.25f, 1.0f);
        }
        for (int k = 0; k < 4; k++) {
            /* scales x, y and w alike, so the quad stays where it is drawn and only clip w changes */
            const GLfloat m[16] = {dist[k], 0, 0, 0, 0, dist[k], 0, 0, 0, 0, 0, 0, 0, 0, 0, dist[k]};

            glUniformMatrix4fv(glGetUniformLocation(prog, "m"), 1, 0, m);
            quad(-1.0f + (float)k / 2, half ? -1.0f : 0.0f, -1.0f + (float)(k + 1) / 2, half ? 0.0f : 1.0f, 0);
        }
    }
    read_back();
    for (int k = 0; k < 4; k++) {
        char label[32];

        snprintf(label, sizeof label, "factors d%d", (int)dist[k]);
        expect(label, 16 * k + 8, 48, want_factors[k], 3);
        snprintf(label, sizeof label, "mix d%d", (int)dist[k]);
        expect(label, 16 * k + 8, 16, want_mix[k], 3);
    }
}

/* extension names are separated by spaces, so a name that starts another one's must not count */
static int has_extension(const char *name)
{
    const char *ext = (const char *)glGetString(GL_EXTENSIONS);
    size_t n = strlen(name);

    while (ext && (ext = strstr(ext, name)) != 0) {
        if (ext[n] == ' ' || ext[n] == 0) {
            return 1;
        }
        ext += n;
    }
    plog("glprobe:   skipped, %s is not listed\n", name);
    return 0;
}

/* case 46: what the driver offers, one name per line. nothing is drawn or checked */
static void case_extensions(void)
{
    static char name[96];
    const char *ext = (const char *)glGetString(GL_EXTENSIONS);
    size_t n = 0;

    stage_case = 46;
    stage = "query";
    plog("glprobe: case 46 extensions (pid %d)\n", getpid());
    plog("glprobe:   renderer %s\n", (const char *)glGetString(GL_RENDERER));
    plog("glprobe:   version %s\n", (const char *)glGetString(GL_VERSION));
    for (; ext && *ext; ext++) {
        if (*ext != ' ' && n + 1 < sizeof name) {
            name[n++] = *ext;
        }
        if ((*ext == ' ' || ext[1] == 0) && n) {
            name[n] = 0;
            plog("glprobe:   offers %s\n", name);
            n = 0;
        }
    }
}

/* a program that samples tex with the given sampler precision and scales the colour */
static GLuint sampling_prog(const char *precision, const char *uv, const char *scale)
{
    static char fs[256];

    snprintf(fs, sizeof fs,
             "precision %s float;\nvarying mediump vec2 v_uv;\nuniform %s sampler2D tex;\n"
             "void main() { gl_FragColor = texture2D(tex, %s) * %s; }\n", precision, precision, uv, scale);
    return prog_from(fs, 1);
}

static const struct {
    GLenum fmt;
    unsigned channels;
    const char *label;
} FLOAT_FORMATS[] = {
    {GL_RGBA, 4, "rgba"}, {GL_RGB, 3, "rgb"}, {GL_LUMINANCE_ALPHA, 2, "la"}, {GL_LUMINANCE, 1, "l"}, {GL_ALPHA, 1, "a"},
};

/*
 * cases 47 and 48: float and half float textures. the sampler's precision picks the form in which a sample reaches
 * the shader, and a computed coordinate samples from the program instead of before it. the first three rows hold
 * 1 to 4, beyond what a fixed point path keeps; lowp cannot, so its row holds a quarter of that.
 */
static void float_textures(int number, const char *name, GLenum type, const char *extension)
{
    static const struct {
        const char *precision, *uv, *scale;
        int small;
    } ROWS[] = {
        {"highp", "v_uv", "0.25", 0}, {"mediump", "v_uv", "0.25", 0}, {"mediump", "v_uv * 0.5 + 0.25", "0.25", 0},
        {"lowp", "v_uv", "1.0", 1},
    };
    static const char *const ROW_NAMES[] = {"highp", "mediump", "computed", "lowp"};
    static const unsigned short HALVES[2][4] = {{0x3c00, 0x4000, 0x4200, 0x4400}, {0x3400, 0x3800, 0x3a00, 0x3c00}};
    static const unsigned char LEVELS[4] = {0x40, 0x80, 0xbf, 0xff};
    static GL_DATA float f[4 * 4 * 4];
    static GL_DATA unsigned short h[4 * 4 * 4];

    make_fbo(0, 1);
    begin(number, name, 0);
    if (!has_extension(extension)) {
        return;
    }
    for (unsigned r = 0; r < 4; r++) {
        GLuint prog = sampling_prog(ROWS[r].precision, ROWS[r].uv, ROWS[r].scale);

        for (unsigned i = 0; i < 5; i++) {
            unsigned n = FLOAT_FORMATS[i].channels;

            for (unsigned t = 0; t < 16 * n; t++) {
                f[t] = (float)(t % n + 1) * (ROWS[r].small ? 0.25f : 1.0f);
                h[t] = HALVES[ROWS[r].small][t % n];
            }
            new_texture(GL_TEXTURE_2D, GL_NEAREST);
            glTexImage2D(GL_TEXTURE_2D, 0, (GLint)FLOAT_FORMATS[i].fmt, 4, 4, 0, FLOAT_FORMATS[i].fmt, type,
                         type == GL_FLOAT ? (const void *)f : (const void *)h);
            check_gl(FLOAT_FORMATS[i].label);
            glViewport((GLint)i * 12, (GLint)r * 16, 12, 16);
            draw_textured(prog);
        }
    }
    glViewport(0, 0, W, H);
    read_back();
    for (unsigned r = 0; r < 4; r++) {
        /* a texture without alpha samples as 1, which the first rows scale like the rest */
        unsigned one = ROWS[r].small ? 0xff : 0x40;

        for (unsigned i = 0; i < 5; i++) {
            char label[32];
            unsigned a = LEVELS[0], want = 0;

            switch (FLOAT_FORMATS[i].fmt) {
            case GL_RGBA:
                want = (unsigned)LEVELS[0] << 24 | (unsigned)LEVELS[1] << 16 | (unsigned)LEVELS[2] << 8 | LEVELS[3];
                break;
            case GL_RGB:
                want = (unsigned)LEVELS[0] << 24 | (unsigned)LEVELS[1] << 16 | (unsigned)LEVELS[2] << 8 | one;
                break;
            case GL_LUMINANCE_ALPHA:
                want = a << 24 | a << 16 | a << 8 | LEVELS[1];
                break;
            case GL_LUMINANCE:
                want = a << 24 | a << 16 | a << 8 | one;
                break;
            default:
                want = a;
                break;
            }
            snprintf(label, sizeof label, "%s %s", FLOAT_FORMATS[i].label, ROW_NAMES[r]);
            expect(label, (int)i * 12 + 6, (int)r * 16 + 8, want, 3);
        }
    }
}

static void case_float_tex(void)
{
    float_textures(47, "float-tex", GL_FLOAT, "GL_OES_texture_float");
}

static void case_half_tex(void)
{
    float_textures(48, "half-tex", GL_HALF_FLOAT_OES, "GL_OES_texture_half_float");
}

/* case 49: packed 4:2:2 textures. the driver does no colour conversion: red is cr, green is y, and blue is cb */
static void case_rgb422(void)
{
    static GL_DATA const unsigned char uyvy[] = {
        0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80,
        0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80,
    };
    static GL_DATA const unsigned char yuyv[] = {
        0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0,
        0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0, 0x80, 0x40, 0x80, 0xc0,
    };
    static const char *const PRECISIONS[2] = {"lowp", "mediump"};

    make_fbo(0, 1);
    begin(49, "rgb422", 0);
    if (!has_extension("GL_APPLE_rgb_422")) {
        return;
    }
    for (int p = 0; p < 2; p++) {
        GLuint prog = sampling_prog(PRECISIONS[p], "v_uv", "1.0");

        for (int i = 0; i < 2; i++) {
            new_texture(GL_TEXTURE_2D, GL_NEAREST);
            glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB, 4, 4, 0, GL_RGB_422_APPLE,
                         i ? GL_UNSIGNED_SHORT_8_8_REV_APPLE : GL_UNSIGNED_SHORT_8_8_APPLE, i ? yuyv : uyvy);
            check_gl("glTexImage2D 422");
            glViewport(i * 32, p * 32, 32, 32);
            draw_textured(prog);
        }
    }
    glViewport(0, 0, W, H);
    read_back();
    for (int p = 0; p < 2; p++) {
        expect(p ? "uyvy mediump" : "uyvy lowp", 16, p * 32 + 16, 0xc08040ff, 3);
        expect(p ? "yuyv mediump" : "yuyv lowp", 48, p * 32 + 16, 0xc08040ff, 3);
    }
}

/* cases 50 and 51: a half float render target, checked by drawing it at a quarter so values above 1 must survive */
static void case_half_target(void)
{
    static const char *const fs =
        "precision mediump float;\nuniform mediump vec4 col;\nvoid main() { gl_FragColor = col; }\n";
    GLuint fbo = 0;

    stage_case = 50;
    stage = "setup";
    if (!has_extension("GL_EXT_color_buffer_half_float") || !has_extension("GL_OES_texture_half_float")) {
        return;
    }
    GLuint prog = prog_from(fs, 0);
    GLuint tex = new_texture(GL_TEXTURE_2D, GL_NEAREST);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, W, H, 0, GL_RGBA, GL_HALF_FLOAT_OES, 0);
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) {
        plog("glprobe: half float framebuffer incomplete\n");
        failures++;
        return;
    }
    glViewport(0, 0, W, H);
    begin(50, "half-target", 0);
    glUseProgram(prog);
    glUniform4f(glGetUniformLocation(prog, "col"), 1.0f, 2.0f, 3.0f, 4.0f);
    quad(-1, -1, 0, 1, 0);
    glFlush();
    make_fbo(0, 1);
    begin(51, "half-sample", 0);
    glBindTexture(GL_TEXTURE_2D, tex);
    draw_textured(sampling_prog("mediump", "v_uv", "0.25"));
    read_back();
    expect("beyond one", 16, 32, 0x4080bfff, 3);
    expect("cleared", 48, 32, 0x0d000040, 2);
}

/*
 * case 52: vertices from 3, 4, 6, and 8 buffers, each with its own stride. every value read from its own place is 1
 * and what lies between is 0, so a wrong stride darkens the quad.
 */
#define STREAMS_MAX 8
static void case_streams(void)
{
    static const int COUNTS[4] = {3, 4, 6, 8};
    static GL_DATA const GLfloat corners[] = {-1, -1, 1, -1, -1, 1, 1, 1};
    static GL_DATA GLfloat data[4 * (STREAMS_MAX + 2)];
    static char vs[768];

    make_fbo(0, 1);
    begin(52, "streams", 0);
    for (int k = 0; k < 4; k++) {
        GLuint buffers[STREAMS_MAX];
        int n = snprintf(vs, sizeof vs, "attribute vec4 pos;\nvarying mediump vec4 v;\n");

        for (int a = 1; a < COUNTS[k]; a++) {
            n += snprintf(vs + n, sizeof vs - (size_t)n, "attribute float a%d;\n", a);
        }
        n += snprintf(vs + n, sizeof vs - (size_t)n, "void main() {\n gl_Position = pos;\n float s = 0.0;\n");
        for (int a = 1; a < COUNTS[k]; a++) {
            n += snprintf(vs + n, sizeof vs - (size_t)n, " s += a%d;\n", a);
        }
        snprintf(vs + n, sizeof vs - (size_t)n, " v = vec4(s / %d.0, 0.5, 0.0, 1.0);\n}\n", COUNTS[k] - 1);
        GLuint prog = link_prog(vs, "varying mediump vec4 v;\nvoid main() { gl_FragColor = v; }\n", 0);

        glUseProgram(prog);
        glGenBuffers(COUNTS[k], buffers);
        glBindBuffer(GL_ARRAY_BUFFER, buffers[0]);
        glBufferData(GL_ARRAY_BUFFER, sizeof corners, corners, GL_STATIC_DRAW);
        glEnableVertexAttribArray(0);
        glVertexAttribPointer(0, 2, GL_FLOAT, 0, 0, 0);
        for (int a = 1; a < COUNTS[k]; a++) {
            char name[8];
            int words = a + 2;

            for (int i = 0; i < 4 * words; i++) {
                data[i] = i % words == 0 ? 1.0f : 0.0f;
            }
            snprintf(name, sizeof name, "a%d", a);
            GLuint at = (GLuint)glGetAttribLocation(prog, name);
            glBindBuffer(GL_ARRAY_BUFFER, buffers[a]);
            glBufferData(GL_ARRAY_BUFFER, 4 * words * 4, data, GL_STATIC_DRAW);
            glEnableVertexAttribArray(at);
            glVertexAttribPointer(at, 1, GL_FLOAT, 0, words * 4, 0);
        }
        glViewport((k & 1) * 32, (k >> 1) * 32, 32, 32);
        glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
        for (GLuint a = 1; a < STREAMS_MAX; a++) {
            glDisableVertexAttribArray(a);
        }
        glBindBuffer(GL_ARRAY_BUFFER, 0);
    }
    glViewport(0, 0, W, H);
    read_back();
    for (int k = 0; k < 4; k++) {
        char label[32];

        snprintf(label, sizeof label, "%d buffers", COUNTS[k]);
        expect(label, (k & 1) * 32 + 4, (k >> 1) * 32 + 4, 0xff8000ff, 2);
        expect(label, (k & 1) * 32 + 27, (k >> 1) * 32 + 27, 0xff8000ff, 2);
    }
}

/* case 53: polygon offset by slope alone, on a plane slanted in depth. the factors differ in size, so a capture
 * shows where the state words keep them */
static void case_slope_bias(void)
{
    static GL_DATA const GLfloat plane[] = {-1, -1, -0.5f, 1, 1, -1, 0.5f, 1, -1, 1, -0.5f, 1, 1, 1, 0.5f, 1};

    make_fbo(GL_DEPTH_COMPONENT16, 1);
    begin(53, "slope-bias", GL_DEPTH_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    glEnable(GL_SCISSOR_TEST);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, plane);
    glScissor(0, 0, W, H);
    flat(1, 0, 0, 1);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    glEnable(GL_POLYGON_OFFSET_FILL);
    glPolygonOffset(-3.0f, 0.0f);
    glScissor(0, 0, W / 2, H);
    flat(0, 1, 0, 1);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    glPolygonOffset(5.0f, 0.0f);
    glScissor(W / 2, 0, W / 2, H);
    flat(0, 0, 1, 1);
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
    glDisable(GL_POLYGON_OFFSET_FILL);
    glDisable(GL_SCISSOR_TEST);
    glDisable(GL_DEPTH_TEST);
    read_back();
    expect("pulled green", 16, 32, 0x00ff00ff, 2);
    expect("pushed red", 48, 32, 0xff0000ff, 2);
}

/* case 54: mipmaps made by the driver, down to targets smaller than a tile of the gpu. the left half of the texture is
 * white and the right half blue, so every level but the last keeps two flat halves */
static void case_small_copies(void)
{
    static GL_DATA unsigned char texels[16 * 16 * 4];
    GLuint tex;

    for (int i = 0; i < 16 * 16; i++) {
        texels[4 * i] = texels[4 * i + 1] = i % 16 < 8 ? 255 : 0;
        texels[4 * i + 2] = texels[4 * i + 3] = 255;
    }
    make_fbo(0, 1);
    begin(54, "small-copies", 0);
    glGenTextures(1, &tex);
    glBindTexture(GL_TEXTURE_2D, tex);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST_MIPMAP_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 16, 16, 0, GL_RGBA, GL_UNSIGNED_BYTE, texels);
    glGenerateMipmap(GL_TEXTURE_2D);
    check_gl("glGenerateMipmap");
    glViewport(0, 32, 16, 16);
    draw_textured(tex_prog);
    glViewport(16, 32, 8, 8);
    draw_textured(tex_prog);
    glViewport(24, 32, 4, 4);
    draw_textured(tex_prog);
    glViewport(28, 32, 2, 2);
    draw_textured(tex_prog);
    glViewport(0, 0, W, H);
    read_back();
    expect("level 0 white", 4, 40, 0xffffffff, 2);
    expect("level 0 blue", 12, 40, 0x0000ffff, 2);
    expect("level 1 white", 17, 36, 0xffffffff, 2);
    expect("level 1 blue", 22, 36, 0x0000ffff, 2);
    expect("level 2 white", 24, 34, 0xffffffff, 2);
    expect("level 2 blue", 27, 34, 0x0000ffff, 2);
    expect("level 3 white", 28, 33, 0xffffffff, 2);
    expect("level 3 blue", 29, 33, 0x0000ffff, 2);
}

/* case 55: a depth buffer the app gives up after the frame, as games do, needs no store */
static void case_depth_discard(void)
{
    static const GLenum depth = GL_DEPTH_ATTACHMENT;

    make_fbo(GL_DEPTH_COMPONENT16, 1);
    begin(55, "depth-discard", GL_DEPTH_BUFFER_BIT);
    glEnable(GL_DEPTH_TEST);
    glDepthFunc(GL_LESS);
    flat(0, 1, 0, 1);
    quad(-1, -1, 0, 1, 0.25f);
    flat(1, 0, 0, 1);
    quad(-1, -1, 1, 1, 0.5f);
    glDisable(GL_DEPTH_TEST);
    glDiscardFramebufferEXT(GL_FRAMEBUFFER, 1, &depth);
    check_gl("glDiscardFramebufferEXT");
    read_back();
    expect("near green", 16, 32, 0x00ff00ff, 2);
    expect("far red", 48, 32, 0xff0000ff, 2);
}

/* case 56: indices that start in the middle of a word of their buffer, as in games that keep many objects in one buffer.
 * read one index early, the draw loses its right top corner */
static void case_index_offset(void)
{
    static GL_DATA const GLfloat v[] = {-1, -1, 0, 1, 1, -1, 0, 1, 1, 1, 0, 1, -1, 1, 0, 1};
    static GL_DATA const unsigned short idx[] = {3, 0, 1, 2, 0, 2, 3};
    GLuint b[2];

    make_fbo(0, 1);
    begin(56, "index-offset", 0);
    glGenBuffers(2, b);
    glBindBuffer(GL_ARRAY_BUFFER, b[0]);
    glBufferData(GL_ARRAY_BUFFER, sizeof v, v, GL_STATIC_DRAW);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, b[1]);
    glBufferData(GL_ELEMENT_ARRAY_BUFFER, sizeof idx, idx, GL_STATIC_DRAW);
    flat(1, 0, 1, 1);
    glEnableVertexAttribArray(0);
    glVertexAttribPointer(0, 4, GL_FLOAT, 0, 0, 0);
    glDrawElements(GL_TRIANGLES, 6, GL_UNSIGNED_SHORT, (const void *)sizeof idx[0]);
    glBindBuffer(GL_ARRAY_BUFFER, 0);
    glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0);
    read_back();
    expect("left bottom", 1, 1, 0xff00ffff, 2);
    expect("right bottom", 62, 1, 0xff00ffff, 2);
    expect("left top", 1, 62, 0xff00ffff, 2);
    expect("right top", 62, 62, 0xff00ffff, 2);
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
    {"layout", case_layout},
    {"blend-alpha", case_blend_alpha},
    {"blend-add", case_blend_add},
    {"discard", case_discard},
    {"scissor", case_scissor},
    {"colormask", case_colormask},
    {"stencil", case_stencil},
    {"cull", case_cull},
    {"frontfacing", case_facing},
    {"fragcoord", case_fragcoord},
    {"points", case_points},
    {"lines", case_lines},
    {"tex-formats", case_tex_formats},
    {"mipmap", case_mipmap},
    {"cube", case_cube},
    {"npot", case_npot},
    {"vbo-elements", case_vbo},
    {"rtt", case_rtt},
    {"rgb565", case_rgb565},
    {"depth-range", case_depth_range},
    {"perspective", case_perspective},
    {"math", case_math},
    {"pvrtc", case_pvrtc},
    {"half", case_half},
    {"half-forms", case_half_forms},
    {"rotation", case_rotation},
    {"minmax", case_minmax},
    {"lowp-forms", case_lowp_forms},
    {"half-swizzle", case_half_swizzle},
    {"fpma-forms", case_fpma_forms},
    {"binary-formats", case_binary_formats},
    {"vertex-colour", case_vertex_colour},
    {"code-heap", case_code_heap},
    {"fog", case_fog},
    {"extensions", case_extensions},
    {"float-tex", case_float_tex},
    {"half-tex", case_half_tex},
    {"rgb422", case_rgb422},
    {"half-target", case_half_target},
    {"streams", case_streams},
    {"slope-bias", case_slope_bias},
    {"small-copies", case_small_copies},
    {"depth-discard", case_depth_discard},
    {"index-offset", case_index_offset},
};

int main(int argc, char **argv)
{
    log_fd = open(LOG_PATH, O_WRONLY | O_CREAT | O_APPEND, 0644);
    catch_signals();
    plog("glprobe: start pid %d\n", getpid());
    stage = "delay";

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

    stage = "context";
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
        stage = "glFinish";
        glFinish();
        stage = "between cases";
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
