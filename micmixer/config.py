"""Central, tweakable configuration for Mic Mixer."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AudioConfig:
    samplerate: int = 48_000
    blocksize: int = 480  # frames per callback (10 ms @ 48 kHz)
    buffer_ms: int = 120  # max audio kept per mic before old samples are dropped (bounds latency)
    output_channels: int = 2  # channels written to the virtual mic / monitor device
    windows_hostapi: str = "Windows WASAPI"  # lowest latency; falls back to PortAudio's default
    hostapi_override: str | None = None  # --hostapi: force a PortAudio host API on any platform
    loopback_sources: bool = True  # --no-loopback: don't offer [Output] sources
    open_monitor: bool = True  # --no-monitor: don't open the headphone monitor output
    open_mix_output: bool = True  # --no-mix-output: don't feed the virtual mic

    @property
    def buffer_frames(self) -> int:
        return max(self.blocksize * 2, int(self.samplerate * self.buffer_ms / 1000))


@dataclass
class VirtualMicConfig:
    sink_name: str = "MicMixer_Sink"
    source_name: str = "MicMixer_Mic"
    description: str = "MicMixer Virtual Mic"
    # Substrings used to auto-detect an installed virtual cable on Windows/macOS.
    external_hints: tuple[str, ...] = ("CABLE Input", "VB-Audio", "BlackHole", "Loopback")
    # Windows (VB-CABLE): which endpoints belong to the cable, and which one the mix is played into.
    windows_cable_hints: tuple[str, ...] = ("VB-Audio Virtual Cable", "CABLE Input", "CABLE Output",
                                            "CABLE In 16ch")
    windows_render_hints: tuple[str, ...] = ("CABLE Input", "CABLE In 16ch")
    windows_rename: bool = True  # show the cable's mic as `description` while the app runs
    windows_hide_on_exit: bool = True  # disable the cable when the app closes
    windows_download_url: str = "https://vb-audio.com/Cable/"


@dataclass
class UIConfig:
    max_gain_percent: int = 300
    meter_refresh_ms: int = 50
    meter_decay: float = 0.80  # visual fall-off per refresh tick


@dataclass
class AppConfig:
    audio: AudioConfig = field(default_factory=AudioConfig)
    virtual_mic: VirtualMicConfig = field(default_factory=VirtualMicConfig)
    ui: UIConfig = field(default_factory=UIConfig)
