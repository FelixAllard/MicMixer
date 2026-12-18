"""Virtual mic feed diagnostics: mix stats, test tone, capture device picking, self-test verdict."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from micmixer.config import AudioConfig, VirtualMicConfig  # noqa: E402
from micmixer.devices import AudioDevice  # noqa: E402
from micmixer.engine import TEST_TONE_LEVEL, MixerEngine  # noqa: E402
from micmixer.virtual_mic import PulseVirtualMic, WindowsCableVirtualMic  # noqa: E402


class _Backend:
    def open_output(self, device, callback):
        return object()


def test_mix_stats_and_test_tone():
    eng = MixerEngine(_Backend(), AudioConfig(samplerate=48000))
    assert not eng.mix_running
    assert np.all(eng.render_mix(480) == 0) and eng.mix_stats.callbacks == 1
    assert eng.mix_stats.take_level() == 0.0

    eng.play_test_tone(0.015)  # 720 frames: 1.5 blocks
    a, b, c = eng.render_mix(480), eng.render_mix(480), eng.render_mix(480)
    assert np.abs(a).max() == pytest.approx(TEST_TONE_LEVEL, abs=0.01)
    assert np.all(b[240:] == 0) and np.abs(b[:240]).max() > 0.1  # tone ends mid-block
    assert np.all(c == 0)
    assert eng.mix_stats.callbacks == 4
    assert eng.mix_stats.take_level() == pytest.approx(TEST_TONE_LEVEL, abs=0.01)

    eng.set_mix_output(AudioDevice("x", "CABLE Input", "output"))
    assert eng.mix_running and eng.mix_stats.callbacks == 0


def test_windows_pick_capture_finds_cable_recording_side():
    vmic = WindowsCableVirtualMic(VirtualMicConfig(), api=object(), sleep=lambda _s: None)
    inputs = [AudioDevice("1", "Microphone (BlackShark V3 XBOX)", "input"),
              AudioDevice("2", "CABLE In 16ch (VB-Audio Virtual Cable)", "input"),
              AudioDevice("3", "MicMixer Virtual Mic (VB-Audio Virtual Cable)", "input")]
    assert vmic.pick_capture(inputs).id == "3"  # renamed CABLE Output, never a render-side name
    not_renamed = [inputs[0], inputs[1], AudioDevice("4", "CABLE Output (VB-Audio Virtual Cable)", "input")]
    assert vmic.pick_capture(not_renamed).id == "4"
    assert vmic.pick_capture(inputs[:1]) is None


def test_pulse_pick_capture_is_the_remap_source():
    cfg = VirtualMicConfig()
    assert PulseVirtualMic(cfg, runner=lambda _a: "").pick_capture([]).id == cfg.source_name


def test_self_test_verdict():
    gui = pytest.importorskip("micmixer.gui")
    assert gui.self_test_verdict(False, "X", 0.3).startswith("PROBLEM: Windows never")
    assert gui.self_test_verdict(True, None, None).startswith("Tone sent")
    assert gui.self_test_verdict(True, "Virtual Mic", 0.29).startswith("OK")
    silent = gui.self_test_verdict(True, "Virtual Mic", 0.0)
    assert silent.startswith("PROBLEM: the tone was sent") and "sample rate" in silent
