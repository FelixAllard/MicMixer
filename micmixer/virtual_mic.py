"""Virtual microphone lifecycle.

* Linux: a real virtual mic is created with PulseAudio/PipeWire modules and removed on exit.
    null-sink  "MicMixer_Sink"   <- the app plays the mix into this
    remap-source "MicMixer_Mic"  <- exposes the sink's monitor as a normal microphone
* Windows: the VB-CABLE driver provides the device. The app *enables* its endpoints on start
  (renaming the mic to "MicMixer Virtual Mic") and *disables* them on exit, so the virtual mic
  only shows up in Discord/OBS/etc. while the app is running.
* macOS: an installed BlackHole is used as-is; create/destroy are no-ops.
"""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from typing import Callable, Protocol, Sequence

from .config import VirtualMicConfig
from .devices import AudioDevice, name_matches
from .pactl import PactlError, Runner, default_runner, list_modules

log = logging.getLogger(__name__)


class VirtualMic(ABC):
    def __init__(self, cfg: VirtualMicConfig) -> None:
        self.cfg = cfg

    @property
    @abstractmethod
    def managed(self) -> bool:
        """True if the app creates/deletes the device itself."""

    @abstractmethod
    def create(self) -> None: ...

    @abstractmethod
    def destroy(self) -> None:
        """Must be idempotent and never raise (called from atexit / signal handlers)."""

    @abstractmethod
    def pick_output(self, outputs: Sequence[AudioDevice]) -> AudioDevice | None:
        """Which output device the mix should be played into."""

    def pick_capture(self, inputs: Sequence[AudioDevice]) -> AudioDevice | None:
        """The virtual mic as seen by other apps (recorded by the self-test). None = unknown."""
        return None

    @abstractmethod
    def status_text(self) -> str: ...


class PulseVirtualMic(VirtualMic):
    def __init__(self, cfg: VirtualMicConfig, runner: Runner = default_runner) -> None:
        super().__init__(cfg)
        self._run = runner
        self._module_ids: list[int] = []

    @property
    def managed(self) -> bool:
        return True

    @property
    def active(self) -> bool:
        return bool(self._module_ids)

    def create(self) -> None:
        if self.active:
            return
        self.cleanup_stale()
        c = self.cfg
        try:
            self._load("module-null-sink", f"sink_name={c.sink_name}",
                       props=("sink_properties", f"{c.description} (mix bus)"))
            self._load("module-remap-source", f"master={c.sink_name}.monitor",
                       f"source_name={c.source_name}",
                       props=("source_properties", c.description))
        except PactlError:
            self.destroy()
            raise
        log.info("Virtual mic created (modules %s)", self._module_ids)

    def destroy(self) -> None:
        while self._module_ids:
            mod_id = self._module_ids.pop()  # reverse order: source first, then sink
            try:
                self._run(["unload-module", str(mod_id)])
                log.info("Unloaded module %s", mod_id)
            except Exception as exc:  # noqa: BLE001 - cleanup must not raise
                log.warning("Could not unload module %s: %s", mod_id, exc)

    def cleanup_stale(self) -> int:
        """Unload leftovers from a previous crashed run. Returns number removed."""
        markers = (f"sink_name={self.cfg.sink_name}", f"source_name={self.cfg.source_name}")
        try:
            stale = [m for m in list_modules(self._run) if any(k in m[2] for k in markers)]
        except PactlError:
            return 0
        for mod_id, *_ in sorted(stale, reverse=True):
            try:
                self._run(["unload-module", str(mod_id)])
            except PactlError:
                pass
        return len(stale)

    def _load(self, module: str, *args: str, props: tuple[str, str]) -> None:
        key, description = props
        variants = [
            f"{key}=\"device.description='{description}'\"",  # PulseAudio modargs quoting
            f"{key}=device.description={_no_spaces(description)}",  # fallback for other parsers
        ]
        last_err: PactlError | None = None
        for prop_arg in variants:
            try:
                out = self._run(["load-module", module, *args, prop_arg]).strip()
                self._module_ids.append(int(out.splitlines()[-1]))
                return
            except PactlError as exc:
                last_err = exc
        assert last_err is not None
        raise last_err

    def pick_output(self, outputs: Sequence[AudioDevice]) -> AudioDevice | None:
        return AudioDevice(self.cfg.sink_name, f"{self.cfg.description} (mix bus)", "output")

    def pick_capture(self, inputs: Sequence[AudioDevice]) -> AudioDevice | None:
        return AudioDevice(self.cfg.source_name, self.cfg.description, "input")

    def status_text(self) -> str:
        state = "active" if self.active else "not created"
        return f"Virtual mic '{self.cfg.description}' — {state}. Select it in Discord/OBS/etc."


def _no_spaces(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in text)


class ExternalCableVirtualMic(VirtualMic):
    """Routes the mix into an installed virtual cable (VB-Cable on Windows, BlackHole on macOS)."""

    @property
    def managed(self) -> bool:
        return False

    def create(self) -> None:
        pass

    def destroy(self) -> None:
        pass

    def pick_output(self, outputs: Sequence[AudioDevice]) -> AudioDevice | None:
        for hint in self.cfg.external_hints:
            for dev in outputs:
                if name_matches(dev.name, hint):
                    return dev
        return None

    def status_text(self) -> str:
        return ("Mix goes to the 'Mix output' device. Install VB-Cable (Windows) or BlackHole "
                "(macOS), then pick 'CABLE Output' / 'BlackHole' as the mic in other apps.")



# ---- Windows ---------------------------------------------------------------------------
class EndpointApi(Protocol):
    """What WindowsCableVirtualMic needs from Core Audio (see win_audio.WindowsEndpointApi)."""

    def list_endpoints(self) -> list: ...
    def set_visible(self, endpoint_id: str, visible: bool) -> None: ...
    def set_desc(self, endpoint_id: str, desc: str) -> None: ...


class WindowsCableVirtualMic(VirtualMic):
    """VB-CABLE endpoints are shown while the app runs and hidden (disabled) when it closes.

    VB-CABLE's licence forbids bundling/auto-installing it, so the user installs it once from
    vb-audio.com; after that this class fully manages its visibility.
    """

    def __init__(self, cfg: VirtualMicConfig, api: EndpointApi | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(cfg)
        self._api = api
        self._sleep = sleep
        self._active = False
        self._renamed: dict[str, str] = {}  # endpoint id -> original DeviceDesc
        self.error: str | None = None  # set when create() could not enable the cable
        self.needs_admin = False

    # -- helpers --
    def _api_or_create(self) -> EndpointApi:
        if self._api is None:
            from .win_audio import WindowsEndpointApi
            self._api = WindowsEndpointApi()
        return self._api

    def _is_cable(self, ep) -> bool:
        return any(name_matches(ep.name, h) or name_matches(ep.interface or "", h)
                   for h in self.cfg.windows_cable_hints)

    def cable_endpoints(self) -> list:
        return [ep for ep in self._api_or_create().list_endpoints() if self._is_cable(ep)]

    @property
    def installed(self) -> bool:
        try:
            return bool(self.cable_endpoints())
        except Exception:  # noqa: BLE001
            return False

    @property
    def managed(self) -> bool:
        return True

    @property
    def active(self) -> bool:
        return self._active

    # -- lifecycle --
    def create(self) -> None:
        self.error, self.needs_admin = None, False
        try:
            cable = self.cable_endpoints()
        except Exception as exc:  # noqa: BLE001
            self.error = f"Could not read Windows audio devices: {exc}"
            return
        if not cable:
            self.error = "VB-CABLE is not installed."
            return
        api = self._api_or_create()
        try:
            for ep in cable:
                if not ep.active:
                    api.set_visible(ep.id, True)
        except Exception as exc:  # noqa: BLE001
            self.needs_admin = True
            self.error = f"Windows refused to enable the virtual cable ({exc})."
            return
        self._active = True
        self._rename_mic(cable)
        self._wait_until_active()
        log.info("Virtual mic enabled (%d VB-CABLE endpoints)", len(cable))

    def _rename_mic(self, cable: list) -> None:
        if not self.cfg.windows_rename:
            return
        for ep in cable:
            if ep.flow != "capture":
                continue
            original = ep.desc if ep.desc and ep.desc != self.cfg.description else "CABLE Output"
            try:
                self._api_or_create().set_desc(ep.id, self.cfg.description)
                self._renamed[ep.id] = original
            except Exception as exc:  # noqa: BLE001 - cosmetic only
                log.info("Could not rename the virtual mic (%s); it keeps its VB-CABLE name", exc)

    def _wait_until_active(self, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if all(ep.active for ep in self.cable_endpoints()):
                    return
            except Exception:  # noqa: BLE001
                return
            self._sleep(0.1)

    def destroy(self) -> None:
        if not self._active:
            return
        self._active = False
        try:
            api = self._api_or_create()
            for ep_id, original in self._renamed.items():
                try:
                    api.set_desc(ep_id, original)
                except Exception:  # noqa: BLE001
                    pass
            self._renamed.clear()
            if self.cfg.windows_hide_on_exit:
                for ep in self.cable_endpoints():
                    try:
                        api.set_visible(ep.id, False)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Could not disable %s: %s", ep.name, exc)
            log.info("Virtual mic disabled")
        except Exception as exc:  # noqa: BLE001 - cleanup must not raise
            log.warning("Virtual mic cleanup failed: %s", exc)

    # -- routing --
    def pick_output(self, outputs: Sequence[AudioDevice]) -> AudioDevice | None:
        for hint in self.cfg.windows_render_hints:
            for dev in outputs:
                if name_matches(dev.name, hint):
                    return dev
        return None

    def pick_capture(self, inputs: Sequence[AudioDevice]) -> AudioDevice | None:
        """The cable's recording side ("CABLE Output", shown renamed while the app runs)."""
        render = self.cfg.windows_render_hints
        for hint in (self.cfg.description, *self.cfg.windows_cable_hints):
            for dev in inputs:
                if name_matches(dev.name, hint) and not any(name_matches(dev.name, r) for r in render):
                    return dev
        return None

    def hidden_device_names(self) -> tuple[str, ...]:
        """Names the app should not offer as sources/monitor outputs (would cause feedback)."""
        return (*self.cfg.windows_cable_hints, *self.cfg.windows_render_hints, self.cfg.description)

    def status_text(self) -> str:
        if self.error:
            return f"Virtual mic not available: {self.error}"
        return (f"Virtual mic '{self.cfg.description}' is ON (VB-CABLE). Pick it as the microphone "
                "in Discord/OBS/etc. It disappears when you close this window.")
