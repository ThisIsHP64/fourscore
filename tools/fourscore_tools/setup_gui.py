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
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import IO, Any, Callable, Union

from . import desktop, location, paths, setup

IPSW_PAGE = "https://ipsw.me/iPhone3,1"
KEYS_URL = "https://api.ipsw.me/v4/keys/ipsw/iPhone3,1/9B208"
G1LBERTJB_PAGE = "https://github.com/g1lbertJB/g1lbertJB"
G1LBERTJB_PREFIX = "g1lbertjb"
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


def find_ipsw(dirs: list[Path]) -> Path | None:
    for d in dirs:
        candidate = d / setup.IPSW_NAME
        if candidate.is_file():
            return candidate
    return None


def find_keys(dirs: list[Path]) -> Path | None:
    for d in dirs:
        try:
            found = sorted(d.glob("*.json"))[:MAX_JSON_PER_DIR]
        except OSError:
            continue
        for candidate in found:
            try:
                if not candidate.is_file() or candidate.stat().st_size > MAX_KEYS_BYTES:
                    continue
                setup.check_keys(candidate)
            except (OSError, setup.SetupError):
                continue
            return candidate
    return None


def find_payload(dirs: list[Path]) -> Path | None:
    for d in dirs:
        try:
            children = sorted(c for c in d.iterdir() if c.name.lower().startswith(G1LBERTJB_PREFIX))
        except OSError:
            continue
        for candidate in children:
            try:
                if candidate.is_dir():
                    setup.resolve_payload(candidate)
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
    building: bool = False
    events: Queue[Event] = field(default_factory=Queue)
    _runner: Any = None
    _cancel_requested: bool = False
    _threads: list[threading.Thread] = field(default_factory=list)

    # facts about the destination

    def existing(self) -> bool:
        return any(p.exists() for p in setup.outputs(self.home))

    def free(self) -> int:
        try:
            return self.free_bytes(setup._existing_parent(self.home))
        except OSError:
            return 0

    def space_error(self) -> str | None:
        try:
            setup.check_space(self.home, self.free_bytes)
        except (setup.SetupError, OSError) as exc:
            return str(exc)
        return None

    # choosing files

    def prefill(self, ipsw: Path | None, keys: Path | None, payload: Path | None,
                dirs: list[Path] | None = None) -> None:
        """uses the paths given as flags, else whatever the usual download spots hold."""
        search = search_dirs() if dirs is None else dirs
        ipsw = ipsw if ipsw is not None else find_ipsw(search)
        keys = keys if keys is not None else find_keys(search)
        payload = payload if payload is not None else find_payload(search)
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
            self._start(self._hash_ipsw, path, row.generation)
            return
        try:
            if name == KEYS:
                setup.check_keys(path)
                row.message = "keys for iOS 5.1.1 (9B208)"
            else:
                payload = setup.resolve_payload(path)
                row.message = f"Cydia bootstrap found in {payload}"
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
            payload = setup.resolve_payload(chosen)
        return setup.SetupInputs(ipsw.path, keys.path, payload, setup.IPSW_SHA1,
                                 location=self.chosen_location(), set_location=True)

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

    def _hash_ipsw(self, path: Path, generation: int) -> None:
        shown = [-1]

        def report(done: int, total: int) -> None:
            pct = done * 100 // max(total, 1)
            if pct != shown[0]:
                shown[0] = pct
                self.events.put(_IpswProgress(generation, pct / 100))
        try:
            digest = setup.check_ipsw(path, report)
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
            setup.check_space(self.home, self.free_bytes)
            setup.run_setup(inputs, self.home, runner, log=lambda m: post(LogLine(m)), on_step=on_step)
        except Exception as exc:
            # any failure has to reach the window, or it would wait on a build that is gone
            if self._cancel_requested:
                post(BuildFinished(False, True, "setup was cancelled, nothing was changed"))
            else:
                post(BuildFinished(False, False, str(exc)))
            return
        post(BuildFinished(True, False, f"the phone is ready in {self.home}"))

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
                        row.state, row.message = RowState.OK, "iOS 5.1.1 (9B208) for iPhone 4 (GSM), verified"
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


ROW_TEXT = {
    IPSW: ("Firmware", f"iOS 5.1.1 (9B208) for iPhone 4 (GSM), {setup.IPSW_NAME}",
           "Get it from ipsw.me", IPSW_PAGE),
    KEYS: ("Firmware keys", "Firmware keys for iOS 5.1.1 (9B208) for iPhone 4 (GSM), in JSON form",
           "Get it from ipsw.me", KEYS_URL),
    PAYLOAD: ("g1lbertJB folder", "A copy of the g1lbertJB repository",
              "Get it on GitHub", G1LBERTJB_PAGE),
}
COLORS = {"ok": "#2e7d32", "bad": "#c62828", "muted": "#5f6368", "link": "#1a5fb4"}
PAD = 12


class SetupWindow:
    """the tk view; reads the model after every event and never decides anything itself."""

    def __init__(self, model: SetupModel, start_after: bool) -> None:
        try:
            import tkinter as tk
            from tkinter import filedialog, font, messagebox, ttk
        except ImportError as exc:
            raise GuiUnavailable(f"tkinter is not installed: {exc}") from exc
        self.tk, self.ttk, self.filedialog, self.messagebox = tk, ttk, filedialog, messagebox
        self.model = model
        self.start_after = start_after
        self.outcome = Outcome.CLOSED
        try:
            self.root = tk.Tk(className="fourscore-setup")
        except tk.TclError as exc:
            raise GuiUnavailable(f"cannot open a window: {exc}") from exc
        self.root.title("Fourscore Setup")
        self.root.minsize(640, 0)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._set_icon()
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        base = font.nametofont("TkDefaultFont")
        self.heading_font = base.copy()
        self.heading_font.configure(size=base.cget("size") + 5, weight="bold")
        self.bold_font = base.copy()
        self.bold_font.configure(weight="bold")
        self.link_font = base.copy()
        self.link_font.configure(underline=True)
        style.configure("Ok.TLabel", foreground=COLORS["ok"])
        style.configure("Bad.TLabel", foreground=COLORS["bad"])
        style.configure("Muted.TLabel", foreground=COLORS["muted"])
        style.configure("Link.TLabel", foreground=COLORS["link"], font=self.link_font)
        style.configure("Heading.TLabel", font=self.heading_font)
        style.configure("Bold.TLabel", font=self.bold_font)

        self.pages: dict[str, Any] = {}
        self._build_choose_page()
        self._build_progress_page()
        self._build_done_page()
        self._build_failed_page()
        self.show("choose")
        self.refresh_rows()
        self.root.after(POLL_MS, self.poll)

    def _set_icon(self) -> None:
        from .desktop import ICON
        try:
            self._icon = self.tk.PhotoImage(file=str(ICON))
            self.root.iconphoto(True, self._icon)
        except (self.tk.TclError, OSError):
            # a missing icon must not stop setup
            pass

    def _label(self, parent: Any, text: str = "", style: str = "TLabel", wrap: int = 600) -> Any:
        return self.ttk.Label(parent, text=text, style=style, wraplength=wrap, justify="left")

    def _link(self, parent: Any, text: str, url: str) -> Any:
        link = self._label(parent, text, "Link.TLabel")
        link.configure(cursor="hand2")
        link.bind("<Button-1>", lambda e: webbrowser.open(url))
        return link

    # pages

    def _page(self, name: str) -> Any:
        frame = self.ttk.Frame(self.root, padding=PAD * 2)
        self.pages[name] = frame
        return frame

    def _build_choose_page(self) -> None:
        ttk, tk = self.ttk, self.tk
        page = self._page("choose")
        self._label(page, "Set up Fourscore", "Heading.TLabel").pack(anchor="w")
        self._label(page, "Fourscore needs you to provide files to set up the device.", "Muted.TLabel").pack(anchor="w", pady=(4, PAD))
        self.row_widgets: dict[str, dict[str, Any]] = {}
        for name in (IPSW, KEYS):
            self._build_row(page, name)
        self.cydia_var = tk.BooleanVar(value=self.model.cydia)
        ttk.Checkbutton(page, text="Install Cydia", variable=self.cydia_var,
                        command=self.on_cydia).pack(anchor="w", pady=(PAD, 0))
        # the holder keeps the payload row's place under the checkbox while it is hidden
        holder = ttk.Frame(page)
        holder.pack(fill="x")
        self.payload_frame = ttk.Frame(holder)
        self._build_row(self.payload_frame, PAYLOAD)
        self._build_location(page)

        ttk.Separator(page).pack(fill="x", pady=PAD)
        self.where_label = self._label(page, "", "Muted.TLabel")
        self.where_label.pack(anchor="w")
        self.existing_label = self._label(page, "", "TLabel")
        self.existing_label.pack(anchor="w", pady=(4, 0))
        buttons = ttk.Frame(page)
        buttons.pack(fill="x", pady=(PAD, 0))
        self.build_button = ttk.Button(buttons, text="Build", command=self.on_build, default="active")
        self.build_button.pack(side="right")
        ttk.Button(buttons, text="Quit", command=self.on_close).pack(side="right", padx=(0, 8))

    def _build_row(self, parent: Any, name: str) -> None:
        ttk = self.ttk
        title, help_text, link_text, url = ROW_TEXT[name]
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=(PAD, 0))
        self._label(frame, title, "Bold.TLabel").pack(anchor="w")
        self._label(frame, help_text, "Muted.TLabel").pack(anchor="w")
        line = ttk.Frame(frame)
        line.pack(fill="x", pady=(4, 0))
        var = self.tk.StringVar()
        entry = ttk.Entry(line, textvariable=var, state="readonly")
        entry.pack(side="left", fill="x", expand=True)
        button = ttk.Button(line, text="Choose...", command=lambda: self.on_choose(name))
        button.pack(side="left", padx=(8, 0))
        status_line = ttk.Frame(frame)
        status_line.pack(fill="x", pady=(2, 0))
        status = self._label(status_line, "", "Muted.TLabel", wrap=440)
        status.pack(side="left", anchor="w")
        bar = ttk.Progressbar(status_line, length=140, maximum=1.0, mode="determinate")
        link = self._link(status_line, link_text, url)
        link.pack(side="right", anchor="e")
        self.row_widgets[name] = {"var": var, "entry": entry, "status": status, "bar": bar, "button": button}

    def _build_location(self, parent: Any) -> None:
        ttk = self.ttk
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=(PAD, 0))
        self._label(frame, "Location", "Bold.TLabel").pack(anchor="w")
        self._label(frame, "The phone has no GPS, so it reports the place you choose here as latitude, longitude. "
                           "Leave it empty for no location. ./fourscore location changes it later; a change applies "
                           "when the phone next starts.", "Muted.TLabel").pack(anchor="w")
        line = ttk.Frame(frame)
        line.pack(fill="x", pady=(4, 0))
        self.location_var = self.tk.StringVar(value=self.model.location_text)
        self.location_entry = ttk.Entry(line, textvariable=self.location_var)
        self.location_entry.pack(side="left", fill="x", expand=True)
        self.here_button = ttk.Button(line, text="Use this computer's location",
                                      command=lambda: self.on_lookup(HERE))
        self.here_button.pack(side="left", padx=(8, 0))
        # offered only after this computer's location service found nothing, since it reveals the ip address
        self.ip_frame = ttk.Frame(frame)
        self.ip_button = ttk.Button(self.ip_frame, text="Look up by IP address", command=lambda: self.on_lookup(BY_IP))
        self.ip_button.pack(side="left")
        self._label(self.ip_frame, f"Sends this computer's public IP address to {location.IP_SERVICE}.",
                    "Muted.TLabel", wrap=420).pack(side="left", padx=(8, 0))
        self.ip_holder = ttk.Frame(frame)
        self.ip_holder.pack(fill="x")
        self.location_status_label = self._label(frame, "", "Muted.TLabel")
        self.location_status_label.pack(anchor="w", pady=(2, 0))
        self._syncing_location = False
        self.location_var.trace_add("write", lambda *_: self.on_location_typed())

    def _build_progress_page(self) -> None:
        ttk, tk = self.ttk, self.tk
        page = self._page("progress")
        self._label(page, "Building the phone", "Heading.TLabel").pack(anchor="w")
        self._label(page, "This will take some time.",
                    "Muted.TLabel").pack(anchor="w", pady=(4, PAD))
        self.step_label = self._label(page, "Starting")
        self.step_label.pack(anchor="w")
        self.step_bar = ttk.Progressbar(page, mode="determinate", maximum=1)
        self.step_bar.pack(fill="x", pady=(6, PAD))
        self.details_var = tk.BooleanVar(value=False)
        controls = ttk.Frame(page)
        controls.pack(fill="x")
        ttk.Checkbutton(controls, text="Show details", variable=self.details_var,
                        command=self.on_details).pack(side="left")
        self.cancel_button = ttk.Button(controls, text="Cancel", command=self.on_cancel)
        self.cancel_button.pack(side="right")
        # a child of the root, so the same log can be packed into the progress or the failed page
        self.log_frame = ttk.Frame(self.root)
        self.log = tk.Text(self.log_frame, height=14, width=76, wrap="none", state="disabled",
                           font="TkFixedFont", relief="flat", borderwidth=1)
        scroll = ttk.Scrollbar(self.log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        self._transient_tail = False

    def _build_done_page(self) -> None:
        ttk = self.ttk
        page = self._page("done")
        self._label(page, "The phone is ready", "Heading.TLabel").pack(anchor="w")
        self.done_label = self._label(page, "")
        self.done_label.pack(anchor="w", pady=(4, PAD))
        buttons = ttk.Frame(page)
        buttons.pack(fill="x")
        self.launcher_button = ttk.Button(buttons, text="Add to app menu", command=self.on_add_launcher)
        self.launcher_button.pack(side="left")
        ttk.Button(buttons, text="Start the phone", command=self.on_start, default="active").pack(side="right")
        if not self.start_after:
            ttk.Button(buttons, text="Close", command=self.on_close).pack(side="right", padx=(0, 8))

    def _build_failed_page(self) -> None:
        ttk = self.ttk
        page = self._page("failed")
        self.failed_heading = self._label(page, "Setup did not finish", "Heading.TLabel")
        self.failed_heading.pack(anchor="w")
        self.failed_label = self._label(page, "", "Bad.TLabel")
        self.failed_label.pack(anchor="w", pady=(4, PAD))
        # packed at the bottom first, so the log shown later fills the space above the buttons
        buttons = ttk.Frame(page)
        buttons.pack(side="bottom", fill="x", pady=(PAD, 0))
        ttk.Button(buttons, text="Back", command=self.on_back, default="active").pack(side="right")
        ttk.Button(buttons, text="Quit", command=self.on_close).pack(side="right", padx=(0, 8))

    def show(self, name: str) -> None:
        for frame in self.pages.values():
            frame.pack_forget()
        self.log_frame.pack_forget()
        if name == "failed":
            # the log stays readable under the error, it holds the tool output that explains it
            self.log_frame.pack(in_=self.pages["failed"], fill="both", expand=True)
        elif name == "progress":
            if self.details_var.get():
                self.log_frame.pack(in_=self.pages["progress"], fill="both", expand=True, pady=(PAD, 0))
        self.pages[name].pack(fill="both", expand=True)
        # the log was created before the later pages, so it would draw underneath them
        self.log_frame.lift(self.pages[name])
        self.current = name

    # drawing the model

    def refresh_rows(self) -> None:
        model = self.model
        for name, w in self.row_widgets.items():
            row = model.rows[name]
            w["var"].set(str(row.path) if row.path is not None else "")
            # the file name at the end of a long path is the part worth seeing
            w["entry"].xview_moveto(1.0)
            style = {RowState.OK: "Ok.TLabel", RowState.BAD: "Bad.TLabel"}.get(row.state, "Muted.TLabel")
            text = row.message or "not chosen yet"
            if row.state is RowState.OK:
                text = "✓ " + text
            if row.state is RowState.CHECKING:
                text = f"{text}, {int(row.progress * 100)}%"
                w["bar"].configure(value=row.progress)
                w["bar"].pack(side="left", padx=(8, 0))
            else:
                w["bar"].pack_forget()
            w["status"].configure(text=text, style=style)
        if self.cydia_var.get():
            self.payload_frame.pack(fill="x")
        else:
            self.payload_frame.pack_forget()
        free = model.free() >> 30
        need = setup.MIN_FREE_BYTES >> 30
        space = model.space_error()
        if space is not None:
            self.where_label.configure(text=f"Not enough space: {space}. Free some space, or set FOURSCORE_HOME "
                                            "to a folder on a bigger disk.", style="Bad.TLabel")
        else:
            self.where_label.configure(text=f"The phone is built in {model.home} ({free} GiB free, "
                                            f"{need} GiB needed while building).", style="Muted.TLabel")
        if model.existing():
            self.existing_label.configure(text="A phone is already built there. Building will replace it. "
                                               "Your saved phone and data are kept.")
            self.build_button.configure(text="Rebuild")
        else:
            self.existing_label.configure(text="")
            self.build_button.configure(text="Build")
        self.refresh_location()
        self.build_button.configure(state="normal" if model.ready() else "disabled")

    def refresh_location(self) -> None:
        model = self.model
        if self.location_var.get() != model.location_text:
            # a lookup filled the box; writing it must not count as typing
            self._syncing_location = True
            self.location_var.set(model.location_text)
            self._syncing_location = False
        state, text = model.location_status()
        style = {RowState.OK: "Ok.TLabel", RowState.BAD: "Bad.TLabel"}.get(state, "Muted.TLabel")
        self.location_status_label.configure(text=("✓ " + text) if state is RowState.OK else text, style=style)
        busy = "disabled" if model.looking_up is not None else "normal"
        self.here_button.configure(state=busy)
        self.ip_button.configure(state=busy)
        self.location_entry.configure(state=busy)
        if model.offer_ip:
            self.ip_frame.pack(in_=self.ip_holder, fill="x", pady=(4, 0))
        else:
            self.ip_frame.pack_forget()

    def append_log(self, text: str, transient: bool) -> None:
        log = self.log
        log.configure(state="normal")
        if self._transient_tail:
            log.delete("end-2l linestart", "end-1c")
        log.insert("end", text + "\n")
        self._transient_tail = transient
        lines = int(log.index("end-1c").split(".")[0])
        if lines > MAX_LOG_LINES:
            log.delete("1.0", f"{lines - MAX_LOG_LINES}.0")
        log.see("end")
        log.configure(state="disabled")

    def poll(self) -> None:
        rows_changed = False
        for event in self.model.pump():
            if isinstance(event, (RowChanged, LocationChanged)):
                rows_changed = True
            elif isinstance(event, StepStarted):
                self.step_bar.configure(maximum=event.total, value=event.number - 1)
                self.step_label.configure(text=f"Step {event.number} of {event.total}: "
                                               f"{event.title[:1].upper()}{event.title[1:]}")
            elif isinstance(event, LogLine):
                self.append_log(event.text, event.transient)
            elif isinstance(event, BuildFinished):
                self.on_finished(event)
        if rows_changed and self.current == "choose":
            self.refresh_rows()
        try:
            self.root.after(POLL_MS, self.poll)
        except self.tk.TclError:
            # the window is already gone
            pass

    # actions

    def on_choose(self, name: str) -> None:
        current = self.model.rows[name].path
        start = str(current.parent if current is not None else Path.home())
        if name == PAYLOAD:
            chosen = self.filedialog.askdirectory(parent=self.root, title="Choose the g1lbertJB folder",
                                                  initialdir=start, mustexist=True)
        else:
            types = [("Firmware", "*.ipsw")] if name == IPSW else [("Key list", "*.json")]
            chosen = self.filedialog.askopenfilename(parent=self.root, title=f"Choose the {ROW_TEXT[name][0].lower()}",
                                                     initialdir=start, filetypes=[*types, ("All files", "*")])
        if chosen:
            self.model.choose(name, Path(chosen))
            self.refresh_rows()

    def on_location_typed(self) -> None:
        if self._syncing_location:
            return
        self.model.set_location_text(self.location_var.get())
        self.refresh_rows()

    def on_lookup(self, kind: str) -> None:
        self.model.start_lookup(kind)
        self.refresh_rows()

    def on_cydia(self) -> None:
        self.model.set_cydia(self.cydia_var.get())
        self.refresh_rows()

    def on_details(self) -> None:
        self.show("progress")

    def on_build(self) -> None:
        if not self.model.ready():
            return
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self._transient_tail = False
        self.step_bar.configure(value=0)
        self.step_label.configure(text="Starting")
        self.cancel_button.configure(state="normal", text="Cancel")
        self.show("progress")
        try:
            self.model.start_build()
        except setup.SetupError as exc:
            self.on_finished(BuildFinished(False, False, str(exc)))

    def on_cancel(self) -> bool:
        """asks before stopping a build; returns whether the build is being stopped."""
        if not self.model.building:
            return True
        if not self.messagebox.askyesno("Stop building?", "Stop building the phone? Nothing is changed.", parent=self.root):
            return False
        self.cancel_button.configure(state="disabled", text="Stopping")
        self.step_label.configure(text="Stopping and cleaning up")
        self.model.cancel()
        return True

    def on_finished(self, event: BuildFinished) -> None:
        if self._closing:
            self.root.destroy()
            return
        if event.ok:
            self.outcome = Outcome.BUILT
            self.step_bar.configure(value=self.step_bar.cget("maximum"))
            start_hint = ("" if self.start_after else
                          " Start it from your app menu or with ./fourscore.")
            self.done_label.configure(text=f"Device saved in {self.model.home}.{start_hint}")
            self.refresh_launcher()
            self.show("done")
        else:
            self.failed_heading.configure(text="Setup was cancelled" if event.cancelled else "Setup did not finish")
            self.failed_label.configure(text=event.message[:1].upper() + event.message[1:])
            self.show("failed")

    def refresh_launcher(self) -> None:
        if self.model.launcher_installed():
            self.launcher_button.configure(text="Added to app menu", state="disabled")
        else:
            self.launcher_button.configure(text="Add to app menu", state="normal")

    def on_add_launcher(self) -> None:
        try:
            self.model.install_launcher()
        except (desktop.DesktopError, OSError) as exc:
            self.messagebox.showerror("Could not add to the app menu", str(exc), parent=self.root)
            return
        self.refresh_launcher()

    def on_back(self) -> None:
        self.show("choose")
        self.refresh_rows()

    def on_start(self) -> None:
        self.outcome = Outcome.START
        self.root.destroy()

    _closing = False

    def on_close(self) -> None:
        if self.model.building:
            # the window waits for the cleanup to finish, then on_finished closes it
            if self.on_cancel():
                self._closing = True
            return
        self.root.destroy()

    def run(self) -> Outcome:
        self.root.mainloop()
        return self.outcome


def open_setup(home: Path | None = None, ipsw: Path | None = None, keys: Path | None = None,
               payload: Path | None = None, start_after: bool = False) -> Outcome:
    """shows the setup window until it is closed; raises GuiUnavailable when there is no display."""
    if not gui_available():
        raise GuiUnavailable("no display to open the setup window on")
    model = SetupModel(home if home is not None else paths.data_home())
    model.prefill(ipsw, keys, payload)
    model.prefill_location()
    window = SetupWindow(model, start_after)
    return window.run()
