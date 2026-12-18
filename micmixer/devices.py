"""Device listing and stream opening, hidden behind a small backend interface.

The engine only deals with mono float32 blocks:
  * input callback:  receives an (frames,) array
  * output callback: given a frame count, returns an (frames,) array
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Iterable, Literal

import numpy as np

from .config import AudioConfig
from .dsp import to_mono
from .loopback_worker import READY_MAGIC

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # for `python -m micmixer...`

log = logging.getLogger(__name__)
InputCallback = Callable[[np.ndarray], None]
OutputCallback = Callable[[int], np.ndarray]


@dataclass(frozen=True)
class AudioDevice:
    id: str  # backend-specific identifier (PortAudio index, Pulse node name, WASAPI endpoint id)
    name: str
    kind: Literal["input", "output", "loopback"]  # loopback = "what you hear" from an output

    @property
    def is_source(self) -> bool:
        return self.kind in ("input", "loopback")


def _sd():
    import sounddevice as sd  # lazy: keeps tests / imports free of PortAudio
    return sd


class _ErrorOnce:
    """Logs the first exception of an audio callback; later ones are counted silently."""

    def __init__(self, what: str) -> None:
        self.what, self.count = what, 0

    def report(self) -> None:
        self.count += 1
        if self.count == 1:
            log.exception("Error in %s callback (further errors suppressed, audio replaced by silence)",
                          self.what)


def _fit_frames(block: np.ndarray, frames: int) -> np.ndarray:
    """Mono float32 block of exactly `frames` samples (truncate or zero-pad)."""
    block = np.asarray(block, dtype=np.float32).ravel()
    if block.size == frames:
        return block
    out = np.zeros(frames, dtype=np.float32)
    n = min(frames, block.size)
    out[:n] = block[:n]
    return out


def _make_input_cb(callback: InputCallback):
    errors = _ErrorOnce("input")

    def cb(indata, frames, time_info, status):  # noqa: ARG001
        try:
            callback(to_mono(indata))
        except Exception:  # noqa: BLE001 - never raise into PortAudio
            errors.report()
    return cb


def _make_output_cb(callback: OutputCallback):
    errors = _ErrorOnce("output")

    def cb(outdata, frames, time_info, status):  # noqa: ARG001
        try:
            # mono mix broadcast to however many channels the device was opened with
            outdata[:] = _fit_frames(callback(frames), frames)[:, None]
        except Exception:  # noqa: BLE001 - never raise into PortAudio
            outdata.fill(0)
            errors.report()
    return cb


@dataclass(frozen=True)
class OpenAttempt:
    channels: int
    auto_convert: bool  # WASAPI: let Windows convert rate/format


def open_attempts(channel_options: Iterable[int], wasapi: bool, device_rate: float | None,
                  engine_rate: int) -> list[OpenAttempt]:
    """Fallback order for opening a PortAudio stream.

    Per channel count: WASAPI auto_convert first, then plain WASAPI (only if the device's
    default rate already equals the engine rate — otherwise WASAPI would reject it anyway).
    """
    attempts: list[OpenAttempt] = []
    for ch in channel_options:
        if not wasapi:
            attempts.append(OpenAttempt(ch, False))
            continue
        attempts.append(OpenAttempt(ch, True))
        if device_rate is not None and int(round(device_rate)) == engine_rate:
            attempts.append(OpenAttempt(ch, False))
    return attempts


class DeviceBackend(ABC):
    def __init__(self, audio: AudioConfig) -> None:
        self.audio = audio

    @abstractmethod
    def list_inputs(self) -> list[AudioDevice]: ...

    @abstractmethod
    def list_outputs(self) -> list[AudioDevice]: ...

    def list_loopbacks(self) -> list[AudioDevice]:
        """Output devices that can be captured ("what you hear"). Empty if unsupported."""
        return []

    def list_sources(self) -> list[AudioDevice]:
        """Everything that can be mixed into the virtual mic: mics first, then outputs."""
        return self.list_inputs() + self.list_loopbacks()

    @abstractmethod
    def open_input(self, device: AudioDevice, callback: InputCallback): ...

    @abstractmethod
    def open_output(self, device: AudioDevice, callback: OutputCallback): ...

    def default_output(self) -> AudioDevice | None:
        outs = self.list_outputs()
        return outs[0] if outs else None

    def _stream_kwargs(self) -> dict:
        return dict(samplerate=self.audio.samplerate, blocksize=self.audio.blocksize,
                    dtype="float32", latency="low")


def name_matches(name: str, hint: str) -> bool:
    """Does a device name belong to `hint`? Compares whole name parts, never substrings.

    "CABLE Output (VB-Audio Virtual Cable)" has the parts "CABLE Output" and
    "VB-Audio Virtual Cable"; one of them must equal the hint. So "CABLE-A Output (VB-Audio
    Cable A)" or "Hi-Fi Cable Output (...)" never match the main VB-CABLE's hints. MME cuts names
    at 31 characters, so a cut-off "(driver" part matches if the hint starts with it.
    """
    low, h = name.lower().strip(), hint.lower().strip()
    head, sep, inner = low.partition("(")
    if head.strip() == h:
        return True
    if not sep:
        return False
    if inner.endswith(")"):
        return inner[:-1].strip() == h
    return len(inner) >= 8 and h.startswith(inner)  # truncated by MME


def hidden_by(name: str, hide: Iterable[str]) -> str | None:
    """The hide hint that hides this device name (None = shown)."""
    return next((h for h in hide if name_matches(name, h)), None)


def _hidden(name: str, hide: Iterable[str]) -> bool:
    return hidden_by(name, hide) is not None


class PortAudioBackend(DeviceBackend):
    """Windows / macOS (and Linux without PulseAudio): devices straight from PortAudio.

    `hide` are name substrings never offered in the UI (the virtual cable itself — capturing
    or monitoring it would feed the mix back into itself).
    """

    def __init__(self, audio: AudioConfig, hide: Iterable[str] = (), hostapi_name: str | None = None) -> None:
        super().__init__(audio)
        self._hide = tuple(hide)
        self._hostapi_name = hostapi_name
        self._hostapi: int | None = None

    def hostapi(self) -> int:
        """One host API only (avoids MME/WASAPI/DS duplicates). Preferred one if present."""
        if self._hostapi is None:
            sd = _sd()
            apis = [a["name"] for a in sd.query_hostapis()]
            wanted = (self._hostapi_name or "").lower()
            match = next((i for i, a in enumerate(apis) if wanted and wanted in a.lower()), None)
            if self._hostapi_name and match is None:
                log.warning("Host API %r not found (available: %s); using default",
                            self._hostapi_name, ", ".join(apis))
            self._hostapi = match if match is not None else sd.default.hostapi
            log.info("Using host API: %s", apis[self._hostapi])
        return self._hostapi

    def _is_wasapi(self) -> bool:
        return "WASAPI" in _sd().query_hostapis(self.hostapi())["name"]

    def _devices(self, kind: str, include_hidden: bool = False) -> list[AudioDevice]:
        sd = _sd()
        key = "max_input_channels" if kind == "input" else "max_output_channels"
        hostapi = self.hostapi()
        hide = () if include_hidden else self._hide
        return [AudioDevice(str(i), d["name"], kind)  # type: ignore[arg-type]
                for i, d in enumerate(sd.query_devices())
                if d[key] > 0 and d["hostapi"] == hostapi and not _hidden(d["name"], hide)]

    def list_inputs(self) -> list[AudioDevice]:
        return self._devices("input")

    def list_outputs(self) -> list[AudioDevice]:
        return self._devices("output")

    def list_all_outputs(self) -> list[AudioDevice]:
        """Outputs including hidden ones (used to find the virtual cable to play the mix into)."""
        return self._devices("output", include_hidden=True)

    def list_all_inputs(self) -> list[AudioDevice]:
        """Inputs including hidden ones (used to listen to the virtual mic in the self-test)."""
        return self._devices("input", include_hidden=True)

    def list_loopbacks(self) -> list[AudioDevice]:
        """[Output] sources = the output devices themselves (captured via WASAPI loopback).

        Listed from PortAudio names only: `soundcard` is NOT touched until such a source is
        actually added, and then only on its own capture thread (see LoopbackStream).
        """
        if not sys.platform.startswith("win") or not self.audio.loopback_sources:
            return []  # PortAudio has no loopback capture on macOS/Linux
        return [AudioDevice(LOOPBACK_PREFIX + d.name, d.name, "loopback") for d in self.list_outputs()]

    def default_output(self) -> AudioDevice | None:
        sd = _sd()
        idx = sd.query_hostapis(self.hostapi())["default_output_device"]
        outs = self.list_outputs()
        return next((d for d in outs if d.id == str(idx)), outs[0] if outs else None)

    def open_input(self, device: AudioDevice, callback: InputCallback):
        if device.kind == "loopback":
            inputs = self.list_inputs()
            cable = cable_capture_for(device.name, inputs)
            if cable is None:
                if "cable" in device.name.lower():
                    log.warning("    no recording side found for cable '%s' (inputs: %s); using loopback. "
                                "Is its Output disabled in Sound settings > Recording?",
                                device.name, ", ".join(d.name for d in inputs) or "none")
                return LoopbackStream(device.name, self.audio, callback).start()
            log.info("    '%s' is a virtual cable: recording its other end '%s' instead of loopback",
                     device.name, cable.name)
            device = cable
        sd = _sd()
        idx = int(device.id)
        max_ch = int(sd.query_devices(idx)["max_input_channels"])
        return self._open(sd.InputStream, idx, _make_input_cb(callback), _channel_options(1, max_ch))

    def open_output(self, device: AudioDevice, callback: OutputCallback):
        sd = _sd()
        idx = int(device.id)
        max_ch = int(sd.query_devices(idx)["max_output_channels"])
        wanted = min(self.audio.output_channels, max_ch)
        return self._open(sd.OutputStream, idx, _make_output_cb(callback), _channel_options(wanted, max_ch))

    def _stream_kwargs(self) -> dict:
        # blocksize=0 + default latency: let the host API pick its native period. Small fixed
        # blocks with latency="low" are a known source of WASAPI driver trouble; the callbacks
        # handle any frame count.
        return dict(samplerate=self.audio.samplerate, blocksize=0, dtype="float32")

    def _open(self, cls, idx: int, cb, channel_options: Iterable[int]):
        sd = _sd()
        info = sd.query_devices(idx)
        attempts = open_attempts(channel_options, self._is_wasapi(), info.get("default_samplerate"),
                                 self.audio.samplerate)
        last_err: Exception | None = None
        for n, att in enumerate(attempts, 1):
            extra = {"extra_settings": sd.WasapiSettings(auto_convert=True)} if att.auto_convert else {}
            log.info("    open #%s '%s' attempt %d/%d: %d ch, %d Hz%s", idx, info.get("name"), n,
                     len(attempts), att.channels, self.audio.samplerate,
                     ", auto_convert" if att.auto_convert else "")
            stream = None
            try:
                stream = cls(device=idx, channels=att.channels, callback=cb, **self._stream_kwargs(), **extra)
                stream.start()
                log.info("    open #%s OK", idx)
                return stream
            except Exception as exc:  # noqa: BLE001 - try the next variant
                log.warning("    open #%s failed: %s", idx, exc)
                last_err = exc
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass
        raise RuntimeError(f"Could not open device #{idx}: {last_err}")


def _channel_options(preferred: int, max_ch: int) -> list[int]:
    return list(dict.fromkeys(c for c in (preferred, 2, max_ch) if 0 < c <= max_ch))


LOOPBACK_PREFIX = "loopback:"


def _split_name(name: str) -> tuple[str, str]:
    """"CABLE-A Input (VB-Audio Virtual Cable A)" -> ("cable-a input", "vb-audio virtual cable a")."""
    head, _, rest = name.partition("(")
    return head.strip().lower(), rest.rstrip(")").strip().lower()


def cable_capture_for(output_name: str, inputs: Iterable[AudioDevice]) -> AudioDevice | None:
    """The recording side of a virtual cable, given its playback side.

    "CABLE-A Input (VB-Audio Virtual Cable A)" -> "CABLE-A Output (VB-Audio Virtual Cable A)".
    Recording a cable's Output is exactly its loopback, so no WASAPI loopback is needed.
    Matched on the cable prefix ("cable-a") + "output", and the driver part when present
    (MME may cut it short).
    """
    head, driver = _split_name(output_name)
    for suffix in (" input", " in 16ch"):
        if head.endswith(suffix):
            prefix = head[: -len(suffix)]
            break
    else:
        return None
    for dev in inputs:
        d_head, d_driver = _split_name(dev.name)
        same_driver = not d_driver or not driver or driver.startswith(d_driver) or d_driver.startswith(driver)
        if d_head == prefix + " output" and same_driver:
            return dev
    return None


class LoopbackStream:
    """Windows "what you hear" capture of an output device, run in a child process.

    The capture (`soundcard`, WASAPI loopback) lives in `micmixer.loopback_worker`. Running it
    inside this process corrupted the heap twice, so it is isolated: a crash only ends this
    one source. Mimics the start/stop/close interface of a sounddevice stream.
    """

    START_TIMEOUT = 10.0

    def __init__(self, speaker_name: str, audio: AudioConfig, callback: InputCallback,
                 command: list[str] | None = None) -> None:
        self._name, self._audio, self._cb = speaker_name, audio, callback
        self._command = command or [sys.executable, "-m", "micmixer.loopback_worker", speaker_name,
                                    str(audio.samplerate), str(audio.blocksize)]
        self._proc: subprocess.Popen | None = None
        self._stopping = False
        self._ready = threading.Event()  # set when started OR failed; see _started
        self._started = False
        self._stderr_tail: list[str] = []

    def start(self) -> "LoopbackStream":
        log.info("    loopback: starting capture process for '%s'", self._name)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(self._command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, cwd=_PROJECT_ROOT, creationflags=flags)
        threading.Thread(target=self._relay_stderr, name="loopback-log", daemon=True).start()
        threading.Thread(target=self._read_audio, name="loopback", daemon=True).start()
        if not self._ready.wait(self.START_TIMEOUT) or not self._started:
            if self._proc.poll() is not None:
                time.sleep(0.1)  # let the stderr relay catch the worker's last words
            detail = _failure_reason(self._stderr_tail)
            self.close()
            raise RuntimeError(f"Could not capture output: {detail}")
        return self

    def _relay_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for raw in self._proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail = (self._stderr_tail + [line])[-20:]
                log.info("    loopback[%s]: %s", self._proc.pid, line)

    def _read_audio(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        out = self._proc.stdout
        nbytes = self._audio.blocksize * 4
        errors = _ErrorOnce("loopback")
        try:
            if _read_exact(out, len(READY_MAGIC)) != READY_MAGIC:
                return
            self._started = True
            self._ready.set()
            while True:
                data = _read_exact(out, nbytes)
                if len(data) < nbytes:
                    break
                try:
                    self._cb(np.frombuffer(data, dtype=np.float32).copy())
                except Exception:  # noqa: BLE001 - keep capturing
                    errors.report()
        finally:
            self._ready.set()
            code = self._proc.wait()
            if self._started and not self._stopping:
                log.warning("Loopback capture of '%s' stopped (process exit code %s). The app keeps "
                            "running; remove and re-add the source to retry.", self._name, code)

    def stop(self) -> None:
        self._stopping = True
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()

    def close(self) -> None:
        self.stop()


def _failure_reason(stderr_lines: list[str]) -> str:
    """The most useful line of a failed worker's stderr (its ERROR or crash line, not a stack frame)."""
    for line in reversed(stderr_lines):
        if line.startswith("ERROR:"):
            return line.removeprefix("ERROR:").strip()
    for line in stderr_lines:
        if "fatal exception" in line.lower() or line.startswith("Fatal Python error"):
            return f"the capture process crashed ({line.strip()}). Install PyAudioWPatch: pip install PyAudioWPatch"
    return stderr_lines[-1] if stderr_lines else "no answer from capture process"


def _read_exact(stream, n: int) -> bytes:
    chunks, got = [], 0
    while got < n:
        chunk = stream.read(n - got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


class PulseBackend(DeviceBackend):
    """Linux: list Pulse/PipeWire nodes via pactl and open them through the ALSA 'pulse' plugin.

    The target node is chosen with PULSE_SOURCE / PULSE_SINK, which libpulse reads when the
    stream is opened — so opening is serialized under a lock.
    """

    _env_lock = threading.Lock()

    def __init__(self, audio: AudioConfig, exclude: Iterable[str] = (), runner=None) -> None:
        super().__init__(audio)
        from .pactl import default_runner
        self._run = runner or default_runner
        self._exclude = set(exclude)

    def list_inputs(self) -> list[AudioDevice]:
        from .pactl import list_nodes
        return [AudioDevice(n.name, n.description, "input") for n in list_nodes("sources", self._run)
                if not n.name.endswith(".monitor") and n.name not in self._exclude]

    def list_outputs(self) -> list[AudioDevice]:
        from .pactl import list_nodes
        return [AudioDevice(n.name, n.description, "output") for n in list_nodes("sinks", self._run)
                if n.name not in self._exclude]

    def list_loopbacks(self) -> list[AudioDevice]:
        """Every sink has a ".monitor" source = what is playing on it."""
        return [AudioDevice(f"{d.id}.monitor", d.name, "loopback") for d in self.list_outputs()]

    def default_output(self) -> AudioDevice | None:
        try:
            name = self._run(["get-default-sink"]).strip()
        except Exception:  # noqa: BLE001 - older pactl lacks get-default-sink
            name = ""
        outs = self.list_outputs()
        return next((d for d in outs if d.name == name or d.id == name), outs[0] if outs else None)

    def _alsa_device(self) -> int | str:
        sd = _sd()
        names = {d["name"]: i for i, d in enumerate(sd.query_devices())}
        for candidate in ("pulse", "pipewire", "default"):
            if candidate in names:
                return names[candidate]
        raise RuntimeError("No ALSA 'pulse' device found. Install the ALSA pulse plugin "
                           "(libasound2-plugins / pipewire-alsa).")

    def _open(self, cls, env: dict[str, str], channels: int, cb):
        with self._env_lock:
            saved = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                stream = cls(device=self._alsa_device(), channels=channels, callback=cb,
                             **self._stream_kwargs())
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        stream.start()
        return stream

    def open_input(self, device: AudioDevice, callback: InputCallback):
        env = {"PULSE_SOURCE": device.id, "PIPEWIRE_NODE": device.id}
        return self._open(_sd().InputStream, env, 1, _make_input_cb(callback))

    def open_output(self, device: AudioDevice, callback: OutputCallback):
        env = {"PULSE_SINK": device.id, "PIPEWIRE_NODE": device.id}
        return self._open(_sd().OutputStream, env, self.audio.output_channels, _make_output_cb(callback))
