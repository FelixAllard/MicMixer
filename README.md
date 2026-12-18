# Mic Mixer

A small Python + tkinter app that merges several microphones **and/or audio outputs** into **one virtual microphone**.

- Add as many sources as you like. A source can be a **[Mic]** or an **[Output]**. An [Output] is whatever is playing on that speaker or headset, for example game or music audio.
- Each source has its own **gain** (0–300%), **Mute** and **level meter**.
- **Listen**: hear any single source in your headphones. It works even if that source is muted in the mix.
- **Master** volume for the virtual mic, plus a separate **Monitor volume** for your headphones.
- The virtual mic **appears when the app starts and disappears when it closes** (window ✕, Ctrl+C, SIGTERM).

```
 Mic A ───────┐  gain/mute                         ┌─► Virtual mic ("MicMixer Virtual Mic") ─► Discord / OBS / Zoom
 Mic B ───────┼──────────────► mix × master ───────┘
 Speakers ────┘   ([Output] = what you hear)
              └─ (Listen on) ► monitor × volume ───────► headphones / speakers
```

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

Then, in Discord, OBS or any other app, pick **"MicMixer Virtual Mic"** as the microphone. On macOS, pick "BlackHole 2ch" instead.

Options: `python main.py --help` (`--name "My Mic"`, `--samplerate`, `--blocksize`, `--buffer-ms`, `-v`).

## Platform setup

### Windows (main target)
Windows only lets a signed driver create a microphone; a Python script can't. Mic Mixer therefore
uses the free **VB-CABLE** driver and **controls it**. You install the driver once, and from then on Mic Mixer handles it:

| Event | What happens |
|---|---|
| App starts | VB-CABLE is **enabled**, and its mic is renamed **"MicMixer Virtual Mic"** |
| App running | Your mix is played into it, so other apps hear it as a normal microphone |
| App closes | The name is restored and VB-CABLE is **disabled**, so the mic **disappears** from Discord/OBS/Windows settings |

One-time setup:
1. Download VB-CABLE from https://vb-audio.com/Cable/ and unzip it. The app also shows a button that opens this page if the cable is missing.
2. Right-click `VBCABLE_Setup_x64.exe`, choose **Run as administrator**, click **Install**, then **reboot**.
3. Run `python main.py`, or double-click **`run_windows.bat`**. The first time, it sets up a local `.venv` and installs the requirements.

Mic Mixer can't install VB-CABLE for you, because VB-CABLE's licence forbids bundling it into another program's installer.

Good to know:
- Enabling and disabling uses the same Windows call as *Sound settings → Disable*. If Windows refuses it on your account, the app offers to restart itself **as administrator**.
- If renaming isn't allowed, the mic still works. It just shows up as "CABLE Output (VB-Audio Virtual Cable)".
- If the app is force-killed (Task Manager), the virtual mic stays visible until the next time Mic Mixer starts and closes normally.
- VB-CABLE is reserved for Mic Mixer: it is disabled every time the app closes. To stop this, set `windows_hide_on_exit = False` in `micmixer/config.py`.
- **[Output] sources** use WASAPI loopback through **PyAudioWPatch** (`pip install PyAudioWPatch`, included in requirements.txt). Each one runs in its own small capture process (`micmixer/loopback_worker.py`), so a crash only silences that source and the app keeps running. `soundcard` is used only as a fallback when PyAudioWPatch is missing; it crashed (0xc0000374) on Python 3.13. An [Output] that is a virtual cable's playback side (e.g. *CABLE-A Input*) skips loopback entirely when possible: the app records the cable's other end (*CABLE-A Output*) instead.
- Audio uses WASAPI with Windows doing the sample-rate conversion. Use `--hostapi NAME` (or `windows_hostapi` in the config) to pick another host API.

#### Bringing one app (e.g. Spotify) into the mix
Mic Mixer uses VB-CABLE for its own virtual mic, so the app hides that cable from its lists. If Spotify played into CABLE Input and Mic Mixer recorded CABLE Output, the mix would go back into itself and create a growing echo.

There are two ways to add a single app:
1. **No install needed:** in Windows, open Settings → System → Sound → Volume mixer, then set Spotify's **Output device** to an output you don't otherwise use. A headset's second endpoint works well (e.g. the *Chat* one). Then in Mic Mixer, add **[Output] that device** as a source.
2. **Second cable:** install another VB-Audio cable, such as *VB-CABLE A+B* or *Hi-Fi Cable* from vb-audio.com. Set Spotify's output to **CABLE-A Input**, then add **[Mic] CABLE-A Output** in Mic Mixer. Mic Mixer shows these cables and never turns them off or renames them.

**A device doesn't show up?** Run `python main.py --list-devices`. It lists every Windows audio endpoint with its state (active / DISABLED / not present) and every device the app can open, and for each one says how Mic Mixer shows it or why it is hidden. Newly installed cables only appear after a reboot. Disabled ones need enabling first: `mmsys.cpl` → right-click → Show Disabled Devices → Enable.

#### Windows troubleshooting: the virtual mic is silent
The **"Sent to the virtual mic"** row shows what the app is actually sending:
- **The meter** moves when your unmuted sources produce sound. If it stays flat, the problem is on the source side: the source is muted, or its gain or Master is at 0 %.
- **The status** shows "sending to CABLE Input…" while it works. "STALLED" means Windows stopped taking audio from the app; restart with `--hostapi "Windows DirectSound"`.
- **The Test button** plays a 2-second 440 Hz tone into the virtual mic, records the virtual mic the way Discord or OBS would, and tells you whether the tone arrived.
  - **If it says OK:** pick "MicMixer Virtual Mic" as the microphone in the other app.
  - **If the tone was sent but not heard:** open Windows Sound settings → Recording → the virtual mic → Properties. Check that it is not muted and not at 0 % on the Levels tab, and that VB-CABLE's input and output use the same format on the Advanced tab.

#### Windows troubleshooting: the app closes without an error
The window now opens **before** any audio output is started, and every stream open is logged
(`attempt 1/4 … OK` / `failed`). If Python itself crashes inside the audio driver, the native
traceback goes to `micmixer.log`. The next start prints it in the console and saves a copy as
`micmixer-crash.log`.

Run these one at a time to narrow down which part crashes:

```bat
python main.py --no-loopback                  :: no [Output] sources (no capture process is started)
python main.py --no-monitor --no-mix-output   :: window only, no audio outputs
python main.py --no-monitor                   :: only the virtual mic feed (CABLE Input)
python main.py --no-mix-output                :: only the headphone monitor
python main.py --hostapi "Windows DirectSound"
python main.py --hostapi MME
```

`--hostapi` also accepts part of a name, e.g. `--hostapi wasapi`. If unsure, run `python -m sounddevice` to see the available host APIs.
When reporting a problem, **send `micmixer.log`** (and `micmixer-crash.log` if there is one).
These files are in the same folder as `main.py`.

### Linux (PulseAudio or PipeWire)
```bash
# Debian/Ubuntu
sudo apt install python3-tk libportaudio2 pulseaudio-utils   # pactl
# plus the ALSA→Pulse bridge (usually preinstalled): libasound2-plugins  or  pipewire-alsa
```

How it works: on start, the app runs `pactl load-module module-null-sink` to create a mix bus, and `module-remap-source` to turn that bus into a real microphone. On exit it unloads both.
[Output] sources are the sinks' `.monitor` sources. If the app is killed with `kill -9`, the modules are cleaned up on the next start.

### macOS: needs a virtual cable
1. `brew install blackhole-2ch` (or download it from https://existential.audio/blackhole/).
2. Run the app. It selects **BlackHole** as the *Mix output* automatically.
3. Choose **"BlackHole 2ch"** as the microphone in other apps. [Output] sources aren't available on macOS.

## Project layout

```
main.py                 entry point, picks a backend, lifecycle and signal cleanup
micmixer/config.py      dataclass config (sample rate, buffer size, names, Windows options, UI limits)
micmixer/dsp.py         RingBuffer, mix(), peak(): pure numpy, unit tested
micmixer/engine.py      MixerEngine + MicChannel (gain/mute/listen/level)
micmixer/devices.py     DeviceBackend: PulseBackend (Linux) / PortAudioBackend (Win/macOS), LoopbackStream
micmixer/virtual_mic.py VirtualMic: PulseVirtualMic / WindowsCableVirtualMic / ExternalCableVirtualMic
micmixer/win_audio.py   Windows Core Audio via comtypes: list endpoints, enable/disable, rename
micmixer/pactl.py       small wrapper around `pactl`
micmixer/gui.py         tkinter UI
tests/                  pytest suite (Windows logic is tested with a fake Core Audio API)
```

To add a backend (for example JACK), subclass `DeviceBackend` and `VirtualMic` and choose it in `main.build()`.

## Tests

```bash
pip install pytest && python -m pytest -q
```

## Notes
- All mics are mixed in mono at 48 kHz (`--samplerate` changes this). On Windows/macOS, a device that can't run at that rate will show an error; try `--samplerate 44100`.
- Latency per mic is limited by `buffer_ms` (default 120 ms). If audio is too old, it is dropped so the delay doesn't grow.
- Mixed audio above 0 dBFS is hard-clipped. Lower the gain if the meter turns red.
