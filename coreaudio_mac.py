"""
notula.coreaudio_mac — what microphones exist right now, straight from CoreAudio.

PortAudio takes its list of devices once, when it is initialised, and never looks
again. AirPods that connect afterwards don't exist as far as it is concerned, and
ones that reconnect are still listed under a device id that is no longer valid —
opening it fails with "Internal PortAudio error" until the app is relaunched.
Re-initialising fixes the list but closes every open stream, so it can't be how a
running recording finds out that something changed.

This asks CoreAudio itself, which is always current and disturbs nothing. Read
only: no device is opened here, so no permission is involved.
"""

from __future__ import annotations

import ctypes as C
import sys

AVAILABLE = False
if sys.platform == "darwin":
    try:
        _ca = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        _cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        _cf.CFStringGetCString.argtypes = [C.c_void_p, C.c_char_p, C.c_long, C.c_uint32]
        _cf.CFStringGetCString.restype = C.c_bool
        _cf.CFRelease.argtypes = [C.c_void_p]
        AVAILABLE = True
    except (OSError, AttributeError):                # pragma: no cover
        pass

_SYSTEM = 1                     # kAudioObjectSystemObject
_UTF8 = 0x08000100


class _Address(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


def _code(four: str) -> int:
    return int.from_bytes(four.encode("ascii"), "big")


def _read(obj: int, selector: str, scope: str = "glob") -> bytes:
    """The raw bytes of one property. Raises OSError if CoreAudio refuses."""
    addr = _Address(_code(selector), _code(scope), 0)
    size = C.c_uint32()
    err = _ca.AudioObjectGetPropertyDataSize(C.c_uint32(obj), C.byref(addr), 0, None,
                                             C.byref(size))
    if err:
        raise OSError(f"CoreAudio {selector}: {err}")
    buf = C.create_string_buffer(max(1, size.value))
    err = _ca.AudioObjectGetPropertyData(C.c_uint32(obj), C.byref(addr), 0, None,
                                         C.byref(size), buf)
    if err:
        raise OSError(f"CoreAudio {selector}: {err}")
    return buf.raw[:size.value]


def _u32s(data: bytes) -> list[int]:
    return list((C.c_uint32 * (len(data) // 4)).from_buffer_copy(data))


def _name(obj: int) -> str:
    ref = C.c_void_p.from_buffer_copy(_read(obj, "lnam")).value
    if not ref:
        return ""
    try:
        buf = C.create_string_buffer(1024)
        return buf.value.decode("utf-8", "replace") if _cf.CFStringGetCString(
            ref, buf, len(buf), _UTF8) else ""
    finally:
        _cf.CFRelease(ref)


def _input_channels(obj: int) -> int:
    """Sum of channels over the device's input AudioBufferList."""
    data = _read(obj, "slay", "inpt")
    n = _u32s(data[:4])[0] if len(data) >= 4 else 0
    # UInt32 count, 4 bytes of padding, then 16-byte AudioBuffers whose first
    # field is the channel count
    return sum(_u32s(data[8 + i * 16:12 + i * 16])[0] for i in range(n)
               if len(data) >= 12 + i * 16)


def inputs() -> list[dict] | None:
    """Every input device: [{id, name, channels, default}], in the order PortAudio
    lists them too. None when CoreAudio can't be asked — which is not the same as
    an empty list, "there is no microphone"."""
    if not AVAILABLE:
        return None
    try:
        default = _u32s(_read(_SYSTEM, "dIn "))[0]
        ids = _u32s(_read(_SYSTEM, "dev#"))
    except (OSError, IndexError):
        return None
    out = []
    for i in ids:
        try:
            ch = _input_channels(i)
            if ch > 0:
                out.append({"id": i, "name": _name(i), "channels": ch,
                            "default": i == default})
        except (OSError, IndexError, ValueError):
            continue            # it went away while we were looking
    return out
