"""Callback safety, stream-open fallback order and crash-log parsing (no PortAudio needed)."""

import logging
import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from micmixer import devices  # noqa: E402
from micmixer.config import AudioConfig  # noqa: E402
from micmixer.devices import (AudioDevice, OpenAttempt, PortAudioBackend, _make_input_cb,  # noqa: E402
                              _make_output_cb, open_attempts)


# ---- callbacks ----------------------------------------------------------------------------
def test_output_cb_broadcasts_mono_to_all_channels_and_fits_frames():
    out = np.full((5, 2), 9.0, np.float32)
    _make_output_cb(lambda n: np.arange(n, dtype=np.float32))(out, 5, None, None)
    assert np.array_equal(out[:, 0], np.arange(5)) and np.array_equal(out[:, 1], np.arange(5))

    out = np.full((6, 1), 9.0, np.float32)
    _make_output_cb(lambda n: np.ones(3, np.float32))(out, 6, None, None)  # too short -> padded
    assert np.array_equal(out[:, 0], [1, 1, 1, 0, 0, 0])

    out = np.full((2, 4), 9.0, np.float32)
    _make_output_cb(lambda n: np.ones(10, np.float32))(out, 2, None, None)  # too long -> truncated
    assert np.array_equal(out, np.ones((2, 4)))


def test_output_cb_error_gives_silence_and_logs_once(caplog):
    def boom(_n):
        raise ValueError("render failed")

    cb = _make_output_cb(boom)
    out = np.full((4, 2), 9.0, np.float32)
    with caplog.at_level(logging.ERROR, logger="micmixer.devices"):
        for _ in range(3):
            cb(out, 4, None, None)  # must not raise
    assert not out.any()
    assert sum("output callback" in r.getMessage() for r in caplog.records) == 1


def test_input_cb_error_is_swallowed(caplog):
    def boom(_block):
        raise RuntimeError("push failed")

    cb = _make_input_cb(boom)
    with caplog.at_level(logging.ERROR, logger="micmixer.devices"):
        cb(np.zeros((4, 1), np.float32), 4, None, None)
        cb(np.zeros((4, 1), np.float32), 4, None, None)
    assert sum("input callback" in r.getMessage() for r in caplog.records) == 1


# ---- open fallback order ------------------------------------------------------------------
def test_open_attempts_order():
    assert open_attempts([2, 8], wasapi=True, device_rate=48000.0, engine_rate=48000) == [
        OpenAttempt(2, True), OpenAttempt(2, False), OpenAttempt(8, True), OpenAttempt(8, False)]
    # device default rate differs -> plain (no auto_convert) attempt skipped
    assert open_attempts([2, 8], wasapi=True, device_rate=44100.0, engine_rate=48000) == [
        OpenAttempt(2, True), OpenAttempt(8, True)]
    assert open_attempts([1, 2], wasapi=False, device_rate=44100.0, engine_rate=48000) == [
        OpenAttempt(1, False), OpenAttempt(2, False)]


class FakeSD:
    """Just enough of the sounddevice module for PortAudioBackend._open."""

    class PortAudioError(Exception):
        pass

    class default:
        hostapi = 0

    def __init__(self, fail_first: int, hostapi="Windows WASAPI", rate=48000.0):
        self.fail_first, self.hostapi_name, self.rate = fail_first, hostapi, rate
        self.created: list[dict] = []
        sd = self

        class FakeStream:
            def __init__(self, **kw):
                sd.created.append(kw)
                self.closed = False
                if len(sd.created) <= sd.fail_first:
                    raise sd.PortAudioError("Invalid device")

            def start(self):
                pass

            def close(self):
                self.closed = True

        self.OutputStream = FakeStream

    def WasapiSettings(self, auto_convert=False):
        return ("wasapi", auto_convert)

    def query_hostapis(self, idx=None):
        apis = [{"name": "MME", "default_output_device": 0}, {"name": self.hostapi_name, "default_output_device": 0}]
        return apis if idx is None else apis[idx]

    def query_devices(self, idx=None):
        dev = {"name": "CABLE Input (VB-Audio Virtual Cable)", "hostapi": 1, "max_output_channels": 8,
               "max_input_channels": 0, "default_samplerate": self.rate}
        return [dev] if idx is None else dev


@pytest.fixture
def fake_sd(monkeypatch):
    def install(**kw):
        sd = FakeSD(**kw)
        monkeypatch.setattr(devices, "_sd", lambda: sd)
        return sd
    return install


def test_open_output_falls_back_in_order(fake_sd):
    sd = fake_sd(fail_first=2)
    be = PortAudioBackend(AudioConfig(), hostapi_name="Windows WASAPI")
    be.open_output(AudioDevice("0", "CABLE Input", "output"), lambda n: np.zeros(n, np.float32))
    tried = [(kw["channels"], kw.get("extra_settings")) for kw in sd.created]
    assert tried == [(2, ("wasapi", True)), (2, None), (8, ("wasapi", True))]
    assert all(kw["blocksize"] == 0 and "latency" not in kw for kw in sd.created)


def test_open_output_raises_after_all_attempts(fake_sd):
    sd = fake_sd(fail_first=99, rate=44100.0)
    be = PortAudioBackend(AudioConfig(), hostapi_name="WASAPI")
    with pytest.raises(RuntimeError, match="Could not open device #0"):
        be.open_output(AudioDevice("0", "CABLE Input", "output"), lambda n: np.zeros(n, np.float32))
    assert len(sd.created) == 2  # auto_convert only (rate mismatch), for 2 and 8 channels


def test_hostapi_override_by_name(fake_sd):
    fake_sd(fail_first=0)
    assert PortAudioBackend(AudioConfig(), hostapi_name="mme").hostapi() == 0
    assert PortAudioBackend(AudioConfig(), hostapi_name="Nope").hostapi() == FakeSD.default.hostapi


# ---- [Output] sources -----------------------------------------------------------------------
def test_loopbacks_listed_without_soundcard(fake_sd, monkeypatch):
    fake_sd(fail_first=0)
    monkeypatch.setattr(devices.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "soundcard", None)  # importing it would raise
    loops = PortAudioBackend(AudioConfig(), hostapi_name="WASAPI").list_loopbacks()
    assert [(d.kind, d.name) for d in loops] == [("loopback", "CABLE Input (VB-Audio Virtual Cable)")]
    assert loops[0].id.startswith(devices.LOOPBACK_PREFIX)
    hidden = PortAudioBackend(AudioConfig(), hide=["CABLE Input"], hostapi_name="WASAPI").list_loopbacks()
    assert hidden == []
    assert PortAudioBackend(AudioConfig(loopback_sources=False), hostapi_name="WASAPI").list_loopbacks() == []


def test_match_loopback():
    from micmixer.loopback_worker import match_loopback

    class M:
        def __init__(self, name, loop):
            self.name, self.isloopback = name, loop
    mics = [M("Speakers (BlackShark V3 XBOX - Game)", False), M("Speakers (BlackShark V3 XBOX - Game)", True),
            M("Headphones (Other)", True)]
    assert match_loopback(mics, "Speakers (BlackShark V3 XBOX - Game)") is mics[1]
    assert match_loopback(mics, "Speakers (BlackShark V3 XBOX - ") is mics[1]  # MME truncation
    with pytest.raises(RuntimeError):
        match_loopback(mics, "Nope")


# ---- crash log ----------------------------------------------------------------------------
def test_find_crash_section():
    import main
    log = "a\nb\nc\nINFO opening virtual mic feed\nWindows fatal exception: access violation\n\nThread 0x1\n"
    section = main.find_crash_section(log)
    assert section is not None and section.startswith("b\nc\nINFO opening")
    assert "access violation" in section and "Thread 0x1" in section
    assert main.find_crash_section("all fine\nExited.") is None
    assert "Fatal Python error: Segmentation fault" in main.find_crash_section(
        "x\nFatal Python error: Segmentation fault\n")


def test_worker_never_queries_device_channels():
    """soundcard's `mic.channels` crashed natively on a 16ch cable: the worker passes channels itself."""
    import io
    import types
    import numpy as np
    from micmixer.loopback_worker import LOOPBACK_CHANNELS, READY_MAGIC, capture_soundcard

    got: dict = {}

    class Out(io.BytesIO):
        def write(self, b):
            if self.tell() > 4 * 64 * 3:
                raise BrokenPipeError  # parent went away after 3 blocks
            return super().write(b)

    class Rec:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def record(self, numframes):
            return np.full((numframes, LOOPBACK_CHANNELS), 0.5, dtype=np.float32)

    class Mic:
        name, isloopback = "CABLE-A In 16ch (VB-Audio Virtual Cable A)", True

        @property
        def channels(self):
            raise AssertionError("mic.channels must not be read")

        def recorder(self, samplerate, channels=None, blocksize=None):
            if channels is None:
                _ = self.channels  # what soundcard does internally
            got["channels"] = channels
            return Rec()

    sc = types.SimpleNamespace(all_microphones=lambda include_loopback=False: [Mic()])
    out = Out()
    capture_soundcard(sc, Mic.name, 48000, 64, out, log=lambda m: None)  # returns on BrokenPipe
    data = out.getvalue()
    assert got["channels"] == LOOPBACK_CHANNELS and data.startswith(READY_MAGIC)
    assert np.allclose(np.frombuffer(data[4:4 + 64 * 4], dtype=np.float32), 0.5)


_FAKE_WORKER = (
    "import sys, struct, time\n"
    "out = sys.stdout.buffer\n"
    "print('fake worker up', file=sys.stderr, flush=True)\n"
    "out.write(b'MMLB'); out.flush()\n"
    "for _ in range({blocks}):\n"
    "    out.write(struct.pack('<{bs}f', *([0.25] * {bs}))); out.flush(); time.sleep(0.005)\n"
    "{end}\n"
)


def _fake_stream(blocks: int, end: str, received: list):
    from micmixer.config import AudioConfig
    from micmixer.devices import LoopbackStream
    audio = AudioConfig(blocksize=32)
    code = _FAKE_WORKER.format(blocks=blocks, bs=32, end=end)
    return LoopbackStream("Fake (Out)", audio, received.append, command=[sys.executable, "-c", code])


def test_loopback_process_streams_audio():
    import time
    received: list = []
    stream = _fake_stream(5, "time.sleep(30)", received).start()
    deadline = time.time() + 5
    while len(received) < 5 and time.time() < deadline:
        time.sleep(0.01)
    stream.close()
    assert len(received) == 5 and all(b.shape == (32,) and abs(b[0] - 0.25) < 1e-6 for b in received)
    assert stream._proc.poll() is not None  # child terminated on close


def test_loopback_process_crash_does_not_kill_app(caplog):
    """A native crash of the capture process (like 0xc0000374) only ends that source."""
    import time
    received: list = []
    stream = _fake_stream(2, "import os; os._exit(0xC0000374 & 0xFF)", received).start()
    deadline = time.time() + 5
    while stream._proc.poll() is None and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    assert len(received) == 2
    assert any("stopped (process exit code" in r.message for r in caplog.records)
    stream.close()


def test_loopback_process_start_error_is_reported():
    from micmixer.config import AudioConfig
    from micmixer.devices import LoopbackStream
    code = "import sys; print('ERROR: No loopback device', file=sys.stderr, flush=True); sys.exit(1)"
    stream = LoopbackStream("X", AudioConfig(), lambda b: None, command=[sys.executable, "-c", code])
    with pytest.raises(RuntimeError, match="No loopback device"):
        stream.start()


def test_worker_module_runs_without_args():
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "micmixer.loopback_worker"], cwd=root, capture_output=True)
    assert r.returncode == 2 and b"usage" in r.stderr


def test_cable_loopback_records_other_end():
    from micmixer.devices import AudioDevice, cable_capture_for
    inputs = [AudioDevice("3", "Microphone (BlackShark V3 XBOX)", "input"),
              AudioDevice("7", "CABLE-A Output (VB-Audio Virtual Cable A)", "input"),
              AudioDevice("8", "CABLE-B Output (VB-Audio Virtual Cable B)", "input")]
    assert cable_capture_for("CABLE-A Input (VB-Audio Virtual Cable A)", inputs).id == "7"
    assert cable_capture_for("CABLE-A In 16ch (VB-Audio Virtual Cable A)", inputs).id == "7"
    assert cable_capture_for("CABLE-B Input (VB-Audio Virtual Cable B)", inputs).id == "8"
    assert cable_capture_for("Speakers (BlackShark V3 XBOX - Game)", inputs) is None
    assert cable_capture_for("CABLE-C Input (VB-Audio Virtual Cable C)", inputs) is None


def test_open_loopback_of_cable_uses_portaudio(monkeypatch):
    import types
    sd = types.SimpleNamespace(InputStream=object, query_devices=lambda idx: {"max_input_channels": 2})
    monkeypatch.setattr(devices, "_sd", lambda: sd)
    from micmixer.config import AudioConfig
    from micmixer.devices import AudioDevice, PortAudioBackend
    backend = PortAudioBackend(AudioConfig(), hostapi_name="WASAPI")
    cable_out = AudioDevice("7", "CABLE-A Output (VB-Audio Virtual Cable A)", "input")
    monkeypatch.setattr(backend, "list_inputs", lambda: [cable_out])
    opened = []
    monkeypatch.setattr(backend, "_open", lambda cls, idx, cb, ch: opened.append(idx) or "stream")
    monkeypatch.setattr(devices, "LoopbackStream", None)  # must not be used
    dev = AudioDevice("loopback:CABLE-A Input (VB-Audio Virtual Cable A)",
                      "CABLE-A Input (VB-Audio Virtual Cable A)", "loopback")
    assert backend.open_input(dev, lambda b: None) == "stream" and opened == [7]


class _PipeOut:
    """Collects bytes; raises BrokenPipe after `limit` bytes like a closed parent pipe."""

    def __init__(self, limit: int) -> None:
        self.data, self.limit = bytearray(), limit

    def write(self, b):
        if len(self.data) > self.limit:
            raise BrokenPipeError
        self.data += b

    def flush(self):
        pass


def test_pyaudiowpatch_capture_16ch_44k():
    """16-channel device at 44.1 kHz with stereo content -> mono 48 kHz at full level."""
    import types
    from micmixer.loopback_worker import READY_MAGIC, capture_pyaudiowpatch
    opened: dict = {}

    class Stream:
        def read(self, n, exception_on_overflow=True):
            block = np.zeros((n, 16), dtype=np.float32)
            block[:, :2] = 0.5  # only L/R carry sound
            return block.tobytes()

        def close(self):
            opened["closed"] = True

    class PA:
        def get_loopback_device_info_generator(self):
            yield {"name": "Speakers (BlackShark V3 XBOX - Game) [Loopback]", "index": 40,
                   "defaultSampleRate": 48000.0, "maxInputChannels": 2}
            yield {"name": "CABLE-A In 16ch (VB-Audio Virtual Cable A) [Loopback]", "index": 41,
                   "defaultSampleRate": 44100.0, "maxInputChannels": 16}

        def open(self, **kw):
            opened.update(kw)
            return Stream()

        def terminate(self):
            opened["terminated"] = True

    pyaudio = types.SimpleNamespace(PyAudio=PA, paFloat32=1)
    out = _PipeOut(48000 * 4)
    capture_pyaudiowpatch(pyaudio, "CABLE-A In 16ch (VB-Audio Virtual Cable A)", 48000, 480, out, log=lambda m: None)
    assert opened["input_device_index"] == 41 and opened["channels"] == 16 and opened["rate"] == 44100
    assert opened["closed"] and opened["terminated"]
    data = bytes(out.data)
    assert data.startswith(READY_MAGIC)
    mono = np.frombuffer(data[4:], dtype=np.float32)
    assert np.allclose(mono, 0.5)  # not divided by 16


def test_resampler_is_continuous_and_rate_correct():
    from micmixer.loopback_worker import LinearResampler
    src, dst = 44100, 48000
    t = np.arange(src) / src
    sine = np.sin(2 * np.pi * 440 * t).astype(np.float32)
    r = LinearResampler(src, dst)
    out = np.concatenate([r.process(sine[i:i + 441]) for i in range(0, src, 441)])
    assert abs(len(out) - dst) <= 2
    expected = np.sin(2 * np.pi * 440 * np.arange(len(out)) / dst)
    assert np.max(np.abs(out - expected)) < 0.01  # no clicks at block edges
    assert np.array_equal(LinearResampler(48000, 48000).process(sine[:10]), sine[:10])


def test_downmix_ignores_silent_channels():
    from micmixer.loopback_worker import downmix
    block = np.zeros((4, 8), dtype=np.float32)
    assert np.all(downmix(block) == 0)
    block[:, 0], block[:, 1] = 0.2, 0.4
    assert np.allclose(downmix(block), 0.3)


def test_failure_reason_picks_useful_line():
    from micmixer.devices import _failure_reason
    crash = ["capturing 'X'", "Windows fatal exception: code 0xc0000374", "", '  File "<frozen runpy>", line 203']
    assert "crashed" in _failure_reason(crash) and "PyAudioWPatch" in _failure_reason(crash)
    assert _failure_reason(["x", "ERROR: No loopback device"]) == "No loopback device"
    assert _failure_reason([]) == "no answer from capture process"


def test_cable_capture_lenient_names():
    from micmixer.devices import AudioDevice, cable_capture_for
    inputs = [AudioDevice("5", "CABLE-A Output (VB-Audio Cable A)", "input"),
              AudioDevice("6", "CABLE-B Output (VB-Audio Virtual C", "input")]  # MME cut
    assert cable_capture_for("CABLE-A Input (VB-Audio Cable A)", inputs).id == "5"
    assert cable_capture_for("CABLE-B In 16ch (VB-Audio Virtual Cable B)", inputs).id == "6"
    assert cable_capture_for("CABLE Input (VB-Audio Virtual Cable)", inputs) is None
