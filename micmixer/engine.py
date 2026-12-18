"""Mixing engine: N mic inputs -> 1 mix output (virtual mic) + 1 monitor output (headphones)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .config import AudioConfig
from .devices import AudioDevice, DeviceBackend
from .dsp import RingBuffer, mix, peak

log = logging.getLogger(__name__)
TEST_TONE_HZ = 440.0
TEST_TONE_LEVEL = 0.3


@dataclass
class MixStats:
    """What actually goes to the virtual mic, read by the UI (written by the audio thread)."""
    callbacks: int = 0  # output callbacks so far: stays 0 if the driver never pulls audio
    level: float = 0.0  # peak since the last take_level()

    def take_level(self) -> float:
        level, self.level = self.level, 0.0
        return level


@dataclass
class MicChannel:
    device: AudioDevice
    buffer_frames: int
    gain: float = 1.0
    muted: bool = False  # removes the mic from the virtual mic mix
    listening: bool = False  # plays the mic to the monitor output
    level: float = 0.0  # last block peak (post-gain), read by the UI meter
    mix_buffer: RingBuffer = field(init=False)
    monitor_buffer: RingBuffer = field(init=False)
    stream: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.mix_buffer = RingBuffer(self.buffer_frames)
        self.monitor_buffer = RingBuffer(self.buffer_frames)

    @property
    def mix_gain(self) -> float:
        return 0.0 if self.muted else self.gain

    @property
    def monitor_gain(self) -> float:
        return self.gain if self.listening else 0.0

    def take_level(self) -> float:
        """Peak since the last call (audio callbacks may arrive in bursts)."""
        level, self.level = self.level, 0.0
        return level

    def push(self, block: np.ndarray) -> None:
        """Called from the input audio thread."""
        self.level = max(self.level, peak(block) * self.gain)  # held until take_level()
        self.mix_buffer.write(block)
        if self.listening:
            self.monitor_buffer.write(block)


class MixerEngine:
    def __init__(self, backend: DeviceBackend, audio: AudioConfig) -> None:
        self.backend = backend
        self.audio = audio
        self.master_gain = 1.0
        self.monitor_volume = 1.0
        self._channels: dict[str, MicChannel] = {}
        self._lock = threading.Lock()
        self._mix_stream: Any = None
        self._monitor_stream: Any = None
        self.mix_stats = MixStats()
        self._tone_pos = 0
        self._tone_left = 0  # frames of test tone still to play

    # ---- inputs -------------------------------------------------------------------------
    @property
    def channels(self) -> list[MicChannel]:
        with self._lock:
            return list(self._channels.values())

    def add_mic(self, device: AudioDevice) -> MicChannel:
        with self._lock:
            if device.id in self._channels:
                return self._channels[device.id]
        channel = MicChannel(device, self.audio.buffer_frames)
        channel.stream = self.backend.open_input(device, channel.push)
        with self._lock:
            self._channels[device.id] = channel
        log.info("Added mic %s", device.name)
        return channel

    def remove_mic(self, device_id: str) -> None:
        with self._lock:
            channel = self._channels.pop(device_id, None)
        if channel:
            _close(channel.stream)

    def set_listening(self, channel: MicChannel, on: bool) -> None:
        channel.listening = on
        if not on:
            channel.monitor_buffer.clear()

    # ---- outputs ------------------------------------------------------------------------
    def set_mix_output(self, device: AudioDevice | None) -> None:
        _close(self._mix_stream)
        self._mix_stream = None
        if device:
            self.mix_stats.callbacks = 0
            self._mix_stream = self.backend.open_output(device, self.render_mix)
            log.info("Virtual mic feed: %s", describe_stream(self._mix_stream))

    def set_monitor_output(self, device: AudioDevice | None) -> None:
        _close(self._monitor_stream)
        self._monitor_stream = None
        if device:
            self._monitor_stream = self.backend.open_output(device, self.render_monitor)

    def render_mix(self, frames: int) -> np.ndarray:
        chans = self.channels
        blocks = [c.mix_buffer.read(frames) for c in chans]  # always drain to keep latency low
        out = mix(blocks, [c.mix_gain for c in chans], self.master_gain, frames)
        if self._tone_left > 0:  # test tone (see play_test_tone)
            n = np.arange(self._tone_pos, self._tone_pos + frames)
            tone = TEST_TONE_LEVEL * np.sin(2 * np.pi * TEST_TONE_HZ * n / self.audio.samplerate)
            tone[min(self._tone_left, frames):] = 0.0
            out = np.clip(out + tone.astype(np.float32), -1.0, 1.0)
            self._tone_pos += frames
            self._tone_left -= frames
        self.mix_stats.callbacks += 1
        self.mix_stats.level = max(self.mix_stats.level, peak(out))
        return out

    def play_test_tone(self, seconds: float = 2.0) -> None:
        """Adds a sine tone to the virtual mic feed (to check the route end to end)."""
        self._tone_pos, self._tone_left = 0, int(seconds * self.audio.samplerate)

    @property
    def mix_running(self) -> bool:
        return self._mix_stream is not None

    def render_monitor(self, frames: int) -> np.ndarray:
        chans = self.channels
        blocks = [c.monitor_buffer.read(frames) for c in chans]
        return mix(blocks, [c.monitor_gain for c in chans], self.monitor_volume, frames)

    # ---- lifecycle ----------------------------------------------------------------------
    def close(self) -> None:
        self.set_mix_output(None)
        self.set_monitor_output(None)
        for channel in self.channels:
            self.remove_mic(channel.device.id)


def describe_stream(stream: Any) -> str:
    """Actual parameters of an opened PortAudio stream (best effort, for logs)."""
    parts = []
    for attr, fmt in (("device", "device {}"), ("samplerate", "{:.0f} Hz"), ("channels", "{} ch"),
                      ("latency", "latency {:.3f} s")):
        try:
            value = getattr(stream, attr)
            parts.append(fmt.format(value))
        except Exception:  # noqa: BLE001
            pass
    return ", ".join(parts) or type(stream).__name__


def _close(stream: Any) -> None:
    if stream is None:
        return
    try:
        stream.stop()
        stream.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("Error closing stream: %s", exc)
