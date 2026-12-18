"""`--list-devices`: explain which audio devices Mic Mixer sees and why some are not listed."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .devices import hidden_by

_STATES = {0x1: "active", 0x2: "DISABLED", 0x4: "not present", 0x8: "unplugged"}


def portaudio_lines(hostapis: Sequence[dict], devices: Sequence[dict], used_hostapi: int,
                    hide: Iterable[str]) -> list[str]:
    """One line per PortAudio device of the host API in use, saying how the app shows it."""
    hide = tuple(hide)
    lines = [f"PortAudio devices ({hostapis[used_hostapi]['name']}, the host API Mic Mixer uses):"]
    for idx, dev in enumerate(devices):
        if dev["hostapi"] != used_hostapi:
            continue
        name = dev["name"]
        hint = hidden_by(name, hide)
        if hint:
            shown = f"hidden: Mic Mixer's own virtual cable (matches '{hint}')"
        else:
            kinds = []
            if dev["max_input_channels"] > 0:
                kinds.append("[Mic] source")
            if dev["max_output_channels"] > 0:
                kinds.append("monitor output + [Output] source")
            shown = ", ".join(kinds) or "no channels"
        lines.append(f"  #{idx:<3} {name}  ->  {shown}")
    if len(lines) == 1:
        lines.append("  (none)")
    return lines


def endpoint_lines(endpoints: Iterable[Any], managed: Any) -> list[str]:
    """Windows Core Audio endpoints with their state (PortAudio only lists *active* ones)."""
    lines = ["Windows audio endpoints (Sound settings):"]
    for ep in sorted(endpoints, key=lambda e: (e.flow, e.name)):
        state = _STATES.get(ep.state, hex(ep.state))
        note = "  [Mic Mixer's virtual mic: enabled at start, disabled at exit]" if managed(ep) else ""
        lines.append(f"  {ep.flow:<7} {state:<11} {ep.name}{note}")
    return lines


def print_device_report(backend: Any, vmic: Any, out=print) -> None:
    """Print everything; each part is optional so one failure doesn't hide the rest."""
    try:
        from .win_audio import WindowsEndpointApi  # Windows only
        api = WindowsEndpointApi()
        for line in endpoint_lines(api.list_endpoints(), getattr(vmic, "_is_cable", lambda _e: False)):
            out(line)
        out("")
    except Exception as exc:  # noqa: BLE001
        out(f"(Windows endpoint list unavailable: {exc})")
    try:
        import sounddevice as sd
        hostapis = sd.query_hostapis()
        used = backend.hostapi() if hasattr(backend, "hostapi") else sd.default.hostapi
        for line in portaudio_lines(hostapis, sd.query_devices(), used, getattr(backend, "_hide", ())):
            out(line)
    except Exception as exc:  # noqa: BLE001
        out(f"(PortAudio device list unavailable: {exc})")
    out("")
    out("Not listed at all? PortAudio only sees ACTIVE endpoints, and only those present when the "
        "app starts. Newly installed cables need a reboot; DISABLED ones must be enabled in "
        "Sound settings (mmsys.cpl -> right-click -> Show Disabled Devices -> Enable).")
