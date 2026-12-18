"""WASAPI loopback capture in a SEPARATE PROCESS (Windows [Output] sources).

Loopback capture libraries have crashed natively here (heap corruption, 0xc0000374), so the
capture runs alone in a child process: if it crashes, only that source stops and the app keeps
running.

Two capture libraries, tried in order:
  1. PyAudioWPatch: a PortAudio build with WASAPI loopback support. Preferred.
  2. soundcard: fallback only; it crashed on the user's machine (Python 3.13).

Protocol (child -> parent):
  stdout: READY_MAGIC once the stream is open, then raw mono float32 samples at <samplerate>
  stderr: human-readable log lines / tracebacks (relayed into micmixer.log by the parent)

Run: python -m micmixer.loopback_worker <output name> <samplerate> <blocksize>
"""

from __future__ import annotations

import faulthandler
import sys
from typing import Any, BinaryIO, Callable, Sequence

import numpy as np

READY_MAGIC = b"MMLB"
LOOPBACK_CHANNELS = 2  # soundcard: always ask for stereo so it never reads the device's format
LOOPBACK_SUFFIX = " [Loopback]"  # PyAudioWPatch names loopback devices "<speaker> [Loopback]"
SILENCE = 1e-6


# ---- pure helpers (unit-tested) -----------------------------------------------------------
def match_name(names: Sequence[str], name: str) -> int:
    """Index of the device called `name`: exact, then prefix (MME cuts names), then substring."""
    for ok in (lambda n: n == name, lambda n: n.startswith(name), lambda n: name in n):
        found = next((i for i, n in enumerate(names) if ok(n)), None)
        if found is not None:
            return found
    raise RuntimeError(f"No loopback device for output '{name}' (have: {', '.join(names) or 'none'})")


def match_loopback(mics: Sequence[Any], name: str) -> Any:
    """soundcard: pick the loopback mic for an output name."""
    loops = [m for m in mics if getattr(m, "isloopback", False)]
    return loops[match_name([m.name for m in loops], name)]


def downmix(frames: np.ndarray) -> np.ndarray:
    """(frames, channels) -> mono. Averages only the channels that carry signal.

    A stereo app played into a 16-channel device (e.g. "CABLE-A In 16ch") fills just 2 of the
    16 channels; a plain mean would make it 8x quieter.
    """
    if frames.ndim == 1:
        return frames.astype(np.float32, copy=False)
    active = np.abs(frames).max(axis=0) > SILENCE
    if not active.any():
        return np.zeros(frames.shape[0], dtype=np.float32)
    return frames[:, active].mean(axis=1).astype(np.float32)


class LinearResampler:
    """Streaming linear-interpolation resampler, continuous across blocks."""

    def __init__(self, src_rate: float, dst_rate: float) -> None:
        self.ratio = float(src_rate) / float(dst_rate)
        self._pos = 0.0  # read position in the current buffer, in source samples
        self._tail = np.zeros(0, dtype=np.float32)  # last source sample of the previous block

    def process(self, x: np.ndarray) -> np.ndarray:
        if self.ratio == 1.0 or x.size == 0:
            return x.astype(np.float32, copy=False)
        buf = np.concatenate([self._tail, x.astype(np.float32, copy=False)])
        last = len(buf) - 1
        count = int((last - self._pos) // self.ratio) + 1 if last >= self._pos else 0
        positions = self._pos + np.arange(count) * self.ratio
        out = np.interp(positions, np.arange(len(buf)), buf).astype(np.float32)
        self._pos = self._pos + count * self.ratio - last
        self._tail = buf[-1:]
        return out


def pump(read: Callable[[], np.ndarray], src_rate: float, dst_rate: float, out: BinaryIO) -> None:
    """Send READY, then loop: read (frames, ch) -> mono -> resample -> write, until the pipe closes."""
    resampler = LinearResampler(src_rate, dst_rate)
    out.write(READY_MAGIC)
    out.flush()
    while True:
        mono = resampler.process(downmix(read()))
        try:
            out.write(np.ascontiguousarray(mono, dtype=np.float32).tobytes())
            out.flush()
        except (BrokenPipeError, OSError, ValueError):
            return  # parent closed the pipe: stop quietly


# ---- capture libraries --------------------------------------------------------------------
def capture_pyaudiowpatch(pyaudio: Any, name: str, samplerate: int, blocksize: int,
                          out: BinaryIO, log=print) -> None:
    pa = pyaudio.PyAudio()
    try:
        loops = list(pa.get_loopback_device_info_generator())
        names = [d["name"].removesuffix(LOOPBACK_SUFFIX) for d in loops]
        dev = loops[match_name(names, name)]
        rate, channels = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"])
        frames = max(64, int(blocksize * rate / samplerate))
        log(f"capturing '{dev['name']}' with PyAudioWPatch ({channels} ch, {rate} Hz)")
        stream = pa.open(format=pyaudio.paFloat32, channels=channels, rate=rate, input=True,
                         input_device_index=dev["index"], frames_per_buffer=frames)
        try:
            def read() -> np.ndarray:
                data = stream.read(frames, exception_on_overflow=False)
                return np.frombuffer(data, dtype=np.float32).reshape(-1, channels)
            pump(read, rate, samplerate, out)
        finally:
            stream.close()
    finally:
        pa.terminate()


def capture_soundcard(sc: Any, name: str, samplerate: int, blocksize: int, out: BinaryIO, log=print) -> None:
    mic = match_loopback(sc.all_microphones(include_loopback=True), name)
    log(f"capturing '{mic.name}' with soundcard (fallback)")
    with mic.recorder(samplerate=samplerate, channels=LOOPBACK_CHANNELS, blocksize=blocksize) as rec:
        pump(lambda: np.asarray(rec.record(numframes=blocksize), dtype=np.float32), samplerate, samplerate, out)


def main(argv: Sequence[str]) -> int:
    faulthandler.enable(sys.stderr)  # a native crash still leaves a traceback in micmixer.log

    def log(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    try:
        name, samplerate, blocksize = argv[0], int(argv[1]), int(argv[2])
    except (IndexError, ValueError):
        log("usage: python -m micmixer.loopback_worker <output name> <samplerate> <blocksize>")
        return 2
    try:
        try:
            import pyaudiowpatch
        except ImportError:
            log("PyAudioWPatch is not installed (pip install PyAudioWPatch); trying soundcard, "
                "which has crashed on some systems")
            import soundcard
            capture_soundcard(soundcard, name, samplerate, blocksize, sys.stdout.buffer, log)
        else:
            capture_pyaudiowpatch(pyaudiowpatch, name, samplerate, blocksize, sys.stdout.buffer, log)
    except Exception as exc:  # noqa: BLE001 - report to the parent and exit
        log(f"ERROR: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
