import array
import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import autoedit

# White picture and a tone at the same moments; black and silent otherwise.
LOUD = "between(t,1,3)+between(t,5,7)+between(t,9,10.5)"


def make(path, rate="30000/1001", size="640x360", sound=LOUD, length=12):
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
           f"color=black:s={size}:r={rate}:d={length},drawbox=c=white:t=fill:enable='{LOUD}'"]
    if sound:
        cmd += ["-f", "lavfi", "-i",
                f"aevalsrc='0.05*sin(2*PI*440*t)*({sound})':s=44100:d={length}", "-c:a", "aac"]
    subprocess.run(cmd + ["-pix_fmt", "yuv420p", str(path)], check=True)


def onsets(values, step, threshold):
    return [i * step for i in range(1, len(values))
            if values[i] > threshold >= values[i - 1]] + ([0.0] if values[0] > threshold else [])


def picture_onsets(path, fps):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=1:1,format=gray",
                          "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    return sorted(onsets(list(raw), float(1 / fps), 128))


def sound_onsets(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "48000",
                          "-f", "s16le", "-"], check=True, capture_output=True).stdout
    samples = array.array("h", raw)
    peaks = [max(map(abs, samples[i:i + 240])) for i in range(0, len(samples), 240)]
    return sorted(onsets(peaks, 0.005, 1500))


class Planning(unittest.TestCase):
    def test_keeps_padding_and_trims_ends(self):
        kept = autoedit.frames_to_keep([(0, 1), (3, 5), (9, 10)], 10, Fraction(10), 0.2)
        self.assertEqual(kept, [(8, 32), (48, 92)])

    def test_all_silent_and_no_silence(self):
        self.assertEqual(autoedit.frames_to_keep([(0, 10)], 10, Fraction(10), 0.2), [])
        self.assertEqual(autoedit.frames_to_keep([], 10, Fraction(10), 0.2), [(0, 100)])

    def test_audio_never_drifts(self):
        fps = Fraction(30000, 1001)
        kept = [(i * 45, i * 45 + 28) for i in range(1000)]
        blocks = autoedit.audio_blocks(kept, fps)
        self.assertAlmostEqual(sum(b - a for a, b in blocks), float(28000 / fps * 1000), delta=1)
        self.assertTrue(all(x[1] <= y[0] for x, y in zip(blocks, blocks[1:])))

    def test_frame_rate(self):
        self.assertEqual(autoedit.pick_fps("2997/100"), Fraction(30000, 1001))
        self.assertEqual(autoedit.pick_fps("0/0"), 30)
        self.assertEqual(autoedit.pick_fps("240/1"), 60)


class Editing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.input, self.output = Path(temp.name, "in put"), Path(temp.name, "out")
        self.input.mkdir()

    def run_tool(self, *extra):
        log = io.StringIO()
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            code = autoedit.main(["--input", str(self.input), "--output", str(self.output), *extra])
        return code, log.getvalue()

    def test_cuts_stay_in_sync(self):
        make(self.input / "my clip's.mp4")
        code, log = self.run_tool()
        self.assertEqual(code, 0, log)
        fps = Fraction(30000, 1001)
        for kind in ("edited", "vertical"):
            result = self.output / f"my clip's_{kind}.mp4"
            self.assertAlmostEqual(autoedit.probe(result)["duration"], 6.4, delta=0.2)
            picture, sound = picture_onsets(result, fps), sound_onsets(result)
            self.assertEqual((len(picture), len(sound)), (3, 3))
            for a, b in zip(picture, sound):
                self.assertAlmostEqual(a, b, delta=0.045)
        size = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                               "stream=width,height", "-of", "csv=p=0", str(result)],
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual(size, "1080,1920")
        self.assertIn("Already edited", self.run_tool()[1])

    def test_audio_is_levelled(self):
        make(self.input / "quiet.mp4")
        self.run_tool("--vertical", "off")
        log = subprocess.run(["ffmpeg", "-nostats", "-i", str(self.output / "quiet_edited.mp4"), "-af",
                              "ebur128", "-f", "null", "-"], capture_output=True, text=True).stderr
        self.assertAlmostEqual(float(re.findall(r"I:\s+(-?[\d.]+) LUFS", log)[-1]), -14, delta=1)

    def test_no_audio_silent_audio_and_bad_file(self):
        make(self.input / "a.mp4", sound=None, length=2)
        make(self.input / "b.mp4", sound="0", length=2)
        (self.input / "c.mp4").write_bytes(b"not a video")
        code, log = self.run_tool("--vertical", "crop")
        self.assertEqual(code, 1)
        self.assertIn("FAILED", log)
        self.assertEqual(sorted(p.name for p in self.output.iterdir()),
                         ["a_edited.mp4", "a_vertical.mp4", "b_edited.mp4", "b_vertical.mp4"])

    def test_many_cuts(self):
        source = self.input / "long.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:r=30:d=900",
                        "-f", "lavfi", "-i", "aevalsrc='0.1*sin(2*PI*440*t)*lt(mod(t,1.5),0.6)':s=48000:d=900",
                        "-pix_fmt", "yuv420p", str(source)], check=True)
        code, log = self.run_tool("--vertical", "off")
        self.assertEqual(code, 0, log)
        streams = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=duration", "-of",
                                  "csv=p=0", str(self.output / "long_edited.mp4")],
                                 capture_output=True, text=True).stdout.split()
        self.assertLess(float(streams[0]), 600)
        self.assertAlmostEqual(float(streams[0]), float(streams[1]), delta=0.1)


if __name__ == "__main__":
    unittest.main()
