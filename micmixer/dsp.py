"""Pure audio helpers (no device access) — easy to unit test."""

from __future__ import annotations

import threading
from typing import Sequence

import numpy as np


class RingBuffer:
    """Thread-safe mono float32 FIFO.

    Writers (input callbacks) never block for long; when full, the oldest audio is
    dropped so latency stays bounded. Readers get zero-padding on underflow.
    """

    def __init__(self, capacity: int) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._buf = np.zeros(capacity, dtype=np.float32)
        self._cap = capacity
        self._read = 0
        self._size = 0
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return self._size

    @property
    def capacity(self) -> int:
        return self._cap

    def write(self, data: np.ndarray) -> None:
        data = np.asarray(data, dtype=np.float32).ravel()[-self._cap :]
        n = data.size
        if n == 0:
            return
        with self._lock:
            overflow = self._size + n - self._cap
            if overflow > 0:  # drop oldest samples
                self._read = (self._read + overflow) % self._cap
                self._size -= overflow
            pos = (self._read + self._size) % self._cap
            first = min(n, self._cap - pos)
            self._buf[pos : pos + first] = data[:first]
            self._buf[: n - first] = data[first:]
            self._size += n

    def read(self, n: int) -> np.ndarray:
        out = np.zeros(n, dtype=np.float32)
        with self._lock:
            k = min(n, self._size)
            first = min(k, self._cap - self._read)
            out[:first] = self._buf[self._read : self._read + first]
            out[first:k] = self._buf[: k - first]
            self._read = (self._read + k) % self._cap
            self._size -= k
        return out

    def clear(self) -> None:
        with self._lock:
            self._read = 0
            self._size = 0


def to_mono(block: np.ndarray) -> np.ndarray:
    """(frames, channels) or (frames,) -> (frames,) float32."""
    block = np.asarray(block, dtype=np.float32)
    if block.ndim == 2:
        return block[:, 0].copy() if block.shape[1] == 1 else block.mean(axis=1)
    return block.copy()


def mix(blocks: Sequence[np.ndarray], gains: Sequence[float], master: float = 1.0,
        frames: int | None = None) -> np.ndarray:
    """Sum mono blocks with per-block gain, apply master gain and hard-clip to [-1, 1]."""
    if len(blocks) != len(gains):
        raise ValueError("blocks and gains must have the same length")
    if frames is None:
        frames = blocks[0].size if blocks else 0
    out = np.zeros(frames, dtype=np.float32)
    for block, gain in zip(blocks, gains):
        if gain:
            out += block[:frames] * np.float32(gain)
    out *= np.float32(master)
    np.clip(out, -1.0, 1.0, out=out)
    return out


def peak(block: np.ndarray) -> float:
    return float(np.max(np.abs(block))) if block.size else 0.0
