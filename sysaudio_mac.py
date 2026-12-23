"""
notula.sysaudio_mac — capture computer/system audio via ScreenCaptureKit.

This is how OBS records "desktop audio" on macOS 13+ without any loopback driver
(BlackHole etc.): ScreenCaptureKit taps the system audio mix directly. It needs
the Screen Recording (Screen & System Audio) privacy permission.

SCK delivers audio as 16 kHz mono Float32 when configured that way (verified), so
no resampling is needed. SCKSystemAudioSource is a Track like the microphone, so
RecordingEngine treats it like any other source and mixes it into the meeting.

A stream doesn't last as long as a meeting: it captures "a display", so closing
the lid, unplugging a monitor or sleeping can end it. Track makes a new one.
"""

from __future__ import annotations

import threading

import numpy as np

from track import SR, Gone, Track

AVAILABLE = True
try:
    import objc
    from Foundation import NSObject
    from ScreenCaptureKit import (
        SCShareableContent, SCStream, SCStreamConfiguration,
        SCContentFilter, SCStreamOutputTypeAudio,
        SCStreamErrorUserDeclined, SCStreamErrorUserStopped,
    )
    from CoreMedia import (
        CMSampleBufferGetDataBuffer, CMBlockBufferGetDataLength,
        CMBlockBufferCopyDataBytes,
    )
    import libdispatch
except Exception:                                    # pragma: no cover
    AVAILABLE = False


if AVAILABLE:

    class _Handler(NSObject):
        """Output and delegate of one stream. It carries that stream's token, so
        anything a stream says after we let go of it is recognised and ignored."""

        def initWithSource_token_(self, src, token):
            self = objc.super(_Handler, self).init()
            if self is None:
                return None
            self._src = src
            self._token = token
            return self

        # SCStreamOutput protocol
        def stream_didOutputSampleBuffer_ofType_(self, stream, sbuf, otype):
            if otype == SCStreamOutputTypeAudio:
                self._src._on_audio(sbuf, self._token)

        # SCStreamDelegate protocol
        def stream_didStopWithError_(self, stream, err):
            self._src._on_stopped(err, self._token)


def _reason(err):
    """What an NSError from ScreenCaptureKit means for us: a Gone for the two
    that retrying would only make worse, text for everything else."""
    code = err.code()
    if code == SCStreamErrorUserDeclined:
        return Gone("Screen Recording permission needed for computer audio")
    if code == SCStreamErrorUserStopped:
        # "Stop sharing" in the menu bar. They meant it.
        return Gone("computer audio was stopped from the menu bar")
    return f"{err.localizedDescription()} ({code})"


class SCKSystemAudioSource(Track):
    """A computer-audio capture source backed by ScreenCaptureKit."""

    kind = "system"
    START_S = 10.0
    # buffers keep coming, as zeros, while nothing is playing (verified), so a
    # silence in the callbacks does mean the stream is dead
    STALL_S = 5.0

    def __init__(self, wav_path: str, write: bool = True):
        super().__init__(wav_path, write)
        self.device = "computer audio"
        self._stream = None
        self._handler = None        # the stream holds it weakly; we must not

    # ---- callbacks (SCK dispatch queues) ----

    def _on_audio(self, sbuf, token):
        try:
            bb = CMSampleBufferGetDataBuffer(sbuf)
            if bb is None:
                return
            n = CMBlockBufferGetDataLength(bb)
            res = CMBlockBufferCopyDataBytes(bb, 0, n, None)
            data = res[1] if isinstance(res, tuple) else res
            self._deliver(np.frombuffer(bytes(data), dtype="<f4"), token)
        except Exception as e:                       # never let the audio thread die
            self.error = repr(e)

    def _on_stopped(self, err, token):
        self._end(token, _reason(err) if err is not None else "capture stopped")

    # ---- the connection (keeper thread; see track.py) ----

    def _connect(self, token):
        """Ask for a stream and return. Three steps, each finishing on a queue of
        SCK's choosing: list the displays, start a capture, receive audio."""
        if not AVAILABLE:
            raise Gone("ScreenCaptureKit not available on this system")

        def on_content(content, error):
            # Stopped while this was being looked up? Then don't start anything:
            # nobody would be left to stop it, and macOS would go on showing the
            # screen as being shared until the app quits.
            with self._lock:
                if token is not self._token:
                    return
            try:
                if error is not None:
                    self._end(token, _reason(error))
                elif not content.displays():
                    self._end(token, "no display to capture from (lid closed?)")
                else:
                    self._open(content.displays()[0], token)
            except Exception as e:
                self._end(token, repr(e))

        SCShareableContent.getShareableContentWithCompletionHandler_(on_content)

    def _open(self, display, token):
        filt = SCContentFilter.alloc().initWithDisplay_excludingWindows_(display, [])
        cfg = SCStreamConfiguration.alloc().init()
        cfg.setCapturesAudio_(True)
        cfg.setExcludesCurrentProcessAudio_(True)
        cfg.setSampleRate_(SR)
        cfg.setChannelCount_(1)
        cfg.setWidth_(2)          # audio-only: keep the (unused) video tiny
        cfg.setHeight_(2)
        handler = _Handler.alloc().initWithSource_token_(self, token)
        stream = SCStream.alloc().initWithFilter_configuration_delegate_(
            filt, cfg, handler)
        stream.addStreamOutput_type_sampleHandlerQueue_error_(
            handler, SCStreamOutputTypeAudio,
            libdispatch.dispatch_queue_create(b"id.val.notula.sck.audio", None), None)

        def on_started(error):
            if token is not self._token:
                # let go of while it was starting, when a stop can still be
                # refused; now it can't
                self._stop_stream(stream)
            elif error is not None:
                self._end(token, _reason(error))

        with self._lock:
            if token is not self._token:
                return
            self._stream, self._handler = stream, handler
        stream.startCaptureWithCompletionHandler_(on_started)

    @staticmethod
    def _stop_stream(stream) -> threading.Event:
        done = threading.Event()
        try:
            stream.stopCaptureWithCompletionHandler_(lambda e: done.set())
        except Exception:
            done.set()
        return done

    def _disconnect(self):
        # The token goes first: from here on, whatever is still on its way up
        # finds itself unwanted and stops.
        with self._lock:
            self._token = None
            stream, self._stream = self._stream, None
        if stream is not None:
            self._stop_stream(stream).wait(3.0)
        self._handler = None
