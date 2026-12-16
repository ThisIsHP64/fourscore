"""the web remote: drive the phone from another phone's browser on the home network.

qemu serves a small page on a port of this computer (see qemu/hw/arm/s5l8930/remote.c). the setting
here says whether launches turn it on and on which port, and an access code kept in a file only the
user can read decides who may use it. the code goes to the other phone inside the link's fragment
(#k=...), which browsers never send in a request, so it shows up in no server log or proxy; the page
hands it over itself once connected. it stays the same between launches, so a bookmark or home screen
icon keeps working, until the user asks for a new one.
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path

FILE_NAME = "remote.json"
CODE_NAME = "remote-code"
DEFAULT_PORT = 8064
# qemu accepts 16 to 128 url safe characters; 32 random bytes encode to 43
CODE_BYTES = 32
CODE_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,128}")
SEGNO_HINT = "install it into the project's venv with: .venv/bin/pip install segno"


class RemoteError(Exception):
    pass


@dataclass(frozen=True)
class RemoteSettings:
    enabled: bool = False
    port: int = DEFAULT_PORT

    def __post_init__(self) -> None:
        check_port(self.port)


def check_port(port: int) -> None:
    # ports below 1024 need root, which the emulator never has
    if not 1024 <= port <= 65535:
        raise RemoteError(f"port {port} is not between 1024 and 65535")


def settings_path(home: Path) -> Path:
    return home / FILE_NAME


def code_path(home: Path) -> Path:
    return home / CODE_NAME


def load(home: Path) -> RemoteSettings:
    """the saved setting; off when none was ever saved."""
    file = settings_path(home)
    try:
        record = json.loads(file.read_text())
    except FileNotFoundError:
        return RemoteSettings()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RemoteError(f"{file} is unreadable ({exc}); set it again with ./fourscore remote on") from exc
    try:
        enabled = record["enabled"]
        port = record.get("port", DEFAULT_PORT)
        if not isinstance(enabled, bool) or not isinstance(port, int) or isinstance(port, bool):
            raise TypeError("enabled must be true or false and port a number")
        return RemoteSettings(enabled, port)
    except (AttributeError, KeyError, TypeError) as exc:
        raise RemoteError(f"{file} does not hold a remote setting ({exc}); set it again with ./fourscore remote on") \
            from exc


def _write_private(path: Path, text: str) -> None:
    """writes atomically, readable by the user only from the moment the file exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save(home: Path, settings: RemoteSettings) -> Path:
    _write_private(settings_path(home), json.dumps({"enabled": settings.enabled, "port": settings.port}, indent=1) + "\n")
    return settings_path(home)


def ensure_code(home: Path, renew: bool = False) -> str:
    """the access code, made on first use or when renew is set.

    a file someone else could read, or one that holds no valid code, gets a fresh code instead of being
    trusted, as anyone who read it could use the remote."""
    file = code_path(home)
    if not renew:
        try:
            st = file.stat()
            code = file.read_text().strip()
        except FileNotFoundError:
            pass
        else:
            if not st.st_mode & 0o077 and CODE_PATTERN.fullmatch(code):
                return code
    code = secrets.token_urlsafe(CODE_BYTES)
    _write_private(file, code + "\n")
    return code


def is_home_address(addr: str) -> bool:
    """a private (not loopback) address, the only kind the remote answers on besides loopback."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version != 4 or ip.is_loopback:
        return False
    return any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def lan_addresses() -> list[str]:
    """this computer's home network addresses, the one with the default route first.

    connecting a udp socket only picks a route, so no packet leaves the machine."""
    found: list[str] = []
    for probe in ("192.168.0.1", "10.0.0.1", "172.16.0.1"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))
                addr = s.getsockname()[0]
        except OSError:
            continue
        if is_home_address(addr) and addr not in found:
            found.append(addr)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = str(info[4][0])
            if is_home_address(addr) and addr not in found:
                found.append(addr)
    except OSError:
        pass
    return found


def link(address: str, port: int, code: str) -> str:
    return f"http://{address}:{port}/#k={code}"


def port_free(port: int) -> bool:
    """whether qemu could listen on the port now; a race with another program is still possible."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def qr_png(text: str, scale: int = 6) -> bytes:
    """the text as a qr code png; raises RemoteError when segno is missing."""
    try:
        import segno
    except ImportError as exc:
        raise RemoteError(f"the qr code needs the segno package; {SEGNO_HINT}") from exc
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=scale, border=4)
    return buf.getvalue()


def show_window(links: list[str], running: bool) -> None:
    """a small window with the qr code of the first link, every link as copyable text, and how to use it."""
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Fourscore remote")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=16)
    frame.grid()
    row = 0
    if not links:
        ttk.Label(frame, text="This computer has no home network address, so no phone can reach the remote.\n"
                              "Connect it to your Wi-Fi or wired network and open this window again.",
                  justify="left").grid(row=row, column=0, sticky="w")
        row += 1
    else:
        try:
            image = tk.PhotoImage(data=base64.b64encode(qr_png(links[0])).decode("ascii"))
        except RemoteError as exc:
            ttk.Label(frame, text=str(exc), justify="left", wraplength=360).grid(row=row, column=0, sticky="w")
        else:
            label = ttk.Label(frame, image=image)
            label.image = image  # type: ignore[attr-defined]  # tk drops images nobody keeps a reference to
            label.grid(row=row, column=0)
        row += 1
        what = "Scan this with the other phone's camera" if running else "Scan this once the phone is running"
        ttk.Label(frame, text=f"{what}. Both must be on the same network.\n"
                              "Anyone with this link can use the phone; ./fourscore remote --new-code replaces it.",
                  justify="center").grid(row=row, column=0, pady=(8, 8))
        row += 1
        for url in links:
            entry = ttk.Entry(frame, width=max(40, len(url)))
            entry.insert(0, url)
            entry.configure(state="readonly")
            entry.grid(row=row, column=0, sticky="we", pady=2)
            row += 1
    ttk.Button(frame, text="Close", command=root.destroy).grid(row=row, column=0, pady=(10, 0))
    root.mainloop()
