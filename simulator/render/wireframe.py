"""A wireframe preview of a film: every frame drawn as outlines straight from the shot data, without Blender.

Same cameras, same timing and same sizes as the real render, so it answers "where is everything in frame, and when".
It does not show brightness, glow, the lens flare or any texture. A whole film takes seconds.

    hull            a box of the class's length, beam and height (enlarged like the render); the bow face is crossed
    ring, sails     circles at their true size and timing
    wedge           the outline of the upper and lower planes and the sidewalls, while the wedge is up (brighter = more)
    stars           dots at fixed directions: they slide when the camera turns
    planets         the outline of the disc they show, with their name
    Sun             a circle with a cross, when it is in view
"""
import math
import shutil
import subprocess

import numpy as np
from PIL import Image, ImageDraw

SENSOR_MM = 36.0                         # Blender's default sensor width; the lens is in millimetres against it
NEAR = 0.05                              # scene units; anything nearer than this is clipped
FACTION = {"red": (255, 120, 110), "blue": (120, 170, 255)}


def _rotate(q, v):                       # q: wxyz, as stored in the shot
    w, x, y, z = q
    u = np.array([x, y, z])
    return v + 2.0 * np.cross(u, np.cross(u, v) + w * v)


class _View:
    def __init__(self, cam, size):
        self.loc = np.array(cam["loc"], float)
        f = np.array(cam["look"], float) - self.loc
        self.f = f / np.linalg.norm(f)
        r = np.cross(self.f, [0.0, 0.0, 1.0])
        self.r = r / np.linalg.norm(r)
        self.u = np.cross(self.r, self.f)
        self.w, self.h = size
        self.k = cam["lens"] / SENSOR_MM * self.w

    def cam(self, p):
        v = np.asarray(p, float) - self.loc
        return np.array([v @ self.r, v @ self.u, v @ self.f])

    def px(self, c):
        return (self.w / 2 + self.k * c[0] / c[2], self.h / 2 - self.k * c[1] / c[2])

    def direction(self, d):              # a point at infinity; None if behind the camera
        c = np.array([d @ self.r, d @ self.u, d @ self.f])
        return self.px(c) if c[2] > 1e-6 else None

    def line(self, draw, a, b, colour, width=1):
        a, b = self.cam(a), self.cam(b)
        if a[2] < NEAR and b[2] < NEAR:
            return
        if a[2] < NEAR:
            a = a + (b - a) * (NEAR - a[2]) / (b[2] - a[2])
        elif b[2] < NEAR:
            b = b + (a - b) * (NEAR - b[2]) / (a[2] - b[2])
        (x0, y0), (x1, y1) = self.px(a), self.px(b)
        lim = 20.0 * max(self.w, self.h)                   # keep absurd coordinates away from the rasteriser
        if max(abs(x0), abs(y0), abs(x1), abs(y1)) < lim:
            draw.line((x0, y0, x1, y1), fill=colour, width=width)

    def loop(self, draw, pts, colour, width=1, closed=True):
        for i in range(len(pts) - (0 if closed else 1)):
            self.line(draw, pts[i], pts[(i + 1) % len(pts)], colour, width)


def _dim(colour, level):
    return tuple(int(c * max(0.0, min(1.0, level))) for c in colour)


def _circle(centre, ax1, ax2, radius, n=48):
    return [centre + radius * (math.cos(a) * ax1 + math.sin(a) * ax2) for a in np.linspace(0.0, 2.0 * math.pi, n, endpoint=False)]


def draw_frame(shot, f, size, stars):
    img = Image.new("RGB", size, (6, 8, 14))
    d = ImageDraw.Draw(img)
    v = _View(shot["camera"][f], size)
    for s, mag in stars:
        p = v.direction(s)
        if p and 0 <= p[0] < size[0] and 0 <= p[1] < size[1]:
            g = int(130 + 125 * mag)
            d.rectangle((p[0], p[1], p[0] + 1, p[1] + 1), fill=(g, g, g))
    if shot.get("sun_dir"):
        p = v.direction(-np.array(shot["sun_dir"][f]))
        if p and -60 < p[0] < size[0] + 60 and -60 < p[1] < size[1] + 60:
            r = size[1] / 30
            d.ellipse((p[0] - r, p[1] - r, p[0] + r, p[1] + r), outline=(255, 220, 120), width=2)
            d.line((p[0] - 2 * r, p[1], p[0] + 2 * r, p[1]), fill=(255, 220, 120))
            d.line((p[0], p[1] - 2 * r, p[0], p[1] + 2 * r), fill=(255, 220, 120))
            d.text((p[0] + r + 3, p[1] - r - 12), "Sun", fill=(255, 220, 120))

    for body in shot.get("bodies") or []:                  # planets and moons: the disc they show, and a terminator-free outline
        if body.get("type") == "star":
            continue
        c = v.cam(body["loc"][f])
        dist = float(np.linalg.norm(c))
        rad = body["radius"][f]
        if c[2] > NEAR and dist > rad:
            x, y = v.px(c)
            r = v.k * rad / math.sqrt(dist * dist - rad * rad) * (dist / c[2])
            if r >= 1.5 and x + r > 0 and x - r < size[0] and y + r > 0 and y - r < size[1] and r < 50 * size[0]:
                d.ellipse((x - r, y - r, x + r, y + r), outline=(110, 190, 140), width=2)
                d.text((min(max(x, 4), size[0] - 60), min(max(y, 40), size[1] - 14)), body["id"], fill=(110, 190, 140))
    scale, W, arr = shot["mesh_scale"], shot["wedge_shape"], shot["arrival"]
    B, E, T = arr["build_s"], arr["emerge_s"], arr["sail_s"]
    order = sorted(shot["ships"], key=lambda s: -v.cam(s["loc"][f])[2])              # far ships first
    for s in order:
        dims = shot["dims"][s["class"]]
        L, bm, ht = dims["length"] * scale, dims["beam"] * scale, dims["height"] * scale
        o, q = np.array(s["loc"][f], float), s["quat"][f]
        ax = [_rotate(q, np.array(e, float)) for e in ((1, 0, 0), (0, 1, 0), (0, 0, 1))]
        at = lambda x, y, z: o + x * ax[0] + y * ax[1] + z * ax[2]
        colour = FACTION.get(s["faction"], (200, 200, 200))
        a = s["arrive_film"][f] if s.get("arrive_film") else None
        gone, dead = s["gone"][f], s["dead"][f]
        # the arrival effect: the ring, then a sail off each end of the hull
        if a is not None and -B <= a <= E + T:
            if a < 0.0:
                u = (a + B) / B
                plane, ring_r, ring_p = 0.5 * L, 0.55 * L * (0.12 + 0.88 * u ** 0.6), 0.25 + 0.75 * u
            elif a <= E:
                plane, ring_r, ring_p = L * (0.5 - 1.1 * a / E), 0.55 * L, 1.0
            else:
                w = (a - E) / T
                plane, ring_r, ring_p = -0.6 * L, 0.55 * L * (1.0 + 1.5 * w), max(0.0, 1.0 - 3.0 * w)
            if ring_p > 0.02:
                v.loop(d, _circle(at(plane, 0, 0), ax[1], ax[2], ring_r), _dim((150, 210, 255), 0.3 + 0.7 * ring_p), 2)
            for x0, a0 in ((0.42 * L, 0.3 * E), (-0.42 * L, E)):
                w = (a - a0) / T
                if 0.0 <= w <= 1.0:
                    r = 2.0 * L * (1.0 - math.exp(-7.0 * w)) * (1.0 + 0.25 * w)
                    c = _dim((90, 150, 255), 0.25 + 0.75 * (1.0 - w) ** 1.5)
                    ring = _circle(at(x0, 0, 0), ax[1], ax[2], r, 64)
                    v.loop(d, ring, c, 1)
                    for p in ring[::8]:
                        v.line(d, at(x0, 0, 0), p, _dim(c, 0.5))
        if gone:
            continue
        # the wedge: the two planes and the two sidewalls
        level = s["wedge"][f][0] if s.get("wedge") else 0.0
        if level > 0.0:
            c = _dim((170, 120, 255), 0.25 + 0.75 * level)

            def edge(x, k=1.0):
                t = (x / W["half_length"] + 1.0) / 2.0
                return (W["stern"][0] + (W["bow"][0] - W["stern"][0]) * t) * WS, (W["stern"][1] + (W["bow"][1] - W["stern"][1]) * t) * WS

            WS = W["size"]                                         # true size, not scaled up with the hull
            for sign in (1.0, -1.0):
                xs = (-W["half_length"], W["half_length"])
                v.loop(d, [at(x * WS, y * edge(x)[0], sign * edge(x)[1]) for x, y in ((xs[0], -1), (xs[0], 1), (xs[1], 1), (xs[1], -1))], c)
                xs = (-W["wall_length"], W["wall_length"])
                v.loop(d, [at(x * WS, sign * W["wall_inset"] * edge(x)[0], z * W["wall_reach"] * edge(x)[1])
                           for x, z in ((xs[0], -1), (xs[0], 1), (xs[1], 1), (xs[1], -1))], _dim(c, 0.6))
        # the hull: a box; during the arrival only the part that has come through the ring
        stern = -0.5 * L
        if a is not None and 0.0 <= a <= E:
            stern = max(stern, L * (0.5 - 1.1 * a / E))
        c = _dim(colour, 0.45 if dead else 1.0)
        ends = [[at(x, y * bm / 2, z * ht / 2) for y, z in ((-1, -1), (1, -1), (1, 1), (-1, 1))] for x in (stern, 0.5 * L)]
        v.loop(d, ends[0], c)
        v.loop(d, ends[1], c, 2)
        for p0, p1 in zip(*ends):
            v.line(d, p0, p1, c)
        v.line(d, ends[1][0], ends[1][2], c)                       # the bow face is crossed
        v.line(d, ends[1][1], ends[1][3], c)
        nose = v.cam(at(0.5 * L, 0, 0))
        if nose[2] > NEAR:
            x, y = v.px(nose)
            d.text((x + 6, y - 14), s["id"].split("-")[-1] + (" (hulk)" if dead else ""), fill=c)

    sh = shot["shots"][shot["shot_of"][f]]
    d.text((10, 8), f"WIREFRAME  {shot['scenario']}  shot: {sh['name']}  lens {shot['camera'][f]['lens']:.0f} mm", fill=(230, 230, 230))
    d.text((10, 22), f"film {f / shot['fps']:6.2f} s   T+{shot['times'][f]:8.2f} s   frame {f}", fill=(230, 230, 230))
    return img


def render(shot, mp4, frames=None, keep=None):
    """Write the wireframe film for a shot (the dict build_sequence returns) to mp4. frames: (a, b) to draw only those,
    as PNGs into `keep` (a folder), with no film. Returns the number of frames drawn."""
    size = tuple(int(x) for x in shot["resolution"])
    rng = np.random.default_rng(7)
    dirs = rng.normal(size=(900, 3))
    stars = list(zip(dirs / np.linalg.norm(dirs, axis=1)[:, None], rng.random(900) ** 3))
    todo = range(*frames) if frames else range(shot["frames"])
    if keep is not None:
        keep.mkdir(parents=True, exist_ok=True)
    proc = None
    if not frames:
        if not shutil.which("ffmpeg"):
            raise FileNotFoundError("ffmpeg not found on PATH")
        mp4.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}",
                                 "-framerate", str(shot["fps"]), "-i", "-", "-pix_fmt", "yuv420p", "-crf", "20", str(mp4)], stdin=subprocess.PIPE)
    for f in todo:
        img = draw_frame(shot, f, size, stars)
        if proc:
            proc.stdin.write(img.tobytes())
        else:
            img.save(keep / f"{f:05d}.png")
    if proc:
        proc.stdin.close()
        proc.wait()
    return len(todo)
