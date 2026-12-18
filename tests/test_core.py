import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from micmixer.config import AudioConfig, VirtualMicConfig  # noqa: E402
from micmixer.devices import AudioDevice  # noqa: E402
from micmixer.dsp import RingBuffer, mix, peak, to_mono  # noqa: E402
from micmixer.engine import MixerEngine  # noqa: E402
from micmixer.pactl import PactlError, list_nodes  # noqa: E402
from micmixer.virtual_mic import ExternalCableVirtualMic, PulseVirtualMic  # noqa: E402


# ---- dsp ----------------------------------------------------------------------------------
def test_ringbuffer_fifo_and_underflow():
    rb = RingBuffer(8)
    rb.write(np.arange(5, dtype=np.float32))
    assert np.array_equal(rb.read(3), [0, 1, 2])
    assert np.array_equal(rb.read(4), [3, 4, 0, 0])  # zero padded
    assert len(rb) == 0


def test_ringbuffer_overflow_drops_oldest_and_wraps():
    rb = RingBuffer(4)
    rb.write([1, 2, 3])
    rb.write([4, 5, 6])
    assert np.array_equal(rb.read(4), [3, 4, 5, 6])
    rb.write(np.arange(10))
    assert np.array_equal(rb.read(4), [6, 7, 8, 9])


def test_mix_gain_master_and_clip():
    a = np.full(4, 0.25, np.float32)
    b = np.full(4, 0.5, np.float32)
    assert np.allclose(mix([a, b], [1.0, 0.5]), 0.5)
    assert np.allclose(mix([a, b], [2.0, 2.0], master=2.0), 1.0)  # clipped
    assert np.allclose(mix([a, b], [0.0, 0.0]), 0.0)
    assert mix([], [], frames=3).shape == (3,)


def test_to_mono_and_peak():
    stereo = np.array([[1.0, 0.0], [0.5, 0.5]], np.float32)
    assert np.allclose(to_mono(stereo), [0.5, 0.5])
    assert peak(np.array([-0.8, 0.3])) == pytest.approx(0.8)


# ---- engine with a fake backend -----------------------------------------------------------
class FakeStream:
    def __init__(self, cb):
        self.cb, self.closed = cb, False

    def stop(self):
        pass

    def close(self):
        self.closed = True


class FakeBackend:
    def __init__(self):
        self.inputs: dict[str, FakeStream] = {}

    def open_input(self, device, callback):
        self.inputs[device.id] = FakeStream(callback)
        return self.inputs[device.id]

    def open_output(self, device, callback):
        return FakeStream(callback)


def test_engine_mix_mute_and_monitor():
    backend = FakeBackend()
    eng = MixerEngine(backend, AudioConfig(blocksize=4, buffer_ms=1, samplerate=48000))
    a = eng.add_mic(AudioDevice("a", "Mic A", "input"))
    b = eng.add_mic(AudioDevice("b", "Mic B", "input"))
    a.gain, b.gain = 2.0, 0.5
    eng.set_listening(b, True)

    backend.inputs["a"].cb(np.full(4, 0.1, np.float32))
    backend.inputs["b"].cb(np.full(4, 0.4, np.float32))
    assert np.allclose(eng.render_mix(4), 0.2 + 0.2)
    assert np.allclose(eng.render_monitor(4), 0.2)  # only B is listened
    assert a.take_level() == pytest.approx(0.2)
    assert a.take_level() == 0.0  # reset after reading

    b.muted = True  # mute affects mix only, monitor still hears it
    backend.inputs["a"].cb(np.full(4, 0.1, np.float32))
    backend.inputs["b"].cb(np.full(4, 0.4, np.float32))
    assert np.allclose(eng.render_mix(4), 0.2)
    assert np.allclose(eng.render_monitor(4), 0.2)

    eng.close()
    assert all(s.closed for s in backend.inputs.values()) and eng.channels == []


# ---- virtual mic lifecycle (pactl mocked) -------------------------------------------------
class FakePactl:
    def __init__(self, stale=""):
        self.calls: list[list[str]] = []
        self.next_id = 100
        self.stale = stale

    def __call__(self, args):
        self.calls.append(args)
        if args[:3] == ["list", "short", "modules"]:
            return self.stale
        if args[0] == "load-module":
            self.next_id += 1
            return f"{self.next_id}\n"
        return ""


def test_pulse_virtual_mic_create_and_destroy():
    run = FakePactl(stale="7\tmodule-null-sink\tsink_name=MicMixer_Sink\n8\tmodule-other\tfoo=bar\n")
    vm = PulseVirtualMic(VirtualMicConfig(), runner=run)
    vm.create()
    assert ["unload-module", "7"] in run.calls  # stale leftover removed, unrelated kept
    assert ["unload-module", "8"] not in run.calls
    loads = [c for c in run.calls if c[0] == "load-module"]
    assert loads[0][1] == "module-null-sink" and loads[1][1] == "module-remap-source"
    assert "master=MicMixer_Sink.monitor" in loads[1]
    assert vm.active
    vm.destroy()
    vm.destroy()  # idempotent
    unloads = [c[1] for c in run.calls if c[0] == "unload-module"]
    assert unloads == ["7", "102", "101"]  # source removed before sink
    assert not vm.active


def test_pulse_virtual_mic_rolls_back_on_failure():
    class Failing(FakePactl):
        def __call__(self, args):
            if args[:2] == ["load-module", "module-remap-source"]:
                raise PactlError("boom")
            return super().__call__(args)

    run = Failing()
    vm = PulseVirtualMic(VirtualMicConfig(), runner=run)
    with pytest.raises(PactlError):
        vm.create()
    assert ["unload-module", "101"] in run.calls and not vm.active


def test_external_cable_detection():
    vm = ExternalCableVirtualMic(VirtualMicConfig())
    outs = [AudioDevice("1", "Speakers", "output"), AudioDevice("5", "CABLE Input (VB-Audio)", "output")]
    assert vm.pick_output(outs).id == "5"
    assert vm.pick_output(outs[:1]) is None


def test_list_nodes_parsing():
    text = "Source #1\n\tState: IDLE\n\tName: alsa_input.usb\n\tDescription: USB Mic\n" \
           "Source #2\n\tName: alsa_output.monitor\n\tDescription: Monitor of X\n"
    nodes = list_nodes("sources", runner=lambda _a: text)
    assert [(n.name, n.description) for n in nodes] == [("alsa_input.usb", "USB Mic"),
                                                        ("alsa_output.monitor", "Monitor of X")]
