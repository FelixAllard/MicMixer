"""Mic Mixer entry point: `python main.py`."""

from __future__ import annotations

import argparse
import atexit
import faulthandler
import logging
import signal
import sys
import tkinter as tk
from pathlib import Path

from micmixer.config import AppConfig
from micmixer.devices import DeviceBackend, PortAudioBackend, PulseBackend
from micmixer.engine import MixerEngine
from micmixer.pactl import pactl_available
from micmixer.virtual_mic import (ExternalCableVirtualMic, PulseVirtualMic, VirtualMic,
                                  WindowsCableVirtualMic)

log = logging.getLogger("micmixer")


LOG_FILE = Path(__file__).with_name("micmixer.log")
PREV_CRASH_FILE = Path(__file__).with_name("micmixer-crash.log")
CRASH_MARKERS = ("Fatal Python error", "Windows fatal exception")
_crash_file = None  # kept open for faulthandler


def find_crash_section(text: str, max_lines: int = 80) -> str | None:
    """The faulthandler dump (from its first marker line) in a previous log, if any."""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if any(m in line for m in CRASH_MARKERS)), None)
    if start is None:
        return None
    return "\n".join(lines[max(0, start - 3): start + max_lines])  # include the last log lines too


def report_previous_crash() -> None:
    """Before micmixer.log is overwritten: print a native crash from the last run, keep a copy."""
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    section = find_crash_section(text)
    if section is None:
        return
    try:
        PREV_CRASH_FILE.write_text(text, encoding="utf-8")
        saved = f" Full previous log saved to {PREV_CRASH_FILE}."
    except OSError:
        saved = ""
    print(f"\n=== The previous Mic Mixer run crashed inside a native library.{saved} ===\n"
          f"{section}\n=== end of previous crash report ===\n", file=sys.stderr, flush=True)


def setup_diagnostics(verbose: bool) -> None:
    """Log to console + micmixer.log, and dump a traceback even on native (C-level) crashes.

    faulthandler can write to one file only. It writes to micmixer.log because the file
    survives the crash; report_previous_crash() prints the dump on the next start.
    """
    global _crash_file
    report_previous_crash()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        _crash_file = open(LOG_FILE, "w", encoding="utf-8", buffering=1)
        handlers.append(logging.StreamHandler(_crash_file))
        faulthandler.enable(_crash_file, all_threads=True)
    except OSError:
        faulthandler.enable(all_threads=True)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    log.debug("Python %s on %s", sys.version.split()[0], sys.platform)


def parse_args() -> AppConfig:
    cfg = AppConfig()
    p = argparse.ArgumentParser(description="Merge several microphones into one virtual mic.")
    p.add_argument("--samplerate", type=int, default=cfg.audio.samplerate)
    p.add_argument("--blocksize", type=int, default=cfg.audio.blocksize)
    p.add_argument("--buffer-ms", type=int, default=cfg.audio.buffer_ms)
    p.add_argument("--name", default=cfg.virtual_mic.description, help="Virtual mic display name")
    p.add_argument("--no-pulse", action="store_true", help="Linux: use PortAudio devices instead of pactl")
    p.add_argument("--hostapi", metavar="NAME", default=None,
                   help='PortAudio host API to use, e.g. "MME", "Windows DirectSound", "WASAPI"')
    p.add_argument("--no-loopback", action="store_true", help="don't offer [Output] (what you hear) sources")
    p.add_argument("--no-monitor", action="store_true", help="don't open the headphone monitor output")
    p.add_argument("--no-mix-output", action="store_true", help="don't open the virtual mic feed")
    p.add_argument("--list-devices", action="store_true",
                   help="print every audio device, whether Mic Mixer shows it and why not, then exit")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    setup_diagnostics(a.verbose)
    cfg.audio.samplerate, cfg.audio.blocksize, cfg.audio.buffer_ms = a.samplerate, a.blocksize, a.buffer_ms
    cfg.audio.hostapi_override = a.hostapi
    cfg.audio.loopback_sources = not a.no_loopback
    cfg.audio.open_monitor = not a.no_monitor
    cfg.audio.open_mix_output = not a.no_mix_output
    cfg.virtual_mic.description = a.name
    cfg._no_pulse = a.no_pulse  # type: ignore[attr-defined]
    cfg._list_devices = a.list_devices  # type: ignore[attr-defined]
    return cfg


def build(cfg: AppConfig) -> tuple[DeviceBackend, VirtualMic]:
    if sys.platform.startswith("win"):
        from micmixer.win_audio import init_com
        init_com()  # must happen before any other audio/COM library touches this thread
        vmic = WindowsCableVirtualMic(cfg.virtual_mic)
        backend = PortAudioBackend(cfg.audio, hide=vmic.hidden_device_names(),
                                   hostapi_name=cfg.audio.hostapi_override or cfg.audio.windows_hostapi)
        return backend, vmic
    if sys.platform.startswith("linux") and not getattr(cfg, "_no_pulse", False) and pactl_available():
        vm = cfg.virtual_mic
        return PulseBackend(cfg.audio, exclude=(vm.sink_name, vm.source_name)), PulseVirtualMic(vm)
    if sys.platform.startswith("linux"):
        log.warning("pactl not available: cannot create a virtual mic, falling back to virtual-cable mode")
    return (PortAudioBackend(cfg.audio, hostapi_name=cfg.audio.hostapi_override),
            ExternalCableVirtualMic(cfg.virtual_mic))


def offer_admin_restart(root: tk.Tk) -> bool:
    """Windows: enabling the cable was refused; offer to restart elevated. True if restarting."""
    from tkinter import messagebox
    from micmixer.win_audio import is_admin, relaunch_as_admin
    if is_admin():
        return False
    root.withdraw()
    ok = messagebox.askyesno(
        "Mic Mixer",
        "Windows did not allow Mic Mixer to switch the virtual mic on.\n\n"
        "Restart Mic Mixer as administrator?", parent=root)
    root.deiconify()
    return ok and relaunch_as_admin()


def main() -> int:
    cfg = parse_args()
    try:
        return run(cfg)
    except Exception:
        log.exception("Mic Mixer crashed")
        raise
    finally:
        log.info("Exited. Full log: %s", LOG_FILE)


def run(cfg: AppConfig) -> int:
    log.info("[1/5] Preparing audio backend")
    backend, vmic = build(cfg)
    if getattr(cfg, "_list_devices", False):
        from micmixer.report import print_device_report
        print_device_report(backend, vmic)
        return 0

    # The virtual mic must exist before PortAudio is initialised (it only lists devices once).
    log.info("[2/5] Creating virtual mic")
    vmic.create()  # virtual mic exists for the whole app lifetime
    atexit.register(vmic.destroy)  # safety net for unexpected exits

    if log.isEnabledFor(logging.DEBUG):  # -v: put the device report in micmixer.log too
        from micmixer.report import print_device_report
        print_device_report(backend, vmic, out=lambda line: log.debug("%s", line) if line else None)

    log.info("[3/5] Opening window")
    root = tk.Tk()
    if getattr(vmic, "needs_admin", False) and offer_admin_restart(root):
        root.destroy()
        return 0

    engine = MixerEngine(backend, cfg.audio)
    closing = False

    def shutdown(*_args) -> None:
        nonlocal closing
        if closing:
            return
        closing = True
        log.info("Shutting down…")
        engine.close()
        vmic.destroy()  # delete the virtual mic
        root.quit()

    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, lambda *_: root.after(0, shutdown))

    def keep_signals_alive() -> None:  # lets Python run signal handlers while Tk's loop is idle
        root.after(200, keep_signals_alive)

    log.info("[4/5] Loading devices")
    from micmixer.gui import MicMixerApp
    MicMixerApp(root, engine, vmic, cfg, on_quit=shutdown)
    keep_signals_alive()
    log.info("[5/5] Window ready; opening audio outputs next. "
             "If the app closes without an error, see %s", LOG_FILE)
    try:
        root.mainloop()
    finally:
        shutdown()
        root.destroy()
    return 0


if __name__ == "__main__":
    sys.exit(main())
