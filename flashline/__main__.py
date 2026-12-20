"""FlashLine command line.

    python -m flashline app       [--config config/hardware.yaml]   desktop app window (what the icon runs)
    python -m flashline station   [--config config/demo.yaml] [--no-browser]
    python -m flashline key set | status | delete            Claude API key (Credential Manager)
    python -m flashline operators list | add NAME [--role supervisor] | pin NAME | disable NAME | enable NAME
    python -m flashline log-robot --port COM5 [--config config/hardware.yaml]
    python -m flashline reset-demo [--config config/demo.yaml]
    python -m flashline doctor     [--config ...]   check prerequisites
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import threading
import time
import webbrowser

from .config import load_config

DEFAULT_CONFIG = "config/demo.yaml"


def cmd_station(args) -> int:
    """Station mode: dashboard + watcher. The operator only plugs boards in."""
    cfg = load_config(args.config)
    from .orchestrator import Station
    from .ui.server import serve
    station = Station(cfg)
    station.start()
    url = f"http://{cfg['ui']['host']}:{cfg['ui']['port']}"
    print(f"\n  FlashLine station running ->  {url}\n  Press Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    try:
        serve(station)            # blocks until Ctrl+C
    finally:
        station.stop()
    return 0


def cmd_app(args) -> int:
    """Desktop-app mode: station + dashboard + a standalone window. Closing it ends the session."""
    cfg = load_config(args.config)
    from .appwindow import _message_box, run_app
    try:
        return run_app(cfg, no_window=args.no_window)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        _message_box("FlashLine", f"FlashLine could not start:\n\n{type(exc).__name__}: {exc}\n\n"
                                  f"Details: {cfg.runtime_dir / 'station.log'}")
        return 1


def cmd_key(args) -> int:
    """Store / check / remove the Claude API key in the OS credential store (never in a file)."""
    import getpass
    from . import credentials
    if args.action == "status":
        src = credentials.key_source()
        key = credentials.get_api_key()
        print(f"API key: {src}" + (f"  ({credentials.mask(key)})" if key else ""))
        if not credentials.keyring_available():
            print("  keyring is not installed: pip install keyring")
        return 0 if key else 1
    if args.action == "set":
        value = getpass.getpass("Paste the API key (input is hidden): ").strip()
        try:
            credentials.set_api_key(value)
        except (RuntimeError, ValueError) as exc:
            print(f"Error: {exc}")
            return 1
        print("Stored in the OS credential store. Nothing was written to any file.")
        if os.environ.get(credentials.ENV_VAR):
            print("Note: ANTHROPIC_API_KEY is also set in the environment and takes priority. "
                  "Remove it to use the stored key.")
        return 0
    print("Removed." if credentials.delete_api_key() else "Nothing to remove.")
    return 0


def cmd_operators(args) -> int:
    """Manage operator accounts from the command line (the dashboard can do the same)."""
    import getpass
    from .shifts import AuthError, OperatorStore
    cfg = load_config(args.config)
    store = OperatorStore(cfg.auth_dir)

    def ask_pin() -> str:
        pin = getpass.getpass("PIN (4-8 digits): ")
        if pin != getpass.getpass("Repeat PIN: "):
            raise AuthError("The two PINs do not match")
        return pin
    if args.action != "list" and not args.name:
        print(f"Error: 'operators {args.action}' needs a NAME")
        return 2
    try:
        if args.action == "list":
            for o in store.list():
                print(f"  {o['name']:<24}{o['role']:<12}{'active' if o['active'] else 'DISABLED'}")
            if not store.has_any():
                print("  (no operators yet: the first one is created on the login screen)")
        elif args.action == "add":
            store.add(args.name, ask_pin(), args.role)
            print(f"Added {args.name} ({args.role})")
        elif args.action == "pin":
            store.set_pin(args.name, ask_pin())
            print(f"PIN changed for {args.name}")
        else:
            store.set_active(args.name, args.action == "enable")
            print(f"{args.name}: {'enabled' if args.action == 'enable' else 'disabled'}")
    except AuthError as exc:
        print(f"Error: {exc}")
        return 1
    return 0


def cmd_log_robot(args) -> int:
    """Developer mode: run the same pipeline once on one port, print the log, exit."""
    cfg = load_config(args.config)
    from .orchestrator import Station
    station = Station(cfg, start_watcher=False)
    station.set_operator(cfg.get("operator", "operator"))   # developer mode: no login screen

    def printer(ev):
        if ev["type"] == "log":
            print(ev["data"]["msg"])
        elif ev["type"] == "state" and ev["data"].get("prompt"):
            p = ev["data"]["prompt"]
            # Answer prompts on the terminal (runs on the station thread, so ask in another thread).
            def ask():
                print(f"\n!! {p['title']}\n   {p['message']}")
                if p.get("patch"):
                    print(p["patch"])
                choices = "/".join(c["id"] for c in p["choices"])
                ans = input(f"   [{choices}] > ").strip() or p["choices"][0]["id"]
                station.respond(p["id"], ans)
            threading.Thread(target=ask, daemon=True).start()
    station.bus.subscribe(printer)

    port = args.port
    if cfg["flasher"]["type"] == "simulated":
        port = station.simulate_plug(args.mac)
    elif not port:
        ports = station.flasher.list_ports()
        if not ports:
            print("No ESP32 found. Plug one in or pass --port COMx.")
            return 2
        port = ports[0]
    snap = station.run_board(port)
    print(f"\n==> {snap['state']}: {snap['headline']}\n    {snap['detail']}")
    return 0 if snap["state"] in ("DONE", "SKIP", "WAIT_UNPLUG") and snap["color"] != "red" else 1


def cmd_reset_demo(args) -> int:
    """Throw away runtime state and re-seed the CSV tracker from the seed folder."""
    cfg = load_config(args.config)
    c = cfg["tracker"]["csv"]
    data_dir, seed = cfg.path(c["data_dir"]), c.get("seed_dir")
    if not seed:
        print("No seed_dir configured; nothing to reset.")
        return 1
    from .tracker.local_csv import LocalCsvTracker
    if data_dir.exists():
        shutil.rmtree(data_dir)
    for sub in ("journal", "sandbox"):
        shutil.rmtree(cfg.runtime_dir / sub, ignore_errors=True)
    (cfg.runtime_dir / "pending_tracker_writes.jsonl").unlink(missing_ok=True)
    LocalCsvTracker(data_dir, seed_dir=cfg.path(seed))
    print(f"Demo data reset from {seed} -> {data_dir}")
    return 0


def cmd_doctor(args) -> int:
    """Check prerequisites and print what is missing."""
    cfg = load_config(args.config)
    ok = True

    def line(good, label, hint=""):
        nonlocal ok
        ok = ok and good
        print(f"  [{'OK' if good else '--'}] {label}" + (f"   -> {hint}" if hint and not good else ""))

    print("FlashLine doctor\n")
    line(sys.version_info >= (3, 10), f"Python {sys.version.split()[0]}", "install Python 3.10+")
    for mod in ("yaml", "serial", "fastapi", "uvicorn", "esptool", "anthropic", "mcp"):
        try:
            __import__(mod)
            line(True, f"python package '{mod}'")
        except ImportError:
            line(False, f"python package '{mod}'", "pip install -e .")
    line(shutil.which("git") is not None, "git on PATH", "install Git")
    from .builder import find_idf
    idf = find_idf(cfg)
    line(idf is not None, f"ESP-IDF {'found: ' + str(idf.get('idf_path')) if idf else 'not found'}",
         "optional: install ESP-IDF (VS Code ESP-IDF extension). Without it builds are simulated")
    from . import credentials
    src = credentials.key_source()
    line(src != "none", f"API key found ({src})" if src != "none" else "API key found",
         "optional: run  python -m flashline key set  (needed for the debugger/reviewer agents; "
         "failures escalate to a human without it)")
    line(credentials.keyring_available(), "OS credential store (keyring) available", "pip install keyring")
    if src == "environment":
        print("  [..] the key comes from an environment variable; the Credential Manager is safer "
              "(python -m flashline key set)")
    try:
        from .flasher.esptool_flasher import EsptoolFlasher
        ports = EsptoolFlasher(cfg).list_ports()
        print(f"  [..] ESP32 boards on USB: {', '.join(ports) if ports else 'none'}")
    except Exception as exc:
        print(f"  [..] could not list USB ports: {exc}")
    print("\nRequired items OK." if ok else "\nSome optional items are missing (see hints).")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="flashline", description="ESP32 provisioning station")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("app", help="run as a desktop app: station + dashboard in its own window")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.add_argument("--no-window", action="store_true", help="start the station but do not open a window")
    p.set_defaults(fn=cmd_app)

    p = sub.add_parser("key", help="store / check / remove the Claude API key (OS credential store)")
    p.add_argument("action", choices=["set", "status", "delete"])
    p.set_defaults(fn=cmd_key)

    p = sub.add_parser("operators", help="manage operator accounts (login names and PINs)")
    p.add_argument("action", choices=["list", "add", "pin", "disable", "enable"])
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--role", choices=["operator", "supervisor"], default="operator")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.set_defaults(fn=cmd_operators)

    p = sub.add_parser("station", help="run the station + dashboard")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.add_argument("--no-browser", action="store_true", help="do not open the dashboard automatically")
    p.set_defaults(fn=cmd_station)

    p = sub.add_parser("log-robot", help="developer mode: run the pipeline once on one board")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.add_argument("--port", default="", help="serial port, e.g. COM5 or /dev/ttyACM0")
    p.add_argument("--mac", default=None, help="simulated mode only: MAC of the fake board")
    p.set_defaults(fn=cmd_log_robot)

    p = sub.add_parser("reset-demo", help="re-seed the demo tracker data")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.set_defaults(fn=cmd_reset_demo)

    p = sub.add_parser("doctor", help="check prerequisites")
    p.add_argument("--config", default=DEFAULT_CONFIG)
    p.set_defaults(fn=cmd_doctor)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
