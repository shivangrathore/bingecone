"""Run: python -m unittest discover -s tests -v

Tests needing ffmpeg, numpy or VLC are skipped when those are missing."""
import importlib.util
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import bingecone  # noqa: E402

HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
VLC = bingecone.find_vlc()
HEADLESS = "--ignore-config -I dummy --vout=dummy --aout=dummy"


def make_episode(path, parts):
    """Write a small video whose audio is noise; parts = [(seed, seconds)]."""
    import numpy as np
    audio = np.concatenate([np.random.default_rng(seed).uniform(-0.4, 0.4, int(sec * 8000))
                            for seed, sec in parts])
    wav = str(path) + ".wav"
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes((audio * 32767).astype("<i2").tobytes())
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=s=64x36:r=5",
                    "-i", wav, "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(path)],
                   check=True)
    os.remove(wav)


class TempDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name).resolve()


class History(TempDir):
    def videos(self, *names):
        for n in names:
            (self.dir / n).touch()
        return bingecone.list_videos(str(self.dir))

    def history(self, videos, times):
        conf = self.dir / "vlc.ini"
        uris = ", ".join(pathlib.Path(v).as_uri() for v in videos)
        conf.write_text(f"[General]\nx=1\n\n[RecentsMRL]\nlist={uris}\n"
                        f"times={', '.join(map(str, times))}\n", encoding="utf-8")
        return mock.patch.object(bingecone, "VLC_CONF", str(conf))

    def test_natural_order(self):
        videos = self.videos("e10.mkv", "e2.mkv", "e1.mkv", "notes.txt")
        self.assertEqual([os.path.basename(v) for v in videos], ["e1.mkv", "e2.mkv", "e10.mkv"])

    def test_continue(self):
        videos = self.videos("Show S01 #1.mkv", "Show S01 #2.mkv", "Show S01 #3 é.mkv")
        with self.history([videos[1]], [5000]):          # stopped mid-way
            self.assertEqual(bingecone.continue_index(videos), 1)
        with self.history([videos[2], videos[0]], [-1, 5000]):   # finished
            self.assertEqual(bingecone.continue_index(videos), 3)
        with self.history([], []):
            self.assertEqual(bingecone.continue_index(videos), 0)


class Credits(unittest.TestCase):
    def find(self, start, end, dur=1500):
        with mock.patch.object(bingecone, "looks_like_credits",
                               lambda path, t, model: start <= t < end):
            return bingecone.find_credits("x", dur, "model")

    def test_credits_to_the_end(self):
        start, end = self.find(1400, 1500)
        self.assertAlmostEqual(start, 1400, delta=2)
        self.assertEqual(end, 1500)

    def test_post_credits_scene(self):
        start, end = self.find(1340, 1420)
        self.assertAlmostEqual(start, 1340, delta=2)
        self.assertAlmostEqual(end, 1420, delta=2)

    def test_no_credits(self):
        self.assertIsNone(self.find(0, 0))


FAKE_OLLAMA = """
import http.server, os
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"models": [{"name": "m:latest"}]}')
host, port = os.environ["OLLAMA_HOST"].split(":")
http.server.HTTPServer((host, int(port)), H).serve_forever()
"""


class OllamaServer(TempDir):
    def setUp(self):
        super().setUp()
        host = f"127.0.0.1:{bingecone.free_port()}"
        for patch in (mock.patch.dict(os.environ, OLLAMA_HOST=host, no_proxy="127.0.0.1"),
                      mock.patch.object(bingecone, "CACHE_DIR", str(self.dir)),
                      mock.patch.object(bingecone, "ollama_command",
                                        lambda: [sys.executable, "-c", FAKE_OLLAMA])):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(bingecone.stop_ollama)

    def test_started_when_off_and_stopped_after(self):
        self.assertIsNone(bingecone.start_ollama("m"))
        self.assertTrue(bingecone.ollama_up())
        bingecone.stop_ollama()
        self.assertFalse(bingecone.ollama_up())

    def test_running_server_is_left_alone(self):
        server = subprocess.Popen([sys.executable, "-c", FAKE_OLLAMA])
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        until = time.time() + 15
        while not bingecone.ollama_up() and time.time() < until:
            time.sleep(0.1)
        self.assertIsNone(bingecone.start_ollama("m"))
        bingecone.stop_ollama()
        self.assertIsNone(server.poll())


@unittest.skipUnless(HAVE_NUMPY and HAVE_FFMPEG, "needs numpy and ffmpeg")
class Intro(TempDir):
    def test_finds_shared_audio(self):
        for i, lead in enumerate([5, 12, 20], 1):
            make_episode(self.dir / f"e{i}.mkv", [(i, lead), (99, 30), (i + 50, 40)])
        found = bingecone.find_intros(bingecone.list_videos(str(self.dir)))
        for i, lead in enumerate([5, 12, 20], 1):
            start, end = found[f"e{i}.mkv"]
            self.assertAlmostEqual(start, lead, delta=3)
            self.assertAlmostEqual(end, lead + 30, delta=3)


@unittest.skipUnless(VLC and HAVE_NUMPY and HAVE_FFMPEG, "needs VLC, numpy and ffmpeg")
class RealVlc(TempDir):
    """Drives a headless VLC over its web interface (the Windows code path)."""

    def episodes(self):
        for i in (1, 2):
            make_episode(self.dir / f"e{i}.mkv", [(i, 60)])
        return bingecone.list_videos(str(self.dir))

    def wait(self, check, seconds=30):
        until = time.time() + seconds
        while time.time() < until:
            value = check()
            if value:
                return value
            time.sleep(0.25)
        self.fail("timed out")

    def test_http_player(self):
        videos = self.episodes()
        port, password = bingecone.free_port(), secrets.token_urlsafe(8)
        proc = subprocess.Popen([VLC, *HEADLESS.split(), "--extraintf=http",
                                 "--http-host=127.0.0.1", f"--http-port={port}",
                                 f"--http-password={password}", *videos],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        player = bingecone.HttpPlayer(port, password)

        def playing(path, after=0.0):
            s = player.state()
            return s and s[0] == "Playing" and s[2] == path and s[1] >= after and s

        first, second = map(bingecone.path_key, videos)
        self.wait(lambda: playing(first, 0.5))
        player.seek(30)
        self.wait(lambda: playing(first, 29))
        player.next()
        self.wait(lambda: playing(second))

    def test_skip_end_to_end(self):
        videos = self.episodes()
        cache = self.dir / "cache"
        cache.mkdir()
        env = dict(os.environ, BINGECONE_CACHE_DIR=str(cache), BINGECONE_BACKEND="http",
                   BINGECONE_VLC=VLC, BINGECONE_VLC_ARGS=HEADLESS + " --play-and-exit",
                   OLLAMA_HOST="127.0.0.1:9", BINGECONE_OLLAMA="off")
        with mock.patch.object(bingecone, "CACHE_DIR", str(cache)), \
                mock.patch.object(bingecone, "CACHE", str(cache / "analysis.json")):
            entry = {"sig": bingecone.folder_sig(videos),
                     "eps": {"e1.mkv": [2.0, 52.0], "e2.mkv": None}}
            bingecone.update_cache(lambda c: c["intro"].__setitem__(str(self.dir), entry))
        subprocess.run([sys.executable, str(ROOT / "bingecone.py"), "-s", str(self.dir), "1"],
                       env=env, check=True, capture_output=True, timeout=60)
        log = cache / "watch.log"

        def said(text):
            return log.exists() and text in log.read_text(encoding="utf-8", errors="replace")

        try:
            self.wait(lambda: said("skipped intro"))
            self.wait(lambda: said("VLC gone"), 120)     # rest of e1, then all of e2
        finally:
            print(log.read_text(encoding="utf-8", errors="replace"))


if __name__ == "__main__":
    unittest.main()
