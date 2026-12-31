"""launch the emulator in a window with a persistent nand image.

the nand model writes guest flash programs and erases straight through to its
backing file, so persistence only needs a private, writable copy of a built
image: the base image stays pristine and can be rebuilt or reused for resets.
"""
from __future__ import annotations

import errno
import fcntl
import ipaddress
import os
import re
import signal
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterator
from contextlib import contextmanager

from . import kernelboot, paths
from .devices import DEFAULT_PHONE, IPHONE4, Device

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QEMU = ROOT / "build" / "qemu" / "qemu-system-arm"
# built by ./fourscore setup; FOURSCORE_HOME moves them
DEFAULT_BUNDLE = paths.bundle_path()
DEFAULT_BASE = paths.base_image_path()
DEFAULT_STATE_DIR = paths.state_dir()
SETUP_HINT = "no phone built yet, run ./fourscore setup (see README.md)"
STATE_IMAGE_NAME = "nand.img"
# held for as long as a run uses a state directory; two qemus writing one nand image would corrupt it
STATE_LOCK_NAME = "run.lock"
# the boot bundle copy that carries this run's location, written next to the run logs
LOCATED_BUNDLE_NAME = "boot-located.fsb"
# the copy with the boot arguments its device always gets
DEVICE_BUNDLE_NAME = "boot-device.fsb"
# the copy that boots with a black logo on white
WHITE_BUNDLE_NAME = "boot-white.fsb"
# kernel argument the guest location helper reads (see location.py, tools/guestlocation)
LOCATION_BOOT_ARG = "fs_location"
# window class of the qemu window, matched by the desktop launcher's StartupWMClass
APP_ID = "fourscore"

# copy in large slices so progress reports stay cheap on multi gigabyte images
_COPY_CHUNK = 64 << 20

NET_MODES = ("user", "none")
# cpu = software renderer, vulkan = pixel stage on the host gpu (falls back to the cpu without one)
RENDERERS = ("cpu", "vulkan")
# device frames drawn around the screen (assets/skins/<name>/skin.json); none shows the bare panel
SKINS_DIR = ROOT / "assets" / "skins"
SKINS = ("black", "white", "none")
# host audio drivers for the speaker and microphone; none still runs the guest audio clock, with
# silent playback and recorded silence
AUDIO_DRIVERS = ("pipewire", "pa", "alsa", "sdl", "none")
AUDIODEV_ID = "snd0"


def skin_layout(name: str, skins_dir: Path = SKINS_DIR) -> Path | None:
    """the layout file of a device frame, or None for the bare panel."""
    if name not in SKINS:
        raise LaunchError(f"skin {name!r} is not one of {', '.join(SKINS)}")
    if name == "none":
        return None
    return skins_dir / name / "skin.json"


def default_render_cache(phone: str = DEFAULT_PHONE) -> Path:
    """where the vulkan renderer keeps compiled pipelines between runs, so a boot does not compile them again.

    each phone has its own file, since both can run at once and the last one to exit would win."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    name = "sgx-vk" if phone == DEFAULT_PHONE else f"sgx-vk-{phone}"
    return Path(base) / "fourscore" / name


# slirp's hostfwd syntax: [tcp|udp]:[hostaddr]:hostport-[guestaddr]:guestport
_HOSTFWD_RE = re.compile(r"(tcp|udp)?:([0-9.]*):(\d{1,5})-([0-9.]*):(\d{1,5})")


class LaunchError(Exception):
    """a user facing problem with the launch inputs or the state image."""


def _data_extents(fd: int, size: int) -> list[tuple[int, int]]:
    """allocated (offset, length) ranges of a file, holes skipped."""
    extents: list[tuple[int, int]] = []
    pos = 0
    while pos < size:
        try:
            start = os.lseek(fd, pos, os.SEEK_DATA)
        except OSError as e:
            # enxio means no data after pos, the rest of the file is a hole
            if e.errno == errno.ENXIO:
                break
            raise
        end = os.lseek(fd, start, os.SEEK_HOLE)
        extents.append((start, end - start))
        pos = end
    return extents


# copy_file_range refuses these (cross filesystem copies, filesystems without support)
_NO_COPY_RANGE = (errno.EXDEV, errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL)


def _copy_range(fin: int, fout: int, n: int, off: int, kernel: list[bool]) -> int:
    """copies up to n bytes at off between the same offsets, in kernel when it can.

    kernel holds one flag that drops to False the first time the kernel refuses,
    so later chunks go straight to the read and write fallback."""
    if kernel[0]:
        try:
            return os.copy_file_range(fin, fout, n, off, off)
        except OSError as exc:
            if exc.errno not in _NO_COPY_RANGE:
                raise
            kernel[0] = False
    data = os.pread(fin, n, off)
    return os.pwrite(fout, data, off) if data else 0


def sparse_copy(src: Path, dst: Path,
                progress: Callable[[int, int], None] | None = None) -> None:
    """copy src to dst keeping holes, written to a temporary name and renamed
    so an interrupted copy never leaves a truncated image behind."""
    tmp = dst.with_name(dst.name + ".partial")
    with open(src, "rb") as fin:
        size = os.fstat(fin.fileno()).st_size
        extents = _data_extents(fin.fileno(), size)
        total = sum(n for _, n in extents)
        done = 0
        kernel = [True]
        try:
            with open(tmp, "wb") as fout:
                fout.truncate(size)
                for off, length in extents:
                    end = off + length
                    while off < end:
                        n = min(_COPY_CHUNK, end - off)
                        copied = _copy_range(fin.fileno(), fout.fileno(), n, off, kernel)
                        if copied <= 0:
                            raise LaunchError(f"short copy from {src} at offset {off:#x}")
                        off += copied
                        done += copied
                        if progress is not None:
                            progress(done, total)
                fout.flush()
                os.fsync(fout.fileno())
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


def ensure_state_image(base: Path, state_dir: Path, reset: bool = False,
                       progress: Callable[[int, int], None] | None = None) -> tuple[Path, bool]:
    """return the persistent nand image, created from base on first use or reset.

    the second value says whether a fresh copy was made."""
    image = state_dir / STATE_IMAGE_NAME
    if image.exists() and not reset:
        if not image.is_file():
            raise LaunchError(f"{image} exists but is not a regular file")
        return image, False
    if not base.is_file():
        raise LaunchError(f"base nand image {base} not found: {SETUP_HINT}")
    state_dir.mkdir(parents=True, exist_ok=True)
    # a reset removes the old image first so a failed copy cannot be mistaken for saved state
    image.unlink(missing_ok=True)
    sparse_copy(base, image, progress)
    return image, True


@dataclass
class LaunchConfig:
    device: Device = IPHONE4
    qemu: Path = DEFAULT_QEMU
    bundle: Path = DEFAULT_BUNDLE
    nand: Path = DEFAULT_BASE
    log_dir: Path = DEFAULT_STATE_DIR
    ephemeral: bool = False
    display: str = "sdl"
    qmp: Path | None = None
    # user = slirp nat behind the emulated access point, none = no network backend
    net: str = "user"
    hostfwd: list[str] = field(default_factory=list)
    renderer: str = "cpu"
    skin: str = "black"
    audio: str = "pipewire"
    # whether the headset controller reports headphones in the jack, which moves ios to its headphone route
    headphones: bool = False
    skins_dir: Path = SKINS_DIR
    # pipeline cache file of the vulkan renderer; its spir-v sits next to it in <path>-spv
    render_cache: Path | None = None
    extra: list[str] = field(default_factory=list)
    # descriptors qemu inherits, such as the state lock, so they live exactly as long as qemu does
    inherit_fds: tuple[int, ...] = ()
    # "LAT,LON" the phone reports this boot; None boots the bundle untouched, which stops any simulation
    location: str | None = None
    # web remote port and the 0600 file with its access code; None leaves the remote off
    remote_port: int | None = None
    remote_code_file: Path | None = None

    def layout(self) -> Path | None:
        """the layout file of the phone's chosen frame, or None for the bare panel."""
        return skin_layout(self.skin, self.skins_dir / self.device.skins_folder)


@contextmanager
def state_lock(state_dir: Path) -> Iterator[int]:
    """holds the run lock of a state directory and yields its descriptor.

    an advisory flock dies with the last process holding the descriptor, so a
    crashed run never leaves a stale lock behind; handing the descriptor to qemu
    keeps the lock held even if the launcher itself is killed first."""
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / STATE_LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LaunchError(f"the phone in {state_dir} is already running; close its window first") from None
        yield fd
    finally:
        os.close(fd)


def qemu_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """the environment for qemu, with sdl's window class set unless the caller chose one.

    sdl reads the class from the environment on both wayland (app id) and x11 (wm class).
    on a wayland session with xwayland, the window goes through x11 (see _prefer_x11)."""
    env = dict(os.environ if base is None else base)
    for key in ("SDL_VIDEO_WAYLAND_WMCLASS", "SDL_VIDEO_X11_WMCLASS"):
        env.setdefault(key, APP_ID)
    _prefer_x11(env)
    return env


def _prefer_x11(env: dict[str, str]) -> None:
    """route sdl and mesa egl through xwayland when the session offers it.

    mesa 26.2 segfaults inside its wayland egl platform when sdl2 creates the window, and egl
    picks wayland from WAYLAND_DISPLAY even when sdl itself is told to use x11, so both are
    redirected and WAYLAND_DISPLAY is hidden from qemu. a caller who chose an sdl video driver,
    or a session without xwayland, is left untouched."""
    if "SDL_VIDEODRIVER" in env or not env.get("WAYLAND_DISPLAY") or not env.get("DISPLAY"):
        return
    del env["WAYLAND_DISPLAY"]
    env["SDL_VIDEODRIVER"] = "x11"
    env["EGL_PLATFORM"] = "x11"


def normalize_hostfwd(rule: str) -> str:
    """checks one port forward and binds it to loopback unless a host address is given.

    the rule is spliced into a comma separated qemu option, so anything outside the
    strict syntax is refused rather than passed on; an empty host address would make
    slirp listen on every interface and expose the phone to the local network.
    """
    m = _HOSTFWD_RE.fullmatch(rule)
    if m is None:
        raise LaunchError(f"port forward {rule!r} is not [tcp|udp]:[hostaddr]:hostport-[guestaddr]:guestport")
    proto, host, hport, guest, gport = m.groups()
    for addr in (host, guest):
        if addr:
            try:
                ipaddress.IPv4Address(addr)
            except ValueError:
                raise LaunchError(f"port forward {rule!r} has a bad address {addr!r}") from None
    for port in (hport, gport):
        if not 1 <= int(port) <= 65535:
            raise LaunchError(f"port forward {rule!r} has a port outside 1 to 65535")
    return f"{proto or 'tcp'}:{host or '127.0.0.1'}:{int(hport)}-{guest}:{int(gport)}"


def nic_option(cfg: LaunchConfig) -> list[str]:
    """qemu arguments that put a network behind the wi-fi chip's access point."""
    if cfg.net == "none":
        # without any network option qemu would add its default user mode nic
        return ["-nic", "none"]
    if cfg.net != "user":
        raise LaunchError(f"network mode {cfg.net!r} is not one of {', '.join(NET_MODES)}")
    opt = f"user,model={cfg.device.wifi_nic}"
    for rule in cfg.hostfwd:
        opt += f",hostfwd={normalize_hostfwd(rule)}"
    return ["-nic", opt]


def build_argv(cfg: LaunchConfig) -> list[str]:
    """qemu command line for an interactive run."""
    # erases become holes, so the sparse state image only holds live flash pages
    drive = f"if=mtd,file={cfg.nand},format=raw,discard=unmap"
    if cfg.ephemeral:
        drive += ",snapshot=on"
    if cfg.display == "none":
        display = "none"
    else:
        # the phone has a touch panel and no pointer of its own, so the host cursor
        # must stay visible over the window; sdl hides it in absolute mode otherwise
        display = f"{cfg.display},show-cursor=on"
    if cfg.audio not in AUDIO_DRIVERS:
        raise LaunchError(f"audio driver {cfg.audio!r} is not one of {', '.join(AUDIO_DRIVERS)}")
    machine = f"{cfg.device.machine},boot-bundle={cfg.bundle},audiodev={AUDIODEV_ID}"
    layout = cfg.layout()
    if layout is not None:
        # qemu splits option values at commas, so such a path would silently set the wrong property
        if "," in str(layout):
            raise LaunchError(f"skin layout path {layout} must not contain a comma")
        machine += f",skin={layout}"
    if cfg.remote_port is not None:
        if cfg.remote_code_file is None:
            raise LaunchError("the web remote needs its access code file")
        # qemu splits option values at commas, so such a path would silently set the wrong property
        if "," in str(cfg.remote_code_file):
            raise LaunchError(f"remote code path {cfg.remote_code_file} must not contain a comma")
        machine += f",remote-port={cfg.remote_port},remote-token-file={cfg.remote_code_file}"
    argv = [
        str(cfg.qemu),
        "-M", machine,
        "-name", "Fourscore",
        # the guest powers off through the pmu and qemu exits; a guest restart does not
        # come back up in this machine yet, so it ends the run the same way
        "-no-reboot",
        "-drive", drive,
        "-display", display,
        "-serial", f"file:{cfg.log_dir / 'uart0.log'}",
        "-serial", f"file:{cfg.log_dir / 'uart1.log'}",
        "-d", "guest_errors",
        "-D", str(cfg.log_dir / "qemu.log"),
    ]
    argv += ["-audiodev", f"{cfg.audio},id={AUDIODEV_ID}"]
    if cfg.headphones and cfg.device.headset is not None:
        argv += ["-global", f"{cfg.device.headset}.headphones=on"]
    if cfg.qmp is not None:
        argv += ["-qmp", f"unix:{cfg.qmp},server,nowait"]
    argv += nic_option(cfg)
    if cfg.renderer not in RENDERERS:
        raise LaunchError(f"renderer {cfg.renderer!r} is not one of {', '.join(RENDERERS)}")
    if cfg.renderer != "cpu":
        argv += ["-global", f"{cfg.device.gpu}.renderer={cfg.renderer}"]
        if cfg.render_cache is not None:
            # qemu splits option values at commas, so such a path would silently set the wrong property
            if "," in str(cfg.render_cache):
                raise LaunchError(f"render cache path {cfg.render_cache} must not contain a comma")
            argv += ["-global", f"{cfg.device.gpu}.render-cache={cfg.render_cache}"]
    return argv + cfg.extra


def check_inputs(cfg: LaunchConfig) -> None:
    if not cfg.qemu.is_file() or not os.access(cfg.qemu, os.X_OK):
        raise LaunchError(f"qemu binary {cfg.qemu} not found or not executable (build it with ninja -C build/qemu)")
    if not cfg.bundle.is_file():
        raise LaunchError(f"boot bundle {cfg.bundle} not found: {SETUP_HINT}")
    if not cfg.nand.is_file():
        raise LaunchError(f"nand image {cfg.nand} not found")
    layout = cfg.layout()
    if layout is not None and not layout.is_file():
        raise LaunchError(f"skin layout {layout} not found")
    if cfg.qmp is not None and len(os.fsencode(cfg.qmp)) >= 108:
        raise LaunchError(f"qmp socket path {cfg.qmp} is longer than the 107 byte unix socket limit")


def located_bundle(bundle: Path, location: str, out_dir: Path) -> Path:
    """writes a copy of the bundle whose kernel command line carries the location, and returns its path."""
    try:
        parsed = kernelboot.Bundle.parse(bundle.read_bytes())
        located = kernelboot.with_boot_arg(parsed, LOCATION_BOOT_ARG, location)
    except kernelboot.KernelBootError as exc:
        raise LaunchError(f"cannot add the location to {bundle}: {exc}") from exc
    return _write_bundle(located, out_dir / LOCATED_BUNDLE_NAME)


def device_bundle(bundle: Path, device: Device, out_dir: Path) -> Path:
    """writes a copy of the bundle whose kernel command line has the device's launch_boot_args, and returns its path."""
    try:
        parsed = kernelboot.Bundle.parse(bundle.read_bytes())
        for key, value in device.launch_boot_args:
            parsed = kernelboot.with_boot_arg(parsed, key, value)
    except kernelboot.KernelBootError as exc:
        raise LaunchError(f"cannot add boot arguments to {bundle}: {exc}") from exc
    return _write_bundle(parsed, out_dir / DEVICE_BUNDLE_NAME)


def white_bundle(bundle: Path, device: Device, out_dir: Path) -> Path:
    """writes a copy of the bundle that boots with a black logo on white, and returns its path."""
    try:
        white = kernelboot.with_white_boot(kernelboot.Bundle.parse(bundle.read_bytes()), device.memory)
    except ValueError as exc:
        raise LaunchError(f"{bundle}: {exc}") from exc
    return _write_bundle(white, out_dir / WHITE_BUNDLE_NAME)


def _write_bundle(bundle: kernelboot.Bundle, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".partial")
    tmp.write_bytes(bundle.serialize())
    os.replace(tmp, out)
    return out


def run(cfg: LaunchConfig) -> int:
    """start qemu in the foreground and return its exit status.

    closing the window or ctrl+c ends qemu normally, which flushes the image."""
    check_inputs(cfg)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    if cfg.renderer != "cpu" and cfg.render_cache is not None:
        cfg.render_cache.parent.mkdir(parents=True, exist_ok=True)
    if cfg.qmp is not None:
        cfg.qmp.unlink(missing_ok=True)
    if cfg.device.launch_boot_args:
        cfg = replace(cfg, bundle=device_bundle(cfg.bundle, cfg.device, cfg.log_dir))
    if cfg.skin == "white" and cfg.device.white_boot:
        cfg = replace(cfg, bundle=white_bundle(cfg.bundle, cfg.device, cfg.log_dir))
    if cfg.location is not None:
        cfg = replace(cfg, bundle=located_bundle(cfg.bundle, cfg.location, cfg.log_dir))
    proc = subprocess.Popen(build_argv(cfg), env=qemu_env(), pass_fds=cfg.inherit_fds)
    # qemu gets ctrl+c from the terminal itself and shuts down cleanly; ignoring it
    # here keeps the launcher alive long enough to report the exit status
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        return proc.wait()
    finally:
        signal.signal(signal.SIGINT, old)
