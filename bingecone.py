#!/usr/bin/env python3
"""bingecone - play a folder of videos in VLC, in episode order, continuing where you left off.

Usage:
  bingecone                 continue in current folder
  bingecone DIR             continue in DIR
  bingecone DIR 3           start DIR from 3rd video
  bingecone FILE            start from FILE, then play the rest of its folder
  bingecone -l [DIR]        list videos and show where it would start (no playback)
  bingecone -p [DIR]        write DIR/playlist.m3u (all videos, in order)

Auto-skip intros and end credits (opt-in):
  bingecone -s [DIR|FILE] [N]   play as above, skipping intros and credits
  bingecone --scan [DIR]        analyse the folder now and print what would be skipped
  --model NAME              Ollama vision model for credits
                            (default qwen2.5vl:7b, or $BINGECONE_MODEL)

  Intro    audio fingerprints of the first 10 min of each episode are compared
           with neighbouring episodes; a 15s-3min stretch that several of them
           share is the intro. Needs ffmpeg + numpy and 2+ episodes in the folder.
  Credits  a local vision model (Ollama) looks at frames walking back from the
           end and finds where the credits start. There VLC moves on to the next
           episode, or jumps to the scene after the credits if there is one.
           The last episode's credits play. If Ollama is installed but not
           running it is started for the analysis, then stopped again
           (BINGECONE_OLLAMA=off to disable).
  Each skip happens once per episode, so seeking back into an intro replays it.
  Results are cached. The first run analyses in the background while you watch
  (current episode first), logging to watch.log in the cache folder:
  ~/.cache/bingecone (Linux) or %LOCALAPPDATA%\\bingecone (Windows).

"Continue" reads VLC's own history (~/.config/vlc/vlc-qt-interface.conf, or
%APPDATA%\\vlc\\vlc-qt-interface.ini on Windows):
  - last video was stopped mid-way  -> start from it (VLC resumes the position)
  - last video finished              -> start from the next one
"""
import argparse
import atexit
import base64
import contextlib
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
    import winreg
else:
    import fcntl

# keep ffmpeg & co. from flashing console windows
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
GUI = False             # True when there is no console (Explorer menu, pythonw)

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".wmv",
             ".flv", ".mpg", ".mpeg", ".3gp", ".ogv"}


def default_paths():
    """(VLC's Qt history file, bingecone's cache folder)"""
    home = os.path.expanduser("~")
    if WINDOWS:
        roaming = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        return (os.path.join(roaming, "vlc", "vlc-qt-interface.ini"),
                os.path.join(local, "bingecone"))
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")
    return os.path.join(config, "vlc", "vlc-qt-interface.conf"), os.path.join(cache, "bingecone")


VLC_CONF = os.environ.get("BINGECONE_VLC_CONF") or default_paths()[0]
CACHE_DIR = os.environ.get("BINGECONE_CACHE_DIR") or default_paths()[1]
CACHE = os.path.join(CACHE_DIR, "analysis.json")
WATCH_LOG = os.path.join(CACHE_DIR, "watch.log")
WATCH_PID = os.path.join(CACHE_DIR, "watch.pid")
DEFAULT_MODEL = "qwen2.5vl:7b"


# ---------------------------------------------------------------- playlist --

def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def list_videos(folder):
    names = [n for n in os.listdir(folder)
             if os.path.splitext(n)[1].lower() in VIDEO_EXT
             and os.path.isfile(os.path.join(folder, n))]
    return [os.path.join(folder, n) for n in sorted(names, key=natural_key)]


def split_qt_list(value):
    """Split a QSettings ini string list: a, "b, with comma", c"""
    items = re.findall(r'\s*(?:"((?:[^"\\]|\\.)*)"|([^,]*))\s*(?:,|$)', value)
    return [q or p for q, p in items if q or p]


def path_key(path):
    """Comparable form of a path (case-insensitive on Windows)."""
    return os.path.normcase(os.path.realpath(path))


def uri_to_path(uri):
    """Key for a file:// MRL, or None for anything else."""
    u = urllib.parse.urlparse(uri)
    if u.scheme != "file":
        return None
    path = u.path
    if u.netloc and u.netloc != "localhost":        # network share
        path = f"//{u.netloc}{path}"
    return path_key(urllib.request.url2pathname(path))


def vlc_history():
    """Yield (path, resume_ms) from VLC's recent list, most recent first."""
    try:
        with open(VLC_CONF, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return
    m = re.search(r"^\[RecentsMRL\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    if not m:
        return
    kv = dict(line.split("=", 1) for line in m.group(1).splitlines() if "=" in line)
    uris = split_qt_list(kv.get("list", ""))
    times = split_qt_list(kv.get("times", ""))
    for i, uri in enumerate(uris):
        path = uri_to_path(uri)
        if not path:
            continue
        try:
            t = int(times[i])
        except (IndexError, ValueError):
            t = -1
        yield path, t


def continue_index(videos):
    """0-based index to start from, based on VLC history."""
    index = {path_key(v): i for i, v in enumerate(videos)}
    for path, t in vlc_history():
        if path in index:
            i = index[path]
            return i if t > 0 else i + 1  # >0 = stopped mid-way; else finished
    return 0


def popup(msg):
    """Message box for runs without a console (Windows only)."""
    if GUI and WINDOWS:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, msg, "bingecone", 0x40)


def die(msg):
    print(f"bingecone: {msg}", file=sys.stderr)
    popup(msg)
    sys.exit(1)


def fmt(sec):
    sec = max(0, int(round(sec)))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 \
        else f"{sec // 60}:{sec % 60:02d}"


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ------------------------------------------------------------------- cache --

def load_cache():
    try:
        with open(CACHE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    data.setdefault("intro", {})
    data.setdefault("credits", {})
    return data


@contextlib.contextmanager
def locked(path):
    with open(path, "a") as fh:
        if WINDOWS:
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield


def replace_file(src, dst):
    """os.replace, retrying while a reader has dst open (Windows)."""
    for _ in range(50):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(src, dst)


def update_cache(change):
    """Read-modify-write the cache under a lock (several watchers may run)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    with locked(CACHE + ".lock"):
        data = load_cache()
        change(data)
        tmp = f"{CACHE}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        replace_file(tmp, CACHE)


def file_sig(path):
    st = os.stat(path)
    return f"{st.st_size}:{int(st.st_mtime)}"


def folder_sig(videos):
    text = "|".join(f"{os.path.basename(v)}:{file_sig(v)}" for v in videos)
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def probe_duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", path], capture_output=True, text=True, **QUIET)
    return float(r.stdout.strip())


# ------------------------------------------- intro: shared audio across eps --

SR, HOP, NFFT = 8000, 800, 2048     # 0.1 s per fingerprint frame
FPS = SR / HOP
HEAD = 600                          # seconds analysed at the start of each episode
NEIGHBOURS = 4                      # compare each episode with the next 4
INTRO_MIN, INTRO_MAX = 15, 180


def _np():
    import numpy
    return numpy


def head_fingerprint(path):
    np = _np()
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-t", str(HEAD), "-i", path,
                        "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                       capture_output=True, **QUIET)
    return fingerprint(np.frombuffer(r.stdout, dtype="<i2").astype(np.float32) / 32768)


def fingerprint(x):
    """(frames, 32) matrix of +-1 bits (Philips-style band-energy deltas).
    Rows for silent frames are 0, so silence never counts as a match."""
    np = _np()
    n = 1 + (len(x) - NFFT) // HOP if len(x) >= NFFT else 0
    if n < 50:
        return np.zeros((0, 32), np.float32)
    win = np.hanning(NFFT).astype(np.float32)
    bins = np.digitize(np.fft.rfftfreq(NFFT, 1 / SR), np.geomspace(300, 3000, 34)) - 1
    to_bands = (bins[:, None] == np.arange(33)).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(x, NFFT)[::HOP][:n]
    band = np.empty((n, 33), np.float32)
    for i in range(0, n, 1024):
        spec = np.abs(np.fft.rfft(frames[i:i + 1024] * win, axis=1)) ** 2
        band[i:i + 1024] = spec @ to_bands
    d = np.diff(band, axis=1)
    delta = np.zeros_like(d)
    delta[1:] = d[1:] - d[:-1]
    fp = np.where(delta > 0, 1.0, -1.0).astype(np.float32)
    loud = 10 * np.log10(band.sum(1) + 1e-12)
    fp[loud < loud.max() - 60] = 0
    fp[0] = 0
    return fp


def best_lags(a, b, k=3):
    """The k best alignments (index in b minus index in a) by cross-correlation."""
    np = _np()
    size = 1 << (len(a) + len(b) - 1).bit_length()
    corr = np.fft.irfft((np.conj(np.fft.rfft(a, size, axis=0))
                         * np.fft.rfft(b, size, axis=0)).sum(1), size)
    lags = np.concatenate([np.arange(len(b)), np.arange(-(len(a) - 1), 0)])
    vals = np.concatenate([corr[:len(b)], corr[size - (len(a) - 1):]])
    picked = []
    for i in np.argsort(vals)[::-1]:
        if all(abs(lags[i] - p) > 2 * FPS for p in picked):
            picked.append(int(lags[i]))
            if len(picked) == k:
                break
    return picked


def runs_at_lag(a, b, lag, min_len=12, max_gap=3, thresh=0.35):
    """Frame ranges [s, e) of a where a[t] matches b[t + lag]."""
    np = _np()
    t0, t1 = max(0, -lag), min(len(a), len(b) - lag)
    if t1 - t0 < min_len * FPS:
        return []
    sim = (a[t0:t1] * b[t0 + lag:t1 + lag]).mean(1)       # 1 = identical bits
    w = int(2 * FPS)
    on = np.convolve(sim, np.ones(w) / w, mode="same") > thresh
    edges = np.flatnonzero(np.diff(np.concatenate(([0], on.astype(np.int8), [0]))))
    runs = []
    for s, e in zip(edges[::2], edges[1::2]):
        if runs and s - runs[-1][1] <= max_gap * FPS:
            runs[-1][1] = e
        else:
            runs.append([s, e])
    return [(t0 + s, t0 + e) for s, e in runs if e - s >= min_len * FPS]


def find_intros(videos):
    """{basename: [start, end] or None}: audio that several episodes share."""
    with ThreadPoolExecutor(min(8, os.cpu_count() or 2)) as ex:
        fps = list(ex.map(head_fingerprint, videos))
    segs = [[] for _ in videos]        # per episode: (start_s, end_s, other_episode)
    for i in range(len(videos)):
        for j in range(i + 1, min(len(videos), i + 1 + NEIGHBOURS)):
            a, b = fps[i], fps[j]
            if not len(a) or not len(b):
                continue
            for lag in best_lags(a, b):
                for s, e in runs_at_lag(a, b, lag):
                    segs[i].append((s / FPS, e / FPS, j))
                    segs[j].append(((s + lag) / FPS, (e + lag) / FPS, i))
    out = {}
    for i, v in enumerate(videos):
        peers = sum(1 for j in range(len(videos)) if j != i and abs(i - j) <= NEIGHBOURS)
        need = min(2, peers)           # 2 votes filter out one-off matches (recaps)
        best = None
        for s, _, _ in segs[i]:
            group = [g for g in segs[i] if abs(g[0] - s) <= 5]
            votes = len({g[2] for g in group})
            starts = sorted(g[0] for g in group)
            ends = sorted(g[1] for g in group)
            start, end = starts[len(starts) // 2], ends[len(ends) // 2] - 0.5
            if votes < need or not INTRO_MIN <= end - start <= INTRO_MAX:
                continue
            if best is None or (votes, end - start) > (best[0], best[2] - best[1]):
                best = (votes, start, end)
        out[os.path.basename(v)] = [round(best[1], 1), round(best[2], 1)] if best else None
    return out


def get_intros(videos, fresh=False):
    folder = os.path.realpath(os.path.dirname(videos[0]))
    sig = folder_sig(videos)
    if not fresh:
        entry = load_cache()["intro"].get(folder)
        if entry and entry.get("sig") == sig:
            return entry["eps"]
    eps = find_intros(videos) if len(videos) > 1 else {os.path.basename(videos[0]): None}
    update_cache(lambda c: c["intro"].__setitem__(folder, {"sig": sig, "eps": eps}))
    return eps


# ------------------------------------------- credits: local vision model --

PROMPT = ("Video frame from a TV episode or film. Answer with one word: CREDITS if it "
          "shows credits text (lists of names and roles, or a 'directed by' style "
          "card), otherwise SCENE.")
STEP = 10           # seconds between frames when walking through the credits
TAIL_SEARCH = 180   # look this far back from the end for the last credits frame
MAX_CREDITS = 900   # never walk back further than this


def ollama_url():
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
    if "://" not in host:
        host = "http://" + host
    return host.rstrip("/").replace("0.0.0.0", "127.0.0.1")


def ollama_problem(model):
    """None if `model` is ready to use, else a short reason."""
    try:
        with urllib.request.urlopen(ollama_url() + "/api/tags", timeout=3) as r:
            names = {m["name"] for m in json.load(r).get("models", [])}
    except (OSError, ValueError):
        return "Ollama is not running"
    if model not in names and f"{model}:latest" not in names:
        return f"model {model} not installed (ollama pull {model})"
    return None


ollama_proc = None      # the server we started ourselves, if any


def ollama_command():
    """How to start the Ollama server here, or None if we can't or shouldn't."""
    exe = os.environ.get("BINGECONE_OLLAMA")
    if exe == "off":
        return None
    if urllib.parse.urlparse(ollama_url()).hostname not in ("127.0.0.1", "localhost", "::1"):
        return None                             # remote server: not ours to start
    exe = exe or shutil.which("ollama")
    if not exe and WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "")
        installed = os.path.join(local, "Programs", "Ollama", "ollama.exe")
        exe = installed if os.path.isfile(installed) else None
    return [exe, "serve"] if exe else None


def ollama_up():
    try:
        with urllib.request.urlopen(ollama_url() + "/api/tags", timeout=10):
            return True
    except OSError:
        return False


def start_ollama(model):
    """Start the server if nothing answers. Returns ollama_problem(model)."""
    global ollama_proc
    command = None if ollama_up() else ollama_command()
    if command:
        stop_ollama()
        os.makedirs(CACHE_DIR, exist_ok=True)
        env = dict(os.environ, OLLAMA_HOST=urllib.parse.urlparse(ollama_url()).netloc)
        try:
            with open(os.path.join(CACHE_DIR, "ollama.log"), "w") as out:
                ollama_proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out,
                                               stderr=subprocess.STDOUT, env=env, **QUIET)
        except OSError as e:
            return f"could not start Ollama: {e}"
        until = time.time() + 30
        while time.time() < until and ollama_proc.poll() is None and not ollama_up():
            time.sleep(0.3)
    return ollama_problem(model)


def stop_ollama():
    """Stop the server, but only if we started it."""
    global ollama_proc
    proc, ollama_proc = ollama_proc, None
    if proc is None or proc.poll() is not None:
        return
    if WINDOWS:                                 # /T takes the model runner with it
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, **QUIET)
    else:
        proc.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)


atexit.register(stop_ollama)    # also covers VLC closing mid-analysis


def grab_frame(path, t):
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{t:.2f}", "-i", path,
                        "-an", "-sn", "-dn", "-frames:v", "1", "-vf", "scale=448:-2",
                        "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "-"],
                       capture_output=True, timeout=120, **QUIET)
    return r.stdout


def looks_like_credits(path, t, model):
    img = grab_frame(path, t)
    if not img:
        return False
    body = {"model": model, "prompt": PROMPT, "images": [base64.b64encode(img).decode()],
            "stream": False, "keep_alive": "2m",
            "options": {"temperature": 0, "num_predict": 8,
                        # leave half the cores for video playback
                        "num_thread": max(2, (os.cpu_count() or 4) // 2)}}
    req = urllib.request.Request(ollama_url() + "/api/generate", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return "CREDIT" in json.load(r).get("response", "").upper()


def find_credits(path, dur, model):
    """[start, end] of the end credits, or None. end < dur: a scene follows them."""
    seen = {}

    def credits_at(t):
        t = round(min(max(t, 0), dur - 1), 1)
        if t not in seen:
            seen[t] = looks_like_credits(path, t, model)
        return seen[t]

    # 1. last credits frame, allowing for a post-credits scene or logos after it
    last, t = None, dur - 3
    while t > max(0, dur - TAIL_SEARCH):
        if credits_at(t):
            last = t
            break
        t -= STEP
    if last is None:
        return None
    # 2. walk back through the credits until two scene frames in a row
    first, misses, t = last, 0, last - STEP
    while t > max(0, dur - MAX_CREDITS):
        if credits_at(t):
            first, misses = t, 0
        else:
            misses += 1
            if misses == 2:
                break
        t -= STEP
    # 3. narrow the start down to ~1s
    lo, hi = first - STEP, first
    while hi - lo > 1.5:
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if credits_at(mid) else (mid, hi)
    start, end = hi, dur
    # 4. a real scene after the credits (not just a logo): find where it begins
    if dur - last > 30:
        lo, hi = last, last + STEP
        while hi - lo > 1.5:
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if credits_at(mid) else (lo, mid)
        end = hi
    if end - start < 15:
        return None
    return [round(start, 1), round(end, 1)]


def cached_credits(path):
    path = path_key(path)
    entry = load_cache()["credits"].get(path)
    return entry if entry and entry.get("sig") == file_sig(path) else None


def get_credits(path, model, fresh=False):
    path = path_key(path)
    sig = file_sig(path)
    if not fresh:
        entry = cached_credits(path)
        if entry:
            return entry
    dur = probe_duration(path)
    entry = {"sig": sig, "model": model, "dur": round(dur, 1),
             "range": find_credits(path, dur, model)}
    update_cache(lambda c: c["credits"].__setitem__(path, entry))
    return entry


# ----------------------------------------------------------------- player --

class MprisPlayer:
    """Control VLC over MPRIS with playerctl (Linux)."""

    def state(self):
        """(status, position_s, path or None), or None if VLC isn't running."""
        try:
            r = subprocess.run(["playerctl", "-p", "vlc", "metadata", "--format",
                                "{{status}}\t{{position}}\t{{xesam:url}}"],
                               capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired:
            return None
        if r.returncode:
            return None
        status, pos, url = (r.stdout.rstrip("\n").split("\t") + ["", "", ""])[:3]
        return status, int(pos or 0) / 1e6, uri_to_path(url)

    def _run(self, *args):
        subprocess.run(["playerctl", "-p", "vlc", *args], capture_output=True, timeout=5)

    def seek(self, sec):
        self._run("position", f"{sec:.1f}")

    def next(self):
        self._run("next")


class HttpPlayer:
    """Control VLC over its web interface on localhost (Windows, or any OS)."""

    def __init__(self, port, password):
        self.base = f"http://127.0.0.1:{port}/requests/"
        self.auth = "Basic " + base64.b64encode(f":{password}".encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.paths = {}                      # playlist id -> path

    def _get(self, page, **params):
        url = self.base + page + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"Authorization": self.auth})
        with self.opener.open(req, timeout=5) as r:
            return json.load(r)

    def _load_paths(self, node):
        if "uri" in node:
            self.paths[str(node.get("id"))] = uri_to_path(node["uri"])
        for child in node.get("children", []):
            self._load_paths(child)

    def state(self):
        try:
            s = self._get("status.json")
            item = str(s.get("currentplid"))
            if item not in self.paths:
                self._load_paths(self._get("playlist.json"))
        except (OSError, ValueError):
            return None
        length = s.get("length") or 0
        # "time" is whole seconds; the position fraction is finer
        pos = s.get("position", 0) * length if length > 0 else s.get("time", 0)
        return str(s.get("state", "")).capitalize(), pos, self.paths.get(item)

    def seek(self, sec):
        self._get("status.json", command="seek", val=math.ceil(sec))

    def next(self):
        self._get("status.json", command="pl_next")


def backend():
    return os.environ.get("BINGECONE_BACKEND") or ("http" if WINDOWS else "mpris")


def make_player():
    if backend() != "http":
        return MprisPlayer()
    port, _, password = os.environ.get("BINGECONE_HTTP", "").partition(":")
    if not password:
        die("--watch is internal; use bingecone -s")
    return HttpPlayer(int(port), password)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def find_vlc():
    found = os.environ.get("BINGECONE_VLC") or shutil.which("vlc")
    if found or not WINDOWS:
        return found
    folders = []
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\VideoLAN\VLC", 0,
                                    winreg.KEY_READ | view) as key:
                    folders.append(winreg.QueryValueEx(key, "InstallDir")[0])
            except OSError:
                pass
    folders += [os.path.join(os.environ[v], "VideoLAN", "VLC")
                for v in ("ProgramFiles", "ProgramFiles(x86)") if v in os.environ]
    return next((exe for exe in (os.path.join(f, "vlc.exe") for f in folders)
                 if os.path.isfile(exe)), None)


def launch_vlc(exe, videos, extra):
    options = shlex.split(os.environ.get("BINGECONE_VLC_ARGS", "")) + extra
    cmd = [exe, *options, *videos]
    if WINDOWS and len(subprocess.list2cmdline(cmd)) > 30000:    # 32767 is the limit
        queue = os.path.join(CACHE_DIR, "queue.m3u8")
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(queue, "w", encoding="utf-8") as fh:
            fh.writelines(pathlib.Path(v).as_uri() + "\n" for v in videos)
        cmd = [exe, *options, queue]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


# ---------------------------------------------------------------- watcher --

def notify(title, body=""):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "bingecone", "-t", "3000", title, body],
                       capture_output=True)


def take_over_watch():
    """Claim the watcher slot; an older watcher sees this and exits."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(WATCH_PID, "w") as fh:
        fh.write(str(os.getpid()))


def replaced():
    """True once a newer bingecone -s has started its own watcher."""
    try:
        with open(WATCH_PID) as fh:
            owner = fh.read().strip()
    except OSError:
        return False
    return owner not in ("", str(os.getpid()))


def watch(videos, start, model):
    player = make_player()
    take_over_watch()
    if not WINDOWS:                     # Windows: priority is set at launch
        with contextlib.suppress(OSError):
            os.nice(10)
    playlist = [path_key(v) for v in videos[start:]]
    info = {p: {} for p in playlist}       # filled in by the analysis thread
    log(f"watching {len(playlist)} videos, model {model}")

    def analyse():
        try:
            intros = get_intros(videos)
            for p in playlist:
                info[p]["intro"] = intros.get(os.path.basename(p))
            log(f"intros: {sum(1 for p in playlist if info[p].get('intro'))}"
                f"/{len(playlist)} found")
        except Exception as e:                       # numpy missing, ffmpeg error...
            log(f"intro detection off: {e!r}")
        problem = None
        for p in playlist:
            t = time.time()
            try:
                entry = cached_credits(p)
                if not entry and not problem:
                    problem = start_ollama(model)
                    if problem:
                        log(f"credits detection off: {problem}")
                    else:
                        entry = get_credits(p, model)
            except Exception as e:                   # Ollama went away mid-way, etc.
                log(f"credits failed for {os.path.basename(p)}: {e!r}")
                continue
            if not entry:
                continue
            info[p]["credits"], info[p]["dur"] = entry["range"], entry["dur"]
            rng = entry["range"]
            log(f"credits {os.path.basename(p)}: "
                f"{fmt(rng[0]) + '-' + fmt(rng[1]) if rng else 'none'}"
                f" ({time.time() - t:.0f}s)")
        stop_ollama()

    threading.Thread(target=analyse, daemon=True).start()

    done, seen, last_seen = set(), False, time.time()
    while True:
        if replaced():
            log("newer bingecone took over, exiting")
            return
        state = player.state()
        now = time.time()
        if state is None:
            if now - last_seen > (8 if seen else 90):
                log("VLC gone, exiting")
                return
            time.sleep(2)
            continue
        seen, last_seen = True, now
        status, pos, path = state
        nap = 1.0
        ep = info.get(path)
        if ep is not None and status == "Playing":
            name = os.path.splitext(os.path.basename(path))[0]
            intro = ep.get("intro")
            if intro and (path, "intro") not in done:
                s, e = intro
                if s - 0.25 <= pos < e - 3:
                    done.add((path, "intro"))
                    player.seek(e)
                    log(f"skipped intro {fmt(s)}-{fmt(e)} in {name}")
                    notify("⏭ Skipped intro", name)
                elif pos < s:
                    nap = min(nap, max(0.2, s - pos))
            cred, dur = ep.get("credits"), ep.get("dur") or 0
            if cred and (path, "credits") not in done:
                s, e = cred
                if s <= pos < e - 2:
                    done.add((path, "credits"))
                    if e < dur - 2:
                        player.seek(e)
                        log(f"skipped credits to post-credits scene in {name}")
                        notify("⏭ Skipped credits", "post-credits scene")
                    elif path != playlist[-1]:
                        player.next()
                        log(f"credits at {fmt(s)} in {name}: next episode")
                        notify("⏭ Skipped credits", "next episode")
                elif pos < s:
                    nap = min(nap, max(0.2, s - pos))
        time.sleep(nap)


# ------------------------------------------------------------------- main --

def skip_summary(videos):
    """{basename: 'intro 4:30-5:30  credits 35:38'} from the cache only."""
    cache = load_cache()
    folder = os.path.realpath(os.path.dirname(videos[0]))
    intros = cache["intro"].get(folder, {}).get("eps", {})
    out = {}
    for v in videos:
        parts = []
        it = intros.get(os.path.basename(v))
        if it:
            parts.append(f"intro {fmt(it[0])}-{fmt(it[1])}")
        cr = cache["credits"].get(path_key(v))
        if cr and cr.get("range"):
            parts.append(f"credits {fmt(cr['range'][0])}")
        out[os.path.basename(v)] = "  ".join(parts)
    return out


def scan(videos, model):
    t = time.time()
    print(f"intro: matching audio across {len(videos)} videos...", flush=True)
    try:
        intros = get_intros(videos, fresh=True)
        print(f"  done in {time.time() - t:.0f}s")
    except Exception as e:
        print(f"  intro detection failed: {e!r}")
        intros = {}
    problem = start_ollama(model)
    print(f"credits: {problem}" if problem else
          f"credits: asking {model} (the first frame loads the model)...", flush=True)
    for i, v in enumerate(videos):
        name = os.path.basename(v)
        it = intros.get(name)
        line = f"{i + 1:>3}. {name}\n       intro   " + \
            (f"{fmt(it[0])} - {fmt(it[1])}" if it else "-")
        if not problem:
            t = time.time()
            try:
                entry = get_credits(v, model, fresh=True)
                rng = entry["range"]
                if rng:
                    after = " (post-credits scene)" if rng[1] < entry["dur"] - 2 else " -> end"
                    line += f"\n       credits {fmt(rng[0])} - {fmt(rng[1])}{after}"
                else:
                    line += "\n       credits -"
                line += f"   [{time.time() - t:.0f}s]"
            except Exception as e:
                line += f"\n       credits failed: {e!r}"
        print(line, flush=True)
    stop_ollama()


def setup_streams():
    global GUI
    GUI = sys.stdout is None or sys.stderr is None
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            setattr(sys, name, open(os.devnull, "w"))
        elif WINDOWS:                   # redirected output defaults to a legacy codepage
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv):
    setup_streams()
    ap = argparse.ArgumentParser(prog="bingecone", add_help=False)
    ap.add_argument("target", nargs="?")
    ap.add_argument("episode", nargs="?")
    ap.add_argument("-h", "--help", action="store_true")
    ap.add_argument("-l", "--list", action="store_true")
    ap.add_argument("-p", "--playlist", action="store_true")
    ap.add_argument("-s", "--skip", action="store_true")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--watch", action="store_true")        # internal: the skip watcher
    ap.add_argument("--model", default=os.environ.get("BINGECONE_MODEL") or DEFAULT_MODEL)
    args = ap.parse_args(argv)
    if args.help:
        print(__doc__.strip())
        return

    if args.target and WINDOWS:         # Explorer passes a drive root as D:\"
        args.target = args.target.rstrip('"')
    target = os.path.abspath(args.target) if args.target else os.getcwd()
    start_file = None
    if os.path.isfile(target):
        start_file, target = os.path.realpath(target), os.path.dirname(target)
    if not os.path.isdir(target):
        die(f"not a folder or file: {target}")

    videos = list_videos(target)
    if not videos:
        die(f"no videos in {target}")

    if args.playlist:
        out = os.path.join(target, "playlist.m3u")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("#EXTM3U\n")
            for v in videos:
                fh.write(f"#EXTINF:-1,{os.path.splitext(os.path.basename(v))[0]}\n")
                fh.write(os.path.basename(v) + "\n")
        print(f"wrote {out} ({len(videos)} videos)")
        return

    if args.scan:
        scan(videos, args.model)
        return

    if start_file:
        start = [path_key(v) for v in videos].index(path_key(start_file))
    elif args.episode:
        try:
            start = int(args.episode) - 1
        except ValueError:
            die(f"episode number expected, got {args.episode!r}")
        if not 0 <= start < len(videos):
            die(f"pick 1-{len(videos)}")
    else:
        start = continue_index(videos)

    if args.watch:
        watch(videos, start, args.model)
        return

    if args.list:
        notes = skip_summary(videos)
        for i, v in enumerate(videos):
            mark = "▶" if i == start else ("✓" if i < start else " ")
            note = notes[os.path.basename(v)]
            print(f" {mark} {i + 1:>2}. {os.path.basename(v)}" + (f"   [{note}]" if note else ""))
        if start >= len(videos):
            print("   all watched")
        return

    if start >= len(videos):
        msg = f"All {len(videos)} watched. Restart with: bingecone \"{target}\" 1"
        print(msg)
        popup(msg)
        return

    exe = find_vlc()
    if not exe:
        die("VLC not found (install it, or set BINGECONE_VLC to its path)")

    extra, env = [], dict(os.environ)
    if args.skip and backend() == "http":
        port, password = free_port(), secrets.token_urlsafe(16)
        env["BINGECONE_HTTP"] = f"{port}:{password}"
        extra = ["--extraintf=http", "--http-host=127.0.0.1", f"--http-port={port}",
                 f"--http-password={password}", "--no-one-instance"]
    elif args.skip and not shutil.which("playerctl"):
        die("auto-skip needs playerctl")

    print(f"▶ {os.path.basename(videos[start])}  ({start + 1}/{len(videos)}, "
          f"{len(videos) - start - 1} more queued)", flush=True)
    launch_vlc(exe, videos[start:], extra)

    if args.skip:
        problem = ollama_problem(args.model)
        if problem and ollama_command() and not ollama_up():
            problem = None                      # the watcher will start it
        print("auto-skip on: intro (audio match)" +
              (f", credits off ({problem})" if problem else f", credits ({args.model})") +
              f"\n  log: {WATCH_LOG}")
        os.makedirs(CACHE_DIR, exist_ok=True)
        detach = {"creationflags": subprocess.CREATE_NO_WINDOW
                  | subprocess.CREATE_NEW_PROCESS_GROUP
                  | subprocess.BELOW_NORMAL_PRIORITY_CLASS} if WINDOWS \
            else {"start_new_session": True}
        with open(WATCH_LOG, "w") as logf:
            subprocess.Popen([sys.executable, os.path.realpath(__file__), "--watch",
                              "--model", args.model, target, str(start + 1)],
                             stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                             env=env, **detach)


if __name__ == "__main__":
    main(sys.argv[1:])
