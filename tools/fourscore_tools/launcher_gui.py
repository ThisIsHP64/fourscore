"""the window every launch opens first: options in the style of the phone's Settings app.

LauncherState holds the choices and saves them; it never touches tk, so tests drive it
directly. the screens only draw it. when no phone is built yet the same window starts
with the setup wizard and moves on to the options once the phone is ready. nothing
boots until Start is pressed; closing the window boots nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from . import desktop, ios5, launch, launchprefs, location, paths, remote, setup_gui
from .devices import DEVICES, Device
from .setup_gui import GuiUnavailable, SetupFlow, SetupModel

PHONE_LABELS = {phone: device.name for phone, device in DEVICES.items()}
RENDERER_LABELS = {"vulkan": "Vulkan", "cpu": "Software"}
SKIN_LABELS = {"black": "Black", "white": "White", "none": "None"}
AUDIO_LABELS = {"pipewire": "PipeWire", "pa": "PulseAudio", "alsa": "ALSA", "sdl": "SDL", "none": "Off"}


@dataclass(frozen=True)
class Choice:
    """what Start hands to the run command."""
    prefs: launchprefs.LaunchPrefs
    ephemeral: bool
    reset: bool


class LauncherState:
    """the options on screen; save writes the ones that outlive this launch."""

    def __init__(self, home: Path, prefs: launchprefs.LaunchPrefs, ephemeral: bool = False, reset: bool = False,
                 has_saved_phone: bool = True, apps_dir: Path | None = None, needs_setup: bool = False,
                 fixed_phone: bool = False) -> None:
        self.home = home
        self.prefs = prefs
        self.ephemeral = ephemeral
        self.reset = reset and not ephemeral
        self.has_saved_phone = has_saved_phone
        self.apps_dir = apps_dir
        # the chosen phone is not built yet, so it has to be set up before it can start
        self.needs_setup = needs_setup
        # the command line named the phone's files, so another phone cannot be picked
        self.fixed_phone = fixed_phone
        self.notes: list[str] = []
        try:
            settings = remote.load(home)
        except remote.RemoteError as exc:
            self.notes.append(str(exc))
            settings = remote.RemoteSettings()
        self.remote_on = settings.enabled
        self.port_text = str(settings.port)
        # the location logic (lookups, typed text, validation) is the wizard's own
        self.where = SetupModel(home, apps_dir=apps_dir)
        self.where.prefill_location()

    # changes

    def set(self, **changes: Any) -> None:
        self.prefs = replace(self.prefs, **changes)

    @property
    def device(self) -> Device:
        return DEVICES[self.prefs.phone]

    def set_phone(self, phone: str) -> None:
        """switches to another phone; erasing was asked for the old one, so it does not carry over."""
        if phone != self.prefs.phone:
            self.reset = False
        self.set(phone=phone)
        self.needs_setup = not paths.is_built(phone, self.home)
        self.has_saved_phone = (paths.state_dir(phone, self.home) / launch.STATE_IMAGE_NAME).exists()

    def set_ephemeral(self, on: bool) -> None:
        self.ephemeral = on
        if on:
            self.reset = False

    def set_reset(self, on: bool) -> None:
        self.reset = on
        if on:
            self.ephemeral = False

    # checks

    def port(self) -> int | None:
        try:
            port = int(self.port_text.strip())
            remote.check_port(port)
        except (ValueError, remote.RemoteError):
            return None
        return port

    def port_error(self) -> str | None:
        if not self.remote_on or self.port() is not None:
            return None
        return "The port must be a number from 1024 to 65535."

    def location_ok(self) -> bool:
        return (self.where.looking_up is None
                and self.where.location_status()[0] is not setup_gui.RowState.BAD)

    def can_start(self) -> bool:
        return self.port_error() is None and self.location_ok()

    def location_summary(self) -> str:
        try:
            chosen = self.where.chosen_location()
        except location.LocationError:
            return "Not Valid"
        return setup_gui._format(chosen) if chosen is not None else "None"

    # saving

    def save(self) -> Choice:
        """writes the options that last, then returns this launch's choice; raises OSError on a write failure."""
        if not self.can_start():
            raise ValueError("the options are not all valid")
        launchprefs.save(self.home, self.prefs)
        port = self.port()
        assert port is not None or not self.remote_on
        remote.save(self.home, remote.RemoteSettings(self.remote_on, port if port is not None
                                                     else remote.DEFAULT_PORT))
        chosen = self.where.chosen_location()
        if chosen is None:
            location.clear(self.home)
        else:
            location.save(self.home, chosen)
        return Choice(self.prefs, self.ephemeral, self.reset)

    def launcher_installed(self) -> bool:
        return self.where.launcher_installed()

    def install_launcher(self) -> Path:
        return self.where.install_launcher()


class OptionsScreen(ios5.Screen):
    style = ios5.SETTINGS
    title = "Fourscore"

    def __init__(self, launcher: Launcher) -> None:
        super().__init__()
        self.launcher = launcher

    @property
    def state(self) -> LauncherState:
        return self.launcher.state

    def content(self, form: ios5.Form) -> None:
        state, prefs = self.state, self.state.prefs
        for note in state.notes:
            form.footer(note, ios5.COLORS["bad"])
        if not state.fixed_phone:
            form.group([ios5.Cell("iPhone", state.device.name, accessory="chevron", action=self.open_phones)])
        form.header("Display")
        form.group([self._pick("Renderer", "renderer", RENDERER_LABELS,
                               "Vulkan draws on this computer's graphics card, and falls back to software when no "
                               "card is usable."),
                    self._pick("Device Frame", "skin", SKIN_LABELS,
                               "The frame's buttons work with the mouse. None shows the bare screen, without "
                               "buttons.")])
        form.header("Sound")
        sound = [self._pick("Audio", "audio", AUDIO_LABELS,
                            "The phone's speaker and microphone. The microphone is only opened while the phone "
                            "records.")]
        if state.device.headset is not None:
            sound.append(ios5.Cell("Headphones", accessory="switch", on=prefs.headphones,
                                   action=lambda: self._change(headphones=not prefs.headphones)))
        form.group(sound)
        if state.device.headset is not None:
            form.footer("With Headphones on, the phone plays full stereo sound. Off sounds like its small built in "
                        "speaker.")
        form.header("Network")
        online = prefs.net != "none"
        network = [ios5.Cell("Internet", accessory="switch", on=online,
                             action=lambda: self._change(net="none" if online else "user"))]
        if state.device.jailbreak:
            network.append(ios5.Cell("SSH Access", accessory="switch", on=prefs.ssh and online, enabled=online,
                                     action=(lambda: self._change(ssh=not prefs.ssh)) if online else None))
        form.group(network)
        if state.device.jailbreak:
            form.footer("While the phone runs: ssh -p 2222 root@localhost." if prefs.ssh and online else
                        "SSH Access forwards port 2222 of this computer to the phone.")
        form.header("Location")
        form.group([ios5.Cell("Location", state.location_summary(), accessory="chevron", action=self.open_location)])
        form.header("Web Remote")
        cells = [ios5.Cell("Web Remote", accessory="switch", on=state.remote_on, action=self.toggle_remote)]
        if state.remote_on:
            cells.append(ios5.Cell("Port", entry=ios5.Entry("port", state.port_text, self.port_typed)))
            cells.append(ios5.Cell("Show QR Code", accessory="chevron", action=self.open_qr,
                                   enabled=state.port() is not None))
        form.group(cells)
        error = state.port_error()
        if error:
            form.footer(error, ios5.COLORS["bad"])
        else:
            form.footer("Use another phone on your network to control this one.")
        form.header("This Launch")
        launch_cells = [ios5.Cell("Don't Save Changes", accessory="switch", on=state.ephemeral,
                                  action=lambda: self._launch(ephemeral=not state.ephemeral))]
        if state.has_saved_phone:
            launch_cells.append(ios5.Cell("Erase iPhone", accessory="switch", on=state.reset,
                                          action=self.toggle_erase))
        form.group(launch_cells)
        form.footer("Only for this start. Don't Save Changes forgets everything done on the phone when it shuts "
                    "down.")
        tools = [] if state.needs_setup else [ios5.Cell("Rebuild iPhone", accessory="chevron",
                                                        action=self.launcher.rebuild)]
        if not state.launcher_installed():
            tools.append(ios5.Cell("Add to App Menu", centered=True, action=self.add_launcher))
        if tools:
            form.group(tools)

    def _pick(self, label: str, name: str, labels: dict[str, str], note: str) -> ios5.Cell:
        current = getattr(self.state.prefs, name)

        def open_choices() -> None:
            assert self.app is not None
            self.app.push(ChoiceScreen(label, labels, lambda: getattr(self.state.prefs, name),
                                       lambda value: self._change(**{name: value}), note))
        return ios5.Cell(label, labels.get(current, current), accessory="chevron", action=open_choices)

    def open_phones(self) -> None:
        assert self.app is not None
        self.app.push(ChoiceScreen("iPhone", PHONE_LABELS, lambda: self.state.prefs.phone, self._pick_phone,
                                   "No data is shared between devices."))

    def _pick_phone(self, phone: str) -> None:
        self.state.set_phone(phone)
        self.refresh()

    def _change(self, **changes: Any) -> None:
        self.state.set(**changes)
        self.refresh()

    def _launch(self, ephemeral: bool) -> None:
        self.state.set_ephemeral(ephemeral)
        self.refresh()

    def toggle_erase(self) -> None:
        assert self.app is not None
        if self.state.reset:
            self.state.set_reset(False)
            self.refresh()
            return

        def erase() -> None:
            self.state.set_reset(True)
            self.refresh()
        self.app.alert("Erase iPhone?", "Everything on the phone is erased when it starts, and it begins again "
                                        "at Setup. This cannot be undone.",
                       [ios5.AlertButton("Cancel"), ios5.AlertButton("Erase", erase, preferred=True)])

    def toggle_remote(self) -> None:
        self.state.remote_on = not self.state.remote_on
        self.refresh()

    def port_typed(self, text: str) -> None:
        self.state.port_text = text
        self.refresh()

    def open_location(self) -> None:
        assert self.app is not None
        where = self.state.where
        screen = setup_gui.LocationScreen(self.app, where, ios5.SETTINGS, on_leave=self.app.pop)
        self.app.push(screen)

    def open_qr(self) -> None:
        assert self.app is not None
        port = self.state.port()
        if port is not None:
            self.app.push(QrScreen(self.state.home, port))

    def add_launcher(self) -> None:
        assert self.app is not None
        try:
            self.state.install_launcher()
        except (desktop.DesktopError, OSError) as exc:
            self.app.alert("Could Not Add to App Menu", str(exc), [ios5.AlertButton("OK", preferred=True)])
            return
        self.refresh()

    def right_button(self) -> ios5.BarButton:
        if self.state.needs_setup:
            return ios5.BarButton("Set Up", self.launcher.rebuild, kind="done")
        return ios5.BarButton("Start", self.launcher.start, kind="done", enabled=self.state.can_start())

    def left_button(self) -> None:
        return None


class ChoiceScreen(ios5.Screen):
    """one option's values as checkmark rows, like the phone's Auto-Lock list."""
    style = ios5.SETTINGS

    def __init__(self, title: str, labels: dict[str, str], current: Callable[[], str],
                 pick: Callable[[str], None], note: str) -> None:
        super().__init__()
        self.title = title
        self.labels = labels
        self.current = current
        self.pick = pick
        self.note = note

    def content(self, form: ios5.Form) -> None:
        now = self.current()
        form.group([ios5.Cell(label, accessory="check", on=value == now, chosen=value == now,
                              action=self._chooser(value)) for value, label in self.labels.items()])
        form.footer(self.note)

    def _chooser(self, value: str) -> Callable[[], None]:
        return lambda: self.choose(value)

    def choose(self, value: str) -> None:
        self.pick(value)
        self.refresh()


class QrScreen(ios5.Screen):
    style = ios5.SETTINGS
    title = "Remote"

    def __init__(self, home: Path, port: int) -> None:
        super().__init__()
        self.home = home
        self.port = port
        self.links: list[str] = []
        self.error = ""
        try:
            code = remote.ensure_code(home)
            self.links = [remote.link(addr, port, code) for addr in remote.lan_addresses()]
        except OSError as exc:
            self.error = f"The access code cannot be kept: {exc}"

    def content(self, form: ios5.Form) -> None:
        assert self.app is not None
        if self.error:
            form.paragraph(self.error, 15, color=ios5.COLORS["bad"])
            return
        if not self.links:
            form.paragraph("This computer has no home network address, so no phone can reach it. Connect it to "
                           "your Wi-Fi or wired network.", 15)
            return
        try:
            png = remote.qr_png(self.links[0], scale=max(3, self.app.look.px(4)))
        except remote.RemoteError as exc:
            form.paragraph(str(exc), 15)
        else:
            form.image(self.app.look.raw_png(("qr", self.links[0], self.app.look.scale), png))
        form.paragraph("Scan this with the other phone's camera once this one is running. Both must be on the "
                       "same network. Anyone with the link can use the phone.", 15)
        form.gap(6)
        for i, url in enumerate(self.links):
            # an entry so the link can be selected and copied; edits are ignored
            form.group([ios5.Cell(entry=ios5.Entry(f"link{i}", url, self.ignore))])

    def ignore(self, text: str) -> None:
        pass


class Launcher:
    """owns the window for one launch: the options, and the setup wizard when it is needed."""

    def __init__(self, app: ios5.App, state: LauncherState, needs_setup: bool) -> None:
        self.app = app
        self.state = state
        self.choice: Choice | None = None
        self.flow: SetupFlow | None = None
        self.options = OptionsScreen(self)
        # a phone that is built can still start, so only a first launch goes straight to the wizard
        if needs_setup and not any(paths.is_built(phone, state.home) for phone in DEVICES):
            self.flow = self._flow(base=[], pick_phone=not state.fixed_phone)
            app.replace(self.flow.screens(welcome=True), animate=False)
        else:
            app.replace([self.options], animate=False)

    def _flow(self, base: list[ios5.Screen], pick_phone: bool = False) -> SetupFlow:
        model = SetupModel(self.state.home, self.state.prefs.phone, apps_dir=self.state.apps_dir)
        model.prefill(None, None, None)
        model.prefill_location()
        flow = SetupFlow(self.app, model, self.after_setup, "Choose how it runs on the next screen, then start it.",
                         base=base, pick_phone=pick_phone)
        return flow

    def after_setup(self) -> None:
        # a fresh build may have changed the location, so the options reread it
        self.state.where.prefill_location()
        if self.state.fixed_phone:
            # its saved state may be in a folder of the user's own, which the phone's usual paths do not show
            self.state.needs_setup = False
            self.state.has_saved_phone = True
        elif self.flow is not None:
            self.state.set_phone(self.flow.model.phone)
        self.flow = None
        self.app.replace([self.options])

    def rebuild(self) -> None:
        """opens the wizard for the chosen phone, whether or not it was built before."""
        self.flow = self._flow(base=[self.options])
        self.app.push(self.flow.screens(welcome=False)[0])

    def start(self) -> None:
        try:
            self.choice = self.state.save()
        except (OSError, ValueError) as exc:
            self.app.alert("Could Not Save the Options", str(exc), [ios5.AlertButton("OK", preferred=True)])
            return
        self.app.close()


def open_launcher(home: Path, prefs: launchprefs.LaunchPrefs, needs_setup: bool, ephemeral: bool = False,
                  reset: bool = False, has_saved_phone: bool = True, fixed_phone: bool = False) -> Choice | None:
    """shows the options until Start (the choice) or close (None); raises GuiUnavailable without a display."""
    if not setup_gui.gui_available():
        raise GuiUnavailable("no display to open the launcher on")
    state = LauncherState(home, prefs, ephemeral, reset, has_saved_phone, needs_setup=needs_setup,
                          fixed_phone=fixed_phone)
    try:
        # the app menu entry claims windows of the phone's class, so the dock shows its icon for this one too
        app = ios5.App("Fourscore", class_name=launch.APP_ID)
    except Exception as exc:  # tk raises TclError, which needs tkinter imported to name
        raise GuiUnavailable(f"cannot open a window: {exc}") from exc
    setup_gui.set_icon(app)
    launcher = Launcher(app, state, needs_setup)
    setup_gui.install_close(app, lambda: launcher.flow, [None], None)
    app.run()
    return launcher.choice
