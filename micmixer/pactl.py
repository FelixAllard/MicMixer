"""Tiny wrapper around the `pactl` CLI (works with PulseAudio and PipeWire-Pulse)."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable

# A runner takes pactl arguments and returns stdout. Injectable for tests.
Runner = Callable[[list[str]], str]


class PactlError(RuntimeError):
    pass


def default_runner(args: list[str]) -> str:
    proc = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10,
                          env={"LC_ALL": "C", **_passthrough_env()})
    if proc.returncode != 0:
        raise PactlError(f"pactl {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _passthrough_env() -> dict[str, str]:
    import os
    keys = ("PATH", "HOME", "XDG_RUNTIME_DIR", "PULSE_SERVER", "DBUS_SESSION_BUS_ADDRESS")
    return {k: os.environ[k] for k in keys if k in os.environ}


def pactl_available() -> bool:
    if shutil.which("pactl") is None:
        return False
    try:
        default_runner(["info"])
        return True
    except (PactlError, OSError, subprocess.TimeoutExpired):
        return False


@dataclass(frozen=True)
class PulseNode:
    name: str
    description: str


def list_nodes(kind: str, runner: Runner = default_runner) -> list[PulseNode]:
    """Parse `pactl list sources|sinks` into (name, description) pairs."""
    if kind not in ("sources", "sinks"):
        raise ValueError(kind)
    nodes: list[PulseNode] = []
    name: str | None = None
    for raw in runner(["list", kind]).splitlines():
        line = raw.strip()
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Description:") and name is not None:
            nodes.append(PulseNode(name, line.split(":", 1)[1].strip()))
            name = None
    return nodes


def list_modules(runner: Runner = default_runner) -> list[tuple[int, str, str]]:
    """Return (id, module_name, args) from `pactl list short modules`."""
    modules = []
    for line in runner(["list", "short", "modules"]).splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].strip().isdigit():
            modules.append((int(parts[0]), parts[1], parts[2] if len(parts) > 2 else ""))
    return modules
