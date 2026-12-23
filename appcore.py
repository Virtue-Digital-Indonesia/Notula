"""
notula.appcore — everything the app does, with nothing that knows what OS it's on.

The UI is a web page either way; only the window around it differs. So this
module owns all the actual behaviour — the recording lifecycle, the live tier,
transcription, the meeting library, settings — and a per-platform *host* supplies
the dozen things that genuinely need native code (see `Host` below). notula.py is
that host on macOS (AppKit + WKWebView), notula_win.py on Windows (WebView2).

Nothing here imports AppKit, pywebview, or ctypes; nothing there decides what a
button does. That split is the whole point: the Windows port is a new window, not
a second copy of the app.

Threading contract, unchanged from the original AppKit version:
  * every method here runs on the UI thread unless marked otherwise;
  * work that blocks goes to a daemon thread and comes back via `host.on_main`;
  * `host.js` is only ever called on the UI thread, because that's the only
    thread a web view will evaluate script on.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading

import cloud
import config
import deps
import library
import live
import osutil
import permissions
import pipeline
import recorder
import sysaudio
import toolpaths
import version

# the gated pyannote model diarization uses — the user must accept its terms once
HF_MODEL_URL = "https://huggingface.co/pyannote/speaker-diarization-community-1"
HF_TOKENS_URL = "https://huggingface.co/settings/tokens"

OPENAI_KEYS_URL = cloud.KEYS_URL

# The launch prompt. Speaker labels come from either credential, so either one
# satisfies it: a HuggingFace token for pyannote on this machine, or an OpenAI
# key for the cloud engine. One field takes both; credential_kind() tells them
# apart by prefix, so neither platform's dialog needs a second field.
CREDENTIAL_PROMPT_TITLE = "Turn on speaker labels"
CREDENTIAL_PROMPT_BODY = (
    "Notula labels who is speaking in one of two ways. Either one is enough.\n\n"
    "A HuggingFace token (free): speaker labels on this computer. Accept the "
    "model's terms once, then create a Read token:\n"
    f"      {HF_MODEL_URL}\n"
    f"      {HF_TOKENS_URL}\n\n"
    "An OpenAI API key: transcribe in the cloud with OpenAI's speaker labels, "
    f"about ${cloud.MODELS[cloud.DEFAULT_MODEL]['usd_per_min']:.3f} a minute, "
    "billed to your OpenAI account:\n"
    f"      {OPENAI_KEYS_URL}\n\n"
    "Paste either one below. You can add the other later under the ⚙ gear. "
    "Not now still gives you full transcripts, just without speaker labels.")
CREDENTIAL_PLACEHOLDER = "hf_… or sk-…"


def needs_credential(cfg) -> bool:
    """Whether to ask at launch: only when there is no way to get speaker
    labels at all. Either credential is enough; neither is required."""
    return not (config.hf_token(cfg) or config.openai_key(cfg))


def credential_kind(value) -> str | None:
    """Which credential a pasted string is: 'hf' for a HuggingFace token,
    'openai' for an OpenAI key, None for neither. Both services publish their
    prefixes (hf_, sk-), so there is nothing to guess."""
    value = (value or "").strip()
    if value.startswith("hf_"):
        return "hf"
    if value.startswith("sk-"):
        return "openai"
    return None

# What ffmpeg is allowed to be pointed at on import. Also a guard: AppKit hands
# the script path to application:openFiles: when the app is run from source, so
# without this a plain `python notula.py` imports notula.py as a "meeting".
MEDIA_EXTS = ("wav", "w64", "mp3", "mp2", "m4a", "m4b", "aac", "aif", "aiff",
              "flac", "ogg", "oga", "opus", "caf", "wma", "amr", "au", "mka",
              "mp4", "mov", "m4v", "webm", "mkv", "avi", "flv", "wmv", "asf",
              "mpg", "mpeg", "ts", "mts", "m2ts", "vob", "3gp", "3g2")


class Host:
    """What a platform shell must provide. Documentation, not a base class —
    the macOS host is an NSObject and can't usefully inherit from this.

    js(fn, *args)            evaluate fn(...json args...) in the web view.
                             UI thread only; must not raise.
    on_main(fn, *args)       run fn(*args) on the UI thread, from any thread.
    is_dark()                whether the desktop is currently in dark mode.
    confirm(msg, info)       modal yes/no; True if the user confirmed.
    alert(title, body)       modal message with a single dismiss button.
    prompt_credential(cb)    ask for a HuggingFace token or an OpenAI key (one
                             field takes either), then call cb(text_or_None) on
                             the UI thread. MUST NOT block the caller: it fires
                             unprompted at startup. Copy: CREDENTIAL_PROMPT_*.
    pick_media_file(exts,cb) open dialog, then cb(path_or_None) on the UI thread.
    pick_folder(prompt,cb)   folder dialog, then cb(path_or_None) on the UI thread.
                             Both MUST NOT block the caller, for the same reason
                             as prompt_hf_token: a modal that opens behind the
                             main window would otherwise freeze everything.
    copy_text(text)          put text on the system clipboard.
    close()                  close the window / quit the app.
    """


def resource_base() -> str:
    """Where assets/ lives: the py2app bundle's Resources, PyInstaller's _MEIPASS,
    or this file's directory when running from source."""
    if getattr(sys, "frozen", False):
        return (os.environ.get("RESOURCEPATH")
                or getattr(sys, "_MEIPASS", "")
                or os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def load_html() -> str:
    """The UI, with IBM Plex inlined as base64 @font-face rules.

    The fonts are embedded rather than linked because the page is loaded as a
    string with no base URL, so there is nothing relative to resolve against —
    and because it must render identically offline on both platforms.
    """
    base = resource_base()
    with open(os.path.join(base, "assets", "notula_ui.html"), encoding="utf-8") as fh:
        html = fh.read()
    faces = ""
    try:
        with open(os.path.join(base, "assets", "fonts", "plex_b64.json"), encoding="utf-8") as fh:
            for key, b64 in json.load(fh).items():
                fam, wt = key.split("|")
                faces += (f"@font-face{{font-family:'{fam}';font-style:normal;"
                          f"font-weight:{wt};font-display:swap;"
                          f"src:url(data:font/woff2;base64,{b64}) format('woff2');}}\n")
    except (OSError, ValueError):
        pass
    return html.replace("__FONTS__", faces)


def fmt_elapsed(sec) -> str:
    sec = int(sec or 0)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


log = logging.getLogger("notula")


def error_summary(err: str) -> str:
    """One useful line out of a subprocess failure.

    pipeline raises "whisper-cli failed:\\n<20 lines of its output>", so taking
    the first line — as this used to — reports the literal string "whisper-cli
    failed:" and discards everything that says why. whisper puts its actual
    complaint at the end, so pair our prefix with the last real line.
    """
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    if not lines:
        return "failed"
    if len(lines) == 1:
        return lines[0]
    head = lines[0].rstrip(":")
    # skip whisper's timing summary, which is noise rather than a cause
    for line in reversed(lines[1:]):
        if not line.startswith(("whisper_print_timings", "main:", "system_info")):
            return f"{head} — {line}"[:300]
    return head


def _incomplete_note(path, key) -> str:
    """'half-downloaded' reads very differently from 'missing', and it's the
    difference between the user waiting and the user re-downloading."""
    try:
        have = path.stat().st_size
    except OSError:
        return ""
    want = deps.SIZES.get(key)
    if not want or have >= want * 0.9:
        return ""
    return f"incomplete — {have / (1 << 20):,.0f} of about {want / (1 << 20):,.0f} MB"


def tool_status(cfg) -> list[dict]:
    """Every external dependency, where we looked, and whether it's there.

    One source of truth for `--selftest` and the UI's setup banner, so the two
    can never disagree about what's missing. Existence is re-checked on each
    call: the paths themselves don't move (toolpaths returns its best guess even
    for something absent), so dropping the binaries into place and hitting
    Refresh is enough to clear the banner.
    """
    model_file = pipeline.MODELS_DIR / f"ggml-{cfg['model']}.bin"
    vad = pipeline.find_vad_model()
    return [
        {"key": "ffmpeg", "label": "ffmpeg", "path": str(pipeline.FFMPEG),
         "ok": os.path.exists(pipeline.FFMPEG), "required": True,
         "for": "mixing your microphone with computer audio, and importing files"},
        {"key": "ffprobe", "label": "ffprobe", "path": str(pipeline.FFPROBE),
         "ok": os.path.exists(pipeline.FFPROBE), "required": True,
         "for": "measuring how long a recording is"},
        {"key": "whisper-cli", "label": "whisper-cli", "path": str(pipeline.WHISPER_CLI),
         "ok": os.path.exists(pipeline.WHISPER_CLI), "required": True,
         "for": "transcribing"},
        # complete, not merely present: a truncated .bin makes whisper-cli exit
        # non-zero with nothing useful to say, and never gets re-downloaded
        # because the file is there
        {"key": "model", "label": f"model ggml-{cfg['model']}.bin", "path": str(model_file),
         "ok": deps.model_complete(model_file, f"ggml-{cfg['model']}.bin"),
         "note": _incomplete_note(model_file, f"ggml-{cfg['model']}.bin"),
         "required": True, "for": "transcribing"},
        {"key": "vad", "label": "VAD model",
         "path": str(vad or (pipeline.MODELS_DIR / pipeline.VAD_MODEL)),
         "ok": vad is not None, "required": True, "for": "transcribing"},
        {"key": "whisper-server", "label": "whisper-server", "path": str(live.WHISPER_SERVER),
         "ok": os.path.exists(live.WHISPER_SERVER), "required": False,
         "for": "the live transcript"},
        {"key": "tx-python", "label": "transcription environment",
         "path": str(pipeline.TX_PYTHON), "ok": os.path.exists(str(pipeline.TX_PYTHON)),
         "required": False, "for": "speaker labels"},
    ]


def setup_hint() -> str:
    """The manual fallback, for contexts with no button to press (--selftest, the
    Details dialog). In the UI the Install button is the instruction."""
    if sys.platform == "win32":
        return ("Run:  Notula.exe --install-deps      (or tools\\setup_windows.cmd, "
                "or click Install in the app)")
    return ("Run:  notula.py --install-deps      (or: brew install ffmpeg "
            "whisper-cpp, then fetch the models)")


def setup_summary(cfg) -> dict:
    """What the UI needs to warn about a half-finished install."""
    tools = tool_status(cfg)
    missing = [t for t in tools if t["required"] and not t["ok"]]
    optional = [t for t in tools if not t["required"] and not t["ok"]]
    steps = deps.plan(cfg)
    return {
        "ok": not missing,
        "missing": [{"label": t["label"], "for": t["for"], "note": t.get("note", "")}
                    for t in missing],
        "optional": [{"label": t["label"], "for": t["for"], "note": t.get("note", "")}
                     for t in optional],
        "hint": setup_hint(),
        # what the in-app installer would fetch, so the button can say how big
        # this is before the user commits to it
        "install_bytes": sum(s["bytes"] for s in steps),
        "install_steps": [s["label"] for s in steps],
        "needs_brew": any(s["kind"] == "brew" for s in steps),
        # ffmpeg is the one whose absence costs you audio rather than just
        # blocking a later step, so the banner calls it out separately
        "loses_audio": any(t["key"] == "ffmpeg" and not t["ok"] for t in tools),
    }


def install_deps_cli(live_models: bool = False) -> int:
    """`--install-deps`: the same fetch the UI button does, with no window.

    Exists for the installer's finish page and for setting up a machine over a
    remote shell, so there's one implementation of "get the tools" rather than a
    Python one and a PowerShell one that drift.
    """
    cfg = config.load()
    steps = deps.plan(cfg, live_models)
    if not steps:
        print("Everything is already installed.")
        return 0
    total = sum(s["bytes"] for s in steps)
    print(f"Installing {len(steps)} item(s), about {total / (1 << 30):.1f} GB:")
    for s in steps:
        print(f"  - {s['label']}")
    last = [-1]

    def on_progress(frac, msg, detail):
        pct = int(frac * 100)
        if pct != last[0]:
            last[0] = pct
            print(f"[{pct:3d}%] {msg} {detail}".rstrip(), flush=True)

    import threading as _t
    result = deps.install(steps, on_progress, _t.Event())
    if result.get("ok"):
        print("Done.")
        return 0
    print(f"FAILED: {result.get('error') or 'cancelled'}")
    return 1


def selftest(wav=None) -> int:
    """Headless check of everything the GUI depends on but doesn't contain.

    With no audio file it reports where each external tool and model resolved to
    and stops — which is the fastest way to diagnose a fresh install, since
    "missing model file" is otherwise the app's only symptom for half a dozen
    different mistakes. Given a wav it goes on to run the real transcribe +
    diarize pass.

        Notula.app/Contents/MacOS/Notula --selftest [audio.wav]
        Notula.exe --selftest [audio.wav]

    Exit code 0 = everything needed is present, 1 = something is missing.
    """
    cfg = config.load()
    token = config.hf_token(cfg)

    checks = [(t["label"], t["path"], t["ok"], t["required"]) for t in tool_status(cfg)]
    checks.append(("diarize script", pipeline.DIARIZE_SCRIPT,
                   pipeline.DIARIZE_SCRIPT.exists(), False))

    print(f"SELFTEST: Notula {version.VERSION}  platform={sys.platform} frozen={getattr(sys, 'frozen', False)}")
    print(f"SELFTEST: config         {config.config_path()}")
    print(f"SELFTEST: library        {cfg['library']}")
    print(f"SELFTEST: system audio   {sysaudio.BACKEND} available={sysaudio.AVAILABLE}")
    print(f"SELFTEST: hf token set   {bool(token)}"
          f"{'' if token else '  (no speaker labels without one)'}")
    okey = config.openai_key(cfg)
    print(f"SELFTEST: engine         {cfg['engine']}"
          f"{'  (' + cfg['cloud_model'] + ')' if cfg['engine'] == 'cloud' else ''}")
    print(f"SELFTEST: openai key set {bool(okey)}"
          f"{'' if okey or cfg['engine'] != 'cloud' else '  (cloud engine needs one)'}")
    missing = []
    for label, path, ok, required in checks:
        mark = "ok " if ok else ("MISSING" if required else "absent ")
        print(f"SELFTEST: {mark:8} {label:<16} {path}")
        if not ok and required:
            missing.append(label)

    if missing:
        print(f"SELFTEST: MISSING REQUIRED: {', '.join(missing)}")
        print(f"SELFTEST: {setup_hint()}")

    if not wav:
        print("SELFTEST: environment check only — pass a wav to run the full pass")
        return 1 if missing else 0
    if not os.path.exists(wav):
        print(f"SELFTEST: no such file: {wav}")
        return 2
    if missing:
        return 1

    outdir = os.path.join(os.path.dirname(os.path.abspath(wav)), "selftest_out")
    try:
        res = pipeline.transcribe_meeting(
            wav, outdir, lang=cfg["lang"], hf_token=token,
            progress_cb=lambda s, f, m: print(f"SELFTEST: {s:<10} {f:4.0%} {m}"))
        print(f"SELFTEST: diarized={res['diarized']} warning={res['warning']}")
        print(f"SELFTEST: output={res['output']}")
        print("SELFTEST: OK")
        return 0
    except Exception as e:
        print(f"SELFTEST: FAILED: {e}")
        return 1


class AppCore:
    """The app. One instance, owned by the platform shell."""

    def __init__(self, host):
        self.host = host
        self.cfg = config.load()
        library.ensure_root(self.cfg["library"])
        self._devices = []
        self.mic = None         # the microphone a recording would start on
        self.system_on = False
        self._mute = {"mic": False, "system": False}
        self.monitor = None
        self.rec = None
        self.rec_mid = None
        self.rec_name = ""
        self.rec_seq = 0        # bumped per recording; survives a mid-flight rename
        self._stopping = False
        self._pending_rename = None   # folder move deferred until the WAVs close
        self.live = None        # LiveTranscriber while it's running
        self._live_status = ""
        self._live_lines = []   # committed lines shown/saved (survives model switches)
        self._live_base = []    # lines from earlier transcriber instances
        self._live_pending = ""
        self.tx_mid = None
        self._tx_progress = None
        self._tx_proc = None
        self._tx_cancel = None        # set on quit, so a cloud run stops at its next event
        self._compress = None         # Settings → Compress while it runs: {done, total}
        self._compressing = set()     # ...and the meetings it's working through
        self._tick_count = 0
        self._last_dark = None
        self._torn = False
        self._asleep = False
        self._watch = None            # thread that notices microphones come and go
        self._watch_quit = threading.Event()
        self._deps_thread = None      # in-app download of ffmpeg / whisper / models
        self._deps_cancel = None
        self._deps_progress = None

    # ---- Python -> JS helpers (always UI thread) ----

    def _js(self, fn, *args):
        try:
            self.host.js(fn, *args)
        except Exception:
            pass

    def _toast(self, text, kind="info"):
        self._js("showToast", text, kind)

    # ---- theme ----

    def _resolve_theme(self):
        mode = os.environ.get("NOTULA_THEME", "").lower() or self.cfg.get("theme", "auto")
        if mode not in ("auto", "light", "dark"):
            mode = "auto"
        dark = self.host.is_dark() if mode == "auto" else (mode == "dark")
        return mode, dark

    def _apply_theme(self):
        mode, dark = self._resolve_theme()
        self._last_dark = dark
        self._js("applyTheme", mode, dark)

    # ---- devices ----

    def _scan_devices(self, refresh=False):
        self._devices = recorder.list_input_devices(refresh)
        self._resolve_selection()
        return self._devices

    def _resolve_selection(self):
        # the picked microphone, or what stands in while it isn't connected
        self.mic = recorder.pick_mic(self._devices, self.cfg.get("mic_device"))
        # computer audio comes from the platform backend (ScreenCaptureKit /
        # WASAPI loopback) — never from a loopback driver the user installed
        self.system_on = bool(self.cfg.get("system_capture")) and sysaudio.AVAILABLE

    @property
    def mic_name(self):
        return self.mic["name"] if self.mic else ""

    def _mic_options(self):
        """What the page's microphone menu offers: [{value, label}]. The value is
        the device's key, or "" to follow the system default."""
        default = next((d["name"] for d in self._devices if d.get("default")), "")
        opts = [{"value": "", "label": "System default"
                 + (f" — {default}" if default else "")}]
        names = [d["name"] for d in self._devices]
        for d in self._devices:
            api = d.get("api") if names.count(d["name"]) > 1 else ""
            opts.append({"value": d["key"], "label": d["name"] + (f" · {api}" if api else "")})
        want = self.cfg.get("mic_device")
        if want and want not in [d["key"] for d in self._devices]:
            # still their choice, just not here: AirPods in their case
            opts.append({"value": want, "label": f"{want.split('|')[-1]} (not connected)"})
        return opts

    def _watch_devices(self):                    # its own thread
        """Keep the menu true as microphones come and go. Off the UI thread: right
        after waking, the audio system can take seconds to answer."""
        last = self._devices
        while not self._watch_quit.wait(1.0):
            try:
                devices = recorder.list_input_devices()
            except Exception:
                continue
            if devices != last:
                last = devices
                self.host.on_main(self._devices_changed, devices)

    def _devices_changed(self, devices):         # UI thread
        self._devices = devices
        self._resolve_selection()
        self._push_devices()
        self._push_state()

    def _push_devices(self):
        self._js("notulaDevices", self._mic_options(), self.cfg.get("mic_device") or "")

    # ---- lifecycle entry points, called by the host ----

    def on_page_loaded(self):
        """The web view finished loading the UI. Push everything it needs."""
        self._scan_devices()
        self._push_init()
        self._push_meetings()
        self._push_state()
        if recorder.LIVE_LIST and self._watch is None:
            self._watch = threading.Thread(target=self._watch_devices, daemon=True)
            self._watch.start()
        self._startup_permissions()

    def on_sleep(self):
        """The machine is about to sleep (lid closed). Close the devices now, while
        they still work: a stream carried across sleep comes back dead or not at
        all. The recording stays open, and the time asleep isn't part of it."""
        if self._asleep:
            return
        self._asleep = True
        for eng in (self.rec, self.monitor):
            if eng is not None:
                eng.suspend(wait=2.0)

    def on_wake(self):
        if not self._asleep:
            return
        self._asleep = False
        for eng in (self.rec, self.monitor):
            if eng is not None:
                eng.resume()
        if self.rec is not None and not self._stopping:
            self._toast("Back from sleep — still paused" if self.rec.paused else
                        "Back from sleep — recording again. The time asleep is left "
                        "out.", "info")
        self._push_state()

    def tick(self):
        """Heartbeat, ~10 Hz, on the UI thread."""
        self._tick_count += 1
        # fast path: stream per-source levels to the meters while recording OR testing
        src = self.rec if (self.rec is not None and self.rec.running) else self.monitor
        if src is not None:
            self._js("notulaLevels", src.levels())
        # ~2 Hz: theme auto-switch + full state snapshot
        if self._tick_count % 5 == 0:
            mode, dark = self._resolve_theme()
            if mode == "auto" and dark != self._last_dark:
                self._apply_theme()
            if (self.rec is not None and not self.rec.running
                    and self.rec_mid is not None and not self._stopping):
                self._finalize_dead_recorder()
            self._push_state()

    def dispatch(self, body):
        """A message from the page. `body` is the decoded postMessage payload."""
        try:
            action = str(body["action"])
        except Exception:
            return
        # someone is clicking, so we're awake, whether or not anyone said so
        self.on_wake()
        try:
            self._handle(action, body)
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._toast(f"Error: {e}", "err")

    # ---- permissions ----

    def _startup_permissions(self):
        """On launch, check + prompt for whatever this platform gates.

        macOS wants Microphone and (for computer audio) Screen Recording, both
        with real prompts. Windows has no prompt to raise, so `mic_status` just
        reports whether the user has switched access off and we say so.
        """
        st = permissions.mic_status()
        if st == permissions.NOT_DETERMINED:
            permissions.request_mic(
                lambda g: self.host.on_main(self._after_startup_mic, bool(g)))
        elif st in (permissions.DENIED, permissions.RESTRICTED):
            self._toast(f"Microphone is off — turn on Notula in "
                        f"{permissions.MIC_SETTINGS_PATH} so it can record you.", "warn")

        # Screen Recording powers computer-audio capture on macOS; on Windows
        # WASAPI loopback needs nothing, and screen_recording_ok() is always True.
        if self.system_on and not permissions.screen_recording_ok():
            permissions.request_screen_recording()
            self._toast(f"Allow Notula in {permissions.SCREEN_SETTINGS_PATH} to "
                        f"capture computer audio, then relaunch.", "warn")

        # Speaker labels need a HuggingFace token (local) or an OpenAI key
        # (cloud). Either is enough, so ask only when neither is set.
        if needs_credential(self.cfg):
            self._prompt_credential()

    def _prompt_credential(self):
        """Launch-time prompt for a HuggingFace token or an OpenAI key.
        Skippable — transcripts still work without either, just with no
        speaker labels.

        Asynchronous by contract. This is the one dialog the app opens *by
        itself*, with no user gesture behind it, so it must never block the
        thread that dispatches UI work: a shell that runs modals on that thread
        would freeze the whole window — including its own close button — behind a
        dialog the user may not even be able to see.
        """
        try:
            self.host.prompt_credential(self._credential_result)
        except Exception:
            self._credential_result(None)

    def _credential_result(self, value):     # UI thread
        value = (value or "").strip()
        if not value:
            self._toast("Not now — transcripts won't have speaker labels until "
                        "you add a HuggingFace token or an OpenAI key (⚙).", "warn")
            return
        kind = credential_kind(value)
        if kind == "hf":
            self.cfg["hf_token"] = value
            config.save(self.cfg)
            self._push_init()
            self._toast("HuggingFace token saved — speaker labels on this "
                        "computer ✓", "ok")
        elif kind == "openai":
            self.cfg["openai_api_key"] = value
            # With no HuggingFace token, the cloud is the only engine that can
            # label speakers, so make it the dialog's default. The dialog still
            # shows the price before every run.
            switched = not config.hf_token(self.cfg)
            if switched:
                self.cfg["engine"] = "cloud"
            config.save(self.cfg)
            self._push_init()
            self._toast("OpenAI key saved — " + (
                "transcribing defaults to OpenAI, with speaker labels. Switch "
                "per meeting in the Transcribe dialog ✓" if switched
                else "the cloud engine is ready ✓"), "ok")
        else:
            self._toast("That isn't a HuggingFace token (hf_…) or an OpenAI key "
                        "(sk-…). Nothing was saved; add one under ⚙.", "err")

    def _after_startup_mic(self, granted):
        if granted:
            self._toast("Microphone ready", "ok")
        else:
            self._toast(f"Microphone access denied — enable it later in "
                        f"{permissions.MIC_SETTINGS_PATH}.", "warn")

    # ---- pushes to the page ----

    def _push_init(self):
        mode, dark = self._resolve_theme()
        self._last_dark = dark
        token = config.hf_token(self.cfg)
        self._js("notulaInit", {
            "theme": {"mode": mode, "dark": dark},
            "settings": {
                "lang": self.cfg["lang"],
                "model": self.cfg["model"],
                "min_speakers": self.cfg["min_speakers"],
                "max_speakers": self.cfg["max_speakers"],
                "library": self.cfg["library"],
                "auto_transcribe": self.cfg["auto_transcribe"],
                "hf_ok": bool(token),
                "hf_token_masked": ("•" * 12) if self.cfg.get("hf_token") else "",
                "engine": self.cfg.get("engine") or "local",
                "cloud_model": cloud.resolve_model(self.cfg.get("cloud_model")),
                "cloud_parallel": bool(self.cfg.get("cloud_parallel", True)),
                "openai_ok": bool(config.openai_key(self.cfg)),
                "live_enabled": bool(self.cfg.get("live_enabled")),
                "live_model": self.cfg.get("live_model") or live.DEFAULT_MODEL,
                # how the meetings list was left; search and date filter are
                # deliberately not persisted — they're a momentary intent, and
                # reopening to a filtered list that hides your recordings would
                # look like they had vanished
                "meetings_collapsed": bool(self.cfg.get("meetings_collapsed")),
                "meetings_limit": int(self.cfg.get("meetings_limit") or 0),
            },
            "live_models": live.available_models(),
            # the cloud engine: what it costs per model, and whether it can run
            # (a key, and ffmpeg to prepare the upload). The page prices each
            # meeting from this before anything is sent.
            "cloud": self._cloud_summary(),
            "inputs": self._mic_options(),
            "mic_selected": self.cfg.get("mic_device") or "",
            "system_capture": self.system_on,
            "system_available": sysaudio.AVAILABLE,
            "screen_ok": permissions.screen_recording_ok(),
            # how this platform captures computer audio, so the page can explain
            # it without hardcoding either OS's story
            "system_backend": sysaudio.BACKEND,
            "system_desc": sysaudio.DESCRIPTION,
            "system_permission_hint": sysaudio.PERMISSION_HINT,
            "system_unavailable": sysaudio.UNAVAILABLE_REASON,
            # a half-finished install is the normal first-run state on Windows,
            # so the page says so rather than letting it surface as a failure
            # halfway through a meeting
            "setup": setup_summary(self.cfg),
            "version": version.VERSION,
            "platform": "Windows" if sys.platform == "win32" else "macOS",
        })

    def _push_meetings(self):
        self._js("notulaMeetings", library.list_meetings(self.cfg["library"]))

    def _push_state(self):
        recording = self.rec is not None and self.rec.running
        paused = recording and self.rec.paused
        monitoring = self.monitor is not None
        elapsed = self.rec.elapsed if self.rec else 0.0
        eng = self.rec if recording else self.monitor
        mic = (eng.mic_name if eng is not None else "") or self.mic_name
        sources = mic + ("  +  computer audio" if self.system_on else "")
        missing = eng.without_audio() if eng is not None and not paused else []
        if missing:
            what = " and ".join({"mic": "microphone", "system": "computer audio"}
                                .get(k, k) for k in missing)
            sources = f"No {what} right now — reconnecting…"
        if recording:
            header = f"{'Paused' if paused else 'Recording'}  {fmt_elapsed(elapsed)}"
            rec_tag, rec_kind = ("Paused", "warn") if paused else ("Recording", "err")
            recmeta = ("Paused — this time is left out of the recording"
                       if paused else sources)
            if missing:
                rec_kind = "warn"
        elif monitoring:
            header = "Testing input…"
            rec_tag, rec_kind = "Testing", "info"
            recmeta = sources
        elif self.tx_mid:
            header = "Transcribing…"
            rec_tag, rec_kind = "Busy", "warn"
            recmeta = ""
        else:
            header = "Idle"
            rec_tag, rec_kind = "Idle", ""
            recmeta = "Ready to record" if self.mic is not None else "No microphone found"
        self._js("notulaState", {
            "recording": recording,
            "paused": paused,
            "monitoring": monitoring,
            "elapsed": fmt_elapsed(elapsed),
            "canRecord": (not recording and not monitoring and not self.tx_mid and self.mic is not None),
            "canTest": (not recording and not self.tx_mid and self.mic is not None),
            "txId": self.tx_mid,
            "recId": self.rec_mid if recording else None,
            "recName": self.rec_name if recording else None,
            "live": {
                "on": bool(self.cfg.get("live_enabled")),
                "running": self.live is not None,
                "ready": bool(self.live is not None and self.live.ready),
                "status": self._live_status,
                "model": self.cfg.get("live_model") or live.DEFAULT_MODEL,
            },
            "progress": self._tx_progress,
            "compress": self._compress,
            "header": header,
            "recTag": rec_tag,
            "recTagKind": rec_kind,
            "recmeta": recmeta,
        })

    # ---- JS -> Python dispatch ----

    def _handle(self, action, body):
        if action == "startRecording":
            self._start_recording(str(body.get("name") or ""))
        elif action == "stopRecording":
            self._stop_recording()
        elif action == "togglePause":
            self._toggle_pause()
        elif action == "setLive":
            self._set_live(bool(body.get("value")))
        elif action == "setLiveModel":
            self._set_live_model(str(body.get("value") or ""))
        elif action == "copyLive":
            self._copy_live()
        elif action == "transcribe":
            self._transcribe(str(body.get("id") or ""),
                             lang=body.get("lang"),
                             min_speakers=body.get("min_speakers"),
                             max_speakers=body.get("max_speakers"),
                             engine=body.get("engine"),
                             cloud_model=body.get("cloud_model"),
                             parallel=body.get("parallel"))
        elif action == "toggleMonitor":
            self._toggle_monitor()
        elif action == "importAudio":
            self._import_dialog()
        elif action == "copyOutput":
            self._copy_output(str(body.get("id") or ""))
        elif action == "openOutput":
            self._open_path(library.output_path(self.cfg["library"], str(body.get("id") or "")))
        elif action == "reveal":
            self._open_path(library.folder(self.cfg["library"], str(body.get("id") or "")))
        elif action == "rename":
            self._rename(str(body.get("id") or ""), str(body.get("name") or ""))
        elif action == "delete":
            self._delete(str(body.get("id") or ""))
        elif action == "pickMic":
            self._pick_mic(body.get("device"))
        elif action == "setSystemCapture":
            self._set_system_capture(bool(body.get("value")))
        elif action == "setMute":
            self._set_mute(str(body.get("kind") or ""), bool(body.get("muted")))
        elif action == "setField":
            self._set_field(str(body.get("key")), body.get("value"))
        elif action == "setLang":
            self._set_lang(str(body.get("value") or ""))
        elif action == "setToken":
            self._set_token(str(body.get("value") or ""))
        elif action == "setOpenAIKey":
            self._set_openai_key(str(body.get("value") or ""))
        elif action == "setEngine":
            self._set_engine(str(body.get("value") or ""))
        elif action == "setCloudModel":
            self._set_cloud_model(str(body.get("value") or ""))
        elif action == "setAuto":
            self.cfg["auto_transcribe"] = bool(body.get("value"))
            config.save(self.cfg)
        elif action == "setMeetingsView":
            self._set_meetings_view(body)
        elif action == "systemHelp":
            self._system_help()
        elif action == "setupHelp":
            self._setup_help()
        elif action == "installDeps":
            self._install_deps(bool(body.get("live")))
        elif action == "cancelDeps":
            self._cancel_deps()
        elif action == "pickLibrary":
            self._pick_library()
        elif action == "setLibrary":
            self._set_library(str(body.get("value") or ""))
        elif action == "openLibrary":
            self._open_path(self.cfg["library"])
        elif action == "compressAudio":
            self._compress_audio()
        elif action == "refresh":
            self._scan_devices(refresh=True)
            self._push_init()
            self._push_meetings()
            self._toast("Refreshed")
        elif action == "setTheme":
            mode = str(body.get("mode") or "auto")
            if mode in ("auto", "light", "dark"):
                self.cfg["theme"] = mode
                config.save(self.cfg)
                self._apply_theme()
        elif action == "quit":
            self.host.close()

    # ---- recording ----

    def _ensure_mic(self, on_ok):
        """Run on_ok() once microphone access is granted; otherwise guide the user.
        Triggers the OS prompt when the decision hasn't been made yet (macOS);
        on Windows there is no prompt, so the status is already final."""
        st = permissions.mic_status()
        if st == permissions.AUTHORIZED:
            on_ok()
        elif st == permissions.NOT_DETERMINED:
            self._toast("Asking for microphone access…")
            permissions.request_mic(
                lambda g: self.host.on_main(self._mic_result, bool(g), on_ok))
        else:
            self._mic_denied()

    def _mic_result(self, granted, on_ok):
        if granted:
            on_ok()
        else:
            self._mic_denied()

    def _start_recording(self, name):
        if self.rec is not None or self.tx_mid:
            return
        if self.monitor is not None:
            self._stop_monitor()
        if self.mic is None:
            self._toast("No microphone available", "err")
            return
        self._ensure_mic(lambda: self._begin_recording(name))

    def _mic_denied(self):
        self._toast(f"Microphone access is off. Opening {permissions.MIC_SETTINGS_PATH} "
                    f"— turn it on for the app, then Record again.", "err")
        permissions.open_privacy_pane("Microphone")

    def _begin_recording(self, name):
        root = self.cfg["library"]
        mid = library.create_meeting(root, name, self.mic_name)
        folder = library.folder(root, mid)
        specs = [{"kind": "mic", "device": self.cfg.get("mic_device")}]
        if self.system_on:
            if permissions.screen_recording_ok():
                specs.append({"kind": "system", "system": True})
            else:
                permissions.request_screen_recording()
                self._toast(f"Grant {permissions.SCREEN_SETTINGS_PATH}, then record "
                            f"again to capture computer audio. Microphone only for "
                            f"now.", "warn")
        engine = recorder.RecordingEngine(specs, folder, on_event=self._capture_event)
        for kind, muted in self._mute.items():
            engine.set_mute(kind, muted)
        try:
            engine.start()
        except Exception as e:
            library.update_meta(root, mid, status=library.ERROR, warning=str(e))
            self._toast(f"Could not start recording: {e}", "err")
            self._push_meetings()
            return
        self.rec = engine
        self.rec_mid = mid
        self.rec_name = library.read_meta(root, mid).get("name") or ""
        self.rec_seq += 1
        self._live_lines, self._live_base, self._live_pending = [], [], ""
        self._pending_rename = None
        self._push_live()
        if self.cfg.get("live_enabled"):
            self._start_live()
        self._push_state()
        self._push_meetings()
        # confirm audio is actually flowing (mic permission / device busy) off the UI thread
        threading.Thread(target=self._await_start, args=(self.rec_seq,), daemon=True).start()

    def _await_start(self, seq):
        rec = self.rec                       # snapshot: UI thread may clear self.rec
        ok = rec.wait_until_started() if rec else False
        self.host.on_main(self._on_started, seq, ok)

    def _on_started(self, seq, ok):
        # a stop (or a superseding start) already in flight owns finalization.
        # keyed on the session counter, not the id — a rename changes the id.
        if self.rec_seq != seq or self.rec is None or self._stopping:
            return
        if ok:
            src = "mic + computer audio" if self.system_on else "microphone"
            self._toast(f"Recording {src}…", "ok")
        else:
            rec, mid = self.rec, self.rec_mid
            self._stop_live()
            self.rec, self.rec_mid, self.rec_name = None, None, ""
            # Forgetting the engine isn't enough: it goes on trying to open the
            # microphone and the screen capture until it's told to stop.
            threading.Thread(target=rec.stop_streams, daemon=True).start()
            why = rec.failure
            library.update_meta(self.cfg["library"], mid, status=library.ERROR,
                                warning="recording did not start" + (f": {why}" if why else ""))
            self._toast("Recording didn't start" + (f" ({why})" if why else "")
                        + f" — check the microphone, and its access in "
                        f"{permissions.MIC_SETTINGS_PATH}.", "err")
            self._push_meetings()
        self._push_state()

    def _toggle_pause(self):
        """Pause/resume the running recording. Paused time is dropped at the
        capture callback, so it's absent from audio.wav and the timer freezes —
        as opposed to Mute, which records silence and keeps the timeline."""
        if self.rec is None or self.rec_mid is None or self._stopping:
            return
        if not self.rec.running:
            return
        paused = not self.rec.paused
        self.rec.set_paused(paused)
        library.update_meta(self.cfg["library"], self.rec_mid,
                            status=library.PAUSED if paused else library.RECORDING)
        self._toast("Paused — nothing is being recorded until you resume" if paused
                    else "Recording again", "warn" if paused else "ok")
        self._push_state()
        self._push_meetings()

    def _stop_recording(self):
        if self.rec is None or self.rec_mid is None or self._stopping:
            return
        self._stopping = True
        rec, mid = self.rec, self.rec_mid
        self._stop_live(mid)      # detaches the tap and writes live.txt off-thread
        self._toast("Finishing recording…")
        threading.Thread(target=self._do_stop, args=(rec, mid), daemon=True).start()

    def _do_stop(self, rec, mid):
        final = rec.stop()
        if os.path.exists(final):
            duration = pipeline.probe_duration(pipeline.Path(final)) or rec.elapsed
        else:
            duration = rec.elapsed
        # the source tracks are kept beside the mix; store them as FLAC too
        for wav in library.wav_files(rec.folder):
            try:
                pipeline.compress_wav(wav)
            except (pipeline.PipelineError, OSError):
                pass          # the WAV stays, and Settings offers it again
        self.host.on_main(self._on_stopped, mid, duration)

    def _on_stopped(self, mid, duration):
        root = self.cfg["library"]
        # The recorder state has to be cleared even if the bookkeeping write
        # fails, or the app wedges: _start_recording, _stop_recording,
        # _toggle_pause and the dead-recorder salvage all bail out early while
        # self.rec / self._stopping are still set, so a single failed meta.json
        # write would mean no further recording until a restart. The audio
        # itself is already safely on disk by this point.
        try:
            library.update_meta(root, mid, status=library.RECORDED, duration=duration)
        except OSError as e:
            self._toast(f"Recording saved, but its details couldn't be written: {e}",
                        "err")
        finally:
            self.rec, self.rec_mid, self.rec_name = None, None, ""
            self._stopping = False
            self._tx_progress = None
        # A rename asked for mid-recording that couldn't move the folder while
        # the WAVs were open. They're closed now, so finish the job.
        pending, self._pending_rename = self._pending_rename, None
        if pending:
            try:
                mid = library.rename_meeting(root, mid, pending)
            except (OSError, ValueError):
                pass          # the display name is already right; keep the folder
        self._push_state()
        self._push_meetings()
        self._toast(f"Saved · {fmt_elapsed(duration)}", "ok")
        if self.cfg.get("auto_transcribe"):
            self._transcribe(mid)

    def _capture_event(self, src, what):          # a source's own thread
        self.host.on_main(self._on_capture_event, src, what)

    def _on_capture_event(self, src, what):
        """Say what happened to a source, once, while it still matters."""
        engines = [e for e in (self.rec, self.monitor) if e is not None]
        if self._stopping or not any(src in e.sources for e in engines):
            return
        mic = src.kind == "mic"
        if what == "lost":
            self._toast("Microphone disconnected — looking for another. The recording "
                        "is still running." if mic else
                        "Computer audio stopped — reconnecting…", "warn")
        elif what == "back":
            self._toast(f"Microphone is now {src.device}" if mic
                        else "Computer audio is back", "ok")
        elif what == "gone":
            self._toast(f"{'Microphone' if mic else 'Computer audio'} is off for this "
                        f"recording: {src.error}", "warn")
        self._push_state()

    def _finalize_dead_recorder(self):
        """Every source has been without a device for minutes (see track.py).
        Salvage what was written and settle the UI instead of recording nothing
        for the rest of the day."""
        self._stopping = True
        rec, mid = self.rec, self.rec_mid
        self._stop_live(mid)

        def finish():                             # mixing can take a while
            try:
                final = rec.stop()
                dur = (pipeline.probe_duration(pipeline.Path(final))
                       if os.path.exists(final) else rec.elapsed)
            except Exception:
                dur = 0.0
            self.host.on_main(self._dead_recorder_done, mid, dur)
        threading.Thread(target=finish, daemon=True).start()

    def _dead_recorder_done(self, mid, dur):
        self.rec, self.rec_mid, self.rec_name = None, None, ""
        self._stopping = False
        saved = bool(dur and dur > 0.5)
        library.update_meta(self.cfg["library"], mid,
                            status=library.RECORDED if saved else library.ERROR,
                            duration=dur or 0,
                            warning=None if saved else "input device stopped")
        self._toast("Recording ended — input device stopped" if saved
                    else "Recording lost — input device stopped",
                    "warn" if saved else "err")
        self._push_meetings()

    # ---- live transcription (optional, toggleable at any time) ----

    def _start_live(self):
        """Attach the live tier to the running recording. Best-effort: any
        failure reports through _live_status_cb and leaves recording alone."""
        if self.live is not None or self.rec is None or not self.rec.running:
            return
        key = live.resolve_model(self.cfg.get("live_model") or live.DEFAULT_MODEL)
        if key != self.cfg.get("live_model"):
            self.cfg["live_model"] = key          # requested model isn't installed
            config.save(self.cfg)
        lt = live.LiveTranscriber(
            key, self.cfg["lang"],
            on_update=lambda lines, pend: self.host.on_main(self._live_update, lines, pend),
            on_status=lambda kind, msg: self.host.on_main(self._live_status_cb, kind, msg),
            # You/Them comes from the energy split between the two capture
            # sources, so it's only meaningful when both are actually running.
            attribute=bool(self.system_on),
        )
        self.live = lt
        lt.start()
        self.rec.set_tap(lt.feed)   # buffers while the model loads — no lost audio
        self._push_state()

    def _stop_live(self, mid=None):
        """Detach the live tier and persist live.txt off the UI thread."""
        lt, self.live = self.live, None
        if lt is None:
            return
        if self.rec is not None:
            try:
                self.rec.set_tap(None)
            except Exception:
                pass
        self._live_base = list(self._live_lines)   # survive a model switch
        self._live_status = ""
        # snapshot the lines for the writer: starting another recording resets
        # _live_lines on the UI thread, and this thread outlives that
        threading.Thread(target=self._finish_live,
                         args=(lt, mid, list(self._live_lines)), daemon=True).start()

    def _finish_live(self, lt, mid, lines):
        try:
            lt.stop()
        except Exception:
            pass
        if not mid:
            return
        text = "\n".join(l["text"] if not l.get("who") else f"{l['who']}: {l['text']}"
                         for l in lines if (l.get("text") or "").strip())
        if not text.strip():
            return
        try:
            with open(library.path(self.cfg["library"], mid, library.LIVE),
                      "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass

    def _live_update(self, lines, pending):        # UI thread
        self._live_lines = self._live_base + list(lines)
        self._live_pending = pending
        self._push_live()

    def _live_status_cb(self, kind, msg):          # UI thread
        self._live_status = msg or ""
        if kind == "error":
            self._toast(f"Live transcript unavailable: {msg}", "warn")
            self.live = None
        self._push_state()

    def _push_live(self):
        # its own channel: the transcript changes on the live tier's cadence, not
        # the 2 Hz UI heartbeat, and re-sending it at 2 Hz would be wasteful
        self._js("notulaLive", {
            "lines": self._live_lines[-80:],
            "pending": self._live_pending,
            "total": len(self._live_lines),
        })

    def _set_live(self, on):
        self.cfg["live_enabled"] = bool(on)
        config.save(self.cfg)
        if on:
            if self.rec is not None and self.rec.running:
                if self.live is None:
                    self._start_live()
            else:
                self._toast("Live transcript on — it starts with your next recording",
                            "info")
        else:
            if self.live is not None:
                self._stop_live(self.rec_mid)
                self._toast("Live transcript off — the recording is unaffected", "info")
        self._push_state()

    def _set_live_model(self, key):
        if key not in live.MODELS:
            return
        p = live.model_path(key)
        if not p or not p.exists():
            self._toast(f"{live.MODELS[key]['label']} isn't installed — download "
                        f"{live.MODELS[key]['file']} into the whisper models "
                        f"folder first.", "warn")
            self._push_init()
            return
        if key == self.cfg.get("live_model"):
            return
        self.cfg["live_model"] = key
        config.save(self.cfg)
        self._push_init()
        if self.live is not None:      # restart on the new model, keeping the text
            self._stop_live(None)
            self._toast(f"Switching live model to "
                        f"{live.MODELS[key]['label'].split(' —')[0]}…", "info")
            self.host.on_main(self._start_live)
        self._push_state()

    def _copy_live(self):
        text = "\n".join(l["text"] if not l.get("who") else f"{l['who']}: {l['text']}"
                         for l in self._live_lines if (l.get("text") or "").strip())
        if self._live_pending:
            text = (text + "\n" + self._live_pending).strip()
        if not text:
            self._toast("Nothing transcribed yet", "warn")
            return
        self.host.copy_text(text)
        self._toast("Live transcript copied", "ok")

    # ---- input monitor (test devices without recording) ----

    def _toggle_monitor(self):
        if self.monitor is not None:
            self._stop_monitor()
            return
        if self.rec is not None or self.tx_mid:
            return
        if self.mic is None:
            self._toast("No microphone available", "err")
            return
        self._ensure_mic(self._begin_monitor)

    def _begin_monitor(self):
        if self.monitor is not None or self.rec is not None:
            return
        specs = [{"kind": "mic", "device": self.cfg.get("mic_device")}]
        if self.system_on and permissions.screen_recording_ok():
            specs.append({"kind": "system", "system": True})
        eng = recorder.RecordingEngine(specs, self.cfg["library"], write=False,
                                       on_event=self._capture_event)
        for kind, muted in self._mute.items():
            eng.set_mute(kind, muted)
        try:
            eng.start()
        except Exception as e:
            self._toast(f"Couldn't open input: {e}", "err")
            return
        self.monitor = eng
        self._push_state()
        self._toast("Testing input — the meters should move as sound comes in", "ok")

    def _stop_monitor(self):
        m, self.monitor = self.monitor, None
        if m is not None:
            # off the UI thread: a device that has just gone can be slow to close
            threading.Thread(target=m.stop_streams, daemon=True).start()
        self._push_state()

    # ---- import a pre-recorded file ----

    def _import_dialog(self):
        # asynchronous for the same reason as pick_folder — see _pick_library
        self.host.pick_media_file(MEDIA_EXTS, self._import_picked)

    def _import_picked(self, path):             # UI thread
        if path:
            self._import_path(path)

    def import_path(self, path):
        """Public: the host calls this for drag-and-drop and 'open with'."""
        self._import_path(path)

    def _import_path(self, path):
        if not path or not os.path.exists(path):
            self._toast("File not found", "warn")
            return
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        if ext not in MEDIA_EXTS:
            self._toast(f"“{os.path.basename(path)}” isn't an audio or video file", "warn")
            return
        if self.tx_mid or self.rec is not None:
            self._toast("Busy — finish the current task first", "warn")
            return
        name = os.path.splitext(os.path.basename(path))[0]
        root = self.cfg["library"]
        mid = library.create_meeting(root, name, "imported")
        library.update_meta(root, mid, status=library.IMPORTING)
        self._push_meetings()
        self._toast(f"Importing “{name}”…")
        threading.Thread(target=self._do_import, args=(mid, path), daemon=True).start()

    def _do_import(self, mid, path):
        dst = library.audio_path(self.cfg["library"], mid)
        ok, err = pipeline.convert_audio(path, dst)
        dur = pipeline.probe_duration(pipeline.Path(dst)) if ok and os.path.exists(dst) else 0.0
        self.host.on_main(self._import_done, mid, ok, dur, err)

    def _import_done(self, mid, ok, dur, err):
        if ok:
            library.update_meta(self.cfg["library"], mid,
                                status=library.RECORDED, duration=dur)
            self._toast(f"Imported · {fmt_elapsed(dur)} — ready to transcribe", "ok")
        else:
            library.update_meta(self.cfg["library"], mid,
                                status=library.ERROR, warning=err or "import failed")
            self._toast(f"Import failed: {err}", "err")
        self._push_meetings()

    # ---- compressing older recordings ----

    def _compress_audio(self):
        """Settings → Compress: every WAV in the library becomes a FLAC of the
        same samples. New recordings are FLAC already; this is for older ones."""
        if self._compress is not None:
            return
        root = self.cfg["library"]
        idle = (library.RECORDED, library.TRANSCRIBED, library.ERROR)
        jobs = [(m["id"], wav) for m in library.list_meetings(root)
                if m["id"] not in (self.rec_mid, self.tx_mid) and m["status"] in idle
                for wav in library.wav_files(library.folder(root, m["id"]))]
        if not jobs:
            self._toast("Nothing to compress — every recording is already compressed")
            return
        self._compressing = {mid for mid, _ in jobs}
        self._compress = {"done": 0, "total": len(jobs)}
        self._push_state()
        threading.Thread(target=self._do_compress, args=(jobs,), daemon=True).start()

    def _do_compress(self, jobs):                 # worker thread
        freed, failed = 0, []
        for i, (mid, wav) in enumerate(jobs):
            try:
                freed += pipeline.compress_wav(wav)
            except (pipeline.PipelineError, OSError) as e:
                failed.append(f"{os.path.basename(wav)} in {mid}: {e}")
            self.host.on_main(self._compress_progress, i + 1)
        self.host.on_main(self._compress_done, freed, failed)

    def _compress_progress(self, done):
        if self._compress is not None:
            self._compress["done"] = done
            self._push_state()

    def _compress_done(self, freed, failed):
        meetings = len(self._compressing)
        self._compress, self._compressing = None, set()
        self._push_state()
        self._push_meetings()
        mb = freed / 1e6
        size = (f"{mb / 1000:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB" if mb >= 1
                else "under 1 MB")
        if failed:
            for line in failed:
                log.warning("compress: %s", line)
            self._toast(f"Freed {size}, but {len(failed)} file(s) stayed WAV — "
                        f"first: {failed[0]}", "warn")
        else:
            self._toast(f"Compressed {meetings} recording{'s' if meetings != 1 else ''}"
                        f" · freed {size}, no quality lost", "ok")

    # ---- transcription ----

    def _transcribe(self, mid, lang=None, min_speakers=None, max_speakers=None,
                    engine=None, cloud_model=None, parallel=None):
        if not mid or self.tx_mid or self.rec is not None:
            return
        if mid in self._compressing:
            self._toast("That recording is being compressed — transcribe it once "
                        "that finishes.", "warn")
            return
        # per-transcription settings from the dialog also become the saved defaults
        changed = False
        if lang:
            self.cfg["lang"] = str(lang).strip()[:8] or "id"
            changed = True
        if engine in ("local", "cloud"):
            self.cfg["engine"] = engine
            changed = True
        if cloud_model in cloud.MODELS:
            self.cfg["cloud_model"] = cloud_model
            changed = True
        if isinstance(parallel, bool):
            # only a diarizing model uses it, but it's remembered either way so
            # the dialog comes back the way it was left
            self.cfg["cloud_parallel"] = parallel
            changed = True
        for key, val in (("min_speakers", min_speakers), ("max_speakers", max_speakers)):
            if val is not None:
                lo, hi = config._NUM_BOUNDS[key]
                try:
                    self.cfg[key] = min(hi, max(lo, int(val)))
                    changed = True
                except (TypeError, ValueError):
                    pass
        if changed:
            config.save(self.cfg)
        root = self.cfg["library"]
        wav = library.audio_path(root, mid)
        if not os.path.exists(wav):
            self._toast("No recording found for that meeting", "err")
            return
        use_cloud = self.cfg.get("engine") == "cloud"
        if use_cloud:
            # Money leaves the account the moment the upload lands, so the
            # things that would make it fail are checked here, not in the worker.
            if not config.openai_key(self.cfg):
                self._toast("The cloud engine needs an OpenAI API key — add one "
                            "under ⚙, or switch the engine back to this computer.",
                            "err")
                return
            if not os.path.exists(pipeline.FFMPEG):
                self._toast("ffmpeg is needed to prepare the upload — see the "
                            "setup notice above.", "err")
                return
        # Mark it busy before claiming it: if this write fails after tx_mid is
        # set, no worker exists to ever clear it and the app can neither record
        # nor transcribe again.
        try:
            library.update_meta(root, mid, status=library.TRANSCRIBING, warning=None)
        except OSError as e:
            self._toast(f"Could not start transcription: {e}", "err")
            return
        self.tx_mid = mid
        self._tx_progress = {"id": mid, "frac": 0.0, "msg": "starting…"}
        self._tx_cancel = threading.Event()
        if use_cloud:
            est = self._estimate(mid)
            model = cloud.resolve_model(self.cfg.get("cloud_model"))
            what = (f"for the remaining {fmt_elapsed(est['seconds'])} — "
                    f"{fmt_elapsed(est['saved'])} is saved from the last attempt"
                    if est.get("saved") else f"for {fmt_elapsed(est['seconds'])}")
            par = cloud.runs_parallel(model, self.cfg.get("cloud_parallel", True))
            mins = max(1, round(cloud.eta_seconds(est["seconds"], model, par) / 60))
            self._toast(f"Sending to OpenAI ({model}) · {est['text']} {what} · "
                        f"takes about {mins} min"
                        + ("" if par else ", one part at a time"), "info")
        self._push_state()
        self._push_meetings()
        threading.Thread(target=self._do_transcribe, args=(mid, wav, use_cloud),
                         daemon=True).start()

    def _estimate(self, mid) -> dict:
        """What the cloud engine would charge for this meeting: its length from
        meta.json (or the file itself if meta has none), less what an earlier,
        interrupted run already paid for, at the rate this user's runs have
        actually cost when there is one."""
        root = self.cfg["library"]
        secs = library.describe(root, mid).get("seconds") or 0
        if not secs:
            secs = pipeline.probe_duration(pipeline.Path(library.audio_path(root, mid)))
        model = cloud.resolve_model(self.cfg.get("cloud_model"))
        saved = cloud.saved_seconds(library.folder(root, mid), model, self.cfg["lang"])
        est = cloud.estimate(max(0.0, secs - saved), model,
                             (self.cfg.get("cloud_rates") or {}).get(model))
        est["saved"] = saved
        return est

    def _do_transcribe(self, mid, wav, use_cloud=False):
        root = self.cfg["library"]
        out_dir = library.folder(root, mid)
        token = config.hf_token(self.cfg)

        def on_progress(stage, frac, msg):        # WORKER thread
            self.host.on_main(self._tx_progress_update, mid, frac, msg)

        try:
            if use_cloud:
                result = cloud.transcribe_meeting(
                    wav, out_dir,
                    model=self.cfg.get("cloud_model"),
                    key=config.openai_key(self.cfg),
                    lang=self.cfg["lang"],
                    progress_cb=on_progress,
                    on_proc=self._set_tx_proc,
                    cancel=self._tx_cancel,
                    parallel=bool(self.cfg.get("cloud_parallel", True)),
                )
            else:
                result = pipeline.transcribe_meeting(
                    wav, out_dir,
                    lang=self.cfg["lang"],
                    min_speakers=self.cfg["min_speakers"] or None,
                    max_speakers=self.cfg["max_speakers"] or None,
                    model=self.cfg["model"],
                    hf_token=token,
                    diarize=True,
                    progress_cb=on_progress,
                    on_proc=self._set_tx_proc,
                )
            self.host.on_main(self._tx_done, mid, result)
        except pipeline.PipelineError as e:
            self.host.on_main(self._tx_failed, mid, str(e))
        except Exception as e:                     # pragma: no cover
            self.host.on_main(self._tx_failed, mid, f"unexpected error: {e}")

    def _set_tx_proc(self, proc):
        self._tx_proc = proc     # worker thread; plain assignment so teardown can kill it

    def _tx_progress_update(self, mid, frac, msg):
        if self.tx_mid == mid:
            self._tx_progress = {"id": mid, "frac": frac, "msg": msg}

    def _tx_done(self, mid, result):
        root = self.cfg["library"]
        is_cloud = result.get("engine") == "cloud"
        try:
            library.update_meta(
                root, mid, status=library.TRANSCRIBED,
                duration=result.get("duration") or 0,
                diarized=bool(result.get("diarized")),
                warning=result.get("warning"),
                engine="cloud" if is_cloud else "local",
                model=result.get("model") or self.cfg["model"],
                cost_usd=(round(float(result.get("cost_usd") or 0), 4)
                          if is_cloud else None),
            )
        except OSError as e:      # see _on_stopped: never leave tx_mid stuck
            self._toast(f"Transcribed, but its details couldn't be written: {e}", "err")
        finally:
            self.tx_mid = None
            self._tx_progress = None
            self._tx_proc = None
        if is_cloud:
            self._learn_rate(result)
        self._push_state()
        self._push_meetings()
        if is_cloud:
            cost = cloud.fmt_usd(float(result.get("cost_usd") or 0))
            tail = (f" · OpenAI cost {cost}" if not result.get("cost_estimated")
                    else f" · OpenAI, about {cost}")
            if result.get("diarized"):
                self._toast(f"Transcribed with speakers ✓{tail}", "ok")
            else:
                self._toast(f"Transcribed (plain — {result.get('warning') or 'no speaker labels'})"
                            f"{tail}", "warn")
            return
        if result.get("diarized"):
            self._toast("Transcribed with speakers ✓", "ok")
        else:
            why = result.get("warning") or "no diarization"
            low = why.lower()
            if any(k in low for k in ("auth", "token", "401", "403", "gated", "permission")):
                self._toast("Transcribed, but diarization couldn't authenticate — "
                            "check your token and that you accepted the model terms "
                            "at huggingface.co/pyannote/speaker-diarization-community-1.",
                            "warn")
            else:
                self._toast(f"Transcribed (plain — {why})", "warn")

    def _learn_rate(self, result):
        """Fold what this run really cost per minute into the rate the next
        estimate uses. Only exact costs count, and only runs long enough to be
        representative; averaged with the previous figure so one unusually
        quiet or talkative meeting doesn't swing it."""
        if result.get("cost_estimated"):
            return
        mins = float(result.get("duration") or 0) / 60.0
        cost = float(result.get("cost_usd") or 0)
        model = result.get("model")
        if mins < 1.0 or cost <= 0 or model not in cloud.MODELS:
            return
        if cloud.MODELS[model]["billing"] == "duration":
            return                      # billed by length: the rate is already exact
        seen = cost / mins
        rates = dict(self.cfg.get("cloud_rates") or {})
        old = rates.get(model)
        rates[model] = round((old + seen) / 2.0 if old else seen, 6)
        self.cfg["cloud_rates"] = rates
        config.save(self.cfg)
        self._push_init()

    def _tx_failed(self, mid, err):
        summary = error_summary(err)
        # The full text is the only thing that says *why* — whisper prints its
        # real complaint on the last line, and the first is our own prefix.
        log.error("transcription failed for %s:\n%s", mid, err)
        try:
            library.update_meta(self.cfg["library"], mid, status=library.ERROR,
                                warning=summary)
        except OSError:           # see _on_stopped: never leave tx_mid stuck
            pass
        finally:
            self.tx_mid = None
            self._tx_progress = None
            self._tx_proc = None
        self._push_state()
        self._push_meetings()
        self._toast(f"Transcription failed: {summary}", "err")

    # ---- meeting actions ----

    def _copy_output(self, mid):
        p = library.output_path(self.cfg["library"], mid)
        if not os.path.exists(p):
            self._toast("No output.txt yet", "warn")
            return
        try:
            with open(p, encoding="utf-8") as fh:
                text = fh.read()
        except OSError as e:
            self._toast(f"Could not read output: {e}", "err")
            return
        self.host.copy_text(text)
        self._toast("Copied output.txt to clipboard", "ok")

    def _open_path(self, path):
        if not path or not os.path.exists(path):
            self._toast("Not found", "warn")
            return
        osutil.open_path(path)

    def _rename(self, mid, name):
        """Rename a meeting — its display name and the folder it's saved in.

        Renaming the in-progress recording is explicitly supported: the folder
        moves out from under the open WAV handles (which keep writing into it),
        and the engine is repointed so the mixdown at stop lands in the renamed
        session. A meeting that a *subprocess* is writing into (transcribing,
        importing) or one already being finalized can't move, so those wait.
        """
        root = self.cfg["library"]
        name = library.clean_name(name)
        if not mid:
            return
        if not name:
            self._toast("A meeting needs a name", "warn")
            self._push_meetings()
            return
        meta = library.read_meta(root, mid)
        if not meta:
            self._toast("That meeting no longer exists", "warn")
            self._push_meetings()
            return
        if name == (meta.get("name") or ""):
            self._push_meetings()          # no-op: just resync the row
            return

        recording = (mid == self.rec_mid and self.rec is not None and not self._stopping)
        if (mid == self.tx_mid or meta.get("status") == library.IMPORTING
                or mid in self._compressing
                or (mid == self.rec_mid and not recording)):
            self._toast("That meeting is busy — rename it once it finishes.", "warn")
            self._push_meetings()
            return

        try:
            new_mid = library.rename_meeting(root, mid, name)
        except ValueError as e:
            self._toast(f"Rename failed: {e}", "err")
            self._push_meetings()
            return
        except OSError as e:
            if not recording:
                self._toast(f"Rename failed: {e}", "err")
                self._push_meetings()
                return
            # Renaming the meeting being recorded is a supported gesture, but on
            # Windows the folder can't move while its WAVs are open. Take the
            # half we can do now — the display name — and move the folder once
            # the recording stops and the handles are closed.
            try:
                library.rename_meeting(root, mid, name, move=False)
            except (OSError, ValueError) as e2:
                self._toast(f"Rename failed: {e2}", "err")
                self._push_meetings()
                return
            self._pending_rename = name
            self.rec_name = name
            self._toast(f"Renamed to “{name}” — the folder follows when you stop",
                        "ok")
            self._push_state()
            self._push_meetings()
            return

        if recording:
            self.rec.relocate(library.folder(root, new_mid))
            self.rec_mid = new_mid
            self.rec_name = name
        self._toast(f"Renamed to “{name}”" + (" — the recording follows" if recording else ""),
                    "ok")
        self._push_state()
        self._push_meetings()

    def _delete(self, mid):
        if not mid or mid in (self.rec_mid, self.tx_mid) or mid in self._compressing:
            self._toast("That meeting is busy", "warn")
            return
        folder = library.folder(self.cfg["library"], mid)
        if not os.path.isdir(folder):
            return
        meta = library.read_meta(self.cfg["library"], mid)
        if not self.host.confirm(f"Delete “{meta.get('name', mid)}” and its recording?",
                                 "This permanently removes the folder and cannot be undone."):
            return
        try:
            shutil.rmtree(folder)
            self._toast("Deleted")
        except OSError as e:
            self._toast(f"Delete failed: {e}", "err")
        self._push_meetings()

    # ---- settings ----

    def _pick_mic(self, key):
        self.cfg["mic_device"] = key if isinstance(key, str) and key else None
        self._resolve_selection()
        config.save(self.cfg)
        for eng in (self.rec, self.monitor):      # a running one moves over to it
            if eng is not None:
                eng.choose_mic(self.cfg["mic_device"])
        self._push_devices()

    def _set_system_capture(self, on):
        self.cfg["system_capture"] = bool(on)
        config.save(self.cfg)
        self._resolve_selection()
        if on and sysaudio.AVAILABLE and not permissions.screen_recording_ok():
            permissions.request_screen_recording()
            self._toast(f"Computer audio needs {permissions.SCREEN_SETTINGS_PATH} — "
                        f"grant it, then it captures on your next recording.", "info")
        self._push_state()

    def _set_meetings_view(self, body):
        """Remember how the meetings list was left — folded, and how many rows.

        Saved without pushing anything back: the page already shows what the user
        just did, and a re-render would fight their typing in the search box.
        """
        if "collapsed" in body:
            self.cfg["meetings_collapsed"] = bool(body.get("collapsed"))
        if "limit" in body:
            lo, hi = config._NUM_BOUNDS["meetings_limit"]
            try:
                self.cfg["meetings_limit"] = min(hi, max(lo, int(body.get("limit"))))
            except (TypeError, ValueError):
                pass
        config.save(self.cfg)

    def _set_mute(self, kind, muted):
        if kind not in ("mic", "system"):
            return
        self._mute[kind] = muted
        for eng in (self.rec, self.monitor):
            if eng is not None:
                eng.set_mute(kind, muted)

    def _set_field(self, key, value):
        if key not in ("min_speakers", "max_speakers"):
            return
        lo, hi = config._NUM_BOUNDS[key]
        try:
            v = int(round(float(value)))
        except (TypeError, ValueError):
            self._js("notulaField", key, self.cfg[key])
            self._toast(f"{key.replace('_', ' ')} must be a number", "warn")
            return
        v = min(hi, max(lo, v))
        self.cfg[key] = v
        config.save(self.cfg)
        self._js("notulaField", key, v)

    def _set_lang(self, value):
        value = (value or "").strip()[:8] or "id"
        self.cfg["lang"] = value
        config.save(self.cfg)

    def _set_token(self, value):
        value = (value or "").strip()
        # ignore the masked placeholder echoed back unchanged
        if value and set(value) == {"•"}:
            return
        self.cfg["hf_token"] = value
        config.save(self.cfg)
        self._push_init()
        self._toast("Token saved" if value else "Token cleared",
                    "ok" if value else "info")

    def _set_openai_key(self, value):
        value = (value or "").strip()
        if value and set(value) == {"•"}:      # the masked placeholder, echoed back
            return
        self.cfg["openai_api_key"] = value
        config.save(self.cfg)
        self._push_init()
        self._toast("OpenAI key saved" if value else "OpenAI key cleared",
                    "ok" if value else "info")

    def _set_engine(self, value):
        if value not in ("local", "cloud"):
            return
        self.cfg["engine"] = value
        config.save(self.cfg)
        self._push_init()
        if value == "cloud" and not config.openai_key(self.cfg):
            self._toast("Cloud engine selected — add your OpenAI API key below "
                        "before transcribing.", "warn")

    def _set_cloud_model(self, value):
        if value not in cloud.MODELS:
            return
        self.cfg["cloud_model"] = value
        config.save(self.cfg)
        self._push_init()

    def _cloud_summary(self) -> dict:
        return {
            "models": cloud.available_models(self.cfg.get("cloud_rates")),
            "chunk_s": cloud.CHUNK_S,
            "concurrency": cloud.CONCURRENCY,
            "key_ok": bool(config.openai_key(self.cfg)),
            "ffmpeg_ok": os.path.exists(pipeline.FFMPEG),
            "ok": bool(config.openai_key(self.cfg)) and os.path.exists(pipeline.FFMPEG),
            "prices_checked": cloud.PRICES_CHECKED,
            "keys_url": cloud.KEYS_URL,
        }

    def _pick_library(self):
        """Browse for a library folder.

        Asynchronous, like every other dialog: the host puts a modal on screen,
        and blocking the dispatch thread behind one that may have opened *behind*
        the main window is how the whole UI freezes with no visible cause.
        """
        self.host.pick_folder("Use folder", self._library_picked)

    def _library_picked(self, path):            # UI thread
        if path:
            self._set_library(path)

    def _set_library(self, path):
        """Point the library at `path`, typed or browsed.

        Verified before it's committed: a path that can't be created or written
        to would otherwise be saved and then fail at the worst possible moment —
        when a recording tries to land in it.
        """
        path = os.path.expanduser((path or "").strip())
        if not path:
            self._toast("A library folder needs a path", "warn")
            self._push_init()
            return
        path = os.path.abspath(path)
        if os.path.normcase(path) == os.path.normcase(self.cfg["library"]):
            self._push_init()                   # no change; just resync the field
            return
        try:
            library.ensure_root(path)
            probe = os.path.join(path, ".notula-write-test")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("")
            os.unlink(probe)
        except OSError as e:
            self._toast(f"Can't use that folder: {e}", "err")
            self._push_init()                   # snap the field back to reality
            return
        self.cfg["library"] = path
        config.save(self.cfg)
        self._push_init()
        self._push_meetings()
        self._toast(f"Library folder is now {path} — existing meetings stay where "
                    f"they are", "ok")

    # ---- installing the external tools, from inside the app ----

    def _install_deps(self, live_models=False):
        """Download ffmpeg / whisper / models without leaving the window.

        Runs on a worker thread: this is gigabytes, and the UI has to stay
        responsive (and cancellable) throughout.
        """
        if self._deps_thread is not None and self._deps_thread.is_alive():
            return
        steps = deps.plan(self.cfg, live_models)
        if not steps:
            self._toast("Everything is already installed", "ok")
            self._push_init()
            return

        need = sum(s["bytes"] for s in steps)
        target = pipeline.Path(pipeline.MODELS_DIR)
        if deps.free_space(target) < need * 1.15:
            self._toast(f"Not enough free space — this needs about "
                        f"{need / (1 << 30):.1f} GB in {target}", "err")
            return

        self._deps_cancel = threading.Event()
        self._deps_progress = {"running": True, "frac": 0.0,
                               "msg": "Starting…", "detail": ""}
        self._push_deps()
        self._deps_thread = threading.Thread(
            target=self._do_install_deps, args=(steps,), daemon=True)
        self._deps_thread.start()

    def _do_install_deps(self, steps):           # worker thread
        def on_progress(frac, msg, detail):
            self.host.on_main(self._deps_update, frac, msg, detail)
        result = deps.install(steps, on_progress, self._deps_cancel)
        self.host.on_main(self._deps_done, result)

    def _deps_update(self, frac, msg, detail):   # UI thread
        self._deps_progress = {"running": True, "frac": frac,
                               "msg": msg, "detail": detail}
        self._push_deps()

    def _deps_done(self, result):                # UI thread
        self._deps_progress = None
        self._push_deps()
        if result.get("cancelled"):
            self._toast("Download stopped — what finished is kept, so it can "
                        "pick up where it left off", "warn")
        elif result.get("ok"):
            self._toast("Everything is installed ✓", "ok")
        else:
            self._toast(f"Install failed: {result.get('error')}", "err")
        # re-checks what's on disk, so the notice clears itself
        self._push_init()
        self._push_meetings()

    def _cancel_deps(self):
        if self._deps_cancel is not None:
            self._deps_cancel.set()
            self._toast("Stopping…", "info")

    def _push_deps(self):
        self._js("notulaSetupProgress", self._deps_progress or {"running": False})

    def _setup_help(self):
        """The full picture: every tool, where Notula looked, and what it's for."""
        rows = []
        for t in tool_status(self.cfg):
            mark = "ok      " if t["ok"] else ("MISSING " if t["required"] else "absent  ")
            rows.append(f"{mark}{t['label']}\n          {t['path']}")
        body = [
            "Notula drives ffmpeg and whisper.cpp rather than bundling them, so "
            "they have to be on this machine. Here is what it found:",
            "",
            "\n".join(rows),
            "",
            setup_hint(),
        ]
        self.host.alert("External tools", "\n".join(body))

    def _system_help(self):
        """Explain how computer audio is captured here — which is a different
        story on each platform, and on neither of them involves a loopback
        driver any more."""
        if not sysaudio.AVAILABLE:
            self.host.alert("Capturing computer audio", sysaudio.UNAVAILABLE_REASON)
            return
        body = [sysaudio.DESCRIPTION, ""]
        if sysaudio.NEEDS_PERMISSION:
            body += [
                f"It needs one permission: {permissions.SCREEN_SETTINGS_PATH}.",
                "",
                "macOS only activates that permission on a relaunch, so after "
                "granting it, quit and reopen Notula once. After that, turning "
                "Computer audio on is all it takes.",
            ]
        else:
            body += [
                "Nothing to install and no permission to grant — it taps the "
                "audio your speakers are already playing.",
                "",
                "It follows your default playback device, so if you switch "
                "output mid-meeting, start the recording again.",
            ]
        self.host.alert("Capturing computer audio", "\n".join(body))

    # ---- teardown ----

    def teardown(self):
        if self._torn:
            return
        self._torn = True
        self._watch_quit.set()
        lt, self.live = self.live, None      # don't orphan whisper-server on quit
        if lt is not None:
            try:
                lt.stop(timeout=2.0)
            except Exception:
                pass
        if self.monitor is not None:
            try:
                self.monitor.stop_streams()
            except Exception:
                pass
        if self._deps_cancel is not None:
            self._deps_cancel.set()      # a half-done download resumes next launch
        if self.rec is not None:        # running or not, it may hold a device open
            try:
                self.rec.stop()     # finalize the WAV so a recording isn't lost on quit
            except Exception:
                pass
        # don't orphan a running whisper/diarize on quit, or keep paying for a
        # cloud run nobody will see the end of
        if self._tx_cancel is not None:
            self._tx_cancel.set()
        osutil.kill_tree(self._tx_proc)
        self._tx_proc = None
