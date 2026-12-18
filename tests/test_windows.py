"""Windows virtual-mic lifecycle and source listing, tested with fakes (runs on any OS)."""

from dataclasses import replace

from micmixer.config import AudioConfig, VirtualMicConfig
from micmixer.devices import AudioDevice, PortAudioBackend, PulseBackend
from micmixer.virtual_mic import WindowsCableVirtualMic
from micmixer.win_audio import DEVICE_STATE_ACTIVE, DEVICE_STATE_DISABLED, Endpoint

CABLE = "VB-Audio Virtual Cable"


class FakeEndpoints:
    def __init__(self, cable_state=DEVICE_STATE_DISABLED, refuse=False, refuse_rename=False):
        self.refuse, self.refuse_rename = refuse, refuse_rename
        self.eps = {
            "spk": Endpoint("spk", "render", DEVICE_STATE_ACTIVE, "Speakers (Realtek)", "Speakers", "Realtek"),
            "mic": Endpoint("mic", "capture", DEVICE_STATE_ACTIVE, "Microphone (USB)", "Microphone", "USB"),
            "cin": Endpoint("cin", "render", cable_state, f"CABLE Input ({CABLE})", "CABLE Input", CABLE),
            "cout": Endpoint("cout", "capture", cable_state, f"CABLE Output ({CABLE})", "CABLE Output", CABLE),
        }
        self.calls: list[tuple] = []

    def list_endpoints(self):
        return list(self.eps.values())

    def set_visible(self, ep_id, visible):
        if self.refuse:
            raise OSError("access denied")
        self.calls.append(("visible", ep_id, visible))
        ep = self.eps[ep_id]
        self.eps[ep_id] = replace(ep, state=DEVICE_STATE_ACTIVE if visible else DEVICE_STATE_DISABLED)

    def set_desc(self, ep_id, desc):
        if self.refuse_rename:
            raise OSError("no rename")
        self.calls.append(("desc", ep_id, desc))
        ep = self.eps[ep_id]
        self.eps[ep_id] = replace(ep, desc=desc, name=f"{desc} ({ep.interface})")


def _vmic(api):
    return WindowsCableVirtualMic(VirtualMicConfig(), api=api, sleep=lambda _s: None)


def test_windows_vmic_appears_on_create_and_disappears_on_destroy():
    api = FakeEndpoints()
    vm = _vmic(api)
    vm.create()
    assert vm.active and vm.error is None
    assert api.eps["cin"].active and api.eps["cout"].active
    assert api.eps["cout"].name == f"MicMixer Virtual Mic ({CABLE})"  # renamed while running
    assert api.eps["spk"].active and api.eps["mic"].active  # real devices untouched
    assert not any(c[1] in ("spk", "mic") for c in api.calls)

    vm.destroy()
    assert not vm.active
    assert not api.eps["cin"].active and not api.eps["cout"].active  # gone from other apps
    assert api.eps["cout"].desc == "CABLE Output"  # original name restored
    n = len(api.calls)
    vm.destroy()  # idempotent
    assert len(api.calls) == n


def test_windows_vmic_left_visible_by_crash_is_still_hidden_on_exit():
    api = FakeEndpoints(cable_state=DEVICE_STATE_ACTIVE)
    api.eps["cout"] = replace(api.eps["cout"], desc="MicMixer Virtual Mic")  # leftover rename
    vm = _vmic(api)
    vm.create()
    vm.destroy()
    assert not api.eps["cout"].active
    assert api.eps["cout"].desc == "CABLE Output"


def test_windows_vmic_not_installed():
    api = FakeEndpoints()
    del api.eps["cin"], api.eps["cout"]
    vm = _vmic(api)
    vm.create()
    assert not vm.active and "not installed" in vm.error and not vm.needs_admin
    vm.destroy()
    assert api.calls == []


def test_windows_vmic_access_denied_requests_admin():
    vm = _vmic(FakeEndpoints(refuse=True))
    vm.create()
    assert not vm.active and vm.needs_admin


def test_windows_vmic_rename_failure_is_not_fatal():
    api = FakeEndpoints(refuse_rename=True)
    vm = _vmic(api)
    vm.create()
    assert vm.active and api.eps["cout"].active
    vm.destroy()
    assert not api.eps["cout"].active


def test_windows_pick_output_and_hidden_names():
    vm = _vmic(FakeEndpoints())
    outs = [AudioDevice("1", "Speakers (Realtek)", "output"),
            AudioDevice("2", "CABLE Input (VB-Audio Virtual C", "output")]  # MME truncates names
    assert vm.pick_output(outs).id == "2"
    backend = PortAudioBackend(AudioConfig(), hide=vm.hidden_device_names())
    from micmixer.devices import _hidden
    assert _hidden("CABLE Output (VB-Audio Virtual Cable)", backend._hide)
    assert _hidden("MicMixer Virtual Mic (VB-Audio Virtual Cable)", backend._hide)
    assert not _hidden("Microphone (USB)", backend._hide)
    # Other VB-Audio cables (A+B, Hi-Fi) stay visible, e.g. Spotify -> CABLE-A Input, app records CABLE-A Output
    for other in ("CABLE-A Output (VB-Audio Cable A)", "CABLE-B Input (VB-Audio Cable B)",
                  "Hi-Fi Cable Output (VB-Audio Hi-Fi Cable)"):
        assert not _hidden(other, backend._hide), other


def test_windows_other_vb_cables_are_not_managed():
    from types import SimpleNamespace
    vm = _vmic(FakeEndpoints())
    cable_a = SimpleNamespace(name="CABLE-A Output (VB-Audio Cable A)", interface="VB-Audio Cable A")
    assert not vm._is_cable(cable_a)  # never disabled/renamed at exit


def test_pulse_loopback_sources_are_sink_monitors():
    sinks = "1\talsa_output.speakers\tmod\ts16le\tRUNNING\n2\tMicMixer_Sink\tmod\ts16le\tIDLE\n"

    def runner(args):
        if args[:3] == ["list", "short", "sinks"]:
            return sinks
        if args[:2] == ["list", "sinks"]:
            return ("Sink #1\n\tName: alsa_output.speakers\n\tDescription: Speakers\n"
                    "Sink #2\n\tName: MicMixer_Sink\n\tDescription: Mix bus\n")
        return ""

    backend = PulseBackend(AudioConfig(), exclude=("MicMixer_Sink",), runner=runner)
    loops = backend.list_loopbacks()
    assert [d.id for d in loops] == ["alsa_output.speakers.monitor"]
    assert loops[0].kind == "loopback" and loops[0].is_source


def test_hi_fi_cable_is_not_managed_or_hidden():
    from types import SimpleNamespace
    vm = _vmic(FakeEndpoints())
    hifi = SimpleNamespace(name="Hi-Fi Cable Output (VB-Audio Hi-Fi Cable)", interface="VB-Audio Hi-Fi Cable")
    assert not vm._is_cable(hifi)
    ours = SimpleNamespace(name="MicMixer Virtual Mic (VB-Audio Virtual Cable)", interface="VB-Audio Virtual Cable")
    assert vm._is_cable(ours)


def test_name_matching_is_by_whole_part():
    from micmixer.devices import name_matches
    assert name_matches("CABLE Output (VB-Audio Virtual Cable)", "CABLE Output")
    assert name_matches("CABLE Output (VB-Audio Virtual Cable)", "VB-Audio Virtual Cable")
    assert name_matches("CABLE Input (VB-Audio Virtual C", "VB-Audio Virtual Cable")  # MME cut
    assert name_matches("VB-Audio Virtual Cable", "VB-Audio Virtual Cable")  # interface name
    assert not name_matches("VB-Audio Virtual Cable A", "VB-Audio Virtual Cable")
    assert not name_matches("CABLE-A Output (VB-Audio Virtual Cable A)", "VB-Audio Virtual Cable")
    assert not name_matches("CABLE-A Output (VB-Audio Cable ", "VB-Audio Virtual Cable")  # MME cut


def test_device_report_explains_visibility():
    from types import SimpleNamespace
    from micmixer.report import endpoint_lines, portaudio_lines
    vm = _vmic(FakeEndpoints())
    hostapis = [{"name": "MME"}, {"name": "Windows WASAPI"}]
    devs = [{"name": "CABLE-A Output (VB-Audio Cable A)", "hostapi": 0, "max_input_channels": 2, "max_output_channels": 0},
            {"name": "CABLE-A Output (VB-Audio Cable A)", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0},
            {"name": "CABLE-A Input (VB-Audio Cable A)", "hostapi": 1, "max_input_channels": 0, "max_output_channels": 2},
            {"name": "CABLE Output (VB-Audio Virtual Cable)", "hostapi": 1, "max_input_channels": 2, "max_output_channels": 0}]
    lines = portaudio_lines(hostapis, devs, 1, vm.hidden_device_names())
    assert "Windows WASAPI" in lines[0] and len(lines) == 4  # MME duplicate skipped
    assert lines[1].endswith("[Mic] source") and "#1" in lines[1]
    assert lines[2].endswith("monitor output + [Output] source")
    assert "hidden" in lines[3]
    eps = [SimpleNamespace(flow="capture", state=2, name="CABLE-A Output (VB-Audio Cable A)", interface="VB-Audio Cable A"),
           SimpleNamespace(flow="capture", state=1, name="CABLE Output (VB-Audio Virtual Cable)",
                           interface="VB-Audio Virtual Cable")]
    out = endpoint_lines(eps, vm._is_cable)
    cable_a = next(line for line in out if "CABLE-A" in line)
    ours = next(line for line in out if "Virtual Cable)" in line)
    assert "DISABLED" in cable_a and "Mic Mixer's virtual mic" not in cable_a
    assert "active" in ours and "Mic Mixer's virtual mic" in ours
