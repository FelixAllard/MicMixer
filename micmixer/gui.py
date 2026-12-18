"""Small tkinter UI."""

from __future__ import annotations

import logging
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from .config import AppConfig
from .devices import AudioDevice
from .engine import MicChannel, MixerEngine
from .virtual_mic import VirtualMic

log = logging.getLogger(__name__)
NO_DEVICE = "— none —"


def source_label(device: AudioDevice) -> str:
    """Mics and captured outputs share one list; make the kind obvious."""
    return f"[Output] {device.name}" if device.kind == "loopback" else f"[Mic] {device.name}"


class LevelMeter(tk.Canvas):
    def __init__(self, master: tk.Misc, width: int = 90, height: int = 10, decay: float = 0.8) -> None:
        super().__init__(master, width=width, height=height, bg="#222", highlightthickness=0)
        # note: never name attributes `_w` on tk widgets — tkinter uses it for the widget path
        self._width, self._height, self._decay, self._shown = width, height, decay, 0.0
        self._bar = self.create_rectangle(0, 0, 0, height, fill="#3c3", width=0)

    def update_level(self, level: float) -> None:
        self._shown = max(min(level, 1.0), self._shown * self._decay)
        color = "#e33" if self._shown >= 0.99 else "#ec3" if self._shown > 0.7 else "#3c3"
        self.coords(self._bar, 0, 0, int(self._shown * self._width), self._height)
        self.itemconfigure(self._bar, fill=color)


class MicRow(ttk.Frame):
    def __init__(self, master: tk.Misc, channel: MicChannel, engine: MixerEngine, cfg: AppConfig,
                 on_remove: Callable[[MicChannel], None]) -> None:
        super().__init__(master, padding=(0, 2))
        self.channel = channel
        name = source_label(channel.device)
        ttk.Label(self, text=name if len(name) <= 30 else name[:29] + "…", width=30).grid(row=0, column=0, sticky="w")

        self._gain = tk.IntVar(value=int(channel.gain * 100))
        self._gain_lbl = ttk.Label(self, width=5, anchor="e")
        ttk.Scale(self, from_=0, to=cfg.ui.max_gain_percent, length=130, variable=self._gain,
                  command=lambda _=None: self._on_gain()).grid(row=0, column=1, padx=4)
        self._gain_lbl.grid(row=0, column=2)
        self._on_gain()

        self._muted = tk.BooleanVar(value=channel.muted)
        ttk.Checkbutton(self, text="Mute", variable=self._muted,
                        command=lambda: setattr(channel, "muted", self._muted.get())).grid(row=0, column=3, padx=2)
        self._listen = tk.BooleanVar(value=channel.listening)
        ttk.Checkbutton(self, text="Listen", variable=self._listen,
                        command=lambda: engine.set_listening(channel, self._listen.get())).grid(row=0, column=4, padx=2)

        self.meter = LevelMeter(self, decay=cfg.ui.meter_decay)
        self.meter.grid(row=0, column=5, padx=4)
        ttk.Button(self, text="✕", width=2, command=lambda: on_remove(channel)).grid(row=0, column=6)

    def _on_gain(self) -> None:
        value = int(float(self._gain.get()))
        self.channel.gain = value / 100
        self._gain_lbl.configure(text=f"{value}%")


class MicMixerApp:
    def __init__(self, root: tk.Tk, engine: MixerEngine, vmic: VirtualMic, cfg: AppConfig,
                 on_quit: Callable[[], None]) -> None:
        self.root, self.engine, self.vmic, self.cfg = root, engine, vmic, cfg
        self.rows: dict[str, MicRow] = {}
        self._inputs: list[AudioDevice] = []
        self._outputs: list[AudioDevice] = []
        self._mix_target: AudioDevice | None = None

        root.title("Mic Mixer")
        root.protocol("WM_DELETE_WINDOW", on_quit)
        frame = ttk.Frame(root, padding=8)
        frame.pack(fill="both", expand=True)

        error = getattr(vmic, "error", None)
        ttk.Label(frame, text=vmic.status_text(), wraplength=600,
                  foreground="#b22" if error else "#555").pack(anchor="w")
        if error and not getattr(vmic, "needs_admin", False):
            self._install_help(frame)

        add = ttk.Frame(frame, padding=(0, 6))
        add.pack(fill="x")
        ttk.Label(add, text="Source:").pack(side="left")
        self._input_combo = ttk.Combobox(add, state="readonly", width=40)
        self._input_combo.pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(add, text="Add", command=self._add_selected).pack(side="left")
        ttk.Button(add, text="↻", width=3, command=self.refresh_devices).pack(side="left", padx=(4, 0))

        self._rows_frame = ttk.LabelFrame(
            frame, text="Sources in the virtual mic (gain · mute · listen · level)", padding=4)
        self._rows_frame.pack(fill="x")
        self._empty = ttk.Label(self._rows_frame, foreground="#888",
                                text="Nothing added yet. [Mic] = microphone, [Output] = what plays on that output.")
        self._empty.pack(anchor="w")

        bottom = ttk.Frame(frame, padding=(0, 6))
        bottom.pack(fill="x")
        self._master = tk.IntVar(value=100)
        self._monitor_vol = tk.IntVar(value=100)
        self._slider(bottom, 0, "Master (mix)", self._master, lambda v: setattr(engine, "master_gain", v))
        self._slider(bottom, 1, "Monitor volume", self._monitor_vol, lambda v: setattr(engine, "monitor_volume", v))

        ttk.Label(bottom, text="Monitor output").grid(row=2, column=0, sticky="w")
        self._monitor_combo = ttk.Combobox(bottom, state="readonly", width=40)
        self._monitor_combo.grid(row=2, column=1, columnspan=2, sticky="we", pady=2)
        self._monitor_combo.bind("<<ComboboxSelected>>", lambda _e: self._apply_monitor())

        self._mix_combo: ttk.Combobox | None = None
        if not vmic.managed:  # Windows/macOS: user picks the virtual cable
            ttk.Label(bottom, text="Mix output").grid(row=3, column=0, sticky="w")
            self._mix_combo = ttk.Combobox(bottom, state="readonly", width=40)
            self._mix_combo.grid(row=3, column=1, columnspan=2, sticky="we", pady=2)
            self._mix_combo.bind("<<ComboboxSelected>>", lambda _e: self._apply_mix())

        self._build_feed_row(frame)
        self.refresh_devices(initial=True)
        self._tick()
        # Open audio outputs only once the window is on screen, so it appears even if a
        # driver misbehaves while a stream is opened.
        root.after(300, self.open_initial_outputs)

    # ---- helpers ------------------------------------------------------------------------
    def _slider(self, parent: ttk.Frame, row: int, label: str, var: tk.IntVar,
                apply: Callable[[float], None]) -> None:
        value_lbl = ttk.Label(parent, text="100%", width=5, anchor="e")

        def on_change(_=None) -> None:
            v = int(float(var.get()))
            apply(v / 100)
            value_lbl.configure(text=f"{v}%")

        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        ttk.Scale(parent, from_=0, to=self.cfg.ui.max_gain_percent, length=260, variable=var,
                  command=on_change).grid(row=row, column=1, padx=4, sticky="we")
        value_lbl.grid(row=row, column=2)

    def _install_help(self, parent: ttk.Frame) -> None:
        """Windows without VB-CABLE: it must be installed once by the user (licence forbids bundling)."""
        url = self.cfg.virtual_mic.windows_download_url
        box = ttk.Frame(parent, padding=(0, 4))
        box.pack(fill="x")
        ttk.Label(box, wraplength=600, text=(
            "One-time setup: download VB-CABLE, unzip it, right-click VBCABLE_Setup_x64.exe → "
            "Run as administrator → Install, reboot, then start Mic Mixer again. After that Mic Mixer "
            "switches the virtual mic on at start and off when it closes.")).pack(anchor="w")
        import webbrowser
        ttk.Button(box, text="Open VB-CABLE download page",
                   command=lambda: webbrowser.open(url)).pack(anchor="w", pady=(2, 0))

    def _error(self, title: str, exc: Exception) -> None:
        log.exception(title)
        messagebox.showerror("Mic Mixer", f"{title}:\n{exc}", parent=self.root)

    # ---- devices ------------------------------------------------------------------------
    def refresh_devices(self, initial: bool = False) -> None:
        try:
            backend = self.engine.backend
            log.info("  listing microphones")
            self._inputs = backend.list_inputs()
            log.info("  listing outputs for [Output] sources")
            self._inputs += backend.list_loopbacks()
            self._outputs = backend.list_outputs()
            all_outputs = getattr(backend, "list_all_outputs", backend.list_outputs)()
            log.info("  found %d sources, %d outputs", len(self._inputs), len(self._outputs))
        except Exception as exc:  # noqa: BLE001
            self._error("Could not list audio devices", exc)
            return
        available = [d for d in self._inputs if d.id not in self.rows]
        self._input_combo["values"] = [source_label(d) for d in available]
        self._input_combo.set(source_label(available[0]) if available else "")
        self._available_inputs = available

        out_names = [NO_DEVICE] + [d.name for d in self._outputs]
        self._monitor_combo["values"] = out_names
        if self._mix_combo is not None:
            self._mix_combo["values"] = out_names

        if initial:  # only pick devices here; streams are opened by open_initial_outputs()
            audio = self.cfg.audio
            default = self.engine.backend.default_output() if audio.open_monitor else None
            self._monitor_combo.set(default.name if default else NO_DEVICE)
            self._mix_target = self.vmic.pick_output(all_outputs) if audio.open_mix_output else None
            if self._mix_combo is not None:
                self._mix_combo.set(self._mix_target.name if self._mix_target else NO_DEVICE)

    def open_initial_outputs(self) -> None:
        self.root.update_idletasks()
        log.info("  opening audio outputs (if the app closes without an error, see micmixer.log)")
        if self.cfg.audio.open_monitor:
            self._apply_monitor()
        else:
            log.info("  monitor output skipped (--no-monitor)")
        if self.cfg.audio.open_mix_output:
            self._apply_mix(self._mix_target)
        else:
            log.info("  virtual mic feed skipped (--no-mix-output)")

    def _device_by_name(self, name: str) -> AudioDevice | None:
        return next((d for d in self._outputs if d.name == name), None)

    def _apply_monitor(self) -> None:
        device = self._device_by_name(self._monitor_combo.get())
        log.info("  opening monitor output: %s", device.name if device else None)
        try:
            self.engine.set_monitor_output(device)
            if device:
                log.info("  monitor output opened OK")
        except Exception as exc:  # noqa: BLE001
            self._error("Could not open monitor output", exc)

    def _apply_mix(self, device: AudioDevice | None = None) -> None:
        if device is None and self._mix_combo is not None:
            device = self._device_by_name(self._mix_combo.get())
        log.info("  opening virtual mic feed: %s", device.name if device else None)
        try:
            self.engine.set_mix_output(device)
            if device:
                log.info("  virtual mic feed opened OK")
        except Exception as exc:  # noqa: BLE001
            self._error("Could not open mix output", exc)

    # ---- mic rows -----------------------------------------------------------------------
    def _add_selected(self) -> None:
        idx = self._input_combo.current()
        if idx < 0:
            return
        device = self._available_inputs[idx]
        try:
            channel = self.engine.add_mic(device)
        except Exception as exc:  # noqa: BLE001
            self._error(f"Could not open '{device.name}'", exc)
            return
        try:
            row = MicRow(self._rows_frame, channel, self.engine, self.cfg, self._remove)
        except Exception:
            self.engine.remove_mic(device.id)  # don't leak the stream if the UI fails
            raise
        self._empty.pack_forget()
        row.pack(fill="x")
        self.rows[device.id] = row
        self._fit_window()
        self.refresh_devices()

    def _fit_window(self) -> None:
        self.root.geometry("")  # let the window grow/shrink with the number of rows

    def _remove(self, channel: MicChannel) -> None:
        self.engine.remove_mic(channel.device.id)
        row = self.rows.pop(channel.device.id, None)
        if row:
            row.destroy()
        if not self.rows:
            self._empty.pack(anchor="w")
        self._fit_window()
        self.refresh_devices()

    # ---- virtual mic feed: meter, status, self-test ------------------------------------
    def _build_feed_row(self, parent: ttk.Frame) -> None:
        box = ttk.LabelFrame(parent, text="Sent to the virtual mic", padding=4)
        box.pack(fill="x")
        self._feed_meter = LevelMeter(box, decay=self.cfg.ui.meter_decay)
        self._feed_meter.grid(row=0, column=0, padx=(0, 6))
        self._feed_status = ttk.Label(box, width=52, foreground="#555")
        self._feed_status.grid(row=0, column=1, sticky="w")
        self._test_btn = ttk.Button(box, text="Test", command=self._run_self_test)
        self._test_btn.grid(row=0, column=2, padx=(6, 0))
        self._feed_last_callbacks = 0
        self._feed_ticks = 0

    def _update_feed_status(self) -> None:
        stats = self.engine.mix_stats
        if not self.engine.mix_running:
            text, color = "not sending (virtual mic feed is not open)", "#b22"
        elif stats.callbacks == self._feed_last_callbacks:
            text, color = "STALLED: Windows is not taking audio from the app", "#b22"
        else:
            name = self._mix_target.name if self._mix_target else "mix output"
            text, color = f"sending to {name}", "#555"
        self._feed_last_callbacks = stats.callbacks
        self._feed_status.configure(text=text, foreground=color)

    def _capture_device(self) -> AudioDevice | None:
        backend = self.engine.backend
        try:
            inputs = getattr(backend, "list_all_inputs", backend.list_inputs)()
        except Exception:  # noqa: BLE001
            inputs = []
        return self.vmic.pick_capture(inputs)

    def _run_self_test(self) -> None:
        """Play a tone into the feed and record the virtual mic like Discord/OBS would."""
        if not self.engine.mix_running:
            messagebox.showwarning("Mic Mixer", "The virtual mic feed is not open, so nothing is sent.\n"
                                   "See micmixer.log for the error.", parent=self.root)
            return
        capture = self._capture_device()
        heard = {"peak": 0.0}
        stream = None
        if capture is not None:
            def on_block(block) -> None:
                heard["peak"] = max(heard["peak"], float(abs(block).max()) if block.size else 0.0)
            try:
                log.info("Self-test: recording %s", capture.name)
                stream = self.engine.backend.open_input(capture, on_block)
            except Exception as exc:  # noqa: BLE001 - the test still checks the sending side
                log.warning("Self-test: could not record the virtual mic: %s", exc)
        else:
            log.warning("Self-test: virtual mic recording device not found")
        self._test_btn.configure(state="disabled", text="Testing…")
        start_callbacks = self.engine.mix_stats.callbacks
        self.engine.play_test_tone(2.0)
        self.root.after(2500, lambda: self._finish_self_test(capture, stream, heard, start_callbacks))

    def _finish_self_test(self, capture, stream, heard: dict, start_callbacks: int) -> None:
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:  # noqa: BLE001
                pass
        self._test_btn.configure(state="normal", text="Test")
        sent = self.engine.mix_stats.callbacks > start_callbacks
        result = self_test_verdict(sent, capture.name if capture else None,
                                   heard["peak"] if stream is not None else None)
        log.info("Self-test: sent=%s heard_peak=%.3f -> %s", sent, heard["peak"], result.splitlines()[0])
        (messagebox.showinfo if result.startswith("OK") else messagebox.showwarning)(
            "Mic Mixer – test", result, parent=self.root)

    def _tick(self) -> None:
        for row in self.rows.values():
            row.meter.update_level(row.channel.take_level())
        self._feed_meter.update_level(self.engine.mix_stats.take_level())
        self._feed_ticks += 1
        if self._feed_ticks % max(1, 1000 // self.cfg.ui.meter_refresh_ms) == 0:  # ~1 s
            self._update_feed_status()
        self.root.after(self.cfg.ui.meter_refresh_ms, self._tick)


def self_test_verdict(sent: bool, capture_name: str | None, heard_peak: float | None) -> str:
    """Human-readable result of the virtual mic self-test (pure, unit-tested)."""
    if not sent:
        return ("PROBLEM: Windows never asked the app for audio, so nothing reached the virtual mic.\n"
                "Try restarting the app with --hostapi \"Windows DirectSound\" or --hostapi MME.")
    if capture_name is None or heard_peak is None:
        return ("Tone sent, but the app could not record the virtual mic to confirm it arrived.\n"
                "Check it yourself: Windows Sound settings → Recording → the virtual mic's level bar "
                "should move while you speak.")
    if heard_peak >= 0.02:
        return (f"OK: the test tone arrived at '{capture_name}' (peak {heard_peak:.2f}).\n"
                "If an app still hears nothing, select this device as its microphone and check that "
                "app's input volume.")
    return (f"PROBLEM: the tone was sent but '{capture_name}' stayed silent (peak {heard_peak:.3f}).\n"
            "Likely causes: the virtual mic is muted or at 0 % in Windows Sound settings → Recording "
            "→ Properties → Levels, or VB-CABLE's Input/Output sample rates differ (Advanced tab: set "
            "both to the same format, e.g. 48000 Hz).")
