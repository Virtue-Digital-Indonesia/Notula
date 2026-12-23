"""
A recording that outlives its devices: AirPods that come and go, a lid that shuts,
a screen capture that dies. Everything here runs on a clock the test moves by hand
and on devices made of Python, so an hour of outages takes a moment, and no real
microphone or screen is ever opened.

    ./.venv/bin/python tests/test_capture.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time
import wave

TMP = pathlib.Path(tempfile.mkdtemp(prefix="notula-capture-"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import numpy as np                       # noqa: E402
import recorder, track                   # noqa: E402
from track import SR, Gone, Timeline, Track  # noqa: E402

try:
    sys.stdout.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

fail = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        fail.append(name)


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


BLOCK = 1024
STEP = BLOCK / SR


class FakeTrack(Track):
    """A source whose device the test plugs, unplugs and refuses."""
    kind = "mic"

    def __init__(self, name, timeline=None, clock=None, write=True):
        super().__init__(str(TMP / f"{name}.wav"), write)
        self.timeline = timeline or Timeline(clock)
        self.device = "A"
        self.plugged, self.refuse, self.dead = True, None, False
        self.opened, self.closed, self.events = 0, 0, []
        self.on_event = lambda src, what: self.events.append(what)
        self._keeper = threading.current_thread()      # the test does its work
        self._wav = wave.open(self.wav_path, "wb")
        self._wav.setnchannels(1); self._wav.setsampwidth(2); self._wav.setframerate(SR)

    def _connect(self, token):
        if self.refuse:
            raise self.refuse
        self.opened += 1

    def _disconnect(self):
        self.closed += 1

    def _link_dead(self):
        return self.dead

    def block(self, value=0.5):
        if self.plugged and self._token is not None:
            self._deliver(np.full(BLOCK, value, dtype="float32"), self._token)

    def drain(self):
        self._write_loop()              # returns once the queue is empty

    def seconds(self):
        self.drain()
        return self.frames / SR

    def samples(self):
        self.drain()
        self._wav.close()
        with wave.open(self.wav_path, "rb") as w:
            return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def run(clock, tracks, seconds):
    """Let time pass: audio every block, the keeper every quarter second."""
    end, nxt = clock.t + seconds, clock.t
    while clock.t < end - 1e-9:
        if clock.t >= nxt:
            for t in tracks:
                t._service()
                t.drain()
            nxt += track.POLL_S
        clock.t += STEP
        for t in tracks:
            t.block()


def near(a, b, tol=0.2):
    return abs(a - b) <= tol


# ---- the timeline ----------------------------------------------------------------

c = Clock()
tl = Timeline(c)
c.t += 5
check("the timeline waits for the first audio", tl.now() == 0.0)
tl.begin(); c.t += 10
tl.hold("pause"); c.t += 100; tl.hold("sleep"); c.t += 100; tl.release("pause"); c.t += 100
check("it stands still while anything holds it", tl.now() == 10.0, tl.now())
tl.release("sleep"); c.t += 5
check("...and goes on from there", tl.now() == 15.0, tl.now())

# ---- a microphone that goes away and comes back --------------------------------------

c = Clock(); tl = Timeline(c)
mic, system = FakeTrack("mic", tl), FakeTrack("system", tl)
both = [mic, system]
run(c, both, 10)
mic.plugged = False                      # callbacks just stop, no error: AirPods
run(c, both, 30)
check("a silent stream is noticed and closed", mic.closed >= 1 and mic.down_for > 20, mic.down_for)
check("the recording is still alive", mic.active)
check("the track keeps up while there is nothing to record", near(mic.seconds(), 40, 1.3), mic.seconds())
check("the user is told once", mic.events == ["lost"], mic.events)
mic.plugged = True
run(c, both, 20)
check("audio resumes when a device is back", mic.down_for == 0.0 and mic.events == ["lost", "back"], mic.events)
check("both tracks are as long as the meeting", near(mic.seconds(), 60) and near(system.seconds(), 60),
      (mic.seconds(), system.seconds()))
x = mic.samples()
check("the outage is silence, in its place",
      x[5 * SR] != 0 and not x[13 * SR:38 * SR].any() and x[55 * SR] != 0)
check("a stream is closed as often as it was opened, less the one in use", mic.opened == mic.closed + 1,
      (mic.opened, mic.closed))

# a short hiccup the stream recovers from by itself
c = Clock(); t = FakeTrack("hiccup", clock=c)
run(c, [t], 5); t.plugged = False; run(c, [t], 0.9); t.plugged = True; run(c, [t], 5)
check("a hiccup is filled without reconnecting", t.opened == 1 and near(t.seconds(), 10.9), t.seconds())

# drift: an audio clock 1% slow for an hour is not missing audio
c = Clock(); t = FakeTrack("drift", clock=c)
run(c, [t], 1)
for i in range(3000):
    c.t += STEP * 1.01; t.block()
    if i % 4 == 0:
        t._service(); t.drain()
check("clock drift never splices silence in", (t.samples()[SR:] != 0).all())

# a source that starts late lines up with the one that didn't
c = Clock(); tl = Timeline(c)
mic, system = FakeTrack("early", tl), FakeTrack("late", tl)
system.plugged = False
run(c, [mic, system], 3); system.plugged = True; run(c, [mic, system], 5)
check("a late source is lined up with the first", near(mic.seconds(), system.seconds(), 0.15),
      (mic.seconds(), system.seconds()))

# ---- pause and sleep -------------------------------------------------------------------

c = Clock(); tl = Timeline(c); t = FakeTrack("pause", tl)
run(c, [t], 10)
t.paused = True; tl.hold("pause")
run(c, [t], 5); t.plugged = False; run(c, [t], 60); t.plugged = True; run(c, [t], 5)
check("the device is reconnected during a pause", t.down_for == 0.0)
tl.release("pause"); t.paused = False
run(c, [t], 10)
check("losing it then adds nothing to the recording", near(t.seconds(), 20), t.seconds())

eng = recorder.RecordingEngine([], str(TMP))
c = Clock(); eng.timeline = Timeline(c)
mic, system = FakeTrack("lid1", eng.timeline), FakeTrack("lid2", eng.timeline)
eng.sources = both = [mic, system]
run(c, both, 10)
eng.suspend(); run(c, both, 0.5)
check("sleep closes every device", mic.closed == 1 and system.closed == 1 and mic._idle.is_set())
opened = mic.opened
run(c, both, 120)                         # macOS wakes in the dark now and then
check("...and they stay closed until someone is back", mic.opened == opened)
eng.resume(); run(c, both, 10)
check("waking carries on", mic.down_for == 0.0 and system.down_for == 0.0)
check("the time asleep isn't in the recording", near(mic.seconds(), 20, 0.4) and near(system.seconds(), 20, 0.4),
      (mic.seconds(), system.seconds()))
check("sleep isn't reported as a fault", mic.events == [] and system.events == [], mic.events + system.events)

# ---- devices that refuse -----------------------------------------------------------------

c = Clock(); t = FakeTrack("refuse", clock=c)
t.refuse = RuntimeError("Internal PortAudio error")
tries = []
real_connect = t._connect
t._connect = lambda token: (tries.append(c.t), real_connect(token))
run(c, [t], 60)
check("it keeps trying, but not in a frenzy", 10 <= len(tries) <= 20, len(tries))
check("the reason is kept", t.error == "Internal PortAudio error" and not t.heard, t.error)
run(c, [t], track.GIVE_UP_S)
check("after minutes of nothing it no longer counts as alive", t.down_for > track.GIVE_UP_S)
t.refuse = None; run(c, [t], 5)
check("...though it still takes a device that turns up", t.heard and t.down_for == 0.0)

c = Clock(); t = FakeTrack("gone", clock=c)
run(c, [t], 5); t._end(t._token, Gone("stopped from the menu bar")); run(c, [t], 60)
check("stopped by the user: not restarted", t.opened == 1 and t.closed == 1 and t.events == ["gone"], t.events)
t.hold(); run(c, [t], 1); t.release(); run(c, [t], 5)
check("...not after a night's sleep either", t.opened == 1)
c = Clock(); t = FakeTrack("lidgone", clock=c)
run(c, [t], 5); t._end(t._token, Gone("looks like the user")); run(c, [t], 1)
t.hold(); run(c, [t], 1); t.release(); run(c, [t], 5)
check("ended by the lid closing: tried again on waking", t.opened == 2 and t.down_for == 0.0)

# ---- nothing is left open ------------------------------------------------------------------

c = Clock(); t = FakeTrack("late", clock=c)
run(c, [t], 2)
old = t._token
t._drop()
before = t._q.qsize()
t._deliver(np.ones(BLOCK, dtype="float32"), old)
check("audio from a stream we let go of is refused", t._q.qsize() == before)


class SlowTrack(FakeTrack):
    """Opening takes a while, as it does with AirPods."""
    gate = None

    def _connect(self, token):
        self.gate.wait(5)
        super()._connect(token)


t = SlowTrack("slow", Timeline()); t.gate = threading.Event()
t.start()
time.sleep(0.05)
stops = [threading.Thread(target=t.stop) for _ in range(2)]
for s in stops:
    s.start()
time.sleep(0.05); t.gate.set()
for s in stops:
    s.join(5)
check("stopped while opening, from two threads: closed exactly once",
      t.opened == 1 and t.closed == 1 and not t._keeper.is_alive(), (t.opened, t.closed))

t = SlowTrack("stuck", Timeline()); t.gate = threading.Event()
real_join, t.start_ = threading.Thread.join, t.start
t.start(); time.sleep(0.05)
keeper = t._keeper
class Impatient:                          # as if the wait had run out
    def join(self, timeout=None): pass
    def is_alive(self): return True
t._keeper = Impatient()
t.stop()
check("a device stuck opening doesn't hold up the stop", t.opened == 0 and t._wav is None)
t.gate.set(); keeper.join(5)
check("...and is closed when it does open", t.opened == 1 and t.closed == 1, (t.opened, t.closed))

# ---- choosing a microphone -------------------------------------------------------------------


def devs(*names, default=0):
    return recorder._with_keys([{"name": n, "channels": 1, "default": i == default, "index": i,
                                 "api": "Core Audio"} for i, n in enumerate(names)])


PODS, BUILTIN, PHONE = "AirPods Pro", "MacBook Pro Microphone", "Someone's iPhone Microphone"
pick = lambda d, want=None: (recorder.pick_mic(d, want) or {}).get("name")
check("the picked microphone wins", pick(devs(PODS, BUILTIN), BUILTIN) == BUILTIN)
check("the default stands in while it's away", pick(devs(BUILTIN, PHONE), PODS) == BUILTIN)
check("next in line is the computer's own, not the phone's",
      [d["name"] for d in recorder.mic_choices(devs(PODS, PHONE, "BlackHole 2ch", BUILTIN), None)]
      == [PODS, BUILTIN, PHONE])
check("no microphone at all is an answer too", pick([]) is None)
two = recorder._with_keys([{"name": "USB", "api": "MME"}, {"name": "USB", "api": "Windows WASAPI"},
                           {"name": "USB", "api": "Windows WASAPI"}])
check("devices with one name still have a key each",
      [d["key"] for d in two] == ["MME|USB", "Windows WASAPI|USB", "Windows WASAPI|USB#2"], two)


class FakePortAudio:
    """sounddevice, with its habit of not noticing what was plugged in."""

    def __init__(self):
        self.real, self.seen, self.bad = [], [], set()
        self.live = []              # streams open now
        self.killed = 0             # streams closed by a re-initialise
        self.default = type("D", (), {"device": [0, 0]})()

    def _terminate(self):
        self.killed += len(self.live)

    def _initialize(self):
        self.seen = list(self.real)

    def query_hostapis(self):
        return [{"name": "Core Audio"}]

    def query_devices(self, i=None):
        d = [{"name": n, "max_input_channels": 1, "default_samplerate": 48000.0, "hostapi": 0}
             for n in self.seen]
        return d if i is None else d[i]

    def InputStream(self, device, callback, **kw):
        pa, name = self, self.seen[device]

        class Stream:
            active = True

            def start(self):
                if name in pa.bad or name not in pa.real:
                    raise RuntimeError(f"Internal PortAudio error: {name}")
                pa.live.append(self)

            def stop(self):
                pass

            def close(self):
                if self in pa.live:
                    pa.live.remove(self)
        s = Stream(); s.name, s.cb = name, callback
        return s

    def play(self):
        for s in list(self.live):
            if s.name in self.real:
                s.cb(np.full((BLOCK, 1), 0.5, dtype="float32"), BLOCK, None, None)
            else:
                s.active = False


pa = FakePortAudio()
recorder.sd = pa
recorder.LIVE_LIST = True
recorder.coreaudio_mac.inputs = lambda: [{"name": n, "channels": 1, "default": i == 0}
                                         for i, n in enumerate(pa.real)]


def mic_run(c, src, seconds):
    end, nxt = c.t + seconds, c.t
    while c.t < end - 1e-9:
        if c.t >= nxt:
            src._service(); src._write_loop(); nxt += track.POLL_S
        c.t += STEP
        pa.play()


def new_mic(want=None):
    c = Clock(); s = recorder.Source("mic", want, str(TMP / "x.wav"), write=False)
    s.timeline = Timeline(c); s.log = []
    s.on_event = lambda src, what: s.log.append((what, src.device))
    return c, s


pa.real = [BUILTIN]
c, s = new_mic()
mic_run(c, s, 5)
pa.real = [PODS, BUILTIN]                 # AirPods connect; macOS makes them the default
mic_run(c, s, 6)
check("AirPods connecting mid-recording are switched to", s.device == PODS and s.log == [("back", PODS)], s.log)
pa.real = [BUILTIN]
mic_run(c, s, 3)
check("disconnecting them falls back at once", s.device == BUILTIN and s.down_for == 0.0, s.log)
pa.real = [PODS, BUILTIN]; mic_run(c, s, 6)
pa.real = [BUILTIN]; mic_run(c, s, 3)
pa.real = [PODS, BUILTIN]; mic_run(c, s, 6)
check("...as often as it takes", s.device == PODS and near(s.frames / SR, 29, 0.3), s.frames / SR)
check("one stream is open, and none was cut off by a rescan", len(pa.live) == 1 and pa.killed == 0,
      (len(pa.live), pa.killed))
s._drop()
check("letting go closes it", pa.live == [] and recorder._pa_open == 0)

pa.bad = {PODS}                           # listed, but opening fails: the -9986 case
c, s = new_mic()
mic_run(c, s, 3)
check("AirPods that won't open: the next microphone records", s.device == BUILTIN, s.device)
pa.bad = set()
mic_run(c, s, 15)
check("...and they get another chance", s.device == PODS, s.device)
s._drop()

pa.real = [PODS, BUILTIN]
c, s = new_mic(BUILTIN)
mic_run(c, s, 10)
check("a picked microphone isn't traded for the default", s.device == BUILTIN and s.log == [])
s.choose(PODS); mic_run(c, s, 5)
check("picking another one moves the running recording", s.device == PODS, s.device)
s._drop()

# ---- the screen-capture source ------------------------------------------------------------------

if sys.platform == "darwin":
    import sysaudio_mac as sck

    class Err:
        def __init__(self, code): self._c = code
        def code(self): return self._c
        def localizedDescription(self): return "stopped"

    class FakeSCK:
        """The three-step start, held up wherever the test wants it."""
        displays = [object()]
        pending, streams = [], []

    class Content:
        @staticmethod
        def getShareableContentWithCompletionHandler_(fn):
            FakeSCK.pending.append(lambda: fn(type("C", (), {"displays": lambda s: FakeSCK.displays})(), None))

    class Stream:
        def __init__(self): self.running, self.on_start = False, None
        @classmethod
        def alloc(cls): return cls()
        def initWithFilter_configuration_delegate_(self, f, c, d): FakeSCK.streams.append(self); return self
        def addStreamOutput_type_sampleHandlerQueue_error_(self, *a): return True
        def startCaptureWithCompletionHandler_(self, fn):
            self.on_start = lambda: (setattr(self, "running", True), fn(None))
        def stopCaptureWithCompletionHandler_(self, fn): self.running = False; fn(None)

    class Filter:
        @classmethod
        def alloc(cls): return cls()
        def initWithDisplay_excludingWindows_(self, d, w): return self

    sck.SCShareableContent, sck.SCStream, sck.SCContentFilter = Content, Stream, Filter

    def new_sck():
        FakeSCK.pending, FakeSCK.streams = [], []
        c = Clock(); s = sck.SCKSystemAudioSource(str(TMP / "s.wav"), write=False)
        s.timeline = Timeline(c)
        return c, s

    c, s = new_sck()
    s._service(); s._drop()                 # Stop pressed before macOS answered
    FakeSCK.pending[0]()
    check("stopped before the capture existed: none is started", FakeSCK.streams == [])

    c, s = new_sck()
    s._service(); FakeSCK.pending[0]()
    s._drop()                               # Stop pressed while it was starting...
    FakeSCK.streams[0].on_start()           # ...and then it starts anyway
    check("stopped while the capture was starting: it doesn't outlive the stop",
          not FakeSCK.streams[0].running)

    c, s = new_sck()
    s._service(); FakeSCK.pending[0](); FakeSCK.streams[0].on_start()
    s._deliver(np.zeros(320, dtype="float32"), s._token)
    s._on_stopped(Err(-3815), s._token); FakeSCK.displays = []
    s._service(); c.t += 1; s._service(); FakeSCK.pending[-1](); s._service()
    check("no display (lid closed) is not a refusal", s._gone is None and "lid" in (s.error or "") + str(s._fault or ""), s.error)
    FakeSCK.displays = [object()]
    c.t += 6; s._service(); FakeSCK.pending[-1](); FakeSCK.streams[-1].on_start()
    check("the capture is back once there's a display", FakeSCK.streams[-1].running and len(FakeSCK.streams) == 2)
    s._on_stopped(Err(-3817), s._token); s._service(); c.t += 60; n = len(FakeSCK.pending); s._service()
    check("Stop Sharing in the menu bar is final", s._gone is not None and len(FakeSCK.pending) == n, s.error)

print()
print("FAILED:", fail if fail else "none")
print("temp dir:", TMP)
sys.exit(1 if fail else 0)
