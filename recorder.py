"""
notula.recorder — real-time capture with per-source level metering and mute.

Recording is done in-process with sounddevice (PortAudio) rather than handing a
device to ffmpeg, so the app can (a) show a live level meter per source and
(b) mute a source on the fly. Each source captures 16 kHz mono float32 and is
written to its own WAV via the stdlib `wave` module; on stop, multiple sources
are mixed down to a single `audio.flac` with ffmpeg's amix.

Two source kinds:
  * "mic"     — a normal input device (your microphone), captured here
  * "system"  — computer audio, captured by the platform backend in sysaudio.py
                (ScreenCaptureKit on macOS, WASAPI loopback on Windows). No
                loopback driver is involved on either platform.

A microphone doesn't always give us the 16 kHz mono we want: CoreAudio will
resample to anything, but WASAPI shared mode is pinned to whatever the endpoint
is configured for. So a source that can't be opened at 16 kHz is opened at its
own rate and converted on the way in (see dsp.py).

Nor does it stay put. Devices come and go during a meeting, and a source follows
them: see track.py for how a recording survives that, and `Source` below for how
the next microphone is chosen.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

import coreaudio_mac
import dsp
import osutil
import toolpaths

# Must run before sounddevice is imported: it resolves its PortAudio DLL at
# import time, and on Windows-on-ARM it picks a name its own wheel doesn't ship.
osutil.ensure_portaudio()

import sounddevice as sd            # noqa: E402  (see above)

from track import SR, Timeline, Track    # noqa: E402
BLOCK = 1024
FFMPEG = toolpaths.FFMPEG

# Input devices that are really loopbacks / aggregates carrying system audio.
# They're excluded from microphone auto-selection: picking "Stereo Mix" as the
# mic records the meeting's own output back into itself.
_LOOPBACK_HINTS = ("blackhole", "loopback", "aggregate", "soundflower",
                   "vb-cable", "vb cable", "ishowu", "multi-output", "existential",
                   "ladiocast", "groundcontrol",
                   # what meeting apps install to share sound; no one speaks into it
                   "microsoft teams audio", "zoomaudio",
                   # Windows
                   "stereo mix", "what u hear", "wave out", "voicemeeter",
                   "cable output", "virtual audio")


# ---- device discovery --------------------------------------------------------

def _is_loopback(name: str) -> bool:
    n = name.lower()
    return any(h in n for h in _LOOPBACK_HINTS)


def _with_keys(devices: list[dict]) -> list[dict]:
    """Give each device a `key` that still means the same device tomorrow.

    PortAudio's index doesn't: it is a position in a list that shifts whenever
    something is plugged in, so a saved "0" was the AirPods one day and an iPhone
    the next. The name does. Windows lists one microphone once per audio API, so
    there the API is part of it; two identical microphones get a "#2".
    """
    seen: dict[str, int] = {}
    for d in devices:
        api = d.get("api") or ""
        key = d["name"] if api in ("", "Core Audio") else f"{api}|{d['name']}"
        seen[key] = seen.get(key, 0) + 1
        d["key"] = key if seen[key] == 1 else f"{key}#{seen[key]}"
        d["loopback"] = _is_loopback(d["name"])
    return devices


def _portaudio_inputs() -> list[dict]:
    """Input devices as PortAudio knows them, i.e. as of the last rescan()."""
    try:
        devices = list(sd.query_devices())
        apis = [a["name"] for a in sd.query_hostapis()]
        default = sd.default.device[0]
    except Exception:
        return []
    return _with_keys([
        {"index": i, "name": d["name"], "channels": d["max_input_channels"],
         "api": apis[d["hostapi"]] if d.get("hostapi", -1) < len(apis) else "",
         "default": i == default}
        for i, d in enumerate(devices) if d.get("max_input_channels", 0) > 0])


def list_input_devices(refresh: bool = False) -> list[dict]:
    """Every input-capable device: [{key, name, channels, default, loopback}].

    Current as of now on macOS. Elsewhere it's PortAudio's own list, which only
    `refresh` brings up to date (and only while nothing is recording)."""
    live = coreaudio_mac.inputs()
    if live is not None:
        return _with_keys(live)
    if refresh:
        with _portaudio():
            _rescan()
    return _portaudio_inputs()


# True when list_input_devices() notices changes by itself, so it can be polled
LIVE_LIST = coreaudio_mac.AVAILABLE


def mic_choices(devices: list[dict], want: str | None) -> list[dict]:
    """The microphones worth trying, best first: the one the user picked, the
    system default, then anything else that is really a microphone (the computer's
    own before a phone's, which has to be woken over the air to answer)."""
    def rank(d):
        return (d["key"] != want if want else 0, not d.get("default"),
                "iphone" in d["name"].lower() or "ipad" in d["name"].lower())
    return sorted((d for d in devices
                   if not d["loopback"] or d.get("default") or d["key"] == want),
                  key=rank)


def pick_mic(devices: list[dict], want: str | None) -> dict | None:
    return next(iter(mic_choices(devices, want)), None)


# ---- PortAudio's global state --------------------------------------------------
#
# Its device list belongs to the whole process and can only be renewed by shutting
# PortAudio down, which closes every stream there is. So everything that touches
# it goes through one lock, and it is renewed only while no stream is open.

_pa_lock = threading.Lock()
_pa_open = 0            # streams open right now
_pa_stuck = False       # a stream refused to close; shutting down would hang on it


class _portaudio:
    """The lock, but not forever: if the audio system hangs in one call, the next
    recording should fail with a message instead of hanging too."""

    def __enter__(self):
        if not _pa_lock.acquire(timeout=10):
            raise RuntimeError("the audio system isn't responding — quit Notula "
                               "and open it again")

    def __exit__(self, *exc):
        _pa_lock.release()


def _rescan() -> None:
    """Make PortAudio look at the hardware again. Call with the lock held."""
    if _pa_open or _pa_stuck:
        return
    try:
        sd._terminate()
    finally:
        sd._initialize()


# ---- the microphone --------------------------------------------------------------

class Source(Track):
    """The microphone track, on whichever microphone is best right now.

    `want` is the key of the device the user picked, or None to follow the system
    default. If it isn't there the default stands in, and when it comes back — the
    AirPods are out of their case again — the track moves back to it.
    """

    CHECK_S = 1.0           # how often to look for a better device
    SETTLE_S = 1.0          # it has to stay the better one this long (Bluetooth
                            # devices come and go a few times while connecting)
    AVOID_S = (10.0, 20.0, 40.0, 60.0)     # leave a device that failed alone for

    def __init__(self, kind: str, want: str | None, wav_path: str, write: bool = True):
        super().__init__(wav_path, write)
        self.kind = kind
        self.want = want
        self._stream = None
        self._convert = None    # set when the device can't give us 16 kHz mono
        self._current = None    # the device in use
        self._tried = None      # its key, kept after it's closed
        self._avoid: dict[str, tuple[float, int]] = {}      # key -> (until, times)
        self._checked = 0.0
        self._better = None     # (key, since) of a device we may move to

    def choose(self, want: str | None) -> None:
        """The user picked another microphone; a running recording moves to it."""
        self.want = want
        self._avoid.clear()

    def _shun(self, key: str, now: float) -> None:
        times = self._avoid.get(key, (0.0, 0))[1]
        wait = self.AVOID_S[min(times, len(self.AVOID_S) - 1)]
        self._avoid[key] = (now + wait, times + 1)

    def _shunned(self, key: str, now: float) -> bool:
        return self._avoid.get(key, (0.0, 0))[0] > now

    # ---- the connection (keeper thread; see track.py) ----

    def _connect(self, token) -> None:
        global _pa_open
        with _portaudio():
            _rescan()
            now = self.timeline.clock()
            # a device that just failed goes to the back of the queue, not out of
            # it: it may be the only one there is
            choices = sorted(mic_choices(_portaudio_inputs(), self.want),
                             key=lambda d: self._shunned(d["key"], now))
            if not choices:
                raise RuntimeError("no microphone found")
            first = None
            for dev in choices:
                try:
                    self._stream = self._open_stream(dev["index"], token)
                except Exception as e:
                    first = first or e      # the one for the device they wanted
                    self._shun(dev["key"], now)
                    continue
                _pa_open += 1
                self._current, self._better = dev, None
                self._tried = dev["key"]
                self.device = dev["name"]
                return
            raise first

    def _open_stream(self, index: int, token):
        """Open the device, preferring 16 kHz mono and falling back if refused.

        PortAudio over CoreAudio converts to whatever you ask for, so on macOS
        the first attempt always wins and nothing else here ever runs. WASAPI
        shared mode does not: it hands over the endpoint's own format or fails,
        and some endpoints won't do mono either. Each stream's callback carries
        the converter for what that attempt asked for.
        """
        try:
            info = sd.query_devices(index)
        except Exception:
            info = {}
        dev_sr = int(info.get("default_samplerate") or 0) or 48000
        dev_ch = max(1, int(info.get("max_input_channels") or 1))

        attempts = [(SR, 1)]
        if dev_sr != SR:
            attempts.append((dev_sr, 1))
        if dev_ch > 1:
            attempts.append((dev_sr, dev_ch))

        last = None
        for rate, ch in attempts:
            convert = dsp.make_converter(rate, ch, SR)

            # None is the common case (a device opened at 16 kHz mono) and costs
            # nothing; otherwise this downmixes and resamples each block
            def callback(indata, n, t, status, convert=convert):
                self._deliver(indata[:, 0] if convert is None else convert(indata),
                              token)

            stream = None
            try:
                stream = sd.InputStream(device=index, samplerate=rate, channels=ch,
                                        dtype="float32", blocksize=BLOCK,
                                        callback=callback)
                self._convert = convert
                stream.start()
                return stream
            except Exception as e:
                last = e
                self._convert = None
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        raise last if last is not None else RuntimeError("could not open input device")

    def _disconnect(self) -> None:
        global _pa_open, _pa_stuck
        stream, self._stream = self._stream, None
        convert, self._convert = self._convert, None
        self._current = None
        if stream is None:
            return

        def close():
            try:
                stream.stop()
            except Exception as e:
                self.error = str(e)
            try:
                stream.close()
            except Exception as e:
                self.error = str(e)

        with _portaudio():
            # On a thread of its own: closing goes through the driver of a device
            # that may have just disappeared, and nothing promises it returns.
            t = threading.Thread(target=close, daemon=True)
            t.start()
            t.join(timeout=4)
            if t.is_alive():
                _pa_stuck = True
            else:
                _pa_open -= 1
        # the resampler still holds the last few samples; the track should be as
        # long as the capture was
        if convert is not None:
            self._deliver(convert.flush(), self._token)

    def _link_dead(self) -> bool:
        try:
            return self._stream is not None and not self._stream.active
        except Exception:
            return True

    def _failed(self, now: float) -> None:
        if self._tried:
            self._shun(self._tried, now)

    def _reroute(self, now: float) -> str | None:
        """Is there a better microphone than the one that's working?"""
        cur = self._current
        if cur is None or now - self._checked < self.CHECK_S:
            return None
        self._checked = now
        if LIVE_LIST:
            devices = list_input_devices()
        elif self.want and self.want != cur["key"]:
            devices = _portaudio_inputs()       # as of when this stream opened
        else:
            return None
        best = pick_mic([d for d in devices if not self._shunned(d["key"], now)
                         or d["key"] == cur["key"]], self.want)
        if best is None or best["key"] == cur["key"]:
            self._better = None
            return None
        if self._better is None or self._better[0] != best["key"]:
            self._better = (best["key"], now)
            return None
        return ("a better microphone is available"
                if now - self._better[1] >= self.SETTLE_S else None)


# ---- the recording engine (one or more sources) ------------------------------

class RecordingEngine:
    def __init__(self, specs: list[dict], folder: str, write: bool = True,
                 on_event=None):
        """specs: a list of sources, order preserved. Each is either
        {'kind':'mic','device':key} (a device key, or None for the system default)
        or {'kind':'system','system':True} (computer audio via the platform backend).
        write=False is monitor mode: live levels only, nothing written to disk.
        on_event(source, what) is called from a worker thread when a source loses
        its device ("lost"), has one again ("back") or won't ("gone")."""
        self.folder = folder
        self.timeline = Timeline()      # one for all sources: it keeps them in step
        self.sources = []
        for s in specs:
            wav = os.path.join(folder, f"src_{s['kind']}.wav")
            if s.get("system") or s.get("sck"):     # 'sck' kept for older callers
                import sysaudio
                self.sources.append(sysaudio.SystemAudioSource(wav, write=write))
            else:
                self.sources.append(Source(s["kind"], s.get("device"), wav, write=write))
        for src in self._tracks():
            src.timeline = self.timeline
            src.on_event = on_event
        self._started = False
        self._stoplock = threading.Lock()
        self._final = None
        self.error = None

    def _tracks(self) -> list[Track]:
        """The sources that look after their own connection. The WASAPI loopback
        source doesn't: it fills its own gaps and isn't reconnected."""
        return [s for s in self.sources if isinstance(s, Track)]

    def start(self):
        """Start every source. Devices open in the background: use
        wait_until_started() to learn whether audio is flowing."""
        try:
            for src in self.sources:
                src.start()
            self._started = True
        except Exception as e:
            self.error = str(e)
            self.stop_streams()
            raise

    def _heard(self) -> bool:
        return any(getattr(src, "heard", False) or src.frames > 0
                   for src in self.sources)

    def wait_until_started(self, timeout: float = 12.0) -> bool:
        """True once any source delivers audio. The default leaves time for a
        microphone that never answers, and then for the next one to be tried."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self._heard():
            time.sleep(0.05)
        return self._heard()

    @property
    def failure(self) -> str:
        """What went wrong, from the first source that has something to say."""
        return next((str(s.error) for s in self.sources if s.error), "")

    @property
    def mic_name(self) -> str:
        return next((s.device for s in self._tracks() if s.kind == "mic"), "")

    def without_audio(self) -> list[str]:
        """Kinds of the sources that have had no device for a noticeable while."""
        return [s.kind for s in self._tracks() if s.down_for > 1.0]

    def choose_mic(self, want: str | None) -> None:
        for src in self.sources:
            if isinstance(src, Source):
                src.choose(want)

    def suspend(self, wait: float = 0.0) -> None:
        """The machine is going to sleep: close every device, stop the clock."""
        self.timeline.hold("sleep")
        for src in self._tracks():
            src.hold()
        end = time.monotonic() + wait
        for src in self._tracks():
            src.wait_idle(max(0.0, end - time.monotonic()))

    def resume(self) -> None:
        self.timeline.release("sleep")
        for src in self._tracks():
            src.release()

    @property
    def running(self) -> bool:
        # Alive as long as ANY source is, and a source that lost its device is
        # still alive while it looks for another (see Track.active). Computer
        # audio without Screen Recording permission, or a microphone nobody plugs
        # back in, must not tear down the whole recording; only all of them does.
        if not self._started:
            return False
        return any(src.active for src in self.sources) if self.sources else False

    @property
    def elapsed(self) -> float:
        if not self.sources:
            return 0.0
        return max(src.frames for src in self.sources) / float(SR)

    def levels(self) -> dict:
        return {src.kind: {"level": round(src.level, 4), "muted": src.muted}
                for src in self.sources}

    def set_mute(self, kind: str, muted: bool):
        for src in self.sources:
            if src.kind == kind:
                src.muted = bool(muted)

    @property
    def paused(self) -> bool:
        return bool(self.sources) and all(src.paused for src in self.sources)

    def set_paused(self, paused: bool) -> None:
        """Pause/resume every source at once.

        Paused audio is dropped in the capture callback, so it never lands on
        disk — the recording holds only the time you were actually recording,
        and the elapsed clock (driven by frames written) freezes with it. The
        streams stay open: re-acquiring a mic or restarting a ScreenCaptureKit
        stream mid-meeting can fail (device seized, permission re-check), and a
        pause that can't resume is worse than one that keeps the device warm.
        """
        paused = bool(paused)
        if not paused:
            self.timeline.release("pause")
        for src in self.sources:
            src.paused = paused
        if paused:
            self.timeline.hold("pause")

    def relocate(self, new_folder: str) -> None:
        """Point the engine at a folder that was renamed underneath it.

        Renaming a directory moves its inode, so the capture threads keep
        writing through their already-open handles without noticing. Only the
        paths we resolve *later* — the per-source WAVs we mix at stop() and the
        final audio.flac — have to be rewritten to the new location.
        """
        self.folder = new_folder
        for src in self.sources:
            src.wav_path = os.path.join(new_folder, os.path.basename(src.wav_path))

    def set_tap(self, fn) -> None:
        """Route every written block to `fn(kind, block)` (or None to detach).
        Used by the live transcriber; safe to attach/detach mid-recording."""
        for src in self.sources:
            src.tap = fn

    def get_source(self, kind: str):
        for src in self.sources:
            if src.kind == kind:
                return src
        return None

    def stop_streams(self):
        for src in self._tracks():
            src.begin_stop()        # all at once, so the waits below overlap
        for src in self.sources:
            src.stop()
        self._started = False

    def stop(self) -> str:
        """Stop capture and produce the final mono 16 kHz recording: audio.flac,
        or audio.wav when ffmpeg can't run. Returns its path. The per-source
        WAVs stay; pipeline.compress_wav can shrink them afterwards.

        Quitting while a recording is being finished gets here a second time. That
        caller waits and gets the same file: two mixdowns would write over each
        other."""
        with self._stoplock:
            if self._final is None:
                self._final = self._finish()
            return self._final

    def _finish(self) -> str:
        self.stop_streams()
        final = os.path.join(self.folder, "audio.flac")
        # only mix sources that actually captured something
        wavs = [s.wav_path for s in self.sources
                if os.path.exists(s.wav_path) and s.frames > 0]
        if not wavs:
            wavs = [s.wav_path for s in self.sources if os.path.exists(s.wav_path)]
        if not wavs:
            return final
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
        for w in wavs:
            cmd += ["-i", w]
        if len(wavs) > 1:
            # mix multiple sources; amix keeps the longest, normalize=0 preserves level
            cmd += ["-filter_complex", f"amix=inputs={len(wavs)}:normalize=0:duration=longest"]
        cmd += ["-ar", str(SR), "-ac", "1", "-c:a", "flac", final]
        try:
            subprocess.run(cmd, check=True, capture_output=True,
                           **osutil.popen_kwargs(new_group=False))
        except (OSError, subprocess.CalledProcessError):
            # a half-written FLAC would be found ahead of the WAV
            if os.path.exists(final):
                os.remove(final)
            final = os.path.join(self.folder, "audio.wav")
            shutil.copyfile(wavs[0], final)   # fall back to the first source
        return final
