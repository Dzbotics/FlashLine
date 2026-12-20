"""`python -m flashline app`: run FlashLine like a desktop application.

The operator double-clicks the FlashLine icon and gets one window (Edge / Chrome in "app"
mode: no tabs, no address bar) showing the login screen. Closing that window ends the
session: the operator is logged out (shift closed) and the station shuts down.

    icon -> pythonw -m flashline app  ->  station + dashboard server  ->  app window

Things that make it behave like an app and not like a script:
  * single instance: starting it again while it is running just opens the window again
  * no console window (pythonw); output goes to runtime/station.log instead
  * a problem on start-up is shown in a message box, not lost in a hidden console
  * a window closed by accident in the middle of a flash is re-opened, never killed
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional


def find_browser(configured: str = "") -> Optional[str]:
    """Path of a Chromium-based browser that supports --app (Edge, Chrome, Chromium, Brave)."""
    if configured and Path(configured).exists():
        return configured
    candidates: list[Optional[str]] = []
    if sys.platform == "win32":
        for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            base = os.environ.get(var)
            if base:
                candidates += [os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
                               os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                               os.path.join(base, "BraveSoftware", "Brave-Browser", "Application", "brave.exe")]
    elif sys.platform == "darwin":
        candidates += ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                       "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    candidates += [shutil.which(n) for n in ("msedge", "microsoft-edge", "google-chrome", "chrome",
                                             "chromium", "chromium-browser")]
    return next((c for c in candidates if c and Path(c).exists()), None)


def _is_running(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "/api/auth/status", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def _message_box(title: str, text: str) -> None:
    """Tell the operator something went wrong, even though there is no console."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, text, title, 0x10)   # MB_ICONERROR
            return
        except Exception:
            pass
    print(f"{title}: {text}", file=sys.stderr)


def _window_command(browser: str, url: str, profile: Path) -> list[str]:
    # A private profile makes this a separate browser process that lives exactly as long
    # as our window does (so we can wait for it), and keeps the login cookie to itself.
    return [browser, f"--app={url}", f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-background-mode", "--window-size=1500,950"]


def _profile_in_use(profile: Path) -> bool:
    """Is a browser still running on this private profile?

    Edge/Chrome's first process hands over to the real browser process and exits, so we
    cannot just wait on it. The browser holds a lock file in its profile for as long as it
    runs (locked on Windows, a symlink on Linux/macOS): that is our "window is open" signal."""
    if sys.platform == "win32":
        lock = profile / "lockfile"
        if not lock.exists():
            return False
        try:
            with open(lock, "rb"):
                return False
        except PermissionError:
            return True
        except OSError:
            return False
    lock = profile / "SingletonLock"
    return lock.is_symlink() or lock.exists()


def _wait_for_window(profile: Path, opened_within: float = 20.0) -> bool:
    """Block until the app window is closed. False if it never appeared."""
    deadline = time.monotonic() + opened_within
    while not _profile_in_use(profile):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)
    while _profile_in_use(profile):
        time.sleep(1.0)
    return True


def run_app(cfg, no_window: bool = False) -> int:
    from .orchestrator import Station
    from .ui.server import create_app

    runtime = cfg.runtime_dir
    log_path = runtime / "station.log"
    if sys.stdout is None or sys.stderr is None:             # started by pythonw: no console
        log = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log

    ui = cfg["ui"]
    url = f"http://{ui['host']}:{ui['port']}"
    browser = None if no_window else find_browser(ui.get("browser", ""))
    profile = runtime / "app-window-profile"

    if _is_running(url):                                     # already running: just show it
        if browser:
            subprocess.Popen(_window_command(browser, url, profile))
        elif not no_window:
            webbrowser.open(url)
        return 0

    import uvicorn
    from .ui.server import check_bind
    check_bind(cfg)                                          # no network exposure without login
    station = Station(cfg)
    station.start()
    server = uvicorn.Server(uvicorn.Config(create_app(station), host=ui["host"], port=int(ui["port"]),
                                           log_level="warning", server_header=False))
    thread = threading.Thread(target=server.run, name="dashboard", daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    if not server.started:
        station.stop()
        _message_box("FlashLine", f"FlashLine could not start its dashboard on {url}.\n"
                                  f"Is another program using port {ui['port']}?\n\nDetails: {log_path}")
        return 1
    print(f"FlashLine station running -> {url}")

    try:
        if browser:
            profile.mkdir(parents=True, exist_ok=True)
            while True:
                subprocess.Popen(_window_command(browser, url, profile))
                if not _wait_for_window(profile):
                    print("The app window did not open; opening the default browser instead.")
                    webbrowser.open(url)
                    while thread.is_alive():          # no way to see that window close: run until killed
                        time.sleep(0.5)
                    break
                # Window closed. Never pull the plug mid-flash: bring the window back instead.
                if not station.busy:
                    break
                time.sleep(1)
        else:
            if not no_window:
                webbrowser.open(url)
                print("No Edge/Chrome found: opened your normal browser. Press Ctrl+C to stop.")
            while thread.is_alive():
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        station.shifts.logout("app closed")                   # end the shift now, whoever it was
        server.should_exit = True
        thread.join(timeout=5)
        station.stop()
    return 0
