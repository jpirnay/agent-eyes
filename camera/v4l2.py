#!/usr/bin/env python3
"""Agent Eyes' camera helper for Linux: the operations and file protocol of camera/main.swift, on V4L2.

  v4l2.py [--detach] devices|authorize|capture DIRECTORY [CAMERA]

devices writes DIRECTORY/result.json with the capture devices. authorize checks that they can be opened: Linux has
no camera prompt, access comes from the device files' group (usually video). capture runs the warm worker that
answers DIRECTORY/request with DIRECTORY/frame.jpg and records films into DIRECTORY/rec-<token>/, as main.swift
does, and exits after 15 idle seconds. --detach starts the operation in its own session and returns at once, as
`open -g -n -a` does for the macOS app.

The camera has to offer MJPEG, as USB cameras do at their larger sizes; frames are passed on as the camera encoded
them when no turn, zoom or scale is asked for. Turning, cropping and scaling need Pillow.
"""
import fcntl
import json
import mmap
import os
import select
import struct
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

# From linux/videodev2.h, checked on x86_64 with a C program (struct v4l2_buffer is 88 bytes there: timestamp at
# 24, memory at 60, the mmap offset at 64 and length at 72). A 32-bit system's smaller struct timeval changes the
# buffer's layout and the ioctl numbers, so main() refuses to run there.
VIDIOC_QUERYCAP = 0x80685600
VIDIOC_ENUM_FMT = 0xC0405602
VIDIOC_ENUM_FRAMESIZES = 0xC02C564A
VIDIOC_ENUM_FRAMEINTERVALS = 0xC034564B
VIDIOC_S_FMT = 0xC0D05605
VIDIOC_S_PARM = 0xC0CC5616
VIDIOC_REQBUFS = 0xC0145608
VIDIOC_QUERYBUF = 0xC0585609
VIDIOC_QBUF = 0xC058560F
VIDIOC_DQBUF = 0xC0585611
VIDIOC_STREAMON = 0x40045612
VIDIOC_STREAMOFF = 0x40045613
CAP_VIDEO_CAPTURE = 0x1
CAP_DEVICE_CAPS = 0x80000000
BUF_TYPE_VIDEO_CAPTURE = 1
MEMORY_MMAP = 1
FIELD_NONE = 1
DISCRETE = 1
PIX_FMT_MJPEG = 0x47504A4D
BUFFERS = 4

SETTLE = 0.5  # seconds of frames dropped after the camera starts, for its exposure (main.swift does the same)
IDLE = 15
WATCHDOG = 12

directory = None  # set by main(): where the protocol's files live


def finish(data, filename):
    path = directory / filename
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)
    sys.exit(0)


def fail(message):
    finish(message.encode(), "error")


def query(path):
    """(card name, bus info, capabilities of this device node), or None when it cannot be asked."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        caps = bytearray(104)
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, caps)
    except OSError:
        return None
    finally:
        os.close(fd)
    card = caps[16:48].split(b"\0")[0].decode(errors="replace")
    bus = caps[48:80].split(b"\0")[0].decode(errors="replace")
    capabilities, device_caps = struct.unpack_from("<II", caps, 84)
    return card, bus, device_caps if capabilities & CAP_DEVICE_CAPS else capabilities


def stable_ids():
    """/dev/videoN -> its /dev/v4l/by-id link, which survives replugging where the number may not."""
    found = {}
    by_id = Path("/dev/v4l/by-id")
    if by_id.is_dir():
        for link in sorted(by_id.iterdir()):
            found.setdefault(os.path.realpath(link), str(link))
    return found


def cameras():
    """The nodes that capture video; a UVC camera also has a metadata node, which does not."""
    ids = stable_ids()
    found = []
    for path in sorted(Path("/dev").glob("video*"), key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else -1):
        info = query(str(path))
        if info and info[2] & CAP_VIDEO_CAPTURE:
            found.append({"id": ids.get(str(path), str(path)), "name": info[0], "path": str(path)})
    return found


def permission():
    """"authorized" when every video node opens, else "denied" (the device files' group is missing)."""
    for path in Path("/dev").glob("video*"):
        if not os.access(path, os.R_OK | os.W_OK):
            return "denied"
    return "authorized"


def mjpeg_formats(fd):
    """[(width, height, [frame rates])] of the camera's discrete MJPEG sizes."""
    index, has_mjpeg = 0, False
    while True:
        desc = bytearray(64)
        struct.pack_into("<II", desc, 0, index, BUF_TYPE_VIDEO_CAPTURE)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FMT, desc)
        except OSError:
            break
        has_mjpeg |= struct.unpack_from("<I", desc, 44)[0] == PIX_FMT_MJPEG
        index += 1
    if not has_mjpeg:
        return []
    sizes, index = [], 0
    while True:
        size = bytearray(44)
        struct.pack_into("<II", size, 0, index, PIX_FMT_MJPEG)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, size)
        except OSError:
            break
        index += 1
        if struct.unpack_from("<I", size, 8)[0] != DISCRETE:
            continue
        width, height = struct.unpack_from("<II", size, 12)
        rates, k = [], 0
        while True:
            interval = bytearray(52)
            struct.pack_into("<IIII", interval, 0, k, PIX_FMT_MJPEG, width, height)
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, interval)
            except OSError:
                break
            k += 1
            if struct.unpack_from("<I", interval, 16)[0] == DISCRETE:
                numerator, denominator = struct.unpack_from("<II", interval, 20)
                if numerator:
                    rates.append(denominator / numerator)
        sizes.append((width, height, rates))
    return sizes


def choose(formats, motion):
    """(width, height, fps): in motion mode 1920x1080 at a nominal 30 fps, otherwise the most pixels and, among
    equally large sizes, the highest rate. USB cameras report a nominal 30 fps as 29.97 or 30.00003."""
    if motion:
        for width, height, rates in formats:
            near = [rate for rate in rates if 29.95 <= rate <= 30.05]
            if (width, height) == (1920, 1080) and near:
                return width, height, near[0]
        return None
    if not formats:
        return None
    width, height, rates = max(formats, key=lambda f: (f[0] * f[1], max(f[2], default=0)))
    return width, height, max(rates, default=0)


class Stream:
    """MJPEG frames through mmap buffers: (driver timestamp in seconds on CLOCK_MONOTONIC, JPEG bytes)."""

    def __init__(self, path, width, height, fps):
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.maps = []
        self.fps = fps
        try:
            fmt = bytearray(208)
            struct.pack_into("<I", fmt, 0, BUF_TYPE_VIDEO_CAPTURE)
            struct.pack_into("<IIII", fmt, 8, width, height, PIX_FMT_MJPEG, FIELD_NONE)
            fcntl.ioctl(self.fd, VIDIOC_S_FMT, fmt)
            self.size = struct.unpack_from("<II", fmt, 8)
            if fps:
                period = 1 / Fraction(fps).limit_denominator(1001)
                parm = bytearray(204)
                struct.pack_into("<I", parm, 0, BUF_TYPE_VIDEO_CAPTURE)
                struct.pack_into("<II", parm, 12, period.numerator, period.denominator)
                fcntl.ioctl(self.fd, VIDIOC_S_PARM, parm)
            request = struct.pack("<III", BUFFERS, BUF_TYPE_VIDEO_CAPTURE, MEMORY_MMAP) + bytes(8)
            request = bytearray(request)
            fcntl.ioctl(self.fd, VIDIOC_REQBUFS, request)
            for index in range(struct.unpack_from("<I", request, 0)[0]):
                buffer = self._buffer(index)
                fcntl.ioctl(self.fd, VIDIOC_QUERYBUF, buffer)
                offset, length = struct.unpack_from("<II", buffer, 64)[0], struct.unpack_from("<I", buffer, 72)[0]
                self.maps.append(mmap.mmap(self.fd, length, mmap.MAP_SHARED, mmap.PROT_READ, offset=offset))
                fcntl.ioctl(self.fd, VIDIOC_QBUF, self._buffer(index))
            fcntl.ioctl(self.fd, VIDIOC_STREAMON, struct.pack("<i", BUF_TYPE_VIDEO_CAPTURE))
        except OSError:
            self.close()
            raise

    @staticmethod
    def _buffer(index):
        buffer = bytearray(88)
        struct.pack_into("<II", buffer, 0, index, BUF_TYPE_VIDEO_CAPTURE)
        struct.pack_into("<I", buffer, 60, MEMORY_MMAP)
        return buffer

    def next(self, timeout):
        """The next frame, or None when none came within `timeout` seconds."""
        if not select.select([self.fd], [], [], timeout)[0]:
            return None
        buffer = self._buffer(0)
        fcntl.ioctl(self.fd, VIDIOC_DQBUF, buffer)
        index = struct.unpack_from("<I", buffer, 0)[0]
        used = struct.unpack_from("<I", buffer, 8)[0]
        seconds, micros = struct.unpack_from("<qq", buffer, 24)
        data = self.maps[index][:used]
        fcntl.ioctl(self.fd, VIDIOC_QBUF, self._buffer(index))
        return seconds + micros / 1e6, data

    def close(self):
        try:
            fcntl.ioctl(self.fd, VIDIOC_STREAMOFF, struct.pack("<i", BUF_TYPE_VIDEO_CAPTURE))
        except OSError:
            pass  # never started
        for area in self.maps:
            area.close()
        os.close(self.fd)


def transform(data, angle, zoom, scale, quality):
    """The frame turned clockwise by `angle`, cropped about its centre by `zoom`, then scaled, in main.swift's order.
    Untouched when none of them applies, so the common case costs no decode."""
    if angle == "0" and zoom == 1 and scale >= 1:
        return data
    try:
        from PIL import Image
    except ImportError:
        fail("Turning, zooming or scaling a frame needs Pillow: pip install Pillow (or use rotate 0, zoom 1, scale 1).")
    import io

    image = Image.open(io.BytesIO(data))
    turned = image.size if angle in ("0", "180") else image.size[::-1]
    cropped = (max(1, int(turned[0] / zoom)), max(1, int(turned[1] / zoom)))
    size = (max(1, round(cropped[0] * scale)), max(1, round(cropped[1] * scale))) if scale < 1 else cropped
    if zoom == 1 and scale < 1:
        # The JPEG decodes straight to the smallest fraction of its size that is not smaller than the result.
        image.draft("RGB", size if angle in ("0", "180") else size[::-1])
    image = image.convert("RGB")
    turn = {"90": Image.Transpose.ROTATE_270, "180": Image.Transpose.ROTATE_180, "270": Image.Transpose.ROTATE_90}
    if angle in turn:
        image = image.transpose(turn[angle])
    if zoom > 1:
        left, top = (image.width - cropped[0]) // 2, (image.height - cropped[1]) // 2
        image = image.crop((left, top, left + cropped[0], top + cropped[1]))
    if image.size != size:
        image = image.resize(size, Image.Resampling.BILINEAR)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=quality)
    return out.getvalue()


def parse(request):
    """A request's fields as main.swift reads them: "<token> <angle> [<seconds> <scale>] [zoom] [motion]"."""
    fields = request.split()
    motion = bool(fields) and fields[-1] == "motion"
    if motion:
        fields.pop()
    zoom = 1.0
    if len(fields) in (3, 5):
        try:
            zoom = float(fields.pop())
        except ValueError:
            fail("Invalid zoom.")
        if not 1 <= zoom <= 8:
            fail("Invalid zoom.")
    record = None
    if len(fields) == 4:
        try:
            seconds, scale = float(fields[2]), float(fields[3])
        except ValueError:
            fail("Malformed recording request.")
        if not (0 < seconds <= 30 and 0 < scale <= 1):
            fail("Malformed recording request.")
        record = (seconds, scale)
    elif len(fields) != 2:
        fail("Malformed frame request.")
    return {"token": fields[0], "angle": fields[1], "zoom": zoom, "record": record, "motion": motion}


def serve(stream, motion, clock=time.monotonic):
    """Answer requests from the running stream until idle, or until a request wants the other camera format (the
    client then launches a worker in that format). Frame times are the driver's, on the clock `clock` reads."""
    request_path = directory / "request"
    first, last_request, pending, recording = None, "", None, None
    last_activity = clock()
    while True:
        frame = stream.next(WATCHDOG)
        if frame is None:
            fail(f"Camera produced no frames in {WATCHDOG} seconds. Check the connection and other camera users.")
        stamp, data = frame
        if first is None:
            first = stamp
        if stamp - first < SETTLE:
            continue
        now = clock()
        if recording:
            last_activity = now
            if stamp < recording["end"]:
                name = f"{recording['count']:05d}-{round((stamp - recording['start']) * 1000):06d}.jpg"
                (recording["folder"] / name).write_bytes(data)  # turned and scaled once the film is over
                recording["count"] += 1
                continue
            for path in sorted(recording["folder"].glob("*.jpg")):
                done = transform(path.read_bytes(), recording["angle"], recording["zoom"], recording["scale"], 80)
                path.write_bytes(done)
            summary = json.dumps({"folder": recording["folder"].name, "count": recording["count"]})
            write_atomic(directory / "frame.jpg", recording["token"].encode() + summary.encode())
            recording = None
            continue
        try:
            request = (request_path).read_text()
        except FileNotFoundError:
            request = ""
        if not request or request == last_request:
            if now - last_activity >= IDLE:
                return
            continue
        fields = parse(request)
        if fields["motion"] != motion:
            return
        if fields["record"]:
            # Recording starts on this frame; the client sends its command once "rolling" names the token, so the
            # change is filmed from its start.
            last_request, last_activity = request, now
            folder = directory / ("rec-" + fields["token"])
            folder.mkdir(exist_ok=True)
            write_atomic(directory / "rolling", fields["token"].encode())
            seconds, scale = fields["record"]
            recording = {"token": fields["token"], "angle": fields["angle"], "zoom": fields["zoom"], "scale": scale,
                         "start": stamp, "end": stamp + seconds, "folder": folder, "count": 0}
            (folder / f"{0:05d}-{0:06d}.jpg").write_bytes(data)
            recording["count"] = 1
            continue
        # A still: a frame delivered after the request was seen, so a firmware step before it is on camera.
        if pending != request:
            pending = request
            continue
        last_request, last_activity = request, now
        still = transform(data, fields["angle"], fields["zoom"], 1, 90)
        write_atomic(directory / "frame.jpg", fields["token"].encode() + still)


def write_atomic(path, data):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def capture(selector):
    lock = os.open(directory / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)  # a worker is already serving this directory
    found = cameras()
    matches = [c for c in found if selector in (c["id"], c["name"], c["path"])] if selector else found
    if len(matches) != 1:
        fail(f"Expected one matching camera, found {len(matches)}. Run devices and choose --camera ID.")
    try:
        request = (directory / "request").read_text()
    except FileNotFoundError:
        request = ""
    motion = request.endswith(" motion")
    path = matches[0]["path"]
    try:
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    except PermissionError:
        fail(f"Cannot open {path}: add your user to its group (ls -l {path}, usually video) and log in again.")
    try:
        formats = mjpeg_formats(fd)
    finally:
        os.close(fd)
    if not formats:
        fail(f"{matches[0]['name']} offers no MJPEG format, which this helper needs.")
    chosen = choose(formats, motion)
    if chosen is None:
        fail("Camera does not support 1920×1080 at 30 fps. Use --mode detail.")
    width, height, fps = chosen
    try:
        stream = Stream(path, width, height, fps)
    except OSError as error:
        fail(f"Cannot start {path}: {error}")
    try:
        if tuple(stream.size) != (width, height):
            fail(f"Camera started at {stream.size[0]}×{stream.size[1]}, expected {width}×{height}.")
        serve(stream, motion)
    finally:
        stream.close()


def main(argv):
    global directory
    if struct.calcsize("l") != 8:
        print("camera/v4l2.py needs a 64-bit Linux: its V4L2 layouts are the 64-bit ones.", file=sys.stderr)
        return 2
    if argv and argv[0] == "--detach":
        subprocess.Popen([sys.executable, __file__, *argv[1:]], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        return 0
    if len(argv) < 2:
        return 2
    operation, directory = argv[0], Path(argv[1])
    selector = argv[2] if len(argv) > 2 else None
    if operation == "devices":
        result = {"cameras": [{"id": c["id"], "name": c["name"]} for c in cameras()], "camera_permission": permission()}
        finish(json.dumps(result).encode(), "result.json")
    if operation == "authorize":
        if permission() != "authorized":
            fail("Cannot open the camera device: add your user to its group (ls -l /dev/video*, usually video) "
                 "and log in again.")
        finish(b"true", "result.json")
    if operation == "capture":
        capture(selector)
        return 0
    fail("Unknown camera operation.")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
