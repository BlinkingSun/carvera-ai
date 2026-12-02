# Engraving text

Carvera AI engraves text, labels and part numbers with a V-bit, straight from a conversation. No CAM
software is involved: `tools/engrave_text.py` turns the text into single-stroke lettering and writes the
program, a ghost program and a preview.

![LowVice_1 engraved into an aluminium vise base with a 60° V-bit, 6 mm letters, 0.8 mm deep](engraving-photo.jpg)

*"LowVice_1" on a vise, straight from a text conversation: no model, no CAM. 6 mm capitals, 60° V-bit,
the surface probed at both ends (it rose 0.05 mm over 41.5 mm and every pass followed it), a ghost pass
1 mm up, then 8 × 0.1 mm to 0.8 mm at 75 mm/min in 19 minutes. That job used the first, hand-drawn
version of the lettering; the generator now uses the Hershey font below, which looks almost the same and
covers every printable character.*

## Ask your agent

```text
/carvera-ai Engrave "VISE 1" where the tool is now: left edge at the
tool, centred top to bottom, 6 mm tall, 0.8 mm deep in 0.1 mm passes.
The bit in slot 6 is a 60° V-bit. Run a ghost pass 1 mm above first.
```

If you leave anything out, the agent asks before it does anything. It needs:

| Question | Examples |
|---|---|
| Text | `VISE 1`, a part number, two lines |
| Size | the capital height in mm (lowercase is about 2/3 of it) |
| Format | where the text attaches to the tool position (left, center or right; top, middle, baseline or bottom), line alignment, rotation |
| Depth | the final depth and the step per pass (0.1 mm passes in aluminium) |
| Tool | the slot, the bit type and angle (30, 60 or 90° V-bit, or a small end mill), the tip width if it is flat-tipped |
| Speeds | default slow: 150 mm/min, plunge 40 mm/min, 18 000 rpm. "Half speed" means half the feed, not half the rpm |

## What the agent does

1. **Preview, no motion.** It reads the tool position, runs the generator with the anchor there, shows
   you the preview with the grooves at their real width, and checks the extents against your site rules.
2. **Probes the surface.** It lifts to safe Z (the probe is longer than a V-bit), loads the probe,
   probes Z0 at one end of the text and touches the other end without re-zeroing. For a two-dimensional
   block it adds a third point. The readings become `--surface`, so every pass stays the same depth
   below the real surface even on a slightly tilted part.
3. **Stows the probe and reloads the bit.** The tool setter measures the bit against the probe, so Z0
   carries over.
4. **Ghost pass** if you want one: the same strokes 1 mm above the surface with the spindle and vacuum off.
5. **Preflight, then your go.** Vacuum on, run, watch, vacuum off. Then it reminds you that Z0 is now
   the engraved surface.

## The generator

![Preview of "Carvera AI" from the generator: grooves at their real width for a 60° V-bit at 0.6 mm](engraving-preview.png)

```sh
python3 tools/engrave_text.py "VISE 1" --height 6 --anchor left-middle --x 25 --y 40 \
  --depth 0.8 --step 0.1 --bit-angle 60 --tool 6 --feed 150 --plunge 40 \
  --surface "25,40,0;66.5,40,0.05" \
  --out vise.cnc --ghost vise_ghost.cnc --preview vise.png
```

| Option | Meaning |
|---|---|
| `TEXT` | Printable ASCII. A literal `\n` starts a new line. |
| `--height` | Capital height in mm. |
| `--x --y` | The anchor point in work coordinates (default 0, 0). |
| `--anchor` | Which part of the text sits on the anchor: `left`, `center` or `right`, then `top`, `middle`, `baseline` or `bottom`, for example `left-middle`. `middle` is the middle of the capital height. |
| `--align` | Line alignment for several lines (defaults to the anchor's horizontal part). |
| `--line-spacing` | Line pitch as a multiple of the height (default 1.6). |
| `--angle` | Rotation about the anchor, degrees counter-clockwise (90 runs the text along +Y). |
| `--spacing` | Extra space between letters, mm. |
| `--depth --step` | Final depth and depth per pass. The last pass lands exactly on `--depth`. |
| `--bit-angle --tip` | V-bit included angle and flat tip width. |
| `--tool-dia` | Instead of `--bit-angle`: the width of a flat end mill or ball. |
| `--tool` | The slot number, for the header. The program has no tool change. |
| `--feed --plunge --rpm` | Cutting feed, plunge feed (mm/min), spindle speed. |
| `--surface` | Probed heights relative to Z0: `x,y,dz;x,y,dz`. 1 point = constant, 2 = slope along the line, 3 or more = best-fit plane. |
| `--travel-z --approach --clear-z` | Height between strokes (1.5), rapid-down height before each plunge (0.3), start/end height (5). |
| `--ghost --ghost-height --ghost-feed` | Also write the ghost program (default 1 mm up, 250 mm/min). |
| `--preview` | PNG preview (needs matplotlib). |
| `--no-smooth` | Keep the font's straight-segment curves (curves are spline-smoothed by default; corners stay sharp). |
| `--json` | Machine-readable summary: extents, groove width, passes, time, files, warnings. |

The program starts `G21 G90 G17 G94`, `G54`, `M370` (no leveling grid applied twice), lifts to machine
Z −3 before any XY move, descends slowly while the spindle spins up, cuts every stroke at each depth, and
ends at machine Z −3. It refuses characters outside the font, a bad anchor, and a missing bit, and it
warns when the groove is too wide for the text.

## Groove width

A V-bit cuts a groove `tip + 2 × depth × tan(angle / 2)` wide:

| Depth | 30° | 60° | 90° |
|---|---|---|---|
| 0.2 mm | 0.11 mm | 0.23 mm | 0.40 mm |
| 0.5 mm | 0.27 mm | 0.58 mm | 1.00 mm |
| 0.8 mm | 0.43 mm | 0.92 mm | 1.60 mm |

Keep the groove under about 15% of the capital height for crisp letters; the generator warns above 22%.
6 mm text with a 60° bit at 0.8 mm (0.92 mm groove) reads well.

## The font

Hershey Roman Simplex, the classic single-stroke engraving font. It is in `tools/fonts/futural.jhf`,
taken unchanged from [kamalmostafa/hershey-fonts](https://github.com/kamalmostafa/hershey-fonts). The
Hershey Fonts were originally created by Dr. A. V. Hershey while working at the U. S. National Bureau of
Standards. The format of the font data was originally created by James Hurt, Cognition, Inc. The full
notice is in `tools/fonts/HERSHEY-LICENSE.txt`.

## Tests

`python3 tests/test_engrave.py`: font loading, anchors and alignment, rotation, depth passes, surface
compensation, ghost pass, program shape (lift first, no nested comments, no tool change), smoothing and
the refusals. No machine or server needed.
