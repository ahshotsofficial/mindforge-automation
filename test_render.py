#!/usr/bin/env python3
"""
Mindforge renderer tests.

Run:  python test_render.py
Lightweight (stdlib unittest): fast unit tests + one small real-MP4
integration test (270x480 preview render, a few seconds of video).
"""

import json
import struct
import subprocess
import sys
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import render  # noqa: E402


def is_valid_mp4_start(path):
    """A real MP4 starts with a box whose size>0 and type is 'ftyp'."""
    with open(path, "rb") as f:
        head = f.read(12)
    if len(head) < 12:
        return False
    size = struct.unpack(">I", head[:4])[0]
    return head[4:8] == b"ftyp" and size > 0


def load_sample_pkg():
    data = {
        "topic": "Test Topic",
        "scenes": [
            {"role": "HOOK", "time": "0:00 - 0:03", "overlay": "HOOK TEXT"},
            {"role": "SETUP", "time": "0:03 - 0:15", "overlay": "SETUP TEXT"},
            {"role": "MECHANISM", "time": "0:15 - 0:32", "overlay": "MECH TEXT"},
            {"role": "PROOF / CONTRAST", "time": "0:32 - 0:48", "overlay": "PROOF TEXT"},
            {"role": "PAYOFF / CTA", "time": "0:48 - 0:60", "overlay": "PAYOFF TEXT"},
        ],
    }
    return data


class TestParsing(unittest.TestCase):
    def test_parse_scenes_edges(self):
        edges = render.parse_scenes(load_sample_pkg())
        self.assertEqual(edges, [(0, 3), (3, 15), (15, 32), (32, 48), (48, 60)])

    def test_parse_scenes_bad_time_raises(self):
        pkg = {"scenes": [{"time": "whenever"}]}
        with self.assertRaises(ValueError):
            render.parse_scenes(pkg)

    def test_scene_window(self):
        edges = render.parse_scenes(load_sample_pkg())
        s, e, lt = render.scene_window(0, edges)
        self.assertEqual((s, e), (0, 3))
        s, e, lt = render.scene_window(47.9, edges)
        self.assertEqual((s, e), (32, 48))
        s, e, lt = render.scene_window(59.99, edges)
        self.assertEqual((s, e), (48, 60))

    def test_parse_decimal_scene_times(self):
        pkg = {"scenes": [
            {"time": "0:00 - 0:01.20"},
            {"time": "0:01.20 - 0:02.50"},
            {"time": "0:02.50 - 0:04"},
        ]}
        self.assertEqual(render.parse_scenes(pkg),
                         [(0.0, 1.2), (1.2, 2.5), (2.5, 4.0)])

    def test_timing_matches_uses_tolerance(self):
        a = {"total_seconds": 4.0,
             "windows": [[0, 1], [1, 2], [2, 3], [3, 3.5], [3.5, 4.0]]}
        b = {"total_seconds": 4.02,
             "windows": [[0, 1.01], [1, 2], [2, 3], [3, 3.5], [3.5, 4.0]]}
        c = {"total_seconds": 4.0,
             "windows": [[0, 1], [1, 2], [2, 3], [3, 3.5], [3.5, 5.0]]}
        self.assertTrue(render._timing_matches(a, b))
        self.assertFalse(render._timing_matches(a, c))
        self.assertTrue(render._timing_matches(None, c))


class TestText(unittest.TestCase):
    def setUp(self):
        self.img = render.Image.new("RGB", (render.W, render.H))
        self.d = render.ImageDraw.Draw(self.img)

    def test_font_found(self):
        self.assertNotEqual(render._find_font_path(), "")

    def test_wrap_respects_width(self):
        font = render.get_font(40)
        lines = render.wrap_line(self.d, "one two three four five six", font, 300)
        for ln in lines:
            self.assertLessEqual(render.text_w(self.d, ln, font), 300 + font.size)

    def test_fit_text_shrinks(self):
        font, lines, lh = render.fit_text(
            self.d, "THIS IS A VERY LONG SENTENCE THAT MUST SHRINK TO FIT THE BOX",
            600, 300, max_size=72)
        self.assertTrue(all(render.text_w(self.d, ln, font) <= 620 for ln in lines))

    def test_overlay_x_stripped(self):
        font, lines, _ = render.fit_text(self.d, "WRONG BELIEF. ✗", 500, 200)
        self.assertNotIn("✗", " ".join(lines))


class TestFrame(unittest.TestCase):
    def test_frame_dimensions_and_mode(self):
        pkg = load_sample_pkg()
        edges = render.parse_scenes(pkg)
        texts = [s["overlay"] for s in pkg["scenes"]]
        for t in (0.0, 5.0, 20.0, 40.0, 55.0):
            img = render.render_frame(pkg, edges, texts, t, size=(270, 480))
            self.assertEqual(img.size, (270, 480))
            self.assertEqual(img.mode, "RGB")

    def test_fade_frame_is_darker(self):
        from PIL import ImageStat
        pkg = load_sample_pkg()
        edges = render.parse_scenes(pkg)
        texts = [s["overlay"] for s in pkg["scenes"]]
        bright = render.render_frame(pkg, edges, texts, 1.5, size=(270, 480))
        dark = render.render_frame(pkg, edges, texts, 0.05, size=(270, 480))
        b_mean = sum(ImageStat.Stat(bright).mean)
        d_mean = sum(ImageStat.Stat(dark).mean)
        self.assertLess(d_mean, b_mean)


class TestIntegration(unittest.TestCase):
    def test_real_mp4_preview_render(self):
        """Renders a tiny real MP4 and checks its container signature."""
        with TemporaryDirectory() as td:
            out = Path(td) / "test_preview.mp4"
            pkg = load_sample_pkg()
            path, frames = render.render_video(
                pkg, out, width=270, height=480, fps=10, max_t=2.0,
                preset="ultrafast", crf="30")
            self.assertTrue(path.exists())
            self.assertGreater(path.stat().st_size, 2000, "MP4 suspiciously small")
            self.assertEqual(frames, 20)
            self.assertTrue(is_valid_mp4_start(path), "not a valid MP4 container")

    def test_adaptive_timing_and_audio_shorten_the_video(self):
        with TemporaryDirectory() as td:
            td = Path(td)
            audio = td / "narration.wav"
            with wave.open(str(audio), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x00\x00" * (24000 * 4))
            timing = {
                "total_seconds": 4.0,
                "windows": [[0.0, 0.8], [0.8, 1.6], [1.6, 2.4],
                            [2.4, 3.2], [3.2, 4.0]],
            }
            (td / "timing.json").write_text(json.dumps(timing), encoding="utf-8")
            out = td / "short.mp4"
            path, frames = render.render_video(
                load_sample_pkg(), out, width=270, height=480, fps=10,
                preset="ultrafast", crf="30", audio_path=audio)
            self.assertTrue(path.exists())
            self.assertEqual(frames, 40)
            self.assertAlmostEqual(render.probe_audio_duration(audio), 4.0,
                                   delta=0.01)
            ff = __import__("imageio_ffmpeg").get_ffmpeg_exe()
            probe = subprocess.run([ff, "-i", str(path)],
                                   capture_output=True, text=True, timeout=60)
            self.assertIn("Duration: 00:00:04", probe.stderr)

    def test_package_timing_controls_rendered_duration(self):
        """Package metadata must drive the render, not just sibling timing."""
        with TemporaryDirectory() as td:
            td = Path(td)
            pkg = load_sample_pkg()
            pkg["duration_seconds"] = 4.0
            pkg["timing"] = {
                "mode": "adaptive",
                "source": "narrator",
                "total_seconds": 4.0,
                "windows": [[0.0, 0.8], [0.8, 1.6], [1.6, 2.4],
                            [2.4, 3.2], [3.2, 4.0]],
            }
            out = td / "pkg_timed.mp4"
            path, frames = render.render_video(
                pkg, out, width=270, height=480, fps=10,
                preset="ultrafast", crf="30")
            self.assertTrue(path.exists())
            self.assertEqual(frames, 40)
            self.assertEqual(render.TRACK_SECONDS, 4.0)
            ff = __import__("imageio_ffmpeg").get_ffmpeg_exe()
            probe = subprocess.run([ff, "-i", str(path)],
                                   capture_output=True, text=True, timeout=60)
            self.assertIn("Duration: 00:00:04", probe.stderr)

    def test_fixed_60s_package_stays_60s_without_timing_metadata(self):
        """Legacy 60s packages (no timing fields) must keep working."""
        with TemporaryDirectory() as td:
            out = Path(td) / "fixed.mp4"
            path, frames = render.render_video(
                load_sample_pkg(), out, width=270, height=480, fps=10,
                max_t=1.0, preset="ultrafast", crf="30")
            self.assertTrue(path.exists())
            self.assertEqual(frames, 10)      # max_t limits the encoded frames
            self.assertEqual(render.TRACK_SECONDS, 60.0)
            self.assertEqual(render.SCENE_EDGES,
                             [(0, 3), (3, 15), (15, 32), (32, 48), (48, 60)])

    def test_stale_package_contradicting_timing_json_is_rejected(self):
        with TemporaryDirectory() as td:
            td = Path(td)
            audio = td / "narration.wav"
            with wave.open(str(audio), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(b"\x00\x00" * (24000 * 4))
            # Package still claims the fixed 60s layout; timing.json is adaptive.
            (td / "timing.json").write_text(json.dumps({
                "total_seconds": 4.0,
                "windows": [[0.0, 0.8], [0.8, 1.6], [1.6, 2.4],
                            [2.4, 3.2], [3.2, 4.0]],
            }), encoding="utf-8")
            pkg = load_sample_pkg()
            pkg["duration_seconds"] = 60.0
            pkg["timing"] = {
                "mode": "fixed", "source": "generated", "total_seconds": 60.0,
                "windows": [[0, 3], [3, 15], [15, 32], [32, 48], [48, 60]],
            }
            with self.assertRaises(ValueError) as ctx:
                render.render_video(
                    pkg, td / "bad.mp4", width=270, height=480, fps=10,
                    preset="ultrafast", crf="30", audio_path=audio)
            self.assertIn("contradicts sibling timing.json", str(ctx.exception))

    def test_package_duration_contradicting_package_timing_is_rejected(self):
        with TemporaryDirectory() as td:
            pkg = load_sample_pkg()
            pkg["duration_seconds"] = 60.0
            pkg["timing"] = {
                "mode": "adaptive", "source": "narrator", "total_seconds": 4.0,
                "windows": [[0.0, 0.8], [0.8, 1.6], [1.6, 2.4],
                            [2.4, 3.2], [3.2, 4.0]],
            }
            with self.assertRaises(ValueError) as ctx:
                render.render_video(
                    pkg, Path(td) / "bad.mp4", width=270, height=480, fps=10,
                    preset="ultrafast", crf="30")
            self.assertIn("duration_seconds", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
