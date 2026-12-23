"""
notula.track — one source's recording, which outlives the device feeding it.

A meeting is longer than a connection to a microphone. AirPods go back in their
case, a call on the phone steals them, the lid closes and the Mac sleeps — and
each of those ends the audio stream underneath us, usually without an error: the
callbacks simply stop. Treating a stream as the recording is how forty minutes of
someone's voice goes missing behind a timer that is still counting.

So the two are separate. A `Track` owns what has to last — the WAV, the level
meter, mute and pause, the position in the meeting. The connection to a device is
something it holds for now. One thread per track (the *keeper*) watches that
connection, and when it dies, or a better device turns up, drops it and makes
another. It is the only thread that connects or disconnects, so a stream can't be
closed twice or opened behind the back of a stop().

Time without audio is written as silence, so the microphone and the computer's
audio stay in step and a transcript's timestamps stay true. Paused time and time
asleep are left out of both. See `Timeline`.
"""

from __future__ import annotations

import queue
import threading
import wave

import numpy as np

import osutil
from dsp import rms_to_level

SR = 16000

POLL_S = 0.25           # how often the keeper looks at its connection
SETTLED_S = 2.0         # audio for this long means a connection is good
TELL_AFTER_S = 2.0      # an outage shorter than this isn't worth a message
GIVE_UP_S = 300.0       # a source this long without audio no longer counts as alive
RETRY_S = (0.0, 0.5, 1.0, 2.0, 4.0, 5.0)      # wait before the nth attempt in a row

HICCUP_S = 0.5          # a gap between two blocks longer than this is missing audio
PAD_AFTER_S = 1.0       # how far a silent track may trail before it is topped up...
PAD_SHORT_S = 0.25      # ...and how far short of "now" that stops, so audio that is
                        # already on its way still has a place to go

_ZEROS = np.zeros(SR, dtype="float32")
_TAP_MAX = 15 * SR      # the live tier keeps only a short tail; don't flood it


class Gone(Exception):
    """This source can't come back by retrying (permission refused, stopped by
    the user). The recording carries on without it."""


class Timeline:
    """Seconds of meeting so far, shared by every track of a recording.

    Runs on a clock that stops while the machine is asleep, starts with the first
    audio any source delivers, and stands still while anything holds it.
    """

    def __init__(self, clock=osutil.awake_clock):
        self.clock = clock
        self._lock = threading.Lock()
        self._banked = 0.0
        self._since = None
        self._begun = False
        self._holds = set()

    def begin(self) -> None:
        with self._lock:
            if not self._begun:
                self._begun = True
                if not self._holds:
                    self._since = self.clock()

    def hold(self, why: str) -> None:
        with self._lock:
            self._holds.add(why)
            if self._since is not None:
                self._banked += self.clock() - self._since
                self._since = None

    def release(self, why: str) -> None:
        with self._lock:
            self._holds.discard(why)
            if self._begun and not self._holds and self._since is None:
                self._since = self.clock()

    def now(self) -> float:
        with self._lock:
            return self._banked + (0.0 if self._since is None
                                   else self.clock() - self._since)


class Track:
    """Subclasses supply the device: `_connect`, `_disconnect`, and optionally
    `_link_dead` and `_reroute`. All four run on the keeper thread only, and
    whatever `_connect` opens hands its audio to `_deliver(block, token)`."""

    kind = "?"
    START_S = 5.0       # a new connection has this long to deliver something
    STALL_S = 1.5       # and after that, never goes quiet for longer than this

    def __init__(self, wav_path: str, write: bool = True):
        self.wav_path = wav_path
        self.muted = False
        self.paused = False     # metered, but dropped before it reaches the WAV
        self.level = 0.0        # smoothed 0..1 for the meter
        self.frames = 0         # samples written (drives elapsed)
        self.tap = None         # optional fn(kind, block) — feeds live transcription
        self.error = None       # the last thing that went wrong, for messages
        self.device = ""        # what is feeding the track right now
        self.timeline = Timeline()
        self.on_event = None    # fn(track, "lost" | "back" | "gone"), keeper thread
        self._write = write     # False = monitor only (levels, no file)
        self._wav = None
        self._q: queue.Queue = queue.Queue(maxsize=512)
        self._lock = threading.Lock()       # _token, _mark and the order of _q
        self._stoplock = threading.Lock()
        self._quit = threading.Event()
        self._kick = threading.Event()      # wakes the keeper early
        self._idle = threading.Event()      # set while held with nothing open
        self._writer = None
        self._keeper = None
        self._writing = False
        self._held = False
        self._gone = None                   # why it can't come back, if it can't
        self._gone_at = 0.0
        # the current connection
        self._linked = False                # something may be open; keeper's alone
        self._token = None                  # audio carrying any other is refused
        self._since = 0.0                   # when it was made
        self._first = None                  # when it first / last delivered
        self._last = None
        self._fault = None                  # set by its callbacks: why it ended
        # across connections
        self._heard = False                 # ever delivered anything
        self._mark = 0.0                    # timeline position the track is filled to
        self._rejoin = True                 # next block is the first of a connection
        self._dropped = 0                   # frames lost to a full queue, owed back
        self._down = None                   # when the outage in progress began
        self._told = None                   # device the user believes is in use
        self._told_lost = False
        self._fails = 0
        self._retry_at = 0.0

    # ---- for subclasses ----

    def _connect(self, token) -> None:
        raise NotImplementedError

    def _disconnect(self) -> None:
        raise NotImplementedError

    def _link_dead(self) -> bool:
        return False

    def _reroute(self, now: float) -> str | None:
        """A reason to leave a connection that works, e.g. a better device."""
        return None

    def _failed(self, now: float) -> None:
        """The connection just dropped never delivered anything."""

    def _end(self, token, why) -> None:
        """For a connection's own callbacks: it is over, and this is why."""
        with self._lock:
            if token is not self._token:
                return
            self._fault = why
        self._kick.set()

    # ---- audio in (any thread; often a realtime one, so keep it light) ----

    def _deliver(self, mono, token) -> None:
        if token is None or token is not self._token or not len(mono):
            return      # a stream we have already let go of, or an empty block
        now = self.timeline.clock()
        if self._first is None:
            self._first = now
        self._last = now
        lvl = rms_to_level(float(np.sqrt(np.mean(mono * mono))))
        # fast attack, slow release — reads like a VU meter
        self.level = lvl if lvl > self.level else self.level * 0.82 + lvl * 0.18
        # Paused: keep metering (seeing the meter move tells you the device is
        # alive) but drop the audio. Unlike Mute — which writes silence and keeps
        # the timeline — paused time is simply absent from the recording.
        if self.paused or self._held:
            return
        self.timeline.begin()
        block = np.zeros_like(mono) if self.muted else mono.copy()
        with self._lock:
            if token is not self._token:
                return
            pos = self.timeline.now()
            gap = pos - self._mark - len(block) / SR
            owed = self._dropped
            if gap > (0.0 if self._rejoin else HICCUP_S):
                owed += int(gap * SR)
            self._rejoin = False
            self._heard = True
            self._mark = max(self._mark, pos)
            try:
                self._q.put_nowait((owed, block))
                self._dropped = 0
            except queue.Full:
                # lose a block rather than stall the audio thread, but remember
                # its length: what follows must not slide earlier
                self._dropped = owed + len(block)

    def _pad(self) -> None:
        """Keep a track that isn't receiving anything moving, with silence."""
        with self._lock:
            if not self._heard:
                return          # nothing to line up with yet; _deliver fills it
            pos = self.timeline.now()
            if pos - self._mark <= PAD_AFTER_S:
                return
            upto = pos - PAD_SHORT_S
            try:
                self._q.put_nowait((int((upto - self._mark) * SR), None))
                self._mark = upto
            except queue.Full:
                pass

    # ---- audio out (writer thread) ----

    def _emit(self, block) -> None:
        if self._wav is not None:
            pcm = np.clip(block * 32767.0, -32768, 32767).astype("<i2")
            self._wav.writeframes(pcm.tobytes())
        self.frames += len(block)

    def _hand_to_tap(self, block) -> None:
        # Live transcription taps here, on the writer thread, deliberately —
        # never on the audio callback, where a slow consumer would cost frames.
        # Paused blocks never arrive and muted ones arrive as silence, so the
        # live tier inherits both semantics for free.
        tap = self.tap
        if tap is not None:
            try:
                tap(self.kind, block)
            except Exception:
                pass

    def _write_loop(self) -> None:
        while self._writing or not self._q.empty():
            try:
                owed, block = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                left = owed
                while left > 0:         # in slices: an outage has no maximum
                    n = min(left, len(_ZEROS))
                    self._emit(_ZEROS[:n])
                    left -= n
                if owed > 0:
                    self._hand_to_tap(np.zeros(min(owed, _TAP_MAX), dtype="float32"))
                if block is not None:
                    self._emit(block)
                    self._hand_to_tap(block)
            except Exception as e:      # a full disk must not end the thread
                self.error = str(e) or repr(e)

    # ---- the keeper ----

    def _keep(self) -> None:
        while not self._quit.is_set():
            try:
                self._service()
            except Exception as e:
                self.error = str(e) or repr(e)
            self._kick.wait(POLL_S)
            self._kick.clear()
        self._drop()

    def _service(self) -> None:
        now = self.timeline.clock()
        if self._held:
            self._drop()
            self._idle.set()
            return
        if self._linked:
            why = self._trouble(now)
            if why is None:
                self._pad()
                if self._first is not None:
                    self._recovered(now)
                return
            if isinstance(why, Gone):
                self._give_up(why)
                return
            silent = self._first is None
            settled = self._first is not None and now - self._first >= SETTLED_S
            self._drop()
            self._fails = 0 if settled else self._fails + 1
            if silent or self._fails > 1:       # once can be the device settling in
                self.error = why
                self._failed(now)
            self._retry_at = now + RETRY_S[min(self._fails, len(RETRY_S) - 1)]
        if self._gone is not None:
            return
        if self._down is None:
            self._down = now
        self._pad()
        if (now - self._down > TELL_AFTER_S and not self._told_lost
                and self._told is not None):
            self._told_lost = True
            self._event("lost")
        if now < self._retry_at or self._quit.is_set():
            return
        token = object()
        with self._lock:
            self._since, self._first, self._last = now, None, None
            self._fault = None
            self._rejoin = True
            self._token = token
        self._linked = True
        try:
            self._connect(token)
            self._since = self.timeline.clock()     # opening can take a while
        except Gone as e:
            self._give_up(e)
        except Exception as e:
            self.error = str(e) or repr(e)
            self._drop()
            self._fails += 1
            self._retry_at = (self.timeline.clock()
                              + RETRY_S[min(self._fails, len(RETRY_S) - 1)])

    def _trouble(self, now: float):
        """Why the current connection has to go, or None while it's fine."""
        if self._fault is not None:
            return self._fault
        if self._link_dead():
            return "the device stopped"
        if self._last is None:
            return "no audio arrived" if now - self._since > self.START_S else None
        if now - self._last > self.STALL_S:
            return "audio stopped arriving"
        return self._reroute(now) if now - self._first >= SETTLED_S else None

    def _recovered(self, now: float) -> None:
        self._down = None
        if now - self._first >= SETTLED_S:
            self._fails = 0
        if self._told is None:
            self._told = self.device        # the first connection isn't news
        elif self._told_lost or self.device != self._told:
            self._told, self._told_lost = self.device, False
            self._event("back")

    def _give_up(self, why) -> None:
        self._drop()
        self._gone = self.error = str(why)
        self._gone_at = self.timeline.clock()
        self._event("gone")

    def _drop(self) -> None:
        """Let go of the current connection. Keeper thread only — and judged by
        its own flag, not the token: a stop() that got tired of waiting clears the
        token, and a device that opens after that must still be closed."""
        if not self._linked:
            return
        self._linked = False
        try:
            self._disconnect()
        except Exception as e:
            self.error = str(e) or repr(e)
        with self._lock:
            self._token = None
        self.level = 0.0

    def _event(self, what: str) -> None:
        fn = self.on_event
        if fn is not None:
            try:
                fn(self, what)
            except Exception:
                pass

    # ---- lifecycle ----

    def start(self) -> None:
        """Begin the track. Returns at once: connecting happens on the keeper, so
        a device that is slow to open (AirPods take a second or two to switch
        their microphone on) never blocks the caller."""
        if self._write:
            self._wav = wave.open(self.wav_path, "wb")
            self._wav.setnchannels(1)
            self._wav.setsampwidth(2)
            self._wav.setframerate(SR)
        self._writing = True
        self._writer = threading.Thread(target=self._write_loop, daemon=True)
        self._writer.start()
        self._keeper = threading.Thread(target=self._keep, daemon=True)
        self._keeper.start()

    @property
    def heard(self) -> bool:
        """Whether a device has delivered anything since start()."""
        return self._first is not None or self._heard

    @property
    def down_for(self) -> float:
        """Seconds this source has been without audio; 0 while it has some."""
        if self._gone is not None:
            return float("inf")
        down = self._down
        return 0.0 if down is None or self._held else self.timeline.clock() - down

    @property
    def active(self) -> bool:
        return (self._keeper is not None and not self._quit.is_set()
                and self.down_for < GIVE_UP_S)

    def hold(self) -> None:
        """Close the device and stay closed until release() — the Mac is going to
        sleep, and a stream carried across that comes back dead or not at all."""
        # The lid closing can end a capture before we hear about the sleep, and in
        # words that look like the user did it. Judge that one again on waking.
        if self._gone is not None and self.timeline.clock() - self._gone_at < 10.0:
            self._gone = None
        self._idle.clear()
        self._held = True
        self._kick.set()

    def wait_idle(self, timeout: float) -> bool:
        return self._keeper is None or self._idle.wait(timeout)

    def release(self) -> None:
        self._fails, self._retry_at, self._down = 0, 0.0, None
        self._held = False
        self._kick.set()

    def begin_stop(self) -> None:
        """Ask the keeper to close up, without waiting for it."""
        self._quit.set()
        self._kick.set()

    def stop(self) -> None:
        """Close the device and finish the WAV. Safe to call twice and from two
        threads: the second caller waits for the first, then finds it done."""
        with self._stoplock:
            self.begin_stop()
            if self._keeper is not None:
                self._keeper.join(timeout=8)
            with self._lock:
                self._token = None      # if the keeper is stuck, refuse its audio
            self._writing = False
            if self._writer is not None:
                self._writer.join(timeout=10)
            wav, self._wav = self._wav, None
            if wav is not None:
                try:
                    wav.close()
                except Exception as e:
                    self.error = str(e) or repr(e)
