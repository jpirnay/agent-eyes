"""Perspective calibration and optional screen detection for the bench viewer."""
import math


def screen_point(corners, point):
    """Invert the projective transform from the unit square to a clockwise quad."""
    def pair(value):
        if (not isinstance(value, list) or len(value) != 2 or
                any(type(n) not in (int, float) or not 0 <= n <= 1 for n in value)):
            raise ValueError("Expected normalized camera coordinates.")
        return value

    if not isinstance(corners, list) or len(corners) != 4:
        raise ValueError("Select four screen corners.")
    quad = [pair(p) for p in corners]
    x, y = pair(point)
    for i in range(4):
        a, b, c = quad[i-2], quad[i-1], quad[i]
        if (b[0]-a[0])*(c[1]-b[1]) - (b[1]-a[1])*(c[0]-b[0]) < 1e-6:
            raise ValueError("Select four distinct corners clockwise from top left.")
    (x0,y0), (x1,y1), (x2,y2), (x3,y3) = quad
    dx1, dx2, dx3 = x1-x2, x3-x2, x0-x1+x2-x3
    dy1, dy2, dy3 = y1-y2, y3-y2, y0-y1+y2-y3
    det = dx1*dy2 - dx2*dy1
    g = (dx3*dy2 - dx2*dy3) / det
    h = (dx1*dy3 - dx3*dy1) / det
    a, b = x1-x0 + g*(x1-x), x3-x0 + h*(x3-x)
    c, d = y1-y0 + g*(y1-y), y3-y0 + h*(y3-y)
    det = a*d - b*c
    if abs(det) < 1e-12:
        raise ValueError("Outside the calibrated screen.")
    u = ((x-x0)*d - b*(y-y0)) / det
    v = (a*(y-y0) - (x-x0)*c) / det
    if not all(-1e-9 <= n <= 1+1e-9 for n in (u, v)):
        raise ValueError("Outside the calibrated screen.")
    return [min(1, max(0, n)) for n in (u, v)]


def detect_screen(jpeg):
    import cv2
    import numpy as np

    gray = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError("Cannot decode camera frame.")
    height, width = gray.shape
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 35, 100)
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidate = None
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        if cv2.contourArea(contour) < height * width * .04:
            break
        quad = cv2.approxPolyDP(contour, .02 * cv2.arcLength(contour, True), True)
        if len(quad) != 4 or not cv2.isContourConvex(quad):
            continue
        pixels = quad.reshape(4, 2)
        if any(min(x/width, y/height, 1-x/width, 1-y/height) < .005 for x, y in pixels):
            continue
        if candidate is None:
            candidate = quad
            continue
        # A similarly sized contour inside the bezel often follows the active glass.
        ratio = cv2.contourArea(quad) / cv2.contourArea(candidate)
        if .55 <= ratio <= .94 and all(cv2.pointPolygonTest(candidate, (float(x), float(y)), False) > 0
                                       for x, y in pixels):
            candidate = quad
            break
    if candidate is not None:
        points = [(float(x)/width, float(y)/height) for x, y in candidate.reshape(4, 2)]
        cx, cy = np.mean(points, axis=0)
        points.sort(key=lambda p: math.atan2(p[1]-cy, p[0]-cx))
        first = min(range(4), key=lambda i: sum(points[i]))
        return points[first:] + points[:first]
    raise ValueError("No screen rectangle found. Select the corners manually.")


def pattern_layout(reply):
    """Centres of the squares in a CrossPoint PATTERN_OK reply, as fractions of the screen as shown: the four
    corner squares clockwise from top left, then the orientation square beside the first."""
    head, _, rest = reply.partition(":")
    fields = rest.split(":")
    if head != "PATTERN_OK" or len(fields) != 4:
        raise ValueError(f"Unexpected pattern reply: {reply}")
    width, height, size = (int(value) for value in fields[:3])
    squares = [[int(n) for n in pair.split(",")] for pair in fields[3].split(";")]
    if width <= 0 or height <= 0 or size <= 0 or len(squares) != 5 or any(len(p) != 2 for p in squares):
        raise ValueError(f"Unexpected pattern reply: {reply}")
    return [((x + size/2) / width, (y + size/2) / height) for x, y in squares]


def order_marks(points):
    """The five square centres seen by the camera, in any order, as the screen's top left, top right, bottom right,
    bottom left and orientation square. The orientation square is the one nearest another, which is the top left;
    their direction is the screen's x axis, so a turned or mirrored screen is ordered by its own corners."""
    def d2(a, b):
        return (a[0]-b[0])**2 + (a[1]-b[1])**2

    _, i, j = min((d2(a, b), i, j) for i, a in enumerate(points) for j, b in enumerate(points) if i < j)
    others = [p for k, p in enumerate(points) if k not in (i, j)]
    far = max(others, key=lambda p: min(d2(p, points[i]), d2(p, points[j])))
    first, orient = points[i], points[j]
    if d2(first, far) < d2(orient, far):
        first, orient = orient, first
    along = (orient[0]-first[0], orient[1]-first[1])
    top_right, bottom_left = sorted((p for p in others if p is not far),
                                    key=lambda p: -((p[0]-first[0])*along[0] + (p[1]-first[1])*along[1]))
    return [first, top_right, far, bottom_left, orient]


def find_pattern(blank_jpeg, marks_jpeg, layout):
    """Screen corners, clockwise from the screen's own top left, from a camera frame of the blank screen and one of
    the pattern's squares on it (CMD:PATTERN:BLANK and MARKS). `layout` is pattern_layout() of the reply."""
    import cv2
    import numpy as np

    blank, marks = (cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE) for jpeg in (blank_jpeg, marks_jpeg))
    if blank is None or marks is None or blank.shape != marks.shape:
        raise ValueError("Cannot compare the two camera frames.")
    height, width = blank.shape
    # Either way round, so a screen drawn inverted is found as well. The squares are a small share of the frame, so
    # the top 0.1 % of the change lies inside them.
    change = cv2.GaussianBlur(cv2.absdiff(blank, marks), (5, 5), 0)
    threshold = max(8.0, float(np.percentile(change, 99.9)) / 2)
    mask = cv2.morphologyEx((change > threshold).astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, _, stats, centroids = cv2.connectedComponentsWithStats(mask)
    found = sorted(range(1, count), key=lambda k: -stats[k, cv2.CC_STAT_AREA])[:5]
    if len(found) < 5:
        raise ValueError(f"Found {len(found)} of the 5 squares. Is the whole screen in view?")
    areas = [int(stats[k, cv2.CC_STAT_AREA]) for k in found]
    if max(areas) > 2.5 * min(areas):
        raise ValueError("The five largest changes differ in size: something else moved.")
    seen = order_marks([tuple(map(float, centroids[k])) for k in found])
    transform = cv2.getPerspectiveTransform(np.float32(layout[:4]), np.float32(seen[:4]))
    # The orientation square only told the corners apart; where the fit puts it checks the fit.
    expected = cv2.perspectiveTransform(np.float32([[layout[4]]]), transform)[0][0]
    side = math.dist(seen[0], seen[1])
    if math.dist(expected, seen[4]) > .05 * side:
        raise ValueError("The squares do not fit one screen. Keep the reader still and try again.")
    corners = cv2.perspectiveTransform(np.float32([[(0, 0), (1, 0), (1, 1), (0, 1)]]), transform)[0]
    return [[float(x) / width, float(y) / height] for x, y in corners]
