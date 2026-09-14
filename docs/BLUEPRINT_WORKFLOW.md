# Populating a blank table from a Stern service manual

Workflow used to populate `BKSOR Pro.vpx` (a stock/blank template) from
`BlackKnight_Pro_web.pdf` (Stern's official Service and Operation Manual).
Generalizes to any Stern SPIKE-era manual with the same section layout.

**Only use the reference material for the exact model/variant you're
building.** A manual folder often has files for multiple variants (Pro, LE,
Premium) — using a diagram from the wrong variant will place elements that
don't exist on your table, or miss ones that do. Check the filename/title
page, not just the folder.

## 1. Extract the structured element tables

Stern manuals have a "Light, Switch, and Driver Reference" section with real
tables (not just prose) — typically:
- **3.2 Driver Reference** — every coil/motor, with a real `Name`.
- **3.3 Switch Reference** — every switch, with `Name` and a `Type` column
  (`Rollover`, `Opto`, `Leaf`, `Micro`, `Leaf, Target`, ...) — the `Type`
  column tells you which VPX item type and shape to use (see
  `VPX_FILE_FORMAT_NOTES.md`'s Trigger-shape section).
- **3.4 Light Reference** — every lamp, including RGB fixtures split into
  three rows (`-R`/`-G`/`-B`) that collapse to one VPX `Light`.

Use `pdfplumber` (`page.extract_tables()`), not raw text extraction — the
manual's tables have blank cells for unused ID slots and wrapped multi-line
names, both of which corrupt naive line-by-line text reads. Restrict to the
pages that actually contain the table (the *following* page is often
"Figure X.X.1" with a diagram and no extractable table — including it in
the page range doesn't hurt, `extract_tables()` just returns nothing for it,
but the *first* page of each section, e.g. the Driver Reference's leading
node-board page, mixes in an unrelated node/DIP-switch table full of
multi-line garbage — exclude that one explicitly).

```python
import pdfplumber
pdf = pdfplumber.open(path)
rows = []
for p in [12]:  # the Driver Reference table page, NOT the node-board page before it
    for t in pdf.pages[p - 1].extract_tables():
        for r in t:
            if r and r[0] != 'ID':
                rows.append([(c or '').replace('\n', ' ').strip() for c in r])
```

Filter to rows where `Name` is non-empty (blank rows are unused ID slots
that still take a row in the table).

## 2. Render the layout diagrams, don't guess from memory

Each reference section's *following* page has a top-view diagram
(`Figure X.X.1`) with numbered callouts matching the table's `ID` column.
These are raster images inside the PDF (checked via `page.get_drawings()` —
a handful of vector rects for leader-line boxes, but the mechanical drawing
itself is one embedded raster image), so there's no vector path data to
extract positions from directly — render at high DPI and read them visually
(`PyMuPDF`/`fitz`, `matrix=fitz.Matrix(3,3)` gives good detail).

## 3. Find the playfield's pixel boundary precisely, PER PAGE — don't assume

All three diagrams (driver/switch/light figures) show the same underlying
mechanical line-art, but **do not assume they're pixel-aligned to each
other** — each page's diagram can sit at a meaningfully different offset
within its own render. Measured on one BKSOR manual: the driver page's
playfield spanned x∈[580,1258], the switch page x∈[557,1232] (a ~4% x-offset
— survivable but still worth fixing), and the light page x∈[312,995] — a
completely different offset, off by nearly 270px (~40% of the playfield
width) from the driver page. Using one page's boundary to convert pixel
coordinates measured on a *different* page silently mispositions everything
read from it, and the error is large enough that a light diagram measurement
run through a switch-page boundary is not a minor rounding error — it can
place things in entirely the wrong area of the table. Run the detection
below **independently on every page you take measurements from**, and keep
a separate boundary (and separate conversion) per page — don't share one
"playfield rect" constant across pages just because they're clearly the
same drawing.

A printed border line spans nearly the full width/height of the drawing and
stands out sharply in a per-row/per-column dark-pixel count:

```python
import numpy as np
from PIL import Image
arr = np.array(Image.open(png_path).convert('L'))
dark = arr < 100
# a full-width row search misses it if there's a solid title banner above —
# restrict to the column span already found from a full-height search first
cols = [x for x in range(arr.shape[1]) if dark[:, x].sum() > arr.shape[0] * 0.5]
# left/right playfield edges are the two extreme values in `cols`
rows_in_bounds = dark[:, cols[0]:cols[-1] + 1].sum(axis=1)
# top/bottom playfield edges are rows near 100% of that column span's width
```

A single threshold doesn't always cleanly isolate exactly two column/row
hits — expect some noise (an inner decorative line, a text-guide rule) and
sanity-check candidates against the page's expected width/height (close to
what you got on other pages) rather than blindly taking the extremes.

Getting this boundary precisely per page, then mapping every element's pixel
position through the boundary of the *page it was actually measured on*
(`vpx_x = (px - x0) / (x1 - x0) * table_width`, matched per-axis for y), is
the single biggest accuracy win over an eyeballed
full-page read — a rough by-eye guess at the boundary alone was enough to
compress and offset an entire first population pass noticeably off-model.
Cross-check the derived table span against the target file's own `GameData`
`RGHT`/`BOTM` tags (`get_game_data_property`) — don't assume the stock
1000x2000 default.

For dense clusters, crop+2x-zoom the region (`Image.crop(...).resize(...)`)
before reading pixel coordinates off it — full-page resolution isn't enough
to place closely-spaced elements (e.g. a ring of inserts around a mechanism)
accurately.

## 4. Build the actual items

See `VPX_FILE_FORMAT_NOTES.md` for why: most non-`Light` item types clone
from a real reference table (`VPXFile.import_item`/`import_items`) rather
than being hand-built from scratch, since several BIFF flags are
undocumented small-int enums and guessing wrong risks silent corruption.
Only `Light` has a safe from-scratch builder (`build_light`).

- Drop targets are commonly a **pair of `Wall` items**, not `Target`/
  `HitTarget` objects — check a real reference table's convention before
  assuming.
- Apply the manual's own switch/light `Type` column and ID numbers to both
  naming (`sw<ID>`/`l<ID>`, see `VPX_FILE_FORMAT_NOTES.md`) and shape
  choice (e.g. `Rollover` → `TriggerWireA`, not the `TriggerStar` a cloned
  template may default to).
- RGB lightning-bolt/mask/eye style lights collapse three driver-numbered
  channels into one VPX `Light` — there's no native multi-channel light
  item.
- Cabinet/backbox-only switches and lamps (coin door, DIP switches,
  start/tournament buttons, tilt, shaker motor, ticket hardware) aren't
  playfield objects — don't place them.
- Some driver-listed mechanisms have no native VPX item type at all (e.g. a
  ball-controlling `Magnet` on SPIKE-era Stern tables) — these are
  script-only features; note them rather than fabricating a placeholder
  item.

## 5. Always save to a new output path, then verify

Never overwrite the source blank template or the reference table. After
saving, reload the output file and spot-check: item/type counts,
`GameData` count tags (`SEDT`/`SCOL`/`SIMG`/`SSND`/`SFNT`) match the real
list lengths, a cloned polygon item's (`Wall`/`Trigger`) point count and
`MAPH` physics-material survived, and a light's point count is non-degenerate
(8, from the octagon default). Ultimately, open it in the real VPX editor —
this caught two bugs (stale `GameData` counts, a wrong MAC algorithm) that
every Python-side check missed because this server's own reader doesn't
replicate VPX's own validation rules.
