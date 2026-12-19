# Copyright (C) 2026 Pronotra Entertainment
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Deterministic ASCII animation engine for enaid.

An art spec is stored as plain text and can be any of:

1. Static ASCII art, rendered as-is.
2. A flipbook: several frames separated by a ``---FRAME---`` line.
3. A procedural 3D preset tag: ``@3d:skull``, ``@3d:torus``, ``@3d:knot``
   or ``@3d:wave`` (``@3d:cube`` and ``@3d:pyramid`` still parse).
4. A JavaScript ``window.frames = [ ... ]`` array (or a bare JSON array) of
   ANSI-escaped strings, as exported by ansi_up.js style CodePens. Escape
   sequences such as ``\x1b``, ``\u001b`` and ``\033`` are decoded before
   playback, so the pasted source text is what gets stored.

Presets and flipbooks may carry ANSI SGR color; the window widgets turn the
escapes into Rich styles. Geometry, shading and color are pure standard
library math and fully deterministic: the same spec, frame index, size and
accent always yield the same bytes.
"""

from __future__ import annotations

import math
import re
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

FRAME_SEPARATOR = "---FRAME---"
FRAMES_RE = re.compile(r"(?:window\s*\.\s*)?frames\s*=\s*", re.IGNORECASE)
MAX_FRAMES = 512
MAX_FRAME_ROWS = 240
PRESET_PREFIX = "@3d:"
PRESETS = ("skull", "torus", "knot", "wave")
LEGACY_PRESETS = ("cube", "pyramid")
ALL_PRESETS = PRESETS + LEGACY_PRESETS
PRESET_FRAMES = 96
PARAM_KEYS = ("speed", "scale")
SPEED_RANGE = (0.2, 6.0)
SCALE_RANGE = (0.3, 2.0)
ANIMATION_FPS = 12

# 68-glyph luminance ramp, densest first: bright surfaces pick '$', shadow
# picks a period or a blank.
DENSITY_RAMP = "$@B%8&WM#*oahkbdpqwmZO0QLCJUYXzcvunxrjft/\\|()1{}[]?-_+~<>i!lI;:,\"^`'. "

RESET = "\x1b[0m"
SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

# --------------------------------------------------------------- sanitizing

# Posted art is untrusted text that every viewer's terminal draws, so only SGR
# (colour and style) may survive. An OSC title write, a cursor move, a screen
# clear or a DCS payload is not decoration: it is an escape into the terminal
# that is viewing it. Those sequences -- and every C0 control character except
# tab and newline -- are removed before a frame is parsed, stored or drawn.
_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC ... BEL or ST
    r"|\x1b[P^_X][^\x1b]*(?:\x1b\\)?"  # DCS / PM / APC / SOS ... ST
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI, which includes SGR
    r"|\x1b[ -/]*[@-~]"  # two-byte escape (ESC c, ESC 7, ESC =)
    r"|\x1b"  # a lone ESC
)
# keeps \t and \n; strips C0, DEL and C1 (U+009B is an 8-bit CSI), plus the
# bidi overrides, zero-width joiners/separators and line separators that made
# `[owner]` read in reverse or split a filtered word in two
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f\x80-\x9f"
    r"\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069"
    r"\ufeff\u2028\u2029]"
)

# One pass, because ESC is itself a control character: cleaning escapes first
# and control characters second would strip the ESC out of the SGR sequences
# the first pass deliberately kept.
def _clean(text: str | None, *, keep_sgr: bool) -> str:
    raw = text or ""
    out: list[str] = []
    index = 0
    length = len(raw)
    while index < length:
        match = _ESCAPE_RE.match(raw, index)
        if match is not None:
            sequence = match.group()
            if keep_sgr and SGR_RE.fullmatch(sequence):
                out.append(sequence)
            index = match.end()
            continue
        char = raw[index]
        if not _CONTROL_RE.match(char):
            out.append(char)
        index += 1
    return "".join(out)


def sanitize_ansi(text: str | None) -> str:
    """Keep SGR colour, drop every other escape and control character.

    Use this for anything meant to carry colour -- ASCII art frames, ANSI
    snippets -- so a post can style itself without being able to move the
    cursor, clear the screen, retitle the window or read it back.
    """
    return _clean(text, keep_sgr=True)


def sanitize_text(text: str | None) -> str:
    """Plain text: no escape sequences at all, no control characters.

    Newlines and tabs are kept so a bio or a snippet still reads as written;
    the UI supplies every colour itself.
    """
    return _clean(text, keep_sgr=False)

# phosphor palette: white-hot rim, green midtones, near-black recesses
WHITE = "#ffffff"
RIM = "#aaffaa"
PHOSPHOR = "#33ff33"
MID = "#005500"
SHADOW = "#1a331a"

TAU = math.tau
CAM_DIST = 3.4
FOV = 3.0
ASPECT = 0.5  # terminal cells are about twice as tall as they are wide
FIT_WIDTH = 0.34
FIT_HEIGHT = 0.92


def _unit(v: tuple[float, float, float]) -> tuple[float, float, float]:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) or 1.0
    return (v[0] / length, v[1] / length, v[2] / length)


def _cross(
    a: tuple[float, float, float], b: tuple[float, float, float]
) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


# light sits upper-left and slightly in front of the object
LIGHT = _unit((-0.5, 0.62, 0.6))
HALF = _unit((LIGHT[0], LIGHT[1], LIGHT[2] + 1.0))


# ------------------------------------------------------------------- colors


def _rgb(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


_ANSI_CACHE: dict[str, str] = {}


def _ansi(color: str) -> str:
    """24-bit SGR foreground sequence for a ``#rrggbb`` color."""
    cached = _ANSI_CACHE.get(color)
    if cached is None:
        r, g, b = _rgb(color)
        cached = f"\x1b[38;2;{r};{g};{b}m"
        _ANSI_CACHE[color] = cached
    return cached


def _dim(color: str, factor: float) -> str:
    """Darken a color toward black, used for depth falloff.

    The factor is quantized so the ANSI escape cache stays small.
    """
    r, g, b = _rgb(color)
    factor = round(max(0.35, min(1.0, factor)) * 20) / 20
    return f"#{int(r * factor):02x}{int(g * factor):02x}{int(b * factor):02x}"


def _valid_hex(color: str | None) -> bool:
    return bool(color) and len(color) == 7 and color.startswith("#") and all(
        ch in "0123456789abcdefABCDEF" for ch in color[1:]
    )


def _tone(luminance: float, accent: str | None = None) -> str:
    """Map luminance onto the phosphor gradient."""
    mid = accent if _valid_hex(accent) else PHOSPHOR
    if luminance >= 0.88:
        return WHITE
    if luminance >= 0.70:
        return RIM
    if luminance >= 0.44:
        return mid
    if luminance >= 0.22:
        return MID
    return SHADOW


def _glyph(luminance: float) -> str:
    if luminance <= 0.035:
        return " "
    index = int((1.0 - luminance) * len(DENSITY_RAMP))
    if index < 0:
        index = 0
    elif index >= len(DENSITY_RAMP):
        index = len(DENSITY_RAMP) - 1
    return DENSITY_RAMP[index]


def _shade(
    nx: float, ny: float, nz: float, accent: str | None, depth: float = 1.0
) -> tuple[str, str]:
    """Return (glyph, color) for a surface normal."""
    lx, ly, lz = LIGHT
    lambert = max(0.0, nx * lx + ny * ly + nz * lz)
    hx, hy, hz = HALF
    specular = max(0.0, nx * hx + ny * hy + nz * hz) ** 22
    luminance = 0.08 + 0.64 * lambert**1.05 + 0.42 * specular
    if luminance > 1.0:
        luminance = 1.0
    glyph = _glyph(luminance)
    color = _dim(_tone(luminance, accent), depth)
    return glyph, color


# ------------------------------------------------------------------ geometry


def _torus(density: int) -> tuple[tuple[float, ...], ...]:
    points: list[tuple[float, ...]] = []
    u_steps = density * 3
    v_steps = density * 2
    major, tube = 1.0, 0.42
    for i in range(u_steps):
        u = TAU * i / u_steps
        cu, su = math.cos(u), math.sin(u)
        for j in range(v_steps):
            v = TAU * j / v_steps
            cv, sv = math.cos(v), math.sin(v)
            radius = major + tube * cv
            points.append(
                (radius * cu, radius * su, tube * sv, cv * cu, cv * su, sv)
            )
    return tuple(points)


def _knot(density: int) -> tuple[tuple[float, ...], ...]:
    """Trefoil knot swept with a circular tube, normals included."""
    points: list[tuple[float, ...]] = []
    steps = density * 7
    tube_steps = max(14, density + 4)
    # the raw trefoil reaches radius ~3.2; shrink it so it never crowds the
    # camera, which would blow up the perspective projection
    radius, shrink = 0.2, 0.3
    for i in range(steps):
        t = TAU * i / steps
        x = (math.sin(t) + 2 * math.sin(2 * t)) * shrink
        y = (math.cos(t) - 2 * math.cos(2 * t)) * shrink
        z = -math.sin(3 * t) * shrink
        tangent = _unit(
            (
                math.cos(t) + 4 * math.cos(2 * t),
                -math.sin(t) + 4 * math.sin(2 * t),
                -3 * math.cos(3 * t),
            )
        )
        up = (0.0, 0.0, 1.0) if abs(tangent[2]) < 0.9 else (0.0, 1.0, 0.0)
        normal = _unit(_cross(tangent, up))
        binormal = _cross(tangent, normal)
        for j in range(tube_steps):
            v = TAU * j / tube_steps
            cv, sv = math.cos(v), math.sin(v)
            nx = cv * normal[0] + sv * binormal[0]
            ny = cv * normal[1] + sv * binormal[1]
            nz = cv * normal[2] + sv * binormal[2]
            points.append(
                (x + radius * nx, y + radius * ny, z + radius * nz, nx, ny, nz)
            )
    return tuple(points)


def _cube(density: int) -> tuple[tuple[float, ...], ...]:
    points: list[tuple[float, ...]] = []
    half = 0.8
    for axis in range(3):
        for sign in (-1.0, 1.0):
            normal = [0.0, 0.0, 0.0]
            normal[axis] = sign
            a1, a2 = [index for index in range(3) if index != axis]
            for i in range(density):
                u = -half + 2 * half * i / max(1, density - 1)
                for j in range(density):
                    v = -half + 2 * half * j / max(1, density - 1)
                    point = [0.0, 0.0, 0.0]
                    point[axis] = half * sign
                    point[a1] = u
                    point[a2] = v
                    points.append(
                        (point[0], point[1], point[2], normal[0], normal[1], normal[2])
                    )
    return tuple(points)


def _pyramid(density: int) -> tuple[tuple[float, ...], ...]:
    apex = (0.0, 1.05, 0.0)
    base = [
        (math.cos(angle), -0.72, math.sin(angle))
        for angle in (TAU / 12, TAU / 12 + TAU / 3, TAU / 12 + 2 * TAU / 3)
    ]
    faces = [
        (apex, base[0], base[1]),
        (apex, base[1], base[2]),
        (apex, base[2], base[0]),
        (base[0], base[2], base[1]),
    ]
    points: list[tuple[float, ...]] = []
    for a, b, c in faces:
        normal = _unit(
            (
                (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1]),
                (b[2] - a[2]) * (c[0] - a[0]) - (b[0] - a[0]) * (c[2] - a[2]),
                (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]),
            )
        )
        centroid = ((a[0] + b[0] + c[0]) / 3, (a[1] + b[1] + c[1]) / 3, (a[2] + b[2] + c[2]) / 3)
        if normal[0] * centroid[0] + normal[1] * centroid[1] + normal[2] * centroid[2] < 0:
            normal = (-normal[0], -normal[1], -normal[2])
        for i in range(density):
            u = i / max(1, density - 1)
            for j in range(density - i):
                v = j / max(1, density - 1)
                points.append(
                    (
                        a[0] + (b[0] - a[0]) * u + (c[0] - a[0]) * v,
                        a[1] + (b[1] - a[1]) * u + (c[1] - a[1]) * v,
                        a[2] + (b[2] - a[2]) * u + (c[2] - a[2]) * v,
                        normal[0],
                        normal[1],
                        normal[2],
                    )
                )
    return tuple(points)


@lru_cache(maxsize=64)
def _geometry(preset: str, density: int) -> tuple[tuple[float, ...], ...]:
    if preset == "torus":
        return _torus(density)
    if preset == "knot":
        return _knot(density)
    if preset == "cube":
        return _cube(density)
    return _pyramid(density)


def _extent(preset: str, density: int) -> float:
    """Bounding radius, used to fit every preset into the same viewport."""
    if preset == "wave":
        return 1.55
    if preset == "skull":
        return 0.80
    points = _geometry(preset, density)
    return max(math.sqrt(p[0] ** 2 + p[1] ** 2 + p[2] ** 2) for p in points)


def _wave_points(frame: int, width: int, height: int) -> list[tuple[float, ...]]:
    """A tilted interference field; heights are sampled per frame."""
    phase = TAU * (frame % PRESET_FRAMES) / PRESET_FRAMES
    points: list[tuple[float, ...]] = []
    columns = max(24, min(72, width))
    rows = max(12, min(36, height * 2))
    span = 1.35
    tilt = -1.02
    ct, st = math.cos(tilt), math.sin(tilt)

    def height(x: float, z: float) -> float:
        return (
            0.46 * math.sin(2.35 * x + phase) * math.cos(2.05 * z - 0.8 * phase)
            + 0.26 * math.sin(3.1 * z + 1.5 * phase + 1.1 * x)
        )

    for ci in range(columns):
        x = -span + 2 * span * ci / max(1, columns - 1)
        for ri in range(rows):
            z = -span + 2 * span * ri / max(1, rows - 1)
            y = height(x, z)
            dx = height(x + 0.04, z) - height(x - 0.04, z)
            dz = height(x, z + 0.04) - height(x, z - 0.04)
            normal = _unit((-dx * 0.55, 0.6, -dz * 0.55))
            # tilt the whole field toward the camera; shade with the world normal
            py = y * ct - z * st
            pz = y * st + z * ct
            points.append((x, py, pz, normal[0], normal[1], normal[2], y))
    return points


# --------------------------------------------------------------------- skull

# Sculpted skull as an ellipsoid cluster: cranium, brow, face, maxilla, jaw and
# two cheekbones. Cavities are subtracted by darkening hits that land inside
# them, which reads as deep sockets and a hollow nose at terminal resolution.
SKULL_PARTS = (
    ((0.0, 0.16, -0.02), (0.60, 0.60, 0.60)),  # cranium
    ((0.0, 0.06, 0.30), (0.34, 0.12, 0.20)),  # brow ridge
    ((0.0, -0.16, 0.28), (0.40, 0.30, 0.34)),  # face
    ((0.0, -0.42, 0.30), (0.30, 0.16, 0.26)),  # maxilla
    ((0.0, -0.64, 0.20), (0.36, 0.20, 0.30)),  # mandible
    ((0.40, -0.10, 0.30), (0.18, 0.13, 0.16)),  # right cheekbone
    ((-0.40, -0.10, 0.30), (0.18, 0.13, 0.16)),  # left cheekbone
)

SKULL_CAVITIES = (
    ((0.24, 0.02, 0.46), (0.17, 0.16, 0.14)),  # right orbit
    ((-0.24, 0.02, 0.46), (0.17, 0.16, 0.14)),  # left orbit
    ((0.0, -0.20, 0.50), (0.09, 0.16, 0.13)),  # nasal cavity
    ((0.0, -0.50, 0.44), (0.27, 0.055, 0.15)),  # tooth line
)

def _ellipsoid_hit(
    origin: tuple[float, float, float],
    direction: tuple[float, float, float],
    center: tuple[float, float, float],
    radii: tuple[float, float, float],
) -> float | None:
    ox = (origin[0] - center[0]) / radii[0]
    oy = (origin[1] - center[1]) / radii[1]
    oz = (origin[2] - center[2]) / radii[2]
    dx = direction[0] / radii[0]
    dy = direction[1] / radii[1]
    dz = direction[2] / radii[2]
    a = dx * dx + dy * dy + dz * dz
    if a <= 1e-9:
        return None
    b = 2.0 * (ox * dx + oy * dy + oz * dz)
    c = ox * ox + oy * oy + oz * oz - 1.0
    disc = b * b - 4.0 * a * c
    if disc <= 0.0:
        return None
    root = math.sqrt(disc)
    for t in ((-b - root) / (2.0 * a), (-b + root) / (2.0 * a)):
        if t > 0.05:
            return t
    return None


def _inside_ellipsoid(
    point: tuple[float, float, float],
    center: tuple[float, float, float],
    radii: tuple[float, float, float],
) -> bool:
    return (
        ((point[0] - center[0]) / radii[0]) ** 2
        + ((point[1] - center[1]) / radii[1]) ** 2
        + ((point[2] - center[2]) / radii[2]) ** 2
        < 1.0
    )


def _render_skull(
    frame: int, width: int, height: int, scale: float, accent: str | None
) -> list[str]:
    angle = TAU * (frame % PRESET_FRAMES) / PRESET_FRAMES
    ca, sa = math.cos(angle), math.sin(angle)
    radius = min(width * FIT_WIDTH, height * FIT_HEIGHT) / _extent("skull", 0) * scale
    half_w, half_h = width / 2.0, height / 2.0
    rows: list[str] = []
    ox = -CAM_DIST * sa
    oz = CAM_DIST * ca
    origin = (ox, 0.0, oz)

    for row in range(height):
        sy = -(row + 0.5 - half_h) / (FOV * radius * ASPECT)
        cells: list[tuple[str, str | None]] = []
        for col in range(width):
            rx = (col + 0.5 + width * 0.0 - half_w) / (FOV * radius)
            ry = sy
            # inverse-rotate the fixed camera ray into skull space
            dx = rx * ca + sa
            dz = rx * sa - ca
            direction = (dx, ry, dz)

            best: float | None = None
            for center, radii in SKULL_PARTS:
                t = _ellipsoid_hit(origin, direction, center, radii)
                if t is not None and (best is None or t < best):
                    best = t
            if best is None:
                cells.append((" ", None))
                continue

            px = origin[0] + direction[0] * best
            py = origin[1] + direction[1] * best
            pz = origin[2] + direction[2] * best
            point = (px, py, pz)

            cavity = False
            for center, radii in SKULL_CAVITIES:
                if _inside_ellipsoid(point, center, radii):
                    cavity = True
                    break

            # normal: gradient of the best-fitting ellipsoid (first containing
            # part is a good enough approximation for shading)
            nx = (px - SKULL_PARTS[0][0][0]) / SKULL_PARTS[0][1][0] ** 2
            ny = (py - SKULL_PARTS[0][0][1]) / SKULL_PARTS[0][1][1] ** 2
            nz = (pz - SKULL_PARTS[0][0][2]) / SKULL_PARTS[0][1][2] ** 2
            for center, radii in SKULL_PARTS[1:]:
                if _inside_ellipsoid(point, center, radii):
                    nx = (px - center[0]) / radii[0] ** 2
                    ny = (py - center[1]) / radii[1] ** 2
                    nz = (pz - center[2]) / radii[2] ** 2
                    break
            nx, ny, nz = _unit((nx, ny, nz))
            # rotate the normal back into world space for lighting
            wx = nx * ca + nz * sa
            wz = -nx * sa + nz * ca

            if cavity:
                glyph = _glyph(0.06)
                color = _dim(SHADOW, 0.7)
            else:
                depth = max(0.55, min(1.0, 1.0 - (best - 2.4) * 0.16))
                glyph, color = _shade(wx, ny, wz, accent, depth)
                # teeth: vertical grooves across the maxilla
                if -0.54 < py < -0.36 and pz > 0.30 and abs(px) < 0.29:
                    if math.sin(px * 46.0) < -0.25:
                        glyph = _glyph(0.12)
                        color = _dim(SHADOW, 0.9)
            cells.append((glyph, color))
        rows.append(_row_text(cells))
    return rows


# ----------------------------------------------------------------- rendering


def _row_text(cells: list[tuple[str, str | None]]) -> str:
    """Join (glyph, color) cells into one ANSI row with minimal escapes."""
    parts: list[str] = []
    previous: str | None = None
    for glyph, color in cells:
        if color != previous:
            parts.append(RESET if color is None else _ansi(color))
            previous = color
        parts.append(glyph)
    if previous is not None:
        parts.append(RESET)
    return "".join(parts)


def _render_preset(
    preset: str,
    frame: int,
    width: int,
    height: int,
    scale: float = 1.0,
    accent: str | None = None,
) -> list[str]:
    if width < 6 or height < 4:
        return [" " * width for _ in range(height)]

    if preset == "skull":
        # the skull keeps the phosphor palette: green inside, white at the rim
        return _render_skull(frame, width, height, scale, None)

    density = max(16, min(24, width // 2))
    angle = TAU * (frame % PRESET_FRAMES) / PRESET_FRAMES
    spin_x = 0.55 if preset == "torus" else (0.3 if preset in ("cube", "pyramid") else 0.0)

    cy, sy = math.cos(angle), math.sin(angle)
    cx, sx = math.cos(spin_x), math.sin(spin_x)

    if preset == "wave":
        points = _wave_points(frame, width, height)
    else:
        points = _geometry(preset, density)

    glyphs = [[" "] * width for _ in range(height)]
    colors: list[list[str | None]] = [[None] * width for _ in range(height)]
    zbuf = [[1e9] * width for _ in range(height)]
    extent = _extent(preset, density)
    radius = min(width * FIT_WIDTH, height * FIT_HEIGHT) / extent * scale
    half_w = width / 2
    half_h = height / 2

    def rotate(x: float, y: float, z: float) -> tuple[float, float, float]:
        if cx != 1.0:
            y, z = y * cx - z * sx, y * sx + z * cx
        if cy != 1.0:
            x, z = x * cy + z * sy, -x * sy + z * cy
        return x, y, z

    def project(x: float, y: float, z: float) -> tuple[float, float, float] | None:
        x, y, z = rotate(x, y, z)
        depth = CAM_DIST - z
        if depth <= 0.25:
            return None
        k = FOV / depth
        return (half_w + x * k * radius, half_h - y * k * radius * ASPECT, depth)

    for point in points:
        px, py, pz, nx, ny, nz = point[:6]
        projected = project(px, py, pz)
        if projected is None:
            continue
        col_f, row_f, depth = projected
        col = int(col_f)
        row = int(row_f)
        if not (0 <= col < width and 0 <= row < height and depth < zbuf[row][col]):
            continue
        nx, ny, nz = rotate(nx, ny, nz)
        luminance_boost = 0.20 * point[6] if len(point) > 6 else 0.0
        attenuation = max(0.55, min(1.0, 1.35 - depth * 0.22))
        glyph, color = _shade(nx, ny, nz, accent, attenuation)
        if luminance_boost:
            boost = max(0.0, min(1.0, 0.5 + luminance_boost))
            glyph = _glyph(boost)
            color = _dim(_tone(boost, accent), attenuation)
        zbuf[row][col] = depth
        glyphs[row][col] = glyph
        colors[row][col] = color

    return [_row_text(list(zip(glyphs[row], colors[row]))) for row in range(height)]


# ------------------------------------------------------------- flipbook text


def visible_width(row: str) -> int:
    """Printable cell count of a row, ignoring ANSI escapes."""
    return len(SGR_RE.sub("", row))


def _fit_row(row: str, width: int) -> str:
    """Pad one row to *width* visible cells, keeping its escapes."""
    if "\x1b[" not in row:
        return row[:width].ljust(width)

    parts: list[str] = []
    used = 0
    index = 0
    length = len(row)
    while index < length and used < width:
        match = SGR_RE.match(row, index)
        if match:
            parts.append(match.group())
            index = match.end()
            continue
        parts.append(row[index])
        used += 1
        index += 1
    while index < length:
        match = SGR_RE.match(row, index)
        if not match:
            break
        parts.append(match.group())
        index = match.end()
    if used < width:
        parts.append(" " * (width - used))
    parts.append(RESET)
    return "".join(parts)


def _trim_frame(rows: list[str]) -> tuple[str, ...]:
    """Drop blank rows above and below a frame; escapes do not count."""
    start, end = 0, len(rows)
    while start < end and not SGR_RE.sub("", rows[start]).strip():
        start += 1
    while end > start and not SGR_RE.sub("", rows[end - 1]).strip():
        end -= 1
    return tuple(rows[start:end])


def _split_frames(text: str) -> tuple[tuple[str, ...], ...]:
    frames: list[list[str]] = [[]]
    for line in text.splitlines():
        if line.strip() == FRAME_SEPARATOR:
            frames.append([])
        else:
            frames[-1].append(sanitize_ansi(line))

    cleaned: list[tuple[str, ...]] = []
    for frame in frames:
        trimmed = _trim_frame(frame)
        if trimmed:
            cleaned.append(trimmed)
        if len(cleaned) >= MAX_FRAMES:
            break
    return tuple(cleaned)


_SGR_RESET_RE = re.compile(r"\x1b\[0*(?:;0*)*m")


def _cells(row: str) -> list[tuple[str, str | None]]:
    """Split one ANSI row into (glyph, active SGR) cells.

    The SGR text is the sequence state in force at that glyph, so a resampled
    cell can be re-emitted anywhere without losing its colour.
    """
    cells: list[tuple[str, str | None]] = []
    state: list[str] = []
    index = 0
    length = len(row)
    while index < length:
        match = SGR_RE.match(row, index)
        if match:
            sequence = match.group()
            if _SGR_RESET_RE.fullmatch(sequence):
                state.clear()
            else:
                state.append(sequence)
            index = match.end()
            continue
        cells.append((row[index], "".join(state) or None))
        index += 1
    return cells


def _cells_text(cells: list[tuple[str, str | None]]) -> str:
    """Join (glyph, SGR state) cells into one row, re-emitting state changes."""
    parts: list[str] = []
    previous: str | None = None
    for glyph, color in cells:
        if color != previous:
            parts.append(RESET if color is None else color)
            previous = color
        parts.append(glyph)
    if previous is not None:
        parts.append(RESET)
    return "".join(parts)


def _sample(index: int, size: int, target: int) -> int:
    """Nearest source index for output cell *index*; ends stay pinned."""
    if target <= 1 or size <= 1:
        return 0
    return index * (size - 1) // (target - 1)


def _fit_frame(frame: tuple[str, ...], width: int, height: int) -> list[str]:
    """Fit a frame into the viewport, scaling it down when it overflows.

    Oversized frames are resampled with one uniform factor for both axes
    (``min(width/src_w, height/src_h)``, nearest neighbour per cell) instead
    of being cropped, so the whole artwork - top, bottom and both edges -
    stays inside the box borders. ANSI state rides along with each sampled
    glyph, so colours survive the scale. Frames that already fit are padded
    as-is and stay left/top aligned.
    """
    rows = list(frame)
    frame_width = max((visible_width(row) for row in rows), default=0)
    if not rows or frame_width == 0:
        return [" " * width for _ in range(height)]

    if frame_width <= width and len(rows) <= height:
        lines = [_fit_row(row, width) for row in rows]
        lines.extend(" " * width for _ in range(height - len(lines)))
        return lines[:height]

    # aspect-ratio fit: a single factor for width and height, so the artwork
    # is never cropped vertically and never spills past the right border
    scale = min(width / frame_width, height / len(rows))
    target_w = max(1, min(width, int(frame_width * scale + 1e-9)))
    target_h = max(1, min(height, int(len(rows) * scale + 1e-9)))

    grid = [_cells(row) for row in rows]
    for row in grid:
        row.extend((" ", None) for _ in range(max(0, frame_width - len(row))))

    left = max(0, (width - target_w) // 2)
    top = max(0, (height - target_h) // 2)
    lines = [" " * width for _ in range(top)]
    for out_row in range(target_h):
        source = grid[_sample(out_row, len(grid), target_h)]
        cells = [source[_sample(col, frame_width, target_w)] for col in range(target_w)]
        line = " " * left + _cells_text(cells)
        pad = width - left - target_w
        lines.append(line if pad <= 0 else line + " " * pad)
    lines.extend(" " * width for _ in range(max(0, height - len(lines))))
    return lines[:height]


# ------------------------------------------------------- window.frames arrays

_JS_ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "`": "`",
}
_HEX = "0123456789abcdefABCDEF"
_QUOTES = "\"'`"


def _decode_js_escapes(raw: str) -> str:
    """Expand JS string escapes: ``\x1b`` / ``\u001b`` / ``\033`` become ESC."""
    out: list[str] = []
    index, length = 0, len(raw)
    while index < length:
        char = raw[index]
        if char != "\\" or index + 1 >= length:
            out.append(char)
            index += 1
            continue
        nxt = raw[index + 1]
        if nxt == "x":
            digits = raw[index + 2 : index + 4]
            if len(digits) == 2 and all(digit in _HEX for digit in digits):
                out.append(chr(int(digits, 16)))
                index += 4
                continue
        elif nxt == "u":
            digits = raw[index + 2 : index + 6]
            if len(digits) == 4 and all(digit in _HEX for digit in digits):
                out.append(chr(int(digits, 16)))
                index += 6
                continue
        elif nxt in "01234567":
            digits = nxt
            cursor = index + 2
            while cursor < length and len(digits) < 3 and raw[cursor] in "01234567":
                digits += raw[cursor]
                cursor += 1
            out.append(chr(int(digits, 8)))
            index = cursor
            continue
        if nxt in _JS_ESCAPES:
            out.append(_JS_ESCAPES[nxt])
        else:
            out.append(nxt)
        index += 2
    return "".join(out)


def _scan_js_string(text: str, index: int) -> tuple[str, int] | None:
    """Read one quoted JS string starting at *index*."""
    quote = text[index]
    index += 1
    raw: list[str] = []
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            raw.append(char)
            raw.append(text[index + 1])
            index += 2
            continue
        if char == quote:
            return _decode_js_escapes("".join(raw)), index + 1
        if char == "\n" and quote != "`":
            return None
        raw.append(char)
        index += 1
    return None


def _scan_js_array(text: str, index: int) -> tuple[list[object], int] | None:
    """Read a JS/JSON array of strings (and nested arrays) at *index*."""
    length = len(text)
    if index >= length or text[index] != "[":
        return None
    index += 1
    items: list[object] = []
    while index < length:
        char = text[index]
        if char.isspace() or char == ",":
            index += 1
            continue
        if char == "]":
            return items, index + 1
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = length if newline < 0 else newline + 1
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = length if end < 0 else end + 2
            continue
        if char in _QUOTES:
            scanned = _scan_js_string(text, index)
            if scanned is None:
                return None
            value, index = scanned
            items.append(value)
            continue
        if char == "[":
            nested = _scan_js_array(text, index)
            if nested is None:
                return None
            value, index = nested
            items.append(value)
            continue
        # numbers, identifiers, objects: skip to the next delimiter
        while index < length and text[index] not in ",]":
            index += 1
    return None


def _looks_like_array(text: str) -> bool:
    """True for ``window.frames = [...]`` and bare arrays of strings."""
    if FRAMES_RE.search(text):
        return True
    stripped = text.lstrip()
    if not stripped.startswith("["):
        return False
    rest = stripped[1:].lstrip()
    return rest[:1] in ('"', "'", "`", "[")


def frames_from_window_array(text: str) -> tuple[tuple[str, ...], ...]:
    """Extract ANSI frames from ``window.frames = [...]`` or a bare array."""
    match = FRAMES_RE.search(text)
    start = match.end() if match is not None else len(text) - len(text.lstrip())
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text) or text[start] != "[":
        return ()
    parsed = _scan_js_array(text, start)
    if parsed is None:
        return ()

    items = parsed[0]
    frames: list[tuple[str, ...]] = []
    for item in items:
        rows: list[str] = []
        if isinstance(item, str):
            rows = item.splitlines()
        elif isinstance(item, list):
            for entry in item:
                if isinstance(entry, str):
                    rows.extend(entry.splitlines())
        if not rows:
            continue
        rows = [sanitize_ansi(row) for row in rows]
        trimmed = _trim_frame(rows[:MAX_FRAME_ROWS])
        if trimmed:
            frames.append(trimmed)
        if len(frames) >= MAX_FRAMES:
            break
    return tuple(frames)


def _js_literal(text: str) -> str:
    """Escape a frame body so it survives a JS string literal."""
    return (
        text.replace("\\", "\\\\")
        .replace("\x1b", "\\x1b")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


def frames_source(frames: tuple[tuple[str, ...], ...]) -> str:
    """Serialize frames as a readable, paste-safe ``window.frames`` block."""
    lines = ["window.frames = ["]
    for frame in frames:
        body = _js_literal("\n".join(frame))
        lines.append(f'  "{body}",')
    lines.append("]")
    return "\n".join(lines)


def normalize_spec(spec: str) -> str:
    """Rewrite a pasted window.frames block into its canonical escaped form."""
    if not _looks_like_array(spec):
        return spec
    frames = frames_from_window_array(spec)
    if not frames:
        return spec
    return frames_source(frames)


# A frame source is typed into a box or passed on the command line, so it is
# either an http(s) URL or a plain local file: no other scheme (`file:`,
# `data:`, `ftp:`) is followed, and the read is capped so one paste cannot pull
# an unbounded amount of text into memory.
MAX_SOURCE_BYTES = 2_000_000


def _read_source(source: str) -> str:
    raw = str(source or "").strip().strip("\"'")
    if not raw:
        raise OSError("no source given")
    if "://" in raw and not raw.startswith(("http://", "https://")):
        raise OSError("only http(s) URLs or local files can be read")
    if raw.startswith(("http://", "https://")):
        with urllib.request.urlopen(raw, timeout=30) as response:
            data = response.read(MAX_SOURCE_BYTES + 1)
            charset = response.headers.get_content_charset() or "utf-8"
        if len(data) > MAX_SOURCE_BYTES:
            raise OSError("that source is too large for an art import")
        return data.decode(charset, "replace")
    path = Path(raw).expanduser()
    if not path.is_file():
        raise OSError(f"no such file: {path}")
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise OSError("that file is too large for an art import")
    return path.read_text(encoding="utf-8", errors="replace")


def read_frames(source: str) -> tuple[tuple[str, ...], ...]:
    """Load frames from a local file or http(s) URL.

    Accepts a ``window.frames`` array, a bare array of ANSI strings, or a
    ``---FRAME---`` separated flipbook. Returns ``()`` when nothing usable
    was found; raises ``OSError`` when the source cannot be read.
    """
    text = _read_source(source)
    frames = frames_from_window_array(text)
    if frames:
        return frames
    if _looks_like_array(text):
        return ()
    return _split_frames(text)


@dataclass(frozen=True)
class AsciiAnimation:
    """One parsed art spec, ready to render at any size."""

    kind: str  # "preset" or "flipbook"
    label: str
    frames: tuple[tuple[str, ...], ...] = ()
    preset: str = ""
    speed: float = 1.0
    scale: float = 1.0

    def __post_init__(self) -> None:
        """Sanitize on construction: the one door every frame comes through.

        Stored specs, presets and the raw-avatar fallback all become an
        AsciiAnimation before they reach a widget, so cleaning here means no
        render path can be added later that forgets to.
        """
        if self.frames:
            object.__setattr__(
                self,
                "frames",
                tuple(
                    tuple(sanitize_ansi(row) for row in frame)
                    for frame in self.frames
                ),
            )

    @property
    def animated(self) -> bool:
        if self.kind == "preset":
            return True
        return len(self.frames) > 1

    @property
    def frame_count(self) -> int:
        if self.kind == "preset":
            return PRESET_FRAMES
        return max(1, len(self.frames))

    @property
    def rows(self) -> int:
        """Natural height: 14 rows everywhere, taller flipbooks kept whole."""
        if self.kind == "preset":
            return 14
        return max(14, max((len(frame) for frame in self.frames), default=0))

    @property
    def colored(self) -> bool:
        return self.kind == "flipbook" and any(
            "\x1b[" in line for frame in self.frames for line in frame
        )

    def render(
        self, index: int, width: int, height: int, accent: str | None = None
    ) -> list[str]:
        if self.kind == "preset":
            return _render_preset(self.preset, index, width, height, self.scale, accent)
        if not self.frames:
            return [" " * width for _ in range(height)]
        return _fit_frame(self.frames[index % len(self.frames)], width, height)


# ------------------------------------------------------------------- parsing


def _parse_params(parts: list[str]) -> tuple[float, float, str | None]:
    """Parse ``speed=2:scale=1.3`` options into a speed and scale pair."""
    speed, scale = 1.0, 1.0
    for part in parts:
        key, _, raw = part.partition("=")
        key, raw = key.strip(), raw.strip()
        if not raw:
            return 0.0, 0.0, f"option '{key}' needs a value like {key}=1"
        if key not in PARAM_KEYS:
            return 0.0, 0.0, f"unknown option '{key}' (speed, scale)"
        try:
            number = float(raw)
        except ValueError:
            return 0.0, 0.0, f"{key} must be a number"
        low, high = SPEED_RANGE if key == "speed" else SCALE_RANGE
        if not low <= number <= high:
            return 0.0, 0.0, f"{key} must be between {low:g} and {high:g}"
        if key == "speed":
            speed = number
        else:
            scale = number
    return speed, scale, None


def _split_tag(tag: str) -> tuple[str, list[str]]:
    """Split ``torus:speed=2`` into its preset name and option strings."""
    body = tag[len(PRESET_PREFIX) :]
    name, _, rest = body.partition(":")
    return name.strip(), [part for part in rest.split(":") if part.strip()]


def preset_animation(name: str, speed: float = 1.0, scale: float = 1.0) -> AsciiAnimation:
    name = name.strip().lower()
    label = f"3d {name}"
    if speed != 1.0:
        label += f" {speed:g}x"
    if scale != 1.0:
        label += f" scale {scale:g}"
    return AsciiAnimation("preset", label, preset=name, speed=speed, scale=scale)


def parse_animation(spec: str | None) -> AsciiAnimation | None:
    """Parse a stored spec. Returns None for empty or invalid presets."""
    text = (spec or "").strip("\n")
    if not text.strip():
        return None

    tag = text.strip().lower()
    if tag.startswith(PRESET_PREFIX):
        name, options = _split_tag(tag)
        if name not in ALL_PRESETS:
            return None
        speed, scale, error = _parse_params(options)
        if error is not None:
            return None
        return preset_animation(name, speed, scale)

    if _looks_like_array(text):
        frames = frames_from_window_array(text)
        if not frames:
            return None
        label = f"frames {len(frames)}f" if len(frames) > 1 else "static"
        return AsciiAnimation("flipbook", label, frames=frames)

    frames = _split_frames(text)
    if not frames:
        return None
    label = f"flipbook {len(frames)}f" if len(frames) > 1 else "static"
    return AsciiAnimation("flipbook", label, frames=frames)


def spec_error(spec: str | None) -> str | None:
    """Human-readable reason a spec is unusable, or None if it is fine."""
    text = (spec or "").strip()
    if not text:
        return "art cannot be blank"
    if text.lower().startswith(PRESET_PREFIX):
        name, options = _split_tag(text.lower())
        if name not in ALL_PRESETS:
            return "preset must be skull, torus, knot or wave"
        _speed, _scale, error = _parse_params(options)
        return error
    if _looks_like_array(text) and not frames_from_window_array(text):
        return "no frames found in window.frames"
    return None
