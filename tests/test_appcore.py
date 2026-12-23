"""
Exercise AppCore against a stub host, verifying the extraction from Bridge kept
every behaviour. Runs with XDG_CONFIG_HOME redirected so the real config is never
touched, and never opens an audio device.
"""
import os
import pathlib
import sys
import tempfile
import threading

TMP = tempfile.mkdtemp(prefix="notula-test-")
# Redirect config on BOTH platforms before importing anything: osutil.config_dir
# reads XDG_CONFIG_HOME on macOS/Linux and APPDATA on Windows, and this suite
# calls config.save() repeatedly. Miss one and it overwrites the real settings.
os.environ["XDG_CONFIG_HOME"] = os.path.join(TMP, "cfg")
os.environ["APPDATA"] = os.path.join(TMP, "cfg")
os.environ["LOCALAPPDATA"] = os.path.join(TMP, "local")
os.environ["NOTULA_THEME"] = "dark"          # deterministic, no host theme call

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import json                              # noqa: E402
import appcore, config, library, recorder  # noqa: E402


class NoDeviceEngine:
    """Stands in for recorder.RecordingEngine for the whole suite.

    The suite dispatches startRecording. With the microphone and Screen
    Recording granted to the terminal — normal on a dev machine — the real
    engine captured the mic and computer audio through ScreenCaptureKit, and a
    later test swapped in a fake without stopping it. macOS then showed the
    terminal as "Currently Sharing" long after the run had ended. Nothing here
    may open a real device; this records that it was asked to, and no more.
    """
    created = []

    def __init__(self, specs, folder, write=True, on_event=None):
        self.specs, self.folder, self.write = specs, folder, write
        self.running, self.paused, self.elapsed = False, False, 0.0
        self.sources, self.on_event = [], on_event
        self.mic_name, self.failure, self.missing, self.log = "", "", [], []
        NoDeviceEngine.created.append(self)

    def start(self):
        self.running = True

    def wait_until_started(self, timeout=None):
        return True

    def stop(self):
        self.running = False
        return os.path.join(self.folder, "audio.wav")

    def stop_streams(self):
        self.running = False
        self.log.append("closed")

    def without_audio(self):
        return self.missing

    def choose_mic(self, want):
        self.log.append(("mic", want))

    def suspend(self, wait=0.0):
        self.log.append("suspend")

    def resume(self):
        self.log.append("resume")

    def levels(self):
        return {}

    def set_mute(self, kind, muted):
        pass

    def set_paused(self, paused):
        self.paused = paused

    def set_tap(self, fn):
        pass

    def relocate(self, folder):
        self.folder = folder


recorder.RecordingEngine = NoDeviceEngine

fail = []


# run directly on a cp1252 console (Windows), a glyph in a detail string must
# not turn into a crash mid-suite
try:
    sys.stdout.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        fail.append(name)


class StubHost:
    """Records everything appcore asks the platform to do."""

    def __init__(self):
        self.js_calls = []
        self.toasts = []
        self.copied = None
        self.opened = []
        self.alerts = []
        self.confirm_result = False
        self.closed = False
        self.token = None
        self.next_file = None            # what a file dialog would return
        self.next_folder = None          # what a folder dialog would return

    def js(self, fn, *args):
        self.js_calls.append((fn, args))
        if fn == "showToast":
            self.toasts.append(args[0])

    def on_main(self, fn, *a):
        fn(*a)                                # run inline: single-threaded test

    def is_dark(self):
        return True

    def confirm(self, msg, info=""):
        return self.confirm_result

    def alert(self, title, body):
        self.alerts.append((title, body))

    def prompt_credential(self, callback):
        # asynchronous by contract; answering inline is allowed (macOS does)
        self.prompted = getattr(self, "prompted", 0) + 1
        callback(self.token)

    # callback-based by contract, so a host is free to run the dialog off-thread
    def pick_media_file(self, exts, callback):
        callback(self.next_file)

    def pick_folder(self, prompt, callback):
        callback(self.next_folder)

    def copy_text(self, text):
        self.copied = text

    def close(self):
        self.closed = True


def fns(host):
    return [c[0] for c in host.js_calls]


# ---- construction -------------------------------------------------------------
host = StubHost()
host.token = "hf_stub_token"
core = appcore.AppCore(host)
lib = os.path.join(TMP, "library")
core.cfg["library"] = lib
config.save(core.cfg)
library.ensure_root(lib)

check("config redirected to temp", config.config_path().startswith(TMP),
      config.config_path())

# ---- page load pushes everything ----------------------------------------------
core.on_page_loaded()
check("notulaInit pushed", "notulaInit" in fns(host))
check("notulaMeetings pushed", "notulaMeetings" in fns(host))
check("notulaState pushed", "notulaState" in fns(host))

init = next(a[0] for f, a in host.js_calls if f == "notulaInit")
for key in ("theme", "settings", "live_models", "inputs", "system_available",
            "system_backend", "system_desc", "system_permission_hint",
            "system_unavailable"):
    check(f"init carries {key}", key in init)
check("init platform strings non-empty", bool(init["system_desc"]), init["system_backend"])

# the HF prompt fires when no token is stored, and the answer is saved
check("hf token prompted + saved", core.cfg["hf_token"] == "hf_stub_token",
      repr(core.cfg["hf_token"])[:20])

# ---- either credential is enough; neither is required ---------------------------
os.environ.pop("HF_TOKEN", None)
os.environ.pop("OPENAI_API_KEY", None)
check("the launch prompt asked once", getattr(host, "prompted", 0) == 1, getattr(host, "prompted", 0))
base_cfg = dict(core.cfg)
check("no prompt with only a HuggingFace token",
      not appcore.needs_credential(dict(base_cfg, hf_token="hf_x", openai_api_key="")))
check("no prompt with only an OpenAI key",
      not appcore.needs_credential(dict(base_cfg, hf_token="", openai_api_key="sk-x")))
check("a prompt only with neither",
      appcore.needs_credential(dict(base_cfg, hf_token="", openai_api_key="")))
check("the prefixes tell the two apart",
      appcore.credential_kind(" hf_abc ") == "hf" and appcore.credential_kind("sk-proj-abc") == "openai"
      and appcore.credential_kind("abc") is None and appcore.credential_kind("") is None)

kept = {k: core.cfg[k] for k in ("hf_token", "openai_api_key", "engine")}
asked = host.prompted
core.cfg.update(hf_token="", openai_api_key="sk-only")
core._startup_permissions()
check("launching with only an OpenAI key doesn't ask for a HuggingFace token",
      host.prompted == asked, host.prompted)

core.cfg.update(hf_token="", openai_api_key="", engine="local")
core._credential_result(" sk-proj-test ")
check("an OpenAI key typed at the prompt is saved as the OpenAI key",
      core.cfg["openai_api_key"] == "sk-proj-test" and core.cfg["hf_token"] == "")
check("...and makes OpenAI the default, the only engine that can label speakers here",
      core.cfg["engine"] == "cloud" and "defaults to OpenAI" in host.toasts[-1], host.toasts[-1])
check("...and the key itself never reaches the page",
      "sk-proj-test" not in json.dumps([a for f, a in host.js_calls if f == "notulaInit"][-1]))
core.cfg.update(hf_token="hf_have", openai_api_key="", engine="local")
core._credential_result("sk-other")
check("with a HuggingFace token already, an OpenAI key leaves the engine alone",
      core.cfg["engine"] == "local" and core.cfg["openai_api_key"] == "sk-other")
core.cfg.update(hf_token="", openai_api_key="")
core._credential_result("hf_new")
check("a HuggingFace token typed at the prompt is saved as such",
      core.cfg["hf_token"] == "hf_new" and core.cfg["openai_api_key"] == "")
core.cfg.update(hf_token="", openai_api_key="")
core._credential_result("not-a-key")
check("anything else is refused, and nothing is saved",
      core.cfg["hf_token"] == "" and core.cfg["openai_api_key"] == ""
      and "isn't a HuggingFace token" in host.toasts[-1], host.toasts[-1])
core._credential_result(None)
check("Not now says either one will do", "HuggingFace token or an OpenAI key" in host.toasts[-1],
      host.toasts[-1])
core.cfg.update(kept)
config.save(core.cfg)

st = next(a[0] for f, a in host.js_calls if f == "notulaState")
check("state has header/canRecord", "header" in st and "canRecord" in st, st["header"])

# ---- dispatch: settings round-trips -------------------------------------------
core.dispatch({"action": "setLang", "value": "en"})
check("setLang", core.cfg["lang"] == "en", core.cfg["lang"])

core.dispatch({"action": "setField", "key": "max_speakers", "value": "4"})
check("setField clamps + persists", core.cfg["max_speakers"] == 4, core.cfg["max_speakers"])

core.dispatch({"action": "setField", "key": "max_speakers", "value": "999"})
check("setField upper bound", core.cfg["max_speakers"] == 20, core.cfg["max_speakers"])

core.dispatch({"action": "setField", "key": "max_speakers", "value": "abc"})
check("setField rejects non-numeric", any("must be a number" in t for t in host.toasts))

core.dispatch({"action": "setAuto", "value": True})
check("setAuto", core.cfg["auto_transcribe"] is True)

core.dispatch({"action": "setTheme", "mode": "light"})
check("setTheme", core.cfg["theme"] == "light" and "applyTheme" in fns(host))

core.dispatch({"action": "setToken", "value": "•" * 12})
check("masked token ignored", core.cfg["hf_token"] == "hf_stub_token")
core.dispatch({"action": "setToken", "value": "hf_real"})
check("setToken", core.cfg["hf_token"] == "hf_real")

# ---- the cloud engine: settings, gating, and what a run leaves behind ----------
import cloud                                  # noqa: E402
check("init carries the cloud menu", "cloud" in init and init["cloud"]["models"], init.get("cloud"))
check("parallel is the default", init["settings"]["cloud_parallel"] is True)
check("init settings carry the engine", init["settings"]["engine"] == "local"
      and init["settings"]["cloud_model"] == cloud.DEFAULT_MODEL, init["settings"].get("engine"))

core.dispatch({"action": "setOpenAIKey", "value": "•" * 12})
check("masked OpenAI key ignored", core.cfg["openai_api_key"] == "")
core.dispatch({"action": "setOpenAIKey", "value": " sk-test-key "})
check("setOpenAIKey trims + persists", core.cfg["openai_api_key"] == "sk-test-key")
init_k = [a[0] for f, a in host.js_calls if f == "notulaInit"][-1]
check("the key itself never reaches the page",
      "sk-test-key" not in json.dumps(init_k) and init_k["settings"]["openai_ok"] is True)

core.dispatch({"action": "setCloudModel", "value": "gpt-9-nope"})
check("unknown cloud model rejected", core.cfg["cloud_model"] == cloud.DEFAULT_MODEL)
core.dispatch({"action": "setCloudModel", "value": "gpt-transcribe"})
check("setCloudModel", core.cfg["cloud_model"] == "gpt-transcribe")
core.dispatch({"action": "setEngine", "value": "bogus"})
check("unknown engine rejected", core.cfg["engine"] == "local")
core.dispatch({"action": "setEngine", "value": "cloud"})
check("setEngine", core.cfg["engine"] == "cloud")

# no key: the cloud engine refuses before touching the meeting
core.cfg["openai_api_key"] = ""
os.environ.pop("OPENAI_API_KEY", None)
core.dispatch({"action": "setEngine", "value": "cloud"})
check("choosing cloud without a key warns", any("OpenAI API key" in t for t in host.toasts))
cloud_mid = library.create_meeting(lib, "Cloud meeting")
library.update_meta(lib, cloud_mid, status=library.RECORDED, duration=3600)
with open(library.audio_path(lib, cloud_mid), "wb") as fh:
    fh.write(b"RIFF")
n = len(host.toasts)
core.dispatch({"action": "transcribe", "id": cloud_mid, "engine": "cloud"})
check("cloud transcribe without a key stops with a clear toast",
      core.tx_mid is None and "OpenAI API key" in host.toasts[-1], host.toasts[-1])
check("...and leaves the meeting untouched",
      library.read_meta(lib, cloud_mid)["status"] == library.RECORDED)

# with a key: the worker is the cloud module, it's told the price up front, and
# meta.json records the engine, model and what it cost
core.cfg["openai_api_key"] = "sk-test-key"
# an earlier cloud run of this meeting stopped halfway: its first 30 minutes
# are saved, so only the rest should be priced (the suite's language is "en")
DIAR = "gpt-4o-transcribe-diarize"
cloud._PartCache(pathlib.Path(library.folder(lib, cloud_mid)), DIAR, "en").save(
    0.0, 1800.0, {"start": 0.0, "end": 1800.0, "segments": []})
check("the row reports what a retry would reuse",
      (library.describe(lib, cloud_mid).get("cloud_resume") or {}).get("done_s") == 1800.0)
calls = []
def fake_cloud(wav, out_dir, **kw):
    calls.append(kw)
    kw["progress_cb"]("upload", 0.5, "uploading…")
    out = pathlib.Path(out_dir); (out / "output.txt").write_text("# x\nhi\n")
    return {"wav": wav, "json": None, "txt": None, "merged": None, "output": out / "output.txt",
            "duration": 3600.0, "diarized": True, "warning": None, "engine": "cloud",
            "model": kw["model"], "chunks": 3, "cost_usd": 0.36, "cost_estimated": False,
            "speakers": 2}
real_cloud_tx = cloud.transcribe_meeting
cloud.transcribe_meeting = fake_cloud
# ffmpeg is checked before the upload; this suite redirects LOCALAPPDATA to a
# temp dir, so on Windows the real path resolves nowhere. Fake it, as the setup
# tests below do.
import pipeline as _pl                          # noqa: E402
_real_ffmpeg, _pl.FFMPEG = _pl.FFMPEG, sys.executable
try:
    core.dispatch({"action": "transcribe", "id": cloud_mid, "engine": "cloud",
                   "cloud_model": "gpt-4o-transcribe-diarize", "parallel": False})
    # the worker is a real thread even against the stub host; give it a moment
    import time as _time
    for _ in range(200):
        if core.tx_mid is None:
            break
        _time.sleep(0.02)
finally:
    cloud.transcribe_meeting = real_cloud_tx
    _pl.FFMPEG = _real_ffmpeg
check("the cloud module ran with the key and model",
      calls and calls[0]["key"] == "sk-test-key" and calls[0]["model"] == "gpt-4o-transcribe-diarize", calls)
check("the dialog's choice became the default",
      core.cfg["engine"] == "cloud" and core.cfg["cloud_model"] == "gpt-4o-transcribe-diarize")
start_toast = next((t for t in host.toasts if t.startswith("Sending to OpenAI")), "")
check("the estimate prices only what isn't saved, at the measured rate",
      "about $0.54" in start_toast and "remaining 30:00" in start_toast
      and "30:00 is saved" in start_toast, start_toast)
check("the start toast says how long it takes, one part at a time",
      "takes about 13 min, one part at a time" in start_toast, start_toast)
check("the dialog's one-at-a-time choice reaches the run and is remembered",
      calls[0].get("parallel") is False and core.cfg["cloud_parallel"] is False,
      (calls[0].get("parallel"), core.cfg["cloud_parallel"]))
check("the run can be cancelled", isinstance(calls[0].get("cancel"), threading.Event))
m = library.read_meta(lib, cloud_mid)
check("meta records engine, model and cost",
      m["status"] == library.TRANSCRIBED and m["engine"] == "cloud"
      and m["model"] == "gpt-4o-transcribe-diarize" and m["cost_usd"] == 0.36, m)
check("the row carries the cost for the page",
      library.describe(lib, cloud_mid)["cost_usd"] == 0.36 and library.describe(lib, cloud_mid)["seconds"] == 3600.0)
check("the done toast says what it cost",
      any("OpenAI cost $0.36" in t for t in host.toasts), host.toasts[-1])
check("the rate this run really cost is learned",
      core.cfg["cloud_rates"].get(DIAR) == 0.006, core.cfg["cloud_rates"])
init_r = [a[0] for f, a in host.js_calls if f == "notulaInit"][-1]
diar_menu = next(m for m in init_r["cloud"]["models"] if m["key"] == DIAR)
check("the page is told the learned rate, and that it is learned",
      diar_menu["usd_per_min"] == 0.006 and diar_menu["rate_source"] == "learned", diar_menu)
cloud._PartCache(pathlib.Path(library.folder(lib, cloud_mid)), DIAR, "en").clear()
check("the next estimate uses the learned rate",
      abs(core._estimate(cloud_mid)["usd"] - 0.36) < 1e-9, core._estimate(cloud_mid))
junk = config._sanitize(dict(config.DEFAULTS, cloud_rates={
    DIAR: "abc", "gpt-9": 0.01, "gpt-transcribe": 0.005, "x": float("nan")}))
check("learned rates are sanitized", junk["cloud_rates"] == {"gpt-transcribe": 0.005}, junk["cloud_rates"])
check("tx state is clear afterwards", core.tx_mid is None and core._tx_progress is None)
core.dispatch({"action": "setEngine", "value": "local"})

core.dispatch({"action": "setMute", "kind": "mic", "muted": True})
check("setMute tracked", core._mute["mic"] is True)

core.dispatch({"action": "pickMic", "index": None})
check("pickMic None -> default", core.cfg["mic_device"] is None)

# settings actually landed on disk
saved = config.load()
check("config persisted to disk", saved["lang"] == "en" and saved["max_speakers"] == 20,
      f"{saved['lang']} {saved['max_speakers']}")

# ---- dispatch: meeting actions on a real library ------------------------------
mid = library.create_meeting(lib, "Test meeting")
library.update_meta(lib, mid, status=library.RECORDED, duration=12)
core.dispatch({"action": "refresh"})
meetings = [a[0] for f, a in host.js_calls if f == "notulaMeetings"][-1]
check("library lists the meeting", any(m["id"] == mid for m in meetings), len(meetings))

with open(library.output_path(lib, mid), "w", encoding="utf-8") as fh:
    fh.write("# header\nhello world\n")
core.dispatch({"action": "copyOutput", "id": mid})
check("copyOutput -> clipboard", host.copied == "# header\nhello world\n", repr(host.copied))

core.dispatch({"action": "rename", "id": mid, "name": "Renamed meeting"})
ids = [m["id"] for m in [a[0] for f, a in host.js_calls if f == "notulaMeetings"][-1]]
check("rename moved the folder", any("Renamed-meeting" in i for i in ids), ids)
new_mid = next(i for i in ids if "Renamed-meeting" in i)

host.confirm_result = False
core.dispatch({"action": "delete", "id": new_mid})
check("delete respects Cancel", os.path.isdir(library.folder(lib, new_mid)))
host.confirm_result = True
core.dispatch({"action": "delete", "id": new_mid})
check("delete removes the folder", not os.path.isdir(library.folder(lib, new_mid)))

# ---- guards --------------------------------------------------------------------
n = len(host.toasts)
core.dispatch({"action": "transcribe", "id": "does-not-exist"})
check("transcribe missing meeting warns", len(host.toasts) > n and core.tx_mid is None,
      host.toasts[-1] if host.toasts else "")

core.dispatch({"action": "copyOutput", "id": "nope"})
check("copyOutput missing warns", "No output.txt yet" in host.toasts)

core.dispatch({"action": "rename", "id": mid, "name": ""})
check("empty rename rejected", "A meeting needs a name" in host.toasts)

core.dispatch({"action": "systemHelp"})
check("systemHelp uses platform copy", host.alerts and "computer audio" in host.alerts[-1][0].lower(),
      host.alerts[-1][1][:60] if host.alerts else "")

core.dispatch({"action": "quit"})
check("quit closes host", host.closed)

core.dispatch({"action": "bogus-action"})
check("unknown action is a no-op", True)
core.dispatch({"not-an-action": 1})
check("malformed message is a no-op", True)

# ---- changing the library folder, typed and browsed ------------------------------
orig_lib = core.cfg["library"]

typed = os.path.join(TMP, "typed-library")
core.dispatch({"action": "setLibrary", "value": typed})
check("a typed path is accepted", core.cfg["library"] == typed, core.cfg["library"])
check("the folder is created", os.path.isdir(typed))
check("it persists", config.load()["library"] == typed)

browsed = os.path.join(TMP, "browsed-library")
host.next_folder = browsed
core.dispatch({"action": "pickLibrary"})
check("browsing sets it too", core.cfg["library"] == browsed, core.cfg["library"])

host.next_folder = None                       # user cancelled the dialog
core.dispatch({"action": "pickLibrary"})
check("cancelling leaves it alone", core.cfg["library"] == browsed)

core.dispatch({"action": "setLibrary", "value": "~/  "})
check("~ is expanded, whitespace trimmed",
      core.cfg["library"] == os.path.abspath(os.path.expanduser("~")), core.cfg["library"])

# a path that cannot be a directory must be refused, not saved and failed on later
blocker = os.path.join(TMP, "iam-a-file")
pathlib.Path(blocker).write_text("x")
before = core.cfg["library"]
n = len(host.toasts)
core.dispatch({"action": "setLibrary", "value": blocker})
check("an unusable path is refused", core.cfg["library"] == before, core.cfg["library"])
check("and the user is told", any("Can't use that folder" in x for x in host.toasts[n:]),
      host.toasts[-1])

core.dispatch({"action": "setLibrary", "value": ""})
check("an empty path is refused", core.cfg["library"] == before)

core.cfg["library"] = lib; config.save(core.cfg)   # restore for later checks

# ---- meetings list: timestamps and remembered view -------------------------------
mm = library.create_meeting(lib, "Timestamped")
row = next(m for m in library.list_meetings(lib) if m["id"] == mm)
check("meetings carry a sortable timestamp", isinstance(row.get("ts"), float) and row["ts"] > 0,
      row.get("ts"))
check("the id's stamp is a fallback when meta has no date",
      library.created_ts("2026-08-12_1430_x", "") > 0)
check("a junk id yields 0 rather than raising", library.created_ts("nonsense", "bad") == 0.0)

core.dispatch({"action": "setMeetingsView", "collapsed": True, "limit": 50})
check("collapse persists", config.load()["meetings_collapsed"] is True)
check("row cap persists", config.load()["meetings_limit"] == 50)
core.dispatch({"action": "setMeetingsView", "limit": 99999})
check("row cap is clamped", config.load()["meetings_limit"] == 1000,
      config.load()["meetings_limit"])
core.dispatch({"action": "setMeetingsView", "limit": "nonsense"})
check("junk row cap is ignored", config.load()["meetings_limit"] == 1000)
core.dispatch({"action": "setMeetingsView", "collapsed": False, "limit": 25})

init2 = None
core.dispatch({"action": "refresh"})
init2 = [a[0] for f, a in host.js_calls if f == "notulaInit"][-1]
check("init carries the remembered view",
      init2["settings"]["meetings_limit"] == 25
      and init2["settings"]["meetings_collapsed"] is False,
      init2["settings"].get("meetings_limit"))

# ---- the setup notice ------------------------------------------------------------
import pipeline                                  # noqa: E402
check("init carries setup", "setup" in init and "ok" in init["setup"], init.get("setup"))

real_ffmpeg = pipeline.FFMPEG
pipeline.FFMPEG = "/definitely/not/here/ffmpeg"
try:
    s = appcore.setup_summary(core.cfg)
    check("missing ffmpeg is not ok", s["ok"] is False)
    check("missing ffmpeg flagged as audio loss", s["loses_audio"] is True)
    check("ffmpeg named in the missing list",
          any("ffmpeg" == m["label"] for m in s["missing"]), s["missing"])
    check("the notice explains what it's for",
          all(m.get("for") for m in s["missing"]))
    check("a fix is suggested", bool(s["hint"]), s["hint"])
    host.alerts.clear()
    core.dispatch({"action": "setupHelp"})
    check("setupHelp lists the paths",
          host.alerts and "/definitely/not/here/ffmpeg" in host.alerts[-1][1],
          host.alerts[-1][0] if host.alerts else "")
finally:
    pipeline.FFMPEG = real_ffmpeg

# ...and goes quiet once everything is there. Faked rather than asserted about
# the real machine: this suite has to pass on a box that hasn't been set up yet,
# which is exactly the case the banner exists for.
import deps                                   # noqa: E402
fake_bin, fake_models = sys.executable, pathlib.Path(TMP) / "models"
fake_models.mkdir(exist_ok=True)
(fake_models / f"ggml-{core.cfg['model']}.bin").write_bytes(b"x")
(fake_models / "ggml-silero-v6.2.0.bin").write_bytes(b"x")
saved = (pipeline.FFMPEG, pipeline.FFPROBE, pipeline.WHISPER_CLI, pipeline.MODELS_DIR)
pipeline.FFMPEG = pipeline.FFPROBE = pipeline.WHISPER_CLI = fake_bin
pipeline.MODELS_DIR = fake_models
# model_complete() measures against the real download size, so a stub file is
# (correctly) "incomplete" — drop the expected size for the duration so the stub
# counts as whole. Writing 2.9 GB to prove a point is not on.
saved_sizes = dict(deps.SIZES)
deps.SIZES.pop(f"ggml-{core.cfg['model']}.bin", None)
deps.SIZES.pop("ggml-silero-v6.2.0.bin", None)
try:
    s = appcore.setup_summary(core.cfg)
    check("a complete install reports ok", s["ok"] is True, s["missing"])
    check("no audio-loss warning when ffmpeg is present", s["loses_audio"] is False)
finally:
    pipeline.FFMPEG, pipeline.FFPROBE, pipeline.WHISPER_CLI, pipeline.MODELS_DIR = saved
    deps.SIZES.clear(); deps.SIZES.update(saved_sizes)


# ---- a truncated model must read as unusable, not as installed -------------------
# This is what "whisper-cli failed" turned out to be: a 2 GB fragment of a 2.9 GB
# model sitting under the final name, so nothing re-downloaded it and whisper
# just failed to load it.
trunc = fake_models / "ggml-trunc-test.bin"
trunc.write_bytes(b"x" * 1000)
deps.SIZES["ggml-trunc-test.bin"] = 10_000
check("a truncated model is not 'complete'", deps.model_complete(trunc, "ggml-trunc-test.bin") is False)
trunc.write_bytes(b"x" * 9_600)          # 96% — within the slack
check("a whole model is 'complete'", deps.model_complete(trunc, "ggml-trunc-test.bin") is True)
deps.SIZES.pop("ggml-trunc-test.bin")
check("an unknown model falls back to non-empty", deps.model_complete(trunc, "who-knows.bin") is True)

check("whisper's real error survives, not just our prefix",
      "failed to load model" in appcore.error_summary(
          "whisper-cli failed:\nwhisper_model_load: loading model\n"
          "whisper_init_with_params_no_state: failed to load model\n"
          "whisper_print_timings:     load time = 12.00 ms"),
      appcore.error_summary("whisper-cli failed:\nx\nfailed to load model"))

# ---- a failed meta write must not wedge the recorder ----------------------------
# On Windows os.replace can hit a sharing violation (an indexer or AV holding
# meta.json). If that exception escaped, self.rec / self._stopping would stay set
# and every later record/stop/pause would bail out early — forever.
class FakeEngine(NoDeviceEngine):
    def __init__(self):
        super().__init__([], TMP)
        self.running = True


core.cfg["auto_transcribe"] = False          # don't chain into a transcription
wedge_mid = library.create_meeting(lib, "Wedge test")
core.rec, core.rec_mid, core._stopping = FakeEngine(), wedge_mid, True
real_update = library.update_meta
library.update_meta = lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked"))
try:
    core._on_stopped(wedge_mid, 5.0)
finally:
    library.update_meta = real_update
check("failed meta write still clears the recorder",
      core.rec is None and core._stopping is False and core.rec_mid is None)
check("failed meta write is reported to the user",
      any("couldn't be written" in t for t in host.toasts), host.toasts[-1])
core.dispatch({"action": "startRecording", "name": "x"})   # would no-op if wedged
check("recording in this suite never opens a real device",
      NoDeviceEngine.created and all(isinstance(e, NoDeviceEngine) for e in NoDeviceEngine.created)
      and isinstance(core.rec, NoDeviceEngine), type(core.rec).__name__)
check("recorder is usable again after the failure", core.tx_mid is None)

# ---- rename during recording, when the folder can't move ------------------------
# POSIX moves a directory out from under open file handles; Windows refuses. The
# display name must still change, with the folder move deferred to stop.
defer_mid = library.create_meeting(lib, "Before")
core.rec, core.rec_mid, core._stopping = FakeEngine(), defer_mid, False
core._pending_rename = None
real_rename = library.rename_meeting
def refuse_move(root_, m, n, move=True):
    if move:
        raise PermissionError("the process cannot access the file")
    return real_rename(root_, m, n, move=False)
library.rename_meeting = refuse_move
try:
    core.dispatch({"action": "rename", "id": defer_mid, "name": "After"})
finally:
    library.rename_meeting = real_rename
check("display name changes even when the folder can't move",
      library.read_meta(lib, defer_mid).get("name") == "After",
      library.read_meta(lib, defer_mid).get("name"))
check("folder move is deferred", core._pending_rename == "After", core._pending_rename)
check("the deferral is explained", any("follows when you stop" in t for t in host.toasts))

core._stopping = True
core._on_stopped(defer_mid, 3.0)              # handles now closed
moved = [m["id"] for m in [a[0] for f, a in host.js_calls if f == "notulaMeetings"][-1]]
check("deferred rename applied on stop", any("After" in i for i in moved), moved)
check("pending rename cleared", core._pending_rename is None)

# ---- Settings → Compress ----------------------------------------------------------
import pipeline as _plc                          # noqa: E402
if not os.path.exists(_plc.FFMPEG):
    print(f"SKIP  compress: ffmpeg not at {_plc.FFMPEG}")
else:
    import array, wave as _wave                  # noqa: E401,E402
    def _wav(p, n=16000):
        with _wave.open(p, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(array.array("h", [(i * 37) % 2000 - 1000 for i in range(n)]).tobytes())
    root = core.cfg["library"]
    old_mid = library.create_meeting(root, "Old WAV meeting")
    library.update_meta(root, old_mid, status=library.TRANSCRIBED, duration=1)
    for nm in ("audio.wav", "src_mic.wav", "src_system.wav"):
        _wav(library.path(root, old_mid, nm))
    busy_mid = library.create_meeting(root, "Importing WAV meeting")
    library.update_meta(root, busy_mid, status=library.IMPORTING)
    _wav(library.path(root, busy_mid, "audio.wav"))
    check("the row reports how much is WAV", library.describe(root, old_mid)["wavBytes"] > 90000)

    # while a meeting is being compressed, nothing else may touch its files
    core._compressing = {old_mid}
    n = len(host.toasts)
    core.dispatch({"action": "transcribe", "id": old_mid})
    check("no transcribing a meeting mid-compress", core.tx_mid is None and "compressed" in host.toasts[-1],
          host.toasts[n:])
    core.dispatch({"action": "rename", "id": old_mid, "name": "Moved away"})
    check("no renaming it either", os.path.isdir(library.folder(root, old_mid)))
    core.host.confirm_result = True
    core.dispatch({"action": "delete", "id": old_mid})
    core.host.confirm_result = False
    check("or deleting it", os.path.isdir(library.folder(root, old_mid)))
    core._compressing = set()

    n = len(host.js_calls)
    core.dispatch({"action": "compressAudio"})
    import time as _t                            # noqa: E402
    for _ in range(500):
        if core._compress is None:
            break
        _t.sleep(0.02)
    states = [a[0] for f, a in host.js_calls[n:] if f == "notulaState"]
    check("the page is told it's compressing", any(st.get("compress") for st in states))
    check("...and when it's done", states and states[-1].get("compress") is None)
    left = sorted(os.listdir(library.folder(root, old_mid)))
    check("every WAV became FLAC", not [x for x in left if x.endswith(".wav")]
          and {"audio.flac", "src_mic.flac", "src_system.flac"} <= set(left), left)
    check("the meeting's recording is now the FLAC", library.audio_path(root, old_mid).endswith("audio.flac"))
    check("a meeting that's importing is left alone",
          os.path.exists(library.path(root, busy_mid, "audio.wav")))
    check("the toast says what it freed",
          host.toasts[-1].startswith("Compressed 1 recording · freed") and "no quality lost" in host.toasts[-1],
          host.toasts[-1])
    library.update_meta(root, busy_mid, status=library.RECORDED)
    library.update_meta(root, old_mid, status=library.TRANSCRIBED)
    os.remove(library.path(root, busy_mid, "audio.wav"))
    core.dispatch({"action": "compressAudio"})
    check("nothing left to compress says so", "Nothing to compress" in host.toasts[-1], host.toasts[-1])

    # a recording that just stopped: the mix is FLAC already, and the source
    # tracks follow before the meeting is handed back
    stop_mid = library.create_meeting(root, "Just stopped")
    _wav(library.path(root, stop_mid, "src_mic.wav"))
    _wav(library.path(root, stop_mid, "src_system.wav"))
    class StoppedEngine(NoDeviceEngine):
        def stop(self):
            out = os.path.join(self.folder, "audio.flac")
            _plc.convert_audio(os.path.join(self.folder, "src_mic.wav"), out)
            return out
    real_auto, core.cfg["auto_transcribe"] = core.cfg.get("auto_transcribe"), False
    core.rec = StoppedEngine([], library.folder(root, stop_mid))
    core.rec_mid, core._stopping = stop_mid, True
    core._do_stop(core.rec, stop_mid)
    core.cfg["auto_transcribe"] = real_auto
    left = sorted(os.listdir(library.folder(root, stop_mid)))
    check("a stopped recording keeps its source tracks as FLAC",
          left == ["audio.flac", "meta.json", "src_mic.flac", "src_system.flac"], left)
    check("...and is saved", library.read_meta(root, stop_mid)["status"] == library.RECORDED
          and core.rec is None)

# ---- devices that come and go ----------------------------------------------------
import time as _time

def dev(name, default=False, **k):
    return dict({"key": name, "name": name, "channels": 1, "default": default,
                 "loopback": False}, **k)

def last(fn):
    return [a for f, a in host.js_calls if f == fn][-1]

def wait_for(cond, seconds=3.0):
    end = _time.monotonic() + seconds
    while _time.monotonic() < end and not cond():
        _time.sleep(0.01)
    return cond()

MAC, PODS = dev("MacBook Pro Microphone", True), dev("AirPods Pro")
core._watch_quit.set()                           # the test decides what's connected
if core._watch is not None:
    core._watch.join(3)
core.rec, core.rec_mid, core._stopping, core.tx_mid = None, None, False, None
core._devices_changed([MAC])
opts, selected = last("notulaDevices")
check("following the system default says which that is",
      opts[0] == {"value": "", "label": "System default — MacBook Pro Microphone"} and selected == "", opts)
n_init = fns(host).count("notulaInit")
core._devices_changed([dev("AirPods Pro", True), dev("MacBook Pro Microphone")])
opts, _ = last("notulaDevices")
check("connecting AirPods updates the menu without a refresh",
      [o["value"] for o in opts] == ["", "AirPods Pro", "MacBook Pro Microphone"], opts)
check("...and leaves the settings being typed alone", fns(host).count("notulaInit") == n_init)
check("...and the next recording uses them", core.mic_name == "AirPods Pro", core.mic_name)

core.dispatch({"action": "pickMic", "device": "AirPods Pro"})
check("a picked microphone is saved by name", config.load()["mic_device"] == "AirPods Pro")
core._devices_changed([MAC])
opts, selected = last("notulaDevices")
check("a picked microphone that's away stays picked",
      selected == "AirPods Pro" and opts[-1]["label"] == "AirPods Pro (not connected)", opts)
check("...while the default stands in", core.mic_name == "MacBook Pro Microphone" and
      last("notulaState")[0]["canRecord"], core.mic_name)
check("a microphone number from an older version becomes the default",
      config._sanitize(dict(config.DEFAULTS, mic_device=0))["mic_device"] is None)

core.dispatch({"action": "startRecording", "name": "Moving about"})
eng = core.rec
check("a recording asks for the microphone by name",
      eng.specs[0] == {"kind": "mic", "device": "AirPods Pro"}, eng.specs)
core.dispatch({"action": "pickMic", "device": ""})
check("picking another microphone moves the running recording", ("mic", None) in eng.log, eng.log)
eng.mic_name = "AirPods Pro"
core._push_state()
check("the page names the microphone really in use", last("notulaState")[0]["recmeta"].startswith("AirPods Pro"))
eng.missing = ["mic"]
core._push_state()
st = last("notulaState")[0]
check("a lost microphone shows while it lasts",
      st["recording"] and "No microphone right now" in st["recmeta"] and st["recTagKind"] == "warn", st["recmeta"])
eng.missing = []

class Src:
    def __init__(self, kind, device="", error=None):
        self.kind, self.device, self.error = kind, device, error
mic = Src("mic", "MacBook Pro Microphone")
eng.sources = [mic]
core._capture_event(mic, "back")
check("a change of microphone is announced", host.toasts[-1] == "Microphone is now MacBook Pro Microphone", host.toasts[-1])
n = len(host.toasts)
core._capture_event(Src("mic"), "lost")
check("news from a recording that's over isn't", len(host.toasts) == n)

core.on_sleep(); core.on_sleep()
check("sleep closes the devices, once", eng.log.count("suspend") == 1, eng.log)
core.on_wake(); core.on_wake()
check("waking opens them again, once", eng.log.count("resume") == 1 and core.rec is eng, eng.log)
check("...and says the time asleep isn't in the recording", "asleep is left out" in host.toasts[-1], host.toasts[-1])
core.on_sleep()
core.dispatch({"action": "setMute", "kind": "mic", "muted": False})
check("a click counts as awake even if the wake-up call never came", eng.log.count("resume") == 2)

# a recording that never starts must let go of the devices, or macOS goes on
# showing the microphone and the screen as in use until the app quits
eng.failure, mid = "Internal PortAudio error", core.rec_mid
core._on_started(core.rec_seq, False)
check("a recording that didn't start closes its devices", wait_for(lambda: "closed" in eng.log), eng.log)
check("...says why", "Internal PortAudio error" in host.toasts[-1], host.toasts[-1])
check("...and leaves the app ready for another try", core.rec is None and
      library.read_meta(core.cfg["library"], mid)["status"] == library.ERROR)

core.dispatch({"action": "startRecording", "name": "Dies"})
eng, mid = core.rec, core.rec_mid
eng.running = False
core.tick_count = 0
for _ in range(5):
    core.tick()
check("a recording whose every source is gone is finished", wait_for(lambda: core.rec is None and not core._stopping))
check("...once, and the app is ready again", library.read_meta(core.cfg["library"], mid)["status"] != library.RECORDING)

# ---- tick + teardown ------------------------------------------------------------
before = len(host.js_calls)
for _ in range(5):
    core.tick()
check("tick pushes state at 2Hz", len(host.js_calls) > before)

tx_cancel = core._tx_cancel
core.teardown()
core.teardown()                                  # idempotent
check("quitting cancels a cloud run", tx_cancel is not None and tx_cancel.is_set())
check("teardown is idempotent", core._torn is True)
check("quitting closes a recorder even if it isn't running", True if core.rec is None else not core.rec.running)

print()
print("FAILED:", fail if fail else "none")
print("temp dir:", TMP)
sys.exit(1 if fail else 0)
