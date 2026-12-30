"""the setup window: pick the firmware files, build the phone, then start it.

SetupModel holds every decision and runs the slow work (hashing the ipsw, the
build) on worker threads. it never touches tk, so tests drive it directly.
SetupWindow only draws the model and forwards clicks. tk is not thread safe, so
workers post events on a queue and the window applies them from its own thread
through SetupModel.pump.
"""
from __future__ import annotations

import enum
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import IO, Any, Callable, Union

from . import desktop, ios5, ios7, launch, launchprefs, location, paths, setup
from .devices import DEFAULT_PHONE, DEVICES, Device, Firmware

# key lists are a few kilobytes; skipping big json keeps the search instant
MAX_KEYS_BYTES = 1 << 20
# bounds the scan of a crowded downloads folder
MAX_JSON_PER_DIR = 200
PROJECT_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = Path(__file__).resolve().parents[1]
# how often the window drains worker events; fast enough that progress looks smooth
POLL_MS = 50
# the log keeps the tail only; a full nand build prints far less, this guards runaway output
MAX_LOG_LINES = 5000
# made by tools/skins/make_chooser.py, one per window scale
CHOOSER_PICTURES = PROJECT_ROOT / "assets" / "chooser"

IPSW, KEYS, PAYLOAD = "ipsw", "keys", "payload"


class Outcome(enum.Enum):
    CLOSED = "closed"
    BUILT = "built"
    START = "start"


class GuiUnavailable(Exception):
    """raised when no window can be opened (no display, or tkinter missing)."""


class RowState(enum.Enum):
    EMPTY = "empty"
    CHECKING = "checking"
    OK = "ok"
    BAD = "bad"


@dataclass
class Row:
    path: Path | None = None
    state: RowState = RowState.EMPTY
    message: str = ""
    # 0 to 1 while the ipsw hash runs
    progress: float = 0.0
    # bumped on every choice so a slow check of an older choice cannot overwrite a newer one
    generation: int = 0


# events the workers post; pump applies them and hands them to the view


@dataclass(frozen=True)
class RowChanged:
    name: str


@dataclass(frozen=True)
class _IpswProgress:
    generation: int
    fraction: float


@dataclass(frozen=True)
class _IpswResult:
    generation: int
    digest: str | None
    error: str | None


@dataclass(frozen=True)
class StepStarted:
    number: int
    total: int
    title: str


@dataclass(frozen=True)
class LogLine:
    text: str
    # a carriage return progress line that the next line replaces
    transient: bool = False


@dataclass(frozen=True)
class BuildFinished:
    ok: bool
    cancelled: bool
    message: str


@dataclass(frozen=True)
class LocationChanged:
    pass


@dataclass(frozen=True)
class _LookupResult:
    generation: int
    kind: str
    found: location.Location | None
    error: str | None


# the two automatic sources: this computer's location service, or a lookup of its ip address
HERE, BY_IP = "here", "ip"

Event = Union[RowChanged, _IpswProgress, _IpswResult, StepStarted, LogLine, BuildFinished, LocationChanged,
              _LookupResult]


def search_dirs() -> list[Path]:
    """the places people usually leave downloads, nearest first, without duplicates."""
    home = Path.home()
    seen: list[Path] = []
    for d in (Path.cwd(), PROJECT_ROOT, PROJECT_ROOT / "firmware", PROJECT_ROOT / "firmware" / "keys",
              home / "Downloads", home / "Desktop", home):
        try:
            resolved = d.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.append(resolved)
    return seen


def find_ipsw(dirs: list[Path], phone: str = DEFAULT_PHONE) -> Path | None:
    for d in dirs:
        candidate = d / DEVICES[phone].firmware.ipsw_name
        if candidate.is_file():
            return candidate
    return None


def find_keys(dirs: list[Path], phone: str = DEFAULT_PHONE) -> Path | None:
    for d in dirs:
        try:
            found = sorted(d.glob("*.json"))[:MAX_JSON_PER_DIR]
        except OSError:
            continue
        for candidate in found:
            try:
                if not candidate.is_file() or candidate.stat().st_size > MAX_KEYS_BYTES:
                    continue
                setup.check_keys(candidate, phone)
            except (OSError, setup.SetupError):
                continue
            return candidate
    return None


def find_payload(dirs: list[Path], phone: str = DEFAULT_PHONE) -> Path | None:
    prefix = DEVICES[phone].jailbreak_source.folder_prefix
    for d in dirs:
        try:
            children = sorted(c for c in d.iterdir() if c.name.lower().startswith(prefix))
        except OSError:
            continue
        for candidate in children:
            try:
                if candidate.is_dir():
                    setup.resolve_payload(candidate, phone)
                    return candidate
            except (OSError, setup.SetupError):
                continue
    return None


def gui_available() -> bool:
    """tk draws through x11 (xwayland on a wayland desktop), so it needs DISPLAY."""
    return bool(os.environ.get("DISPLAY")) and importlib.util.find_spec("tkinter") is not None


class ChildRunner:
    """runs each pipeline step as a child process, streaming its output line by line.

    a child per step lets cancel stop a step that is deep inside a long write, and
    keeps the tools' prints out of this process's own stdout."""

    def __init__(self, on_line: Callable[[str, bool], None], python: str = sys.executable,
                 module: str = "fourscore_tools.cli") -> None:
        self._on_line = on_line
        self._python = python
        self._module = module
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._cancelled = False

    def command(self, argv: list[str]) -> list[str]:
        return [self._python, "-m", self._module, *argv]

    def __call__(self, argv: list[str]) -> int:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(TOOLS_DIR), env.get("PYTHONPATH", "")) if p)
        env["PYTHONUNBUFFERED"] = "1"
        with self._lock:
            if self._cancelled:
                return -signal.SIGTERM
            # its own session, so cancel reaches anything the step starts in turn
            proc = subprocess.Popen(self.command(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env=env, start_new_session=True)
            self._proc = proc
        try:
            assert proc.stdout is not None
            self._stream(proc.stdout)
            return proc.wait()
        finally:
            with self._lock:
                self._proc = None

    def _stream(self, pipe: IO[bytes]) -> None:
        pending = b""
        while chunk := pipe.read1(1 << 16):  # type: ignore[attr-defined]
            pending += chunk
            # a line ending in a bare carriage return is a progress update meant to be overwritten
            while (m := re.search(rb"\r\n|\n|\r", pending)) is not None:
                line, ending, pending = pending[:m.start()], m.group(), pending[m.end():]
                self._on_line(line.decode(errors="replace"), ending == b"\r")
        if pending:
            self._on_line(pending.decode(errors="replace"), False)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


@dataclass
class SetupModel:
    """the state behind the window; every method runs on the window's thread except the workers."""

    home: Path
    # the phone being set up, by its name in DEVICES
    phone: str = DEFAULT_PHONE
    free_bytes: Callable[[Path], int] = field(default=lambda p: shutil.disk_usage(p).free)
    # builds the step runner for one build; tests swap in a fake
    make_runner: Callable[[Callable[[str, bool], None]], Callable[[list[str]], int]] | None = None
    # where the app menu entry goes; None is the user's own applications folder
    apps_dir: Path | None = None
    rows: dict[str, Row] = field(default_factory=lambda: {IPSW: Row(), KEYS: Row(), PAYLOAD: Row()})
    cydia: bool = False
    # "latitude, longitude" as shown in the location box; empty reports no location
    location_text: str = ""
    # where the boxed text came from, while it still matches what that source found
    location_found: location.Location | None = None
    # the automatic lookup running now (HERE or BY_IP), or None
    looking_up: str | None = None
    lookup_message: str = ""
    # the ip lookup is offered once this computer's location service gave nothing
    offer_ip: bool = False
    locate_here: Callable[[], location.Location] = field(default=location.from_geoclue)
    locate_by_ip: Callable[[], location.Location] = field(default=location.from_ip)
    _lookup_generation: int = 0
    # what prefill was given, so another phone's files are looked for the same way
    _given: tuple[Path | None, Path | None, Path | None, list[Path] | None] = (None, None, None, None)
    building: bool = False
    events: Queue[Event] = field(default_factory=Queue)
    _runner: Any = None
    _cancel_requested: bool = False
    _threads: list[threading.Thread] = field(default_factory=list)

    # facts about the destination

    @property
    def device(self) -> Device:
        return DEVICES[self.phone]

    def existing(self) -> bool:
        return any(p.exists() for p in setup.outputs(self.home, self.phone))

    def free(self) -> int:
        try:
            return self.free_bytes(setup._existing_parent(self.home))
        except OSError:
            return 0

    def space_error(self) -> str | None:
        try:
            setup.check_space(self.home, self.free_bytes, self.phone)
        except (setup.SetupError, OSError) as exc:
            return str(exc)
        return None

    # choosing the phone and its files

    def set_phone(self, phone: str) -> None:
        """switches to another phone and looks for its files; the old phone's choices do not fit it."""
        if phone == self.phone:
            return
        self.phone = phone
        self.cydia = False
        for name, row in self.rows.items():
            # the next generation, so a check of the old phone's file that is still running is ignored
            self.rows[name] = Row(generation=row.generation + 1)
        ipsw, keys, _payload, dirs = self._given
        # the previous phone's payload folder does not fit the new one, so it is looked for afresh
        self._given = (ipsw, keys, None, dirs)
        self.prefill(*self._given)

    def prefill(self, ipsw: Path | None, keys: Path | None, payload: Path | None,
                dirs: list[Path] | None = None) -> None:
        """uses the paths given as flags, else whatever the usual download spots hold."""
        self._given = (ipsw, keys, payload, dirs)
        search = search_dirs() if dirs is None else dirs
        ipsw = ipsw if ipsw is not None else find_ipsw(search, self.phone)
        keys = keys if keys is not None else find_keys(search, self.phone)
        if payload is None:
            payload = find_payload(search, self.phone)
        if ipsw is not None:
            self.choose(IPSW, ipsw)
        if keys is not None:
            self.choose(KEYS, keys)
        if payload is not None:
            self.cydia = True
            self.choose(PAYLOAD, payload)

    def choose(self, name: str, path: Path) -> None:
        row = self.rows[name]
        row.generation += 1
        row.path = path
        row.progress = 0.0
        if name == IPSW:
            row.state = RowState.CHECKING
            row.message = "checking the firmware"
            self._start(self._hash_ipsw, path, row.generation, self.phone)
            return
        try:
            if name == KEYS:
                setup.check_keys(path, self.phone)
                firmware = self.device.firmware
                row.message = f"keys for iOS {firmware.ios_version} ({firmware.build})"
            else:
                payload = setup.resolve_payload(path, self.phone)
                row.message = f"jailbreak bootstrap found in {payload}"
            row.state = RowState.OK
        except (setup.SetupError, OSError) as exc:
            row.state = RowState.BAD
            row.message = str(exc)

    def set_cydia(self, on: bool) -> None:
        self.cydia = on

    # the location

    def prefill_location(self) -> None:
        """shows the location an earlier setup or ./fourscore location chose, so a rebuild keeps it."""
        try:
            saved = location.load(self.home)
        except location.LocationError:
            saved = None
        if saved is not None:
            self.location_text = _format(saved)
            self.location_found = saved

    def set_location_text(self, text: str) -> None:
        self.location_text = text
        # an edit invalidates a lookup still running, so its answer cannot overwrite what was typed
        self._lookup_generation += 1
        self.looking_up = None

    def chosen_location(self) -> location.Location | None:
        """the location the boxed text names, None for an empty box; raises LocationError for bad text."""
        text = self.location_text.strip()
        if not text:
            return None
        typed = location.parse(text)
        found = self.location_found
        if found is not None and _format(found) == _format(typed):
            return found
        return typed

    def location_status(self) -> tuple[RowState, str]:
        if self.looking_up == HERE:
            return RowState.CHECKING, "asking this computer's location service; your desktop may ask you to allow it"
        if self.looking_up == BY_IP:
            return RowState.CHECKING, f"looking up this computer's ip address at {location.IP_SERVICE}"
        try:
            chosen = self.chosen_location()
        except location.LocationError as exc:
            return RowState.BAD, str(exc)
        if chosen is None:
            note = f"{self.lookup_message}. " if self.lookup_message else ""
            return RowState.EMPTY, note + "No location: apps on the phone will not find one"
        origin = {"geoclue": " from this computer", "ip": f" from {location.IP_SERVICE}"}.get(chosen.source, "")
        return RowState.OK, f"The phone reports {chosen.describe()}{origin}"

    def start_lookup(self, kind: str) -> None:
        self._lookup_generation += 1
        self.looking_up = kind
        self.lookup_message = ""
        locate = self.locate_here if kind == HERE else self.locate_by_ip
        self._start(self._lookup, kind, locate, self._lookup_generation)

    def ready(self) -> bool:
        needed = [IPSW, KEYS] + ([PAYLOAD] if self.cydia else [])
        return (not self.building and self.space_error() is None and self.looking_up is None
                and self.location_status()[0] is not RowState.BAD
                and all(self.rows[n].state is RowState.OK for n in needed))

    def inputs(self) -> setup.SetupInputs:
        ipsw, keys = self.rows[IPSW], self.rows[KEYS]
        assert ipsw.path is not None and keys.path is not None
        payload = None
        if self.cydia:
            chosen = self.rows[PAYLOAD].path
            assert chosen is not None
            payload = setup.resolve_payload(chosen, self.phone)
        return setup.SetupInputs(ipsw.path, keys.path, payload, self.device.firmware.ipsw_sha1,
                                 location=self.chosen_location(), set_location=True, phone=self.phone)

    # the app menu entry

    def launcher_installed(self) -> bool:
        return desktop.entry_path(self.apps_dir).exists()

    def install_launcher(self) -> Path:
        """the same entry ./fourscore install-launcher writes with its default options."""
        return desktop.install(desktop.entry_args(list(desktop.DEFAULT_RUN_ARGS)), apps_dir=self.apps_dir)

    # building

    def start_build(self) -> None:
        if not self.ready():
            raise setup.SetupError("the files are not all checked yet")
        inputs = self.inputs()
        self.building = True
        self._cancel_requested = False
        post = self.events.put
        factory = self.make_runner or (lambda on_line: ChildRunner(on_line))
        self._runner = factory(lambda text, transient: post(LogLine(text, transient)))
        self._start(self._build, inputs, self._runner)

    def stopping(self) -> bool:
        """true from a cancel until the build has cleaned up."""
        return self.building and self._cancel_requested

    def cancel(self) -> None:
        if not self.building:
            return
        self._cancel_requested = True
        cancel = getattr(self._runner, "cancel", None)
        if cancel is not None:
            cancel()

    # workers; these only post events and never touch the rows

    def _start(self, target: Callable[..., None], *args: Any) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _hash_ipsw(self, path: Path, generation: int, phone: str) -> None:
        shown = [-1]

        def report(done: int, total: int) -> None:
            pct = done * 100 // max(total, 1)
            if pct != shown[0]:
                shown[0] = pct
                self.events.put(_IpswProgress(generation, pct / 100))
        try:
            digest = setup.check_ipsw(path, report, phone)
        except (setup.SetupError, OSError) as exc:
            self.events.put(_IpswResult(generation, None, str(exc)))
        else:
            self.events.put(_IpswResult(generation, digest, None))

    def _lookup(self, kind: str, locate: Callable[[], location.Location], generation: int) -> None:
        try:
            found = locate()
        except Exception as exc:
            # any failure has to reach the window, or the box would stay busy forever
            self.events.put(_LookupResult(generation, kind, None, str(exc)))
        else:
            self.events.put(_LookupResult(generation, kind, found, None))

    def _build(self, inputs: setup.SetupInputs, runner: Callable[[list[str]], int]) -> None:
        post = self.events.put

        def on_step(number: int, total: int, title: str) -> None:
            post(StepStarted(number, total, title))
            post(LogLine(f"[{number}/{total}] {title}"))
        try:
            setup.check_space(self.home, self.free_bytes, inputs.phone)
            setup.run_setup(inputs, self.home, runner, log=lambda m: post(LogLine(m)), on_step=on_step)
        except Exception as exc:
            # any failure has to reach the window, or it would wait on a build that is gone
            if self._cancel_requested:
                post(BuildFinished(False, True, "setup was cancelled, nothing was changed"))
            else:
                post(BuildFinished(False, False, str(exc)))
            return
        post(BuildFinished(True, False, f"the phone is ready in {paths.phone_home(inputs.phone, self.home)}"))

    def pump(self) -> list[Event]:
        """applies queued worker events on the caller's thread and returns them for the view."""
        out: list[Event] = []
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                return out
            row = self.rows[IPSW]
            if isinstance(event, _IpswProgress):
                if event.generation == row.generation:
                    row.progress = event.fraction
                    out.append(RowChanged(IPSW))
            elif isinstance(event, _IpswResult):
                if event.generation == row.generation:
                    row.progress = 1.0
                    if event.error is None:
                        firmware = self.device.firmware
                        row.state = RowState.OK
                        row.message = f"iOS {firmware.ios_version} ({firmware.build}) for {firmware.model}, verified"
                    else:
                        row.state, row.message = RowState.BAD, event.error
                    out.append(RowChanged(IPSW))
            elif isinstance(event, _LookupResult):
                if event.generation == self._lookup_generation:
                    self.looking_up = None
                    if event.found is not None:
                        self.location_found = event.found
                        self.location_text = _format(event.found)
                    else:
                        self.lookup_message = event.error or "no location found"
                        if event.kind == HERE:
                            self.offer_ip = True
                    out.append(LocationChanged())
            else:
                if isinstance(event, BuildFinished):
                    self.building = False
                    self._runner = None
                out.append(event)

    def wait(self, timeout: float = 10.0) -> None:
        """joins the workers; tests use it to make the asynchronous steps deterministic."""
        for thread in list(self._threads):
            thread.join(timeout)


def _format(loc: location.Location) -> str:
    return f"{loc.lat:.{location.DECIMALS}f}, {loc.lon:.{location.DECIMALS}f}"


ROW_TITLES = {IPSW: "Firmware", KEYS: "Firmware Keys", PAYLOAD: "Jailbreak"}


def row_text(name: str, device: Device) -> tuple[str, str, str]:
    """what a file is, and the label and address of the link to get it."""
    firmware = device.firmware
    if name == IPSW:
        return (f"Fourscore builds the phone from Apple's iOS {firmware.ios_version} restore image for the "
                f"{firmware.model}, {firmware.ipsw_name}.", "Get it from ipsw.me", firmware.ipsw_page)
    if name == KEYS:
        return ("The firmware is encrypted. Its keys come as a small JSON file: open the link below and "
                "save the page, for example as keys.json.", "Get the keys from ipsw.me", firmware.keys_url)
    source = device.jailbreak_source
    return (f"A copy of the {source.name} repository holds the jailbreak bootstrap.",
            "Get it on GitHub", source.project_url)


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _gib(n: int) -> str:
    return f"{n / (1 << 30):.0f} GB"


# each phone's screens look like the ios it runs
THEMES: dict[str, ios5.Theme] = {"iphone4": ios5.THEME, "iphone5": ios7.THEME}


def theme_for(phone: str) -> ios5.Theme:
    return THEMES[phone]


class SetupFlow:
    """the wizard over one SetupModel inside an ios5.App; on_done runs from the Thank You screen.

    rebuild starts at the firmware screen instead of the welcome slider, for a phone
    that is already built. base holds the screens that stay under the Thank You screen."""

    def __init__(self, app: Any, model: SetupModel, on_done: Callable[[], None], done_hint: str,
                 base: list[Any] | None = None) -> None:
        self.app, self.model = app, model
        self.theme = theme_for(model.phone)
        # set when another wizard takes over, so this one stops looking for events
        self.closed = False
        self.base = list(base or [])
        self.on_done = on_done
        self.done_hint = done_hint
        self.step = (0, 0, "Starting")
        self.details = False
        self.result: BuildFinished | None = None
        self.log_lines: list[str] = []
        self._transient_tail = False
        self._logs: list[Any] = []
        self._close_after = False
        self.finished_closing: Callable[[], None] | None = None
        self.app.root.after(POLL_MS, self.poll)

    def screens(self, welcome: bool) -> list[Any]:
        return [WelcomeScreen(self)] if welcome else [self.first_step()]

    def first_step(self) -> Any:
        return FileScreen(self, IPSW)

    # worker events

    def poll(self) -> None:
        if self.closed:
            return
        changed = False
        for event in self.model.pump():
            if isinstance(event, (RowChanged, LocationChanged)):
                changed = True
            elif isinstance(event, StepStarted):
                self.step = (event.number, event.total, event.title)
                changed = True
            elif isinstance(event, LogLine):
                self.append_log(event.text, event.transient)
            elif isinstance(event, BuildFinished):
                self.on_finished(event)
        top = self.app.top
        ours = (isinstance(top, _FlowScreen) and top.flow is self) or (isinstance(top, LocationScreen)
                                                                      and top.model is self.model)
        if changed and ours and top is not None:
            top.refresh()
        try:
            self.app.root.after(POLL_MS, self.poll)
        except self.app.tk.TclError:
            # the window is already gone
            pass

    def append_log(self, text: str, transient: bool) -> None:
        if self._transient_tail and self.log_lines:
            self.log_lines.pop()
        self.log_lines.append(text)
        self._transient_tail = transient
        if len(self.log_lines) > MAX_LOG_LINES:
            del self.log_lines[:len(self.log_lines) - MAX_LOG_LINES]
        self._logs = [w for w in self._logs if w.winfo_exists()]
        for widget in self._logs:
            self._fill_log(widget)

    def log_text(self) -> str:
        return "\n".join(self.log_lines) + ("\n" if self.log_lines else "")

    def make_log(self, parent: Any) -> Any:
        tk = self.app.tk
        colors = self.theme.log_colors
        frame = tk.Frame(parent, background=colors["background"], highlightthickness=0, borderwidth=0)
        text = tk.Text(frame, wrap="none", state="disabled", font="TkFixedFont", relief="flat", borderwidth=0,
                       highlightthickness=0, padx=6, pady=4, background=colors["background"],
                       foreground=colors["foreground"])
        scroll = tk.Scrollbar(frame, command=text.yview, width=10, relief="flat", borderwidth=0,
                              background=colors["scrollbar"], troughcolor=colors["background"])
        text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        frame.text = text
        self._logs.append(frame)
        self._fill_log(frame)
        return frame

    def _fill_log(self, frame: Any) -> None:
        text = frame.text
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("end", self.log_text())
        text.see("end")
        text.configure(state="disabled")

    # actions

    def start_build(self) -> None:
        model = self.model
        if not model.ready():
            return
        self.log_lines = []
        self._transient_tail = False
        self.step = (0, 0, "Starting")
        self.result = None
        building = BuildingScreen(self)
        self.app.push(building)
        try:
            model.start_build()
        except setup.SetupError as exc:
            self.on_finished(BuildFinished(False, False, str(exc)))

    def confirm_cancel(self, then: Callable[[], None] | None = None) -> None:
        def stop() -> None:
            self._close_after = then is not None
            self.finished_closing = then
            self.model.cancel()
            top = self.app.top
            if top is not None:
                top.refresh()
        self.app.alert("Stop building?", "The phone is left as it was.",
                       [ios5.AlertButton("Keep Building"), ios5.AlertButton("Stop", stop, preferred=True)])

    def on_finished(self, event: BuildFinished) -> None:
        self.result = event
        if self._close_after and self.finished_closing is not None:
            self.finished_closing()
            return
        if event.ok:
            self.app.replace([*self.base, ThankYouScreen(self)])
        else:
            self.app.push(FailedScreen(self))

    def back_to_review(self) -> None:
        review = next((s for s in self.app.stack if isinstance(s, ReviewScreen)), None)
        if review is not None:
            self.app.pop_to(review)


class ChooserScreen(ios5.Screen):
    """the first screen: one half for each phone, in the look its own screens have."""
    style = ios5.SETUP
    has_bar = False
    # in points: where the phones stand, the middles of the two lines below them, and the strip at the bottom
    FLOOR, NAME_Y, IOS_Y, STRIP = 332, 360, 386, 34

    def __init__(self, current: str, pick: Callable[[str], None]) -> None:
        super().__init__()
        self.theme = ios5.THEME
        # the phone Return opens; the last one used, until the pointer or the arrow keys move it
        self.current = current
        self.pick = pick

    def content(self, form: ios5.Form) -> None:
        app = self.app
        assert app is not None
        c, bar, old, new = app.body, app.bar, app.look_for(ios5.THEME), app.look_for(ios7.THEME)
        assert isinstance(new, ios7.Look7)
        px = old.px
        top = -px(ios5.NAV_H)
        half = px(ios5.SCREEN_W / 2)
        # as high as the taller phone's window, which this screen slides into
        linen = old.background(ios5.SETUP, new.h)
        c.create_image(0, top, image=linen, anchor="nw")
        bar.create_image(0, 0, image=linen, anchor="nw")
        for canvas in (c, bar):
            canvas.create_rectangle(half, top, old.w, new.h, fill="#ffffff", width=0)
        for i, (phone, device) in enumerate(DEVICES.items()):
            cx = half // 2 + i * half
            image = self.picture(phone)
            if image is not None:
                c.create_image(cx, top + px(self.FLOOR), image=image, anchor="s")
            flat = theme_for(phone) is ios7.THEME
            font = new.font(19) if flat else old.font(19, True)
            lit = phone == self.current
            y = top + px(self.NAME_Y)
            if lit:
                w = font.measure(device.name) + px(24)
                pill = new.pill(w, px(30)) if flat else old.bar_button(w, ios5.SETUP, "done", False)
                c.create_image(cx, y, image=pill)
            if not flat:
                c.create_text(cx, y - 1, text=device.name, font=font, fill=old_shadow(lit))
            c.create_text(cx, y, text=device.name, font=font, fill="#000000" if flat and not lit else "#ffffff")
            small = new.font(14) if flat else old.font(14)
            c.create_text(cx, top + px(self.IOS_Y), text=f"iOS {device.firmware.ios_version}", font=small,
                          fill=ios7.COLORS["value"] if flat else ios5.COLORS["linen_header"])
            x0, x1 = i * half, (i + 1) * half
            for where, y0, y1 in (("body", 0, old.h + top), ("bar", 0, px(ios5.NAV_H))):
                form.view.hits.append((where, ios5._Hit(("phone", phone), (x0, y0, x1, y1), self._opener(phone))))
        c.create_rectangle(0, top + old.h - px(self.STRIP), old.w, new.h, fill="#1c1c1e", width=0)
        c.create_text(half, top + old.h - px(self.STRIP / 2), text="No data is shared between devices.",
                      font=old.font(13), fill="#d4d4d6")

    def picture(self, phone: str) -> Any:
        """the phone's picture for this window's scale, or the next smaller one; None if it cannot be read."""
        assert self.app is not None
        look = self.app.look
        folder = CHOOSER_PICTURES / phone
        try:
            sizes = sorted(int(p.stem) for p in folder.glob("*.png"))
            size = max((s for s in sizes if s <= round(look.scale * 100)), default=sizes[0])
            return look.raw_png(("chooser", phone, size), (folder / f"{size}.png").read_bytes())
        except (OSError, ValueError, IndexError, self.app.tk.TclError) as exc:
            # the names below still tell the phones apart
            print(f"warning: no picture of the {DEVICES[phone].name} ({exc})", file=sys.stderr)
            return None

    def _opener(self, phone: str) -> Callable[[], None]:
        return lambda: self.open(phone)

    def open(self, phone: str) -> None:
        self.current = phone
        self.pick(phone)

    def highlight(self, phone: str) -> None:
        if phone != self.current:
            self.current = phone
            self.refresh()

    def on_hover(self, x: float, y: float) -> None:
        self.highlight(list(DEVICES)[min(int(x // (ios5.SCREEN_W / 2)), 1)])

    def on_arrow(self, step: int) -> None:
        phones = list(DEVICES)
        self.highlight(phones[max(0, min(len(phones) - 1, phones.index(self.current) + step))])

    def on_return(self) -> None:
        self.open(self.current)

    def on_escape(self) -> None:
        # there is nothing to go back to, so this closes the window like its own button
        if self.app is not None:
            self.app.close()


def old_shadow(lit: bool) -> str:
    """the dark edge above white text, on the blue button or on the linen."""
    return "#1a1a1a" if lit else ios5.COLORS["linen_shadow"]


class _FlowScreen(ios5.Screen):
    style = ios5.SETUP

    def __init__(self, flow: SetupFlow) -> None:
        super().__init__()
        self.flow = flow
        self.theme = flow.theme

    @property
    def model(self) -> SetupModel:
        return self.flow.model

    def next_button(self, make: Callable[[], ios5.Screen], enabled: bool, label: str = "Next") -> ios5.BarButton:
        return ios5.BarButton(label, lambda: self.flow.app.push(make()), kind="done", enabled=enabled)


class WelcomeScreen(_FlowScreen):
    """the slide to set up screen."""
    title = ""
    has_bar = False

    def content(self, form: ios5.Form) -> None:
        form.welcome("Fourscore", self.model.device.welcome, "slide to set up", self.on_return)

    def on_return(self) -> None:
        self.flow.app.push(self.flow.first_step())


class FileScreen(_FlowScreen):
    """one of the two firmware files."""

    def __init__(self, flow: SetupFlow, name: str) -> None:
        super().__init__(flow)
        self.name = name
        self.title = ROW_TITLES[name]

    def content(self, form: ios5.Form) -> None:
        explain, link_text, url = row_text(self.name, self.model.device)
        form.paragraph(explain, 15)
        form.gap(10)
        form.group(file_cells(self, self.name, "Choose File..."))
        form.link(link_text, url)

    def right_button(self) -> ios5.BarButton:
        ok = self.model.rows[self.name].state is RowState.OK
        if self.name == IPSW:
            return self.next_button(lambda: FileScreen(self.flow, KEYS), ok)
        return self.next_button(lambda: JailbreakScreen(self.flow), ok)


def file_cells(screen: _FlowScreen, name: str, choose_label: str) -> list[ios5.Cell]:
    row = screen.model.rows[name]
    cells: list[ios5.Cell] = []
    if row.path is not None:
        colors = screen.flow.theme.colors
        color = {RowState.OK: colors["ok"], RowState.BAD: colors["bad"]}.get(row.state, "")
        message = _sentence(row.message)
        if row.state is RowState.CHECKING:
            message = f"{message}, {int(row.progress * 100)}%"
        cells.append(ios5.Cell(row.path.name, subtitle=message, subtitle_color=color,
                               progress=row.progress if row.state is RowState.CHECKING else None,
                               accessory="check" if row.state is RowState.OK else "", on=True))
    else:
        cells.append(ios5.Cell("Not Chosen", subtitle="Not found in Downloads, Desktop, or this folder",
                               enabled=False))
    cells.append(ios5.Cell(choose_label, accessory="chevron", action=lambda: choose_file(screen, name)))
    return cells


def choose_file(screen: _FlowScreen, name: str) -> None:
    from tkinter import filedialog

    model = screen.model
    current = model.rows[name].path
    start = str(current.parent if current is not None else Path.home())
    root = screen.flow.app.root
    if name == PAYLOAD:
        folder = model.device.jailbreak_source.name
        chosen = filedialog.askdirectory(parent=root, title=f"Choose the {folder} folder", initialdir=start,
                                         mustexist=True)
    else:
        types = [("Firmware", "*.ipsw")] if name == IPSW else [("Key list", "*.json")]
        chosen = filedialog.askopenfilename(parent=root, title=f"Choose the {ROW_TITLES[name].lower()}",
                                            initialdir=start, filetypes=[*types, ("All files", "*")])
    if chosen:
        model.choose(name, Path(chosen))
        screen.refresh()


class JailbreakScreen(_FlowScreen):
    title = "Jailbreak"

    def content(self, form: ios5.Form) -> None:
        model = self.model
        form.paragraph("Fourscore can jailbreak the phone while it builds.", 15)
        form.gap(10)
        form.group([ios5.Cell("Install Jailbreak", accessory="check", on=model.cydia, chosen=model.cydia,
                              action=lambda: self.pick(True)),
                    ios5.Cell("Don't Install", accessory="check", on=not model.cydia, chosen=not model.cydia,
                              action=lambda: self.pick(False))])
        if model.cydia:
            form.header(f"{model.device.jailbreak_source.name} Folder")
            form.group(file_cells(self, PAYLOAD, "Choose Folder..."))
            _, link_text, url = row_text(PAYLOAD, model.device)
            form.link(link_text, url)

    def pick(self, on: bool) -> None:
        self.model.set_cydia(on)
        self.refresh()

    def right_button(self) -> ios5.BarButton:
        ok = not self.model.cydia or self.model.rows[PAYLOAD].state is RowState.OK
        return self.next_button(lambda: wizard_location(self.flow), ok)


class LocationScreen(ios5.Screen):
    """where the phone says it is; shared by the wizard and the options screen.

    next_screen makes the wizard's following screen; without it the screen saves the
    choice when left, as the options screen wants."""

    title = "Location"

    def __init__(self, app: Any, model: SetupModel, style: str,
                 next_screen: Callable[[], ios5.Screen] | None = None,
                 on_leave: Callable[[], None] | None = None) -> None:
        super().__init__()
        self.app = app
        self.model = model
        self.style = style
        self.next_screen = next_screen
        self.on_leave = on_leave

    def content(self, form: ios5.Form) -> None:
        model = self.model
        busy = model.looking_up is not None
        form.paragraph("The phone has no GPS, so the device will use the location you set here.", 15)
        form.gap(10)
        cells = [ios5.Cell("Use This Computer's Location", accessory="spinner" if model.looking_up == HERE else "",
                           action=lambda: self.lookup(HERE), enabled=not busy)]
        if model.offer_ip or model.looking_up == BY_IP:
            cells.append(ios5.Cell("Look Up by IP Address", accessory="spinner" if model.looking_up == BY_IP else "",
                                   action=self.confirm_ip, enabled=not busy))
        form.group(cells)
        form.header("Latitude, Longitude")
        form.group([ios5.Cell(entry=ios5.Entry("coordinates", model.location_text, self.typed, enabled=not busy))])
        state, message = model.location_status()
        form.footer(message, form.colors["bad"] if state is RowState.BAD else "")
        form.group([ios5.Cell("No Location", centered=True, action=lambda: self.typed(""),
                              enabled=not busy and bool(model.location_text.strip()))])

    def lookup(self, kind: str) -> None:
        self.model.start_lookup(kind)
        self.refresh()

    def confirm_ip(self) -> None:
        assert self.app is not None
        self.app.alert("Look Up by IP Address?", f"This sends this computer's public IP address to "
                                                 f"{location.IP_SERVICE}. It is accurate to about a city.",
                       [ios5.AlertButton("Cancel"), ios5.AlertButton("Look Up", lambda: self.lookup(BY_IP),
                                                                     preferred=True)])

    def typed(self, text: str) -> None:
        self.model.set_location_text(text)
        self.refresh()

    def valid(self) -> bool:
        return self.model.looking_up is None and self.model.location_status()[0] is not RowState.BAD

    def right_button(self) -> ios5.BarButton | None:
        if self.next_screen is None:
            return None
        make = self.next_screen
        return ios5.BarButton("Next", lambda: self.app.push(make()) if self.app else None, kind="done",
                              enabled=self.valid())

    def left_button(self) -> ios5.BarButton | None:
        back = super().left_button()
        if back is None or self.on_leave is None:
            return back
        leave = self.on_leave
        # an unfinished entry keeps the user here rather than silently dropping it
        return ios5.BarButton(back.label, leave, kind="back", enabled=self.valid())


def wizard_location(flow: SetupFlow) -> LocationScreen:
    """the location screen as a step of the wizard, with the last look after it."""
    return LocationScreen(flow.app, flow.model, ios5.SETUP, next_screen=lambda: ReviewScreen(flow))


class ReviewScreen(_FlowScreen):
    title = "Ready"

    def content(self, form: ios5.Form) -> None:
        model = self.model
        try:
            chosen = model.chosen_location()
        except location.LocationError:
            chosen = None
        form.paragraph("Fourscore builds the phone with these choices. It takes a minute or two.", 15)
        form.gap(10)
        device = model.device
        form.group([ios5.Cell("iPhone", device.name),
                    ios5.Cell("Firmware", f"iOS {device.firmware.ios_version}"),
                    ios5.Cell("Firmware Keys", device.firmware.build),
                    ios5.Cell("Jailbreak", "Install" if model.cydia else "Off"),
                    ios5.Cell("Location", _format(chosen) if chosen else "None")])
        form.header("Storage")
        form.group([ios5.Cell("Folder", str(paths.phone_home(model.phone, model.home))),
                    ios5.Cell("Free Space", _gib(model.free()))])
        space = model.space_error()
        if space is not None:
            form.footer(f"Not enough space: {space}. Free some space, or set FOURSCORE_HOME to a folder on a "
                        "bigger disk.", form.colors["bad"])
        else:
            form.footer(f"Building needs {_gib(setup.min_free_bytes(model.phone))} free while it runs.")
        if model.existing():
            form.footer("A phone is already built here. Building replaces it; your saved phone and its data "
                        "are kept.")

    def right_button(self) -> ios5.BarButton:
        return ios5.BarButton("Build", self.build, kind="done", enabled=self.model.ready())

    def build(self) -> None:
        if not self.model.existing():
            self.flow.start_build()
            return
        self.flow.app.alert("Rebuild the phone?", "Your saved phone and its data are kept.",
                            [ios5.AlertButton("Cancel"),
                             ios5.AlertButton("Rebuild", self.flow.start_build, preferred=True)])


class BuildingScreen(_FlowScreen):
    title = "Setting Up"

    def content(self, form: ios5.Form) -> None:
        number, total, title = self.flow.step
        stopping = self.model.stopping()
        form.gap(36)
        form.spinner()
        if stopping:
            text = "Stopping and cleaning up"
        elif total:
            text = f"Step {number} of {total}: {_sentence(title)}"
        else:
            text = "Starting"
        form.paragraph(text, 17, bold=True)
        form.gap(8)
        form.progress((number - 1) / total if total else 0.0)
        form.paragraph("This takes a minute or two.", 15)
        form.gap(18)
        form.group([ios5.Cell("Show Details", accessory="switch", on=self.flow.details, action=self.toggle)])
        if self.flow.details:
            form.widget("log", self.flow.make_log, 150)

    def toggle(self) -> None:
        self.flow.details = not self.flow.details
        self.refresh()

    def left_button(self) -> ios5.BarButton | None:
        if not self.model.building or self.model.stopping():
            return None
        return ios5.BarButton("Cancel", self.flow.confirm_cancel)

    def on_escape(self) -> None:
        if self.model.building and not self.model.stopping():
            self.flow.confirm_cancel()


class FailedScreen(_FlowScreen):
    def __init__(self, flow: SetupFlow) -> None:
        super().__init__(flow)
        cancelled = flow.result is not None and flow.result.cancelled
        self.title = "Cancelled" if cancelled else "Setup Failed"

    def content(self, form: ios5.Form) -> None:
        result = self.flow.result
        form.paragraph(_sentence(result.message if result else ""), 16, bold=True)
        form.gap(10)
        form.widget("log", self.flow.make_log, 250)

    def left_button(self) -> ios5.BarButton:
        return ios5.BarButton("Back", self.flow.back_to_review, kind="back")

    def on_escape(self) -> None:
        self.flow.back_to_review()


class ThankYouScreen(_FlowScreen):
    title = "Thank You"

    def content(self, form: ios5.Form) -> None:
        model = self.model
        form.gap(4)
        form.paragraph("Your iPhone is now set up.", 17, bold=True)
        form.paragraph(self.flow.done_hint, 16)
        form.gap(12)
        form.image(form.look.set_up_phone())
        installed = model.launcher_installed()
        form.group([ios5.Cell("Add to App Menu", accessory="check", on=installed, chosen=installed,
                              action=None if installed else self.add_launcher)])
        form.button("Start Using iPhone", self.flow.on_done)

    def add_launcher(self) -> None:
        try:
            self.model.install_launcher()
        except (desktop.DesktopError, OSError) as exc:
            self.flow.app.alert("Could Not Add to App Menu", str(exc), [ios5.AlertButton("OK", preferred=True)])
            return
        self.refresh()

    def right_button(self) -> None:
        return None

    def left_button(self) -> None:
        return None

    def on_return(self) -> None:
        self.flow.on_done()


def open_setup(home: Path | None = None, ipsw: Path | None = None, keys: Path | None = None,
               payload: Path | None = None, start_after: bool = False, phone: str | None = None) -> Outcome:
    """shows the setup wizard until it is closed; raises GuiUnavailable when there is no display.

    start_after only changes the wording: the caller starts the phone on Outcome.START.
    phone leaves out the screen that asks which one to build."""
    if not gui_available():
        raise GuiUnavailable("no display to open the setup window on")
    home = home if home is not None else paths.data_home()
    try:
        # the app menu entry claims windows of the phone's class, so the dock shows its icon for this one too
        app = ios5.App("Fourscore Setup", class_name=launch.APP_ID)
    except Exception as exc:  # tk raises TclError, which needs tkinter imported to name
        raise GuiUnavailable(f"cannot open a window: {exc}") from exc
    outcome = [Outcome.CLOSED]
    base: list[ios5.Screen] = []
    flow: SetupFlow | None = None

    def done() -> None:
        assert flow is not None
        try:
            remember_phone(home, flow.model.phone)
        except OSError as exc:
            app.alert("Could Not Save the Options", str(exc), [ios5.AlertButton("OK", preferred=True)])
            return
        outcome[0] = Outcome.START
        app.close()

    hint = ("Start it now." if start_after else "Start it now, or later from the app menu or with ./fourscore.")

    def begin(chosen: str) -> None:
        nonlocal flow
        if flow is not None:
            flow.closed = True
        model = SetupModel(home, chosen)
        model.prefill(ipsw, keys, payload)
        model.prefill_location()
        flow = SetupFlow(app, model, done, hint, base=base)
        app.push(flow.screens(welcome=not paths.is_built(chosen, home))[0])

    set_icon(app)
    install_close(app, lambda: flow, outcome)
    if phone is None:
        base.append(ChooserScreen(saved_phone(home), begin))
        app.replace(base, animate=False)
    else:
        begin(phone)
    app.run()
    if outcome[0] is Outcome.CLOSED and flow is not None and flow.result is not None and flow.result.ok:
        return Outcome.BUILT
    return outcome[0]


def saved_phone(home: Path) -> str:
    """the phone the last launch used."""
    try:
        return launchprefs.load(home).phone
    except launchprefs.PrefsError:
        # the launch itself reports a damaged file
        return DEFAULT_PHONE


def remember_phone(home: Path, phone: str) -> None:
    """makes phone the one the next launch starts; the other options stay as they were."""
    try:
        prefs = launchprefs.load(home)
    except launchprefs.PrefsError:
        # the launch itself reports a damaged file, and starts with the defaults
        prefs = launchprefs.LaunchPrefs()
    if prefs.phone != phone:
        launchprefs.save(home, launchprefs.merged(prefs, phone=phone))


def set_icon(app: Any) -> None:
    try:
        icon = app.tk.PhotoImage(master=app.root, file=str(desktop.ICON))
        app.keep.append(icon)
        app.root.iconphoto(True, icon)
    except (app.tk.TclError, OSError):
        # a missing icon must not stop the window
        pass


def install_close(app: Any, active: Callable[[], SetupFlow | None], outcome: list[Any],
                  closed: Any = Outcome.CLOSED) -> None:
    """closing the window mid build asks first, then waits for the cleanup before it goes."""
    def on_close() -> None:
        flow = active()
        if flow is not None and flow.model.building:
            if not app.alert_open():
                flow.confirm_cancel(then=app.close)
            return
        outcome[0] = closed
        app.close()
    app.root.protocol("WM_DELETE_WINDOW", on_close)
