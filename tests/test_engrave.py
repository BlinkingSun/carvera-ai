"""tools/engrave_text.py: font, layout and anchors, depth passes, surface compensation, ghost pass,
G-code shape (lift first, no nested comments, no tool change) and refusals. No machine or server needed."""
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "engrave_text.py")
sys.path.insert(0, os.path.join(ROOT, "tools"))
import engrave_text as et  # noqa: E402


def moves(path):
    """(x, y, z, line) for every G0/G1 in work coordinates, skipping G53 lines."""
    x = y = z = None
    out = []
    for ln in open(path, newline="").read().split("\r\n"):
        if not ln or ln.startswith("(") or ln.startswith("G53"):
            continue
        w = dict(re.findall(r"([XYZ])(-?\d*\.?\d+)", ln))
        x = float(w.get("X", x if x is not None else "nan"))
        y = float(w.get("Y", y if y is not None else "nan"))
        z = float(w.get("Z", z if z is not None else "nan"))
        out.append((x, y, z, ln))
    return out


class Engrave(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="engrave-")

    def run_tool(self, *args, ok=True):
        p = subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr)
        return p

    def out(self, name):
        return os.path.join(self.tmp, name)

    def test_01_font(self):
        f = et.load_font()
        self.assertEqual(len(f), 95)
        left, right, strokes = f["H"]
        ys = [p[1] for s in strokes for p in s]
        self.assertEqual((min(ys), max(ys)), (-12, 9))          # capitals span 21 units
        self.assertEqual(f[" "][2], [])                          # space has no ink

    def test_02_anchor_left_middle(self):
        o = self.out("a.cnc")
        self.run_tool("VISE_1", "--height", "6", "--anchor", "left-middle", "--x", "-40", "--y", "25",
                      "--depth", "0.8", "--step", "0.1", "--bit-angle", "60", "--out", o, "--no-smooth")
        font = et.load_font()
        block, m = et.layout("VISE_1", 6, font)
        placed = et.place(block, m, "left-middle", -40.0, 25.0, 0)
        xs = [p[0] for s in placed for p in s]
        self.assertAlmostEqual(min(xs), -40.0, places=6)        # left ink edge on the anchor
        self.assertAlmostEqual(m["middle"], 3.0)                  # middle of the 6 mm capitals
        cut = [mv for mv in moves(o) if mv[2] < 0]
        self.assertAlmostEqual(min(mv[0] for mv in cut), -40.0, places=3)
        o2 = self.out("a2.cnc")                                   # smoothed curves keep the exact anchor too
        self.run_tool("CoC", "--height", "6", "--anchor", "left-middle", "--x", "10", "--y", "0",
                      "--depth", "0.2", "--bit-angle", "60", "--out", o2)
        cut = [mv for mv in moves(o2) if mv[2] < 0]
        self.assertAlmostEqual(min(mv[0] for mv in cut), 10.0, places=3)

    def test_03_anchor_center_baseline_and_right_top(self):
        font = et.load_font()
        block, m = et.layout("ABC", 10, font)
        c = et.place(block, m, "center-baseline", 50, 20, 0)
        xs = [p[0] for s in c for p in s]; ys = [p[1] for s in c for p in s]
        self.assertAlmostEqual((min(xs) + max(xs)) / 2, 50, places=6)
        self.assertAlmostEqual(min(ys), 20, places=6)             # capitals sit on the baseline
        r = et.place(block, m, "right-top", 0, 0, 0)
        self.assertAlmostEqual(max(p[0] for s in r for p in s), 0, places=6)
        self.assertAlmostEqual(max(p[1] for s in r for p in s), 0, places=6)

    def test_04_depth_passes(self):
        self.assertEqual(et.depth_list(0.8, 0.1), [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8])
        self.assertEqual(et.depth_list(0.5, 0.2), [0.2, 0.4, 0.5])
        self.assertEqual(et.depth_list(0.3, 1.0), [0.3])
        o = self.out("d.cnc")
        self.run_tool("AB", "--height", "5", "--depth", "0.8", "--step", "0.1", "--bit-angle", "60", "--out", o)
        zs = sorted({round(mv[2], 3) for mv in moves(o) if mv[3].startswith("G1") and mv[2] < 0})
        self.assertEqual(zs[0], -0.8)
        self.assertEqual(len([ln for ln in open(o) if ln.startswith("(pass depth")]), 8)

    def test_05_surface_two_points(self):
        z, note = et.surface_fn([(-40.0, 25.0, 0.0), (1.5, 25.0, 0.05)])
        self.assertAlmostEqual(z(-40.0, 10), 0.0)
        self.assertAlmostEqual(z(1.5, 80), 0.05)              # slope only along the probe line
        self.assertAlmostEqual(z(-19.25, 25.0), 0.025)
        o = self.out("s.cnc")
        self.run_tool("VISE_1", "--height", "6", "--anchor", "left-middle", "--x", "-40", "--y", "25",
                      "--depth", "0.8", "--step", "0.1", "--bit-angle", "60",
                      "--surface", "-40,25,0;1.5,25,0.05", "--out", o)
        deep = [mv for mv in moves(o) if mv[3].startswith("G1") and mv[2] < -0.7]
        for x, y, zz, _ in deep:                                  # every deepest point is 0.8 below the surface
            if zz < -0.75:
                self.assertAlmostEqual(zz, z(x, y) - 0.8, places=3)

    def test_06_surface_plane(self):
        pts = [(0, 0, 0.1), (10, 0, 0.3), (0, 10, -0.1), (10, 10, 0.1)]
        z, note = et.surface_fn(pts)
        for x, y, zz in pts:
            self.assertAlmostEqual(z(x, y), zz, places=9)
        with self.assertRaises(et.EngraveError):
            et.surface_fn([(0, 0, 0), (1, 1, 0), (2, 2, 0)])     # collinear

    def test_07_ghost(self):
        o, g = self.out("r.cnc"), self.out("g.cnc")
        self.run_tool("OK", "--height", "6", "--depth", "0.5", "--bit-angle", "90", "--out", o, "--ghost", g,
                      "--ghost-height", "1.0")
        text = open(g).read()
        self.assertIsNone(re.search(r"\bM[345]\b|\bS\d", text))        # no spindle at all
        draw = [mv for mv in moves(g) if mv[3].startswith("G1") and mv[2] < 2]
        self.assertTrue(draw)
        self.assertAlmostEqual(min(mv[2] for mv in draw), 1.0, places=3)
        self.assertIn("S18000 M3", open(o).read())

    def test_08_program_shape(self):
        o = self.out("p.cnc")
        self.run_tool("Te(s)t", "--height", "4", "--depth", "0.2", "--bit-angle", "60", "--out", o)
        lines = open(o, newline="").read().split("\r\n")
        body = [ln for ln in lines if ln and not ln.startswith("(")]
        self.assertEqual(body[:4], ["G21 G90 G17 G94", "G54", "M370", "G53 G0 Z-3."])
        self.assertTrue(body[4].startswith("G0 X"))              # first XY move only after the lift
        self.assertEqual(body[-2:], ["G53 G0 Z-3.", "M30"])
        for ln in lines:
            if ln.startswith("("):
                self.assertEqual(ln.count("("), 1, ln)          # no nested comments
                self.assertTrue(ln.endswith(")"))
        self.assertFalse(any(re.search(r"\bM6\b", ln) for ln in body))
        self.assertTrue(any(ln.startswith("G0 Z0.3") for ln in body))   # rapid to the approach height

    def test_09_rotation(self):
        font = et.load_font()
        block, m = et.layout("IIII", 5, font)
        r = et.place(block, m, "left-baseline", 0, 0, 90)
        xs = [p[0] for s in r for p in s]; ys = [p[1] for s in r for p in s]
        self.assertGreater(max(ys) - min(ys), max(xs) - min(xs))  # the word now runs along +Y

    def test_10_multiline_center(self):
        font = et.load_font()
        block, m = et.layout("WIDE LINE\nI", 5, font, align="center")
        self.assertEqual(m["lines"], 2)
        top = [p for s in block for p in s if p[1] > -1]
        low = [p for s in block for p in s if p[1] < -3]
        cx = lambda pts: (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2
        self.assertAlmostEqual(cx(top), cx(low), places=6)

    def test_11_smoothing_keeps_corners(self):
        sq = [(0, 0), (10, 0), (10, 10)]
        sm = et.smooth(sq)
        self.assertIn((10, 0), [(round(x, 9), round(y, 9)) for x, y in sm])   # 90 deg corner stays
        circ = [(math.cos(a) * 5, math.sin(a) * 5) for a in [i * math.pi / 8 for i in range(17)]]
        sm = et.smooth(circ)
        self.assertTrue(all(abs(math.hypot(x, y) - 5) < 0.06 for x, y in sm))  # rounder than the 16-gon

    def test_12_refusals(self):
        o = self.out("x.cnc")
        p = self.run_tool("Café", "--height", "5", "--depth", "0.2", "--bit-angle", "60", "--out", o, ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("not in the font", p.stderr)
        p = self.run_tool("A", "--height", "5", "--depth", "0.2", "--out", o, ok=False)
        self.assertIn("--bit-angle", p.stderr)
        p = self.run_tool("A", "--height", "5", "--depth", "0.2", "--bit-angle", "60", "--anchor", "middle-left",
                          "--out", o, ok=False)
        self.assertIn("--anchor", p.stderr)
        p = self.run_tool("A", "--height", "5", "--depth", "1.2", "--bit-angle", "90", "--out", o, "--json")
        self.assertIn("letters will close up", p.stdout)        # 2.4 mm groove on 5 mm text: warned


if __name__ == "__main__":
    unittest.main(verbosity=2)
