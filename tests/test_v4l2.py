import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "camera/v4l2.py"
spec = importlib.util.spec_from_file_location("v4l2", HELPER)
v4l2 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v4l2)

try:
    from PIL import Image
except ImportError:
    Image = None

# A 20MP USB camera's MJPEG sizes and rates as V4L2 lists them: 30 fps only at 16:9 sizes.
CAMERA = [(5120, 3840, [27.5, 25, 10]), (5120, 2880, [30, 27.5, 25]), (3840, 2160, [30, 25]),
          (1920, 1080, [30.00003, 25]), (1600, 1200, [27.5, 25]), (640, 480, [27.5])]


class ChooseTest(unittest.TestCase):
    def test_detail_takes_the_most_pixels(self):
        self.assertEqual(v4l2.choose(CAMERA, motion=False), (5120, 3840, 27.5))

    def test_motion_takes_1080p_at_a_nominal_30(self):
        self.assertEqual(v4l2.choose(CAMERA, motion=True), (1920, 1080, 30.00003))
        self.assertIsNone(v4l2.choose([(1920, 1080, [25])], motion=True))

    def test_equal_sizes_prefer_the_faster(self):
        self.assertEqual(v4l2.choose([(800, 600, [15]), (600, 800, [30])], motion=False), (600, 800, 30))


class ParseTest(unittest.TestCase):
    def test_fields_as_main_swift_reads_them(self):
        self.assertEqual(v4l2.parse("t 90"), {"token": "t", "angle": "90", "zoom": 1.0, "record": None, "motion": False})
        self.assertEqual(v4l2.parse("t 270 2.5 motion")["zoom"], 2.5)
        film = v4l2.parse("t 0 2 0.5 1.5 motion")
        self.assertEqual((film["record"], film["zoom"], film["motion"]), ((2.0, 0.5), 1.5, True))

    def test_bad_requests_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            v4l2.directory = Path(tmp)
            for bad in ("t 0 9", "t 0 2 2", "t 0 31 0.5", "t"):
                with self.assertRaises(SystemExit):
                    v4l2.parse(bad)
                self.assertTrue((Path(tmp) / "error").exists())


@unittest.skipIf(Image is None, "needs Pillow")
class TransformTest(unittest.TestCase):
    def frame(self):
        # Wide, with a white block at the top left, to see which way it turned.
        image = Image.new("RGB", (160, 80), (0, 0, 0))
        image.paste((255, 255, 255), (0, 0, 40, 20))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=95)
        return out.getvalue()

    def open(self, data):
        return Image.open(io.BytesIO(data)).convert("L")

    def test_untouched_frame_is_passed_on(self):
        data = self.frame()
        self.assertIs(v4l2.transform(data, "0", 1, 1, 90), data)

    def test_turns_clockwise(self):
        turned = self.open(v4l2.transform(self.frame(), "90", 1, 1, 90))
        self.assertEqual(turned.size, (80, 160))
        self.assertGreater(turned.getpixel((70, 10)), 200)  # the top left went to the top right
        self.assertLess(turned.getpixel((10, 10)), 50)

    def test_zoom_crops_the_middle_then_scale_shrinks(self):
        self.assertEqual(self.open(v4l2.transform(self.frame(), "0", 2, 1, 90)).size, (80, 40))
        self.assertEqual(self.open(v4l2.transform(self.frame(), "270", 2, 0.5, 90)).size, (20, 40))
        self.assertEqual(self.open(v4l2.transform(self.frame(), "0", 1, 0.5, 90)).size, (80, 40))


class FakeStream:
    """Frames at 30 fps, numbered in their bytes; `at` maps a frame number to what the client does then."""

    def __init__(self, at, limit=2000):
        self.k, self.at, self.limit = 0, at, limit

    def stamp(self):
        return self.k / 30

    def next(self, timeout):
        if self.k >= self.limit:
            return None
        if self.k in self.at:
            self.at[self.k]()
        frame = (self.stamp(), f"JPEG{self.k}".encode())
        self.k += 1
        return frame


class ServeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        v4l2.directory = self.dir

    def request(self, text):
        return lambda: (self.dir / "request").write_text(text)

    def test_a_still_and_a_film(self):
        seen = {}

        def take(name):
            def read():
                seen[name] = (self.dir / "frame.jpg").read_bytes()
                (self.dir / "request").unlink()
            return read

        stream = FakeStream({20: self.request("one 0"), 25: take("still"), 30: self.request("two 0 0.2 1"),
                             45: take("film")})
        v4l2.serve(stream, motion=False, clock=stream.stamp)
        # The request was seen on frame 20; the answer is the next frame, taken after it.
        self.assertEqual(seen["still"], b"oneJPEG21")
        self.assertEqual((self.dir / "rolling").read_text(), "two")
        summary = json.loads(seen["film"][3:])
        frames = sorted((self.dir / summary["folder"]).iterdir())
        # 0.2 s at 30 fps from frame 30: six frames, timed from the first.
        self.assertEqual(summary["count"], 6)
        self.assertEqual([f.name for f in frames][:2], ["00000-000000.jpg", "00001-000033.jpg"])
        self.assertEqual(frames[0].read_bytes(), b"JPEG30")
        # Idle for 15 s after the film, then it leaves on its own.
        self.assertAlmostEqual(stream.stamp(), 36 / 30 + v4l2.IDLE, delta=0.1)

    def test_the_first_half_second_is_dropped(self):
        stream = FakeStream({0: self.request("early 0"), 30: lambda: (self.dir / "request").unlink()})
        v4l2.serve(stream, motion=False, clock=stream.stamp)
        self.assertEqual((self.dir / "frame.jpg").read_bytes(), b"earlyJPEG16")

    def test_the_other_format_ends_the_worker(self):
        stream = FakeStream({20: self.request("m 0 motion")})
        v4l2.serve(stream, motion=False, clock=stream.stamp)
        self.assertEqual(stream.k, 21)
        self.assertFalse((self.dir / "frame.jpg").exists())

    def test_no_frames_is_an_error(self):
        with self.assertRaises(SystemExit):
            v4l2.serve(FakeStream({}, limit=0), motion=False)
        self.assertIn("no frames", (self.dir / "error").read_text())


if __name__ == "__main__":
    unittest.main()
