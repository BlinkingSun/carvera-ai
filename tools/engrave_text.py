#!/usr/bin/env python3
"""Engrave text on the Carvera: single-stroke lettering to G-code, for a V-bit or a small end mill.

The lettering uses the Hershey Roman Simplex font (tools/fonts/futural.jhf; see HERSHEY-LICENSE.txt).
Each letter is drawn as centre lines, so a V-bit cuts every stroke as one groove, the way engraving
machines do it.

It writes:
  - the engraving program: every stroke at each depth pass (for example 0.1 mm steps down to 0.8 mm),
    optional surface tilt compensation from probed points, spindle on, and a slow descent for spin-up;
  - a ghost program (--ghost): the same strokes 1 mm above the surface with the spindle off, to check
    the position and the lettering in the air first;
  - a preview PNG (--preview, needs matplotlib) with the grooves drawn at their real width.
It prints a summary, or JSON with --json: extents in work coordinates, groove width, passes and time.

Coordinates are work (G54). X/Y are whatever G54 is set to; Z0 is the probed surface. The anchor
point (--x/--y, default 0,0) is where the text attaches, and --anchor picks which part of the text sits
on it: horizontal left|center|right, vertical top|middle|baseline|bottom. "middle" is the middle of the
capital height (of the whole block, for several lines); "baseline" is the last line's baseline;
"bottom" includes descenders. --height is the CAPITAL height in mm.

usage: engrave_text.py "TEXT" --height 6 --depth 0.8 --step 0.1 --bit-angle 60 --out text.cnc
         [--x X --y Y] [--anchor left-middle] [--align left|center|right] [--line-spacing 1.6]
         [--angle 0] [--spacing 0] [--tip 0] [--tool-dia D] [--tool N] [--feed 150] [--plunge 40]
         [--rpm 18000] [--travel-z 1.5] [--clear-z 5] [--surface "x,y,dz;x,y,dz[;x,y,dz]"]
         [--seg 0.5] [--approach 0.3] [--no-smooth] [--ghost ghost.cnc --ghost-height 1.0 --ghost-feed 250]
         [--preview p.png] [--json]

  A literal "\\n" in TEXT starts a new line. Printable ASCII only.
  --bit-angle  V-bit included angle (30, 60, 90 ...); --tip is its flat tip width (0 = sharp).
               Without --bit-angle, --tool-dia is the groove width (flat end mill or ball).
  --surface    probed surface heights relative to Z0 at work X,Y points. 1 point = constant offset,
               2 points = slope along the line between them, 3 or more = best-fit plane. Every cut
               follows it, so the depth below the surface stays the same along the text.
  --tool       slot number, written in the header only. The program has no tool change: load the bit
               through the API first, measured against the probe that set Z0.
The program lifts to machine Z-3 before any XY move and ends there. Check the printed extents against
your site rules before uploading.
"""
import argparse
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.path.join(HERE, "fonts", "futural.jhf")
CAP_UNITS = 21.0      # Roman Simplex capitals span y -12..+9 (y grows downward); the baseline is +9
BASELINE_UNITS = 9.0
H_ALIGN = ("left", "center", "right")
V_ALIGN = ("top", "middle", "baseline", "bottom")


class EngraveError(ValueError):
    pass


# ----------------------------------------------------------------------------------------- font
def load_font(path=FONT_PATH):
    """Parse a Hershey .jhf file: {char: (left, right, [stroke, ...])}, stroke = [(x, y), ...] in
    font units, y downward. Records can wrap across lines; the vertex count says how long each is."""
    with open(path, encoding="ascii") as f:
        raw = f.read()
    glyphs, i, n = [], 0, len(raw)
    while i < n:
        if raw[i] in "\r\n":
            i += 1
            continue
        count = int(raw[i + 5:i + 8])
        i += 8
        data = []
        while len(data) < 2 * count and i < n:
            c = raw[i]
            i += 1
            if c not in "\r\n":
                data.append(c)
        left, right = ord(data[0]) - 82, ord(data[1]) - 82
        strokes, cur = [], []
        for k in range(2, len(data) - 1, 2):
            if data[k] == " " and data[k + 1] == "R":      # pen up
                if cur:
                    strokes.append(cur)
                cur = []
                continue
            cur.append((ord(data[k]) - 82, ord(data[k + 1]) - 82))
        if cur:
            strokes.append(cur)
        glyphs.append((left, right, strokes))
    if len(glyphs) < 95:
        raise EngraveError(f"{path}: expected 95 glyphs (ASCII 32-126), found {len(glyphs)}")
    return {chr(32 + k): g for k, g in enumerate(glyphs[:95])}


# --------------------------------------------------------------------------------------- layout
def layout(text, height, font, spacing=0.0, line_spacing=1.6, align="left", smooth_curves=False):
    """Strokes in block coordinates (mm): the first line's baseline at y = 0, capitals reach y = height,
    lines stack downward; the block's ink spans x = 0..width. Returns (strokes, metrics)."""
    bad = sorted({c for c in text if c != "\n" and c not in font})
    if bad:
        raise EngraveError("characters not in the font (printable ASCII only): " + " ".join(repr(c) for c in bad))
    s = height / CAP_UNITS
    pitch = line_spacing * height
    lines = []
    for li, line in enumerate(text.split("\n")):
        strokes, x = [], 0.0
        for ch in line:
            left, right, gs = font[ch]
            for st in gs:
                strokes.append([(x + (px - left) * s, (BASELINE_UNITS - py) * s - li * pitch) for px, py in st])
            x += (right - left) * s + spacing
        if smooth_curves:
            strokes = [smooth(st) for st in strokes]
        lines.append(strokes)
    ink = [[p[0] for st in ln for p in st] for ln in lines]
    spans = [(min(xs), max(xs)) if xs else None for xs in ink]
    widths = [b - a for a, b in (sp for sp in spans if sp)]
    if not widths:
        raise EngraveError("nothing to engrave (the text has no visible characters)")
    block_w = max(widths)
    out = []
    for strokes, sp in zip(lines, spans):
        if not sp:
            continue
        a, b = sp
        shift = {"left": -a, "center": (block_w - (b - a)) / 2 - a, "right": block_w - b}[align]
        out += [[(x + shift, y) for x, y in st] for st in strokes]
    ys = [p[1] for st in out for p in st]
    n_lines = len(lines)
    last_base = -(n_lines - 1) * pitch
    metrics = {"width": block_w, "cap_top": max(height, max(ys)), "ink_bottom": min(ys),
               "last_baseline": last_base, "middle": (height + last_base) / 2, "lines": n_lines}
    return out, metrics


def parse_anchor(anchor):
    parts = anchor.split("-")
    if len(parts) != 2 or parts[0] not in H_ALIGN or parts[1] not in V_ALIGN:
        raise EngraveError(f"--anchor {anchor!r}: horizontal-vertical, horizontal {'|'.join(H_ALIGN)}, "
                           f"vertical {'|'.join(V_ALIGN)} (e.g. left-middle)")
    return parts


def place(strokes, metrics, anchor, x, y, angle):
    """Move the block so the anchor point sits on (x, y), then rotate it about (x, y)."""
    h, v = parse_anchor(anchor)
    ax = {"left": 0.0, "center": metrics["width"] / 2, "right": metrics["width"]}[h]
    ay = {"top": metrics["cap_top"], "middle": metrics["middle"], "baseline": metrics["last_baseline"],
          "bottom": metrics["ink_bottom"]}[v]
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return [[(x + (px - ax) * c - (py - ay) * s, y + (px - ax) * s + (py - ay) * c) for px, py in st]
            for st in strokes]


# -------------------------------------------------------------------------------------- surface
def parse_surface(spec):
    pts = []
    for part in (spec or "").replace(" ", "").split(";"):
        if not part:
            continue
        try:
            x, y, z = (float(v) for v in part.split(","))
        except ValueError:
            raise EngraveError(f"--surface: {part!r} is not x,y,dz")
        pts.append((x, y, z))
    return pts


def surface_fn(points):
    """z(x, y) of the probed surface relative to Z0: none = flat 0, 1 point = constant, 2 = slope along
    the line through them, 3+ = least-squares plane."""
    if not points:
        return lambda x, y: 0.0, "flat (Z0 everywhere)"
    if len(points) == 1:
        z = points[0][2]
        return lambda x, y: z, f"constant {z:+.3f} mm"
    if len(points) == 2:
        (x1, y1, z1), (x2, y2, z2) = points
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        if l2 < 1e-6:
            raise EngraveError("--surface: the two points are at the same X,Y")
        return (lambda x, y: z1 + (z2 - z1) * ((x - x1) * dx + (y - y1) * dy) / l2,
                f"slope {z2 - z1:+.3f} mm over {math.sqrt(l2):.1f} mm")
    n = len(points)
    sx = sum(p[0] for p in points); sy = sum(p[1] for p in points); sz = sum(p[2] for p in points)
    sxx = sum(p[0] ** 2 for p in points); syy = sum(p[1] ** 2 for p in points)
    sxy = sum(p[0] * p[1] for p in points)
    sxz = sum(p[0] * p[2] for p in points); syz = sum(p[1] * p[2] for p in points)
    m = [[n, sx, sy, sz], [sx, sxx, sxy, sxz], [sy, sxy, syy, syz]]
    for col in range(3):                                   # Gauss-Jordan with partial pivoting
        piv = max(range(col, 3), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-9:
            raise EngraveError("--surface: the points are in a line; give a third point off that line")
        m[col], m[piv] = m[piv], m[col]
        for r in range(3):
            if r != col:
                f = m[r][col] / m[col][col]
                m[r] = [a - f * b for a, b in zip(m[r], m[col])]
    a, b, c = (m[r][3] / m[r][r] for r in range(3))
    resid = max(abs(a + b * p[0] + c * p[1] - p[2]) for p in points)
    return lambda x, y: a + b * x + c * y, f"plane through {n} points (max residual {resid:.3f} mm)"


def segment(stroke, max_len):
    out = [stroke[0]]
    for p, q in zip(stroke, stroke[1:]):
        k = max(1, math.ceil(math.dist(p, q) / max_len))
        out += [(p[0] + (q[0] - p[0]) * i / k, p[1] + (q[1] - p[1]) * i / k) for i in range(1, k + 1)]
    return out


def smooth(stroke, corner_deg=60.0, max_len=0.25):
    """Round Hershey's straight-segment curves with a Catmull-Rom spline. Vertices that turn by
    corner_deg or more (the corner of an L, the point of a V) stay sharp; closed loops stay closed."""
    pts = [p for i, p in enumerate(stroke) if i == 0 or math.dist(p, stroke[i - 1]) > 1e-9]
    if len(pts) < 3:
        return pts
    closed = math.dist(pts[0], pts[-1]) < 1e-6
    n = len(pts)

    def turn(i):
        a, b, c = pts[i - 1], pts[i], pts[(i + 1) % n if not closed else (i + 1) % (n - 1)]
        if closed and i == 0:
            a = pts[-2]
        v1, v2 = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
        l1, l2 = math.hypot(*v1), math.hypot(*v2)
        if l1 < 1e-9 or l2 < 1e-9:
            return 180.0
        cosang = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
        return math.degrees(math.acos(cosang))

    corner = [False] * n
    for i in range(n):
        if (i == 0 or i == n - 1) and not closed:
            corner[i] = True
        elif closed and i == n - 1:
            corner[i] = corner[0]
        else:
            corner[i] = turn(i) >= corner_deg

    def nb(i, step):
        j = i + step
        if closed:
            return pts[j % (n - 1)]
        return pts[j] if 0 <= j < n else None

    out = [pts[0]]
    for i in range(n - 1):
        p1, p2 = pts[i], pts[i + 1]
        p0 = None if corner[i] else nb(i, -1)
        p3 = None if corner[i + 1] else nb(i + 1, 1)
        p0 = p0 or (2 * p1[0] - p2[0], 2 * p1[1] - p2[1])
        p3 = p3 or (2 * p2[0] - p1[0], 2 * p2[1] - p1[1])
        k = max(1, math.ceil(math.dist(p1, p2) / max_len))
        for j in range(1, k + 1):
            t = j / k
            t2, t3 = t * t, t * t * t
            out.append(tuple(0.5 * ((2 * p1[d]) + (-p0[d] + p2[d]) * t + (2 * p0[d] - 5 * p1[d] + 4 * p2[d] - p3[d]) * t2
                                    + (-p0[d] + 3 * p1[d] - 3 * p2[d] + p3[d]) * t3) for d in (0, 1)))
    out[-1] = pts[-1]
    return out


# --------------------------------------------------------------------------------------- G-code
def fmt(v):
    t = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if t in ("", "-0") else t


def comment(text):
    """A G-code comment that cannot nest: parentheses inside become brackets."""
    return "(" + str(text).replace("(", "[").replace(")", "]") + ")"


def depth_list(depth, step):
    n = max(1, math.ceil(depth / step - 1e-9))
    return [round(min(depth, step * k), 4) for k in range(1, n + 1)]


def program(strokes, depths, zs, *, feed, plunge, rpm, travel_z, clear_z, header, approach=0.3):
    """depths > 0 cut below the surface; a negative depth is a ghost height above it (spindle off)."""
    ghost = rpm is None
    out = [comment(h) for h in header]
    out += ["G21 G90 G17 G94", "G54", "M370", "G53 G0 Z-3."]
    sx, sy = strokes[0][0]
    out.append(f"G0 X{fmt(sx)} Y{fmt(sy)}")
    if not ghost:
        out.append(f"S{int(rpm)} M3")
    out.append(f"G1 Z{fmt(clear_z)} F300")
    for d in depths:
        out.append(comment(f"ghost pass {-d:.2f} mm above the surface" if d < 0 else f"pass depth {d:.2f} mm"))
        for st in strokes:
            x, y = st[0]
            if out[-1] != f"G0 Z{fmt(travel_z)}":
                out.append(f"G0 Z{fmt(travel_z)}")
            out.append(f"G0 X{fmt(x)} Y{fmt(y)}")
            if d > 0 and travel_z > zs(x, y) + approach + 0.05:
                out.append(f"G0 Z{fmt(zs(x, y) + approach)}")
            out.append(f"G1 Z{fmt(zs(x, y) - d)} F{fmt(plunge)}")
            first = True
            for x, y in st[1:]:
                out.append(f"G1 X{fmt(x)} Y{fmt(y)} Z{fmt(zs(x, y) - d)}" + (f" F{fmt(feed)}" if first else ""))
                first = False
            out.append(f"G0 Z{fmt(travel_z)}")
    out.append(f"G0 Z{fmt(clear_z)}")
    if not ghost:
        out.append("M5")
    out += ["G53 G0 Z-3.", "M30"]
    return out


def write_lines(path, lines):
    with open(path, "w", newline="\r\n") as f:
        f.write("\n".join(lines) + "\n")


# -------------------------------------------------------------------------------------- preview
def preview(path, strokes, groove, anchor_xy, title):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return "matplotlib not installed; no preview"
    xs = [p[0] for st in strokes for p in st]; ys = [p[1] for st in strokes for p in st]
    pad = max(2.0, 0.35 * (max(ys) - min(ys)))
    x0, x1 = min(xs + [anchor_xy[0]]) - pad, max(xs + [anchor_xy[0]]) + pad
    y0, y1 = min(ys + [anchor_xy[1]]) - pad, max(ys + [anchor_xy[1]]) + pad
    fig_w = 10.0
    fig, ax = plt.subplots(figsize=(fig_w, max(1.5, fig_w * (y1 - y0) / (x1 - x0))), dpi=150)
    pt_per_mm = 72 * fig_w / (x1 - x0)
    ax.add_patch(plt.Rectangle((x0, y0), x1 - x0, y1 - y0, color="#c9ccd1"))
    for st in strokes:
        if len(st) == 1:
            st = st * 2
        ax.plot([p[0] for p in st], [p[1] for p in st], color="#3a3d42", lw=groove * pt_per_mm,
                solid_capstyle="round", solid_joinstyle="round")
    ax.plot(*anchor_xy, marker="+", color="#c62828", ms=14, mew=1.5)
    ax.text(x0 + 0.3, y1 - 0.3, title, va="top", fontsize=7.5, color="#222222")
    ax.set_xlim(x0, x1); ax.set_ylim(y0, y1); ax.set_aspect("equal"); ax.axis("off")
    fig.savefig(path, bbox_inches="tight", pad_inches=0.05)
    plt.close(fig)
    return None


# ----------------------------------------------------------------------------------------- main
def build(args):
    if args.height <= 0 or args.depth <= 0 or args.step <= 0:
        raise EngraveError("--height, --depth and --step must be positive")
    if args.bit_angle is None and not args.tool_dia:
        raise EngraveError("give --bit-angle (V-bit) or --tool-dia (end mill or ball)")
    if args.bit_angle is not None and not 0 < args.bit_angle < 180:
        raise EngraveError("--bit-angle is the included angle, between 0 and 180 degrees")
    if args.travel_z < 0.5:
        raise EngraveError("--travel-z below 0.5 mm leaves no clearance between strokes")
    text = args.text.replace("\\n", "\n")
    font = load_font()
    align = args.align or parse_anchor(args.anchor)[0]
    block, metrics = layout(text, args.height, font, args.spacing, args.line_spacing, align,
                            smooth_curves=not args.no_smooth)
    strokes = place(block, metrics, args.anchor, args.x, args.y, args.angle)
    zs, surface_note = surface_fn(parse_surface(args.surface))
    sloped = bool(args.surface) and len(parse_surface(args.surface)) > 1
    if sloped:
        strokes = [segment(st, args.seg) for st in strokes]
    groove = (args.tip + 2 * args.depth * math.tan(math.radians(args.bit_angle / 2))
              if args.bit_angle is not None else args.tool_dia)
    depths = depth_list(args.depth, args.step)
    warnings = []
    if groove > 0.22 * args.height:
        warnings.append(f"groove {groove:.2f} mm is {100 * groove / args.height:.0f}% of the capital height: "
                        "letters will close up; use bigger text, less depth or a finer bit")
    if args.bit_angle is None and args.step > 0.5 * args.tool_dia:
        warnings.append(f"--step {args.step} is more than half the {args.tool_dia} mm cutter")
    bit = (f"{args.bit_angle:g} deg V-bit" + (f", {args.tip:g} mm tip" if args.tip else "")
           if args.bit_angle is not None else f"{args.tool_dia:g} mm cutter")
    tool = f"T{args.tool} " if args.tool is not None else ""
    shown = text.replace("\n", " / ")
    header = [f"ENGRAVE: {shown}",
              f"capital height {args.height:g} mm, anchor {args.anchor} at work X{fmt(args.x)} Y{fmt(args.y)}, "
              f"angle {args.angle:g} deg, Hershey Roman Simplex",
              f"tool {tool}{bit}: groove {groove:.2f} mm at {args.depth:g} mm; {len(depths)} passes to {args.depth:g} mm",
              f"surface: {surface_note}; Z0 = the probed surface; no tool change in this program"]
    real = program(strokes, depths, zs, feed=args.feed, plunge=args.plunge, rpm=args.rpm,
                   travel_z=args.travel_z, clear_z=args.clear_z, header=header, approach=args.approach)
    write_lines(args.out, real)
    files = {"program": os.path.abspath(args.out)}
    if args.ghost:
        g = program(strokes, [-args.ghost_height], zs, feed=args.ghost_feed, plunge=args.ghost_feed, rpm=None,
                    travel_z=max(args.travel_z, args.ghost_height + 1.5), clear_z=args.clear_z,
                    header=[f"GHOST, {args.ghost_height:g} mm above the surface, spindle off"] + header)
        write_lines(args.ghost, g)
        files["ghost"] = os.path.abspath(args.ghost)
    xs = [p[0] for st in strokes for p in st]; ys = [p[1] for st in strokes for p in st]
    path_len = sum(math.dist(p, q) for st in strokes for p, q in zip(st, st[1:]))
    plunge_mm = sum(min(args.travel_z, args.approach) + d for d in depths) * len(strokes)
    minutes = len(depths) * path_len / args.feed + plunge_mm / args.plunge + 0.5
    if args.preview:
        note = preview(args.preview, strokes, groove, (args.x, args.y),
                       f"{shown if len(shown) <= 40 else shown[:39] + '...'}  |  capital height {args.height:g} mm  |  groove {groove:.2f} mm at "
                       f"{args.depth:g} mm  |  + = anchor {args.anchor}")
        if note:
            warnings.append(note)
        else:
            files["preview"] = os.path.abspath(args.preview)
    return {"text": text, "height": args.height, "anchor": args.anchor, "x": args.x, "y": args.y,
            "angle": args.angle, "extents": {"x": [round(min(xs), 3), round(max(xs), 3)],
                                             "y": [round(min(ys), 3), round(max(ys), 3)]},
            "groove_width": round(groove, 3), "groove_note": "groove edges extend half the width beyond the extents",
            "depths": depths, "passes": len(depths), "strokes": len(strokes),
            "path_length_per_pass": round(path_len, 1), "est_minutes": round(minutes, 1),
            "surface": surface_note, "files": files, "warnings": warnings}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text")
    ap.add_argument("--height", type=float, required=True, help="capital height, mm")
    ap.add_argument("--depth", type=float, required=True, help="final depth below the surface, mm")
    ap.add_argument("--step", type=float, help="depth per pass, mm (default: one pass)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--x", type=float, default=0.0)
    ap.add_argument("--y", type=float, default=0.0)
    ap.add_argument("--anchor", default="left-baseline")
    ap.add_argument("--align", choices=H_ALIGN)
    ap.add_argument("--line-spacing", type=float, default=1.6, help="line pitch as a multiple of --height")
    ap.add_argument("--angle", type=float, default=0.0, help="rotation about the anchor, degrees CCW")
    ap.add_argument("--spacing", type=float, default=0.0, help="extra space between letters, mm")
    ap.add_argument("--bit-angle", type=float)
    ap.add_argument("--tip", type=float, default=0.0)
    ap.add_argument("--tool-dia", type=float)
    ap.add_argument("--tool", type=int)
    ap.add_argument("--feed", type=float, default=150.0)
    ap.add_argument("--plunge", type=float, default=40.0)
    ap.add_argument("--rpm", type=int, default=18000)
    ap.add_argument("--travel-z", type=float, default=1.5)
    ap.add_argument("--clear-z", type=float, default=5.0)
    ap.add_argument("--surface")
    ap.add_argument("--seg", type=float, default=0.5)
    ap.add_argument("--approach", type=float, default=0.3, help="rapid down to this height above the surface, then plunge")
    ap.add_argument("--no-smooth", action="store_true", help="keep Hershey's straight-segment curves")
    ap.add_argument("--ghost")
    ap.add_argument("--ghost-height", type=float, default=1.0)
    ap.add_argument("--ghost-feed", type=float, default=250.0)
    ap.add_argument("--preview")
    ap.add_argument("--json", action="store_true")
    argv = list(sys.argv[1:] if argv is None else argv)
    for i in range(len(argv) - 1):                         # "--surface -12,3,0;..." starts with a minus
        if argv[i] == "--surface" and argv[i + 1].startswith("-"):
            argv[i:i + 2] = [f"--surface={argv[i + 1]}", ""]
    args = ap.parse_args([a for a in argv if a != ""])
    if args.step is None:
        args.step = args.depth or 1.0
    try:
        res = build(args)
    except EngraveError as e:
        print(f"engrave_text: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        ex = res["extents"]
        print(f"{res['strokes']} strokes, {res['path_length_per_pass']} mm per pass, {res['passes']} passes "
              f"{res['depths']}, groove {res['groove_width']} mm, about {res['est_minutes']} min")
        print(f"work extents X {ex['x'][0]}..{ex['x'][1]}  Y {ex['y'][0]}..{ex['y'][1]} (groove edges +/- "
              f"{res['groove_width'] / 2:.2f})  surface: {res['surface']}")
        for k, v in res["files"].items():
            print(f"{k}: {v}")
        for w in res["warnings"]:
            print("WARNING:", w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
