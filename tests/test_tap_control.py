import importlib.util
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tap_control import screen_point


CLI = Path(__file__).resolve().parents[1] / "agent-eyes"


class TapTest(unittest.TestCase):
    def test_projective_mapping(self):
        # Forward projection of a unit square with a known perspective term.
        def project(u, v):
            w = 1 + .25*u + .15*v
            return [(.12 + .9*u + .08*v)/w, (.08 + .12*u + .85*v)/w]

        corners = [project(*p) for p in ((0, 0), (1, 0), (1, 1), (0, 1))]
        for u, v in ((0, 0), (1, 0), (1, 1), (0, 1), (.27, .81)):
            actual = screen_point(corners, project(u, v))
            self.assertAlmostEqual(actual[0], u)
            self.assertAlmostEqual(actual[1], v)
        for quad, point in ((corners, [0, 0]), (corners[::-1], [.5, .5]),
                            (corners[:1]*4, [.5, .5]), (corners, [float("nan"), 0])):
            with self.assertRaises(ValueError):
                screen_point(quad, point)

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "optional OpenCV")
    def test_detector_prefers_inner_display(self):
        import cv2
        import numpy as np
        from tap_control import detect_screen

        image = np.zeros((600, 400), dtype=np.uint8)
        cv2.rectangle(image, (40, 40), (360, 560), 200, -1)
        cv2.rectangle(image, (60, 65), (340, 515), 80, -1)
        ok, jpeg = cv2.imencode(".jpg", image)
        self.assertTrue(ok)
        corners = detect_screen(jpeg.tobytes())
        for actual, expected in zip(corners, [(60, 65), (340, 65), (340, 515), (60, 515)]):
            self.assertAlmostEqual(actual[0]*400, expected[0], delta=4)
            self.assertAlmostEqual(actual[1]*600, expected[1], delta=4)

    def test_pattern_reply_gives_square_centres(self):
        from tap_control import pattern_layout
        layout = pattern_layout("PATTERN_OK:480:800:40:12,12;428,12;428,748;12,748;68,12")
        self.assertEqual(layout[0], (32/480, 32/800))
        self.assertEqual(layout[2], (448/480, 768/800))
        self.assertEqual(layout[4], (88/480, 32/800))
        for reply in ("PATTERN_OK", "PATTERN_ERROR:framebuffer lent", "PATTERN_OK:480:800:40:12,12;428,12",
                      "PATTERN_OK:0:800:40:1,1;2,2;3,3;4,4;5,5", "PATTERN_OK:480:800:40:1,1;2,2;3;4,4;5,5"):
            with self.assertRaises(ValueError):
                pattern_layout(reply)

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "optional OpenCV")
    def test_pattern_finds_the_screens_own_top_left_however_it_is_turned(self):
        import cv2
        import numpy as np
        from tap_control import find_pattern, pattern_layout

        width, height, size = 480, 800, 40
        squares = [(12, 12), (428, 12), (428, 748), (12, 748), (68, 12)]
        reply = f"PATTERN_OK:{width}:{height}:{size}:" + ";".join(f"{x},{y}" for x, y in squares)
        layout = pattern_layout(reply)

        def screen(marks):
            image = np.full((height, width), 225, np.uint8)
            for x, y in squares if marks else ():
                image[y:y+size, x:x+size] = 30
            return image

        # Where the screen's corners land in a 1200 x 900 frame: upright, turned each way and mirrored, with
        # some perspective.
        quads = {
            "upright": [(400, 80), (790, 110), (770, 820), (380, 800)],
            "upside down": [(770, 820), (380, 800), (400, 80), (790, 110)],
            "quarter turn": [(1050, 200), (1080, 640), (220, 660), (200, 230)],
            "mirrored": [(790, 110), (400, 80), (380, 800), (770, 820)],
        }
        for name, quad in quads.items():
            transform = cv2.getPerspectiveTransform(np.float32([(0, 0), (width, 0), (width, height), (0, height)]),
                                                    np.float32(quad))
            frames = []
            for marks in (False, True):
                frame = cv2.warpPerspective(screen(marks), transform, (1200, 900), borderValue=70)
                frame = cv2.add(frame, np.random.default_rng(1).integers(0, 6, frame.shape, np.uint8))
                frames.append(cv2.imencode(".jpg", frame)[1].tobytes())
            corners = find_pattern(*frames, layout)
            for actual, expected in zip(corners, quad):
                self.assertAlmostEqual(actual[0] * 1200, expected[0], delta=3, msg=name)
                self.assertAlmostEqual(actual[1] * 900, expected[1], delta=3, msg=name)

        with self.assertRaisesRegex(ValueError, "Found 0 of the 5 squares"):
            blank = cv2.imencode(".jpg", np.full((900, 1200), 120, np.uint8))[1].tobytes()
            find_pattern(blank, blank, layout)

    def test_control_request_writes_one_crosspoint_command(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen([CLI, "--port", os.ttyname(slave), "--read-time", "0", "view",
                               "--tap", "--listen-port", "0"], stdout=subprocess.PIPE, text=True) as viewer:
            try:
                self.assertTrue(select.select([viewer.stdout], [], [], 5)[0])
                url, token = viewer.stdout.readline().split()[-1].split("#")
                corners = [[.1,.1], [.9,.1], [.9,.9], [.1,.9]]

                def request(path, point, key=token):
                    body = json.dumps({"corners": corners, "point": point}).encode()
                    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + key}
                    with urlopen(Request(url+path, body, headers), timeout=5) as response:
                        return json.load(response)

                for point, key, code in (([.5,.5], "invalid", 403), ([0,0], token, 400)):
                    with self.assertRaises(HTTPError) as ctx:
                        request("tap", point, key)
                    ctx.exception.close()
                    self.assertEqual(ctx.exception.code, code)
                self.assertTrue(request("calibrate", None)["ok"])
                self.assertFalse(select.select([master], [], [], 0)[0])
                result = request("tap", [.3,.7])
                self.assertEqual(result["command"], "CMD:TAP 0.250000 0.750000")
                self.assertFalse(result["ack"])
                self.assertEqual(os.read(master, 128), b"CMD:TAP 0.250000 0.750000\n")
                self.assertEqual(request("back", None)["command"], "CMD:KEY BACK")
                self.assertEqual(os.read(master, 128), b"CMD:KEY BACK\n")
                self.assertIn("Viewer released", request("release", None)["message"])
                with subprocess.Popen([CLI, "--port", os.ttyname(slave), "session"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as agent:
                    try:
                        agent.stdin.write('{"op":"read","read_time":0}\n')
                        agent.stdin.flush()
                        self.assertTrue(json.loads(agent.stdout.readline())["ok"])
                        agent.stdin.write('{"op":"send","command":"PING","read_time":0.2}\n')
                        agent.stdin.flush()
                        self.assertTrue(select.select([master], [], [], 2)[0])
                        self.assertEqual(os.read(master, 128), b"PING\n")
                        self.assertIn("Release requested", request("release", None)["message"])
                        self.assertTrue(json.loads(agent.stdout.readline())["sent"])
                        self.assertEqual(agent.wait(timeout=2), 0)
                    finally:
                        if agent.poll() is None:
                            agent.terminate()
                self.assertIn("No releasable", request("release", None)["message"])
            finally:
                viewer.terminate()
