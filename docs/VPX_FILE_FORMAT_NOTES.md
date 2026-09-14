# VPX file format notes

Everything here was reverse-engineered and verified against real files during
development of this server — mostly against `vpinball/vpinball`'s own C++
source (`src/parts/pintable.cpp`, `src/utils/BiffWriter.cpp`,
`src/parts/light.cpp`, `src/parts/trigger.cpp`, `src/parts/dragpoint.cpp/.h`,
`src/parts/PartGroup.h`, `src/core/vpinball.idl`) and cross-checked
byte-for-byte against real 10.8.1 tables — including a live diff against a
light a user placed by hand in VPX's own editor, which is what surfaced the
`SMTH`/`RADI`/`HGHT` defaults and the PartGroup requirement below. Nothing
here is guessed — where a claim depends on real-file verification, that's
noted.

## GameData caches element counts — you must keep them in sync

`GameData` contains BIFF tags that cache the number of elements in the file:

| Tag | Count of |
|---|---|
| `SEDT` | `GameItem*` streams (all editable objects) |
| `SCOL` | `Collection*` streams |
| `SIMG` | `Image*` streams |
| `SSND` | `Sound*` streams |
| `SFNT` | `Font*` streams |

**VPX trusts these cached numbers instead of scanning the OLE storage for
streams.** If you add/remove items, collections, images, sounds, or fonts
and don't update the matching tag, VPX will only load as many elements as
the stale count says — the rest of the streams are silently ignored, and the
file is flagged as inconsistent/corrupt (though it may still load).

`VPXFile.save()` calls `_sync_game_data_counts()` first, which recomputes
all five tags from the real list lengths. This happens automatically on
every save — you don't need to do anything extra when using `add_light`,
`import_item`, `duplicate_item`, `add_collection`, etc. This was confirmed
by loading `BKSOR Pro.vpx` (stock template, `SEDT=6`), adding 117 items
without this fix, and having Visual Pinball itself report the resulting file
as corrupt (it loaded, but only exposed the original 6 elements).

## The MAC integrity hash

VPX stores a 16-byte MD2 hash in `GameStg/MAC` and re-validates it on load,
warning (not always blocking) if it doesn't match. The naive approach —
hash the full raw bytes of every stream — is **wrong** and will still get
flagged as corrupt even once element counts are fixed.

The real algorithm, read out of `PinTable::SaveToStorage` and `BiffWriter`:

1. Hash the fixed key `b"Visual Pinball"` (14 bytes, `TABLE_KEY` in
   `pintable.cpp`).
2. Hash the 4-byte version int.
3. Hash a **fixed subset** of `TableInfo` stream values, **in this exact
   order**, each as its full raw stream bytes (UTF-16LE, no framing) —
   **skip any that are empty/absent**:
   `TableName, AuthorName, TableVersion, ReleaseDate, AuthorEmail,
   AuthorWebSite, TableBlurb, TableDescription, TableRules`.
   Notably `TableSaveDate` and `TableSaveRev` are **never** hashed (VPX
   passes a NULL hash context when writing them), and `Screenshot` bytes are
   hashed too but only if the entry exists (rare in practice).
4. Hash the `CustomInfoTags` stream (see below).
5. Hash the `GameData` stream.
6. Hash each `Collection*` stream, in order.

**`GameItem*`, `Sound*`, `Image*`, and `Font*` contents are never hashed at
all** — `BiffWriter` is constructed with a null hash context for those
writes. Adding/editing items, sounds, images, or fonts has zero effect on
the MAC; only touching TableInfo, GameData, or a Collection changes it.

### Within a hashed BIFF stream, the record's own SIZE field is excluded

`BiffWriter::WriteRecordSize` only feeds the crypto hash when writing a
*nested skippable* sub-object's size (rare, not used by GameData/Collection
at the level this server touches); everything else funnels through
`WriteBytes`, which always hashes. Net effect for a normal top-level BIFF
record `[SIZE(4)][TAG(4)][DATA]`: **the hash consumes `TAG+DATA`, not the
leading 4-byte SIZE.**

The one exception is the `CODE` (script) record: it hashes `b"CODE"` plus
the raw script text only — both the record's own SIZE and the script's
internal 4-byte length prefix are excluded.

This server's `_hash_biff_stream()` (in `vpx_file.py`) implements exactly
this: walk records via `_iter_biff_raw`, emit `data[start+4:end]` for each
(skipping the leading SIZE), with `CODE` special-cased to `b"CODE" + script`.

### CustomInfoTags

A separate stream under `GameStg` (not `TableInfo`!) holding the *names* of
any custom info fields, BIFF-framed: one `WriteString(FID(CUST), name)` per
custom tag, terminated by a lone `ENDB`. The corresponding *values* live as
their own named streams under `TableInfo`, hashed via the same rule as the
fixed TableInfo keys above. A table with zero custom tags still has this
stream — it's just 8 bytes (`04000000` + `"ENDB"`), contributing 4 hashed
bytes (`"ENDB"`). This server didn't track this stream at all originally
(meaning `save()` never even wrote it) — it's now read in `_load()` and
preserved in `self.custom_info_tags`.

### How this was verified

`_compute_mac()`'s output was checked against the **actual stored MAC** of
two real files (`BKSOR Pro.vpx` and a Beatles VLM2 recreation) by loading
each with zero modifications and re-saving: the resulting MAC matched the
original file's on-disk MAC byte-for-byte in both cases. That's about as
strong a confirmation as is possible without a live VPX install.

## Every item carries a trailing point list — not just polygon shapes

After an item's own flat properties end, real 10.8+ items append a *point
list*: a `DPNT` marker (empty payload) followed by that point's fields
(`VCEN`, `POSZ`, `SMTH`, `SLNG`, `ATEX`, `TEXC`, `LOCK`, `LVIS`), terminated
by `ENDB` — repeated once per point, with one further lone `ENDB` ending the
whole list. Point count varies by item type and is **not always 1 and not
always vestigial**:

| Item type | Point list |
|---|---|
| `Wall`, `Trigger` (custom shape) | N points — this **is** the actual outline/collision polygon |
| `Light` | Points **are the actual rendered insert shape** — see below, this is NOT vestigial |
| `Kicker`, `Bumper`, `Gate`, `Spinner`, `Flipper` | Usually 1 point, value unrelated to the item's own center — genuinely vestigial for these types (their real position/shape comes from flat tags: `VCEN`, or `VPOS`/`VSIZ`/`ROTZ` for `Target`) |
| `Target` | No point list at all |

**Corruption trap this caused:** the byte-surgery helpers used for every
edit (`_set_tag_value`, `_delete_tag`, via `_iter_biff_raw`) originally
stopped at the *first* `ENDB` seen — which for any item with a point list is
that first point's terminator, not the item's own. Every existing edit
(rename, `set_item_visible`, `duplicate_item`, bulk property changes...)
silently truncated the point list off any item it touched. Fixed by making
`_iter_biff_raw` walk to the true end of the stream and having
`_set_tag_value` insert missing tags before the first `ENDB` without
stopping there. See `_split_points`/`_build_point_tail` for the
parse/rebuild helpers, and `translate_item`/`_clone_item_data` for how
repositioning an item now correctly moves both a flat position tag *and*
every point.

## Light shape: always custom, and it's not decorative

`Light::m_d.m_shape` only has two values, `ShapeCircle` and `ShapeCustom` —
and **every modern (10.8+) light is `ShapeCustom`** (set unconditionally in
`Light::Load`). The `SHAP` BIFF tag is a **legacy VP9-migration flag only**:
its mere *presence* in an old file (regardless of payload) sets a local
`roundLight` bool which, after loading, calls `InitShape()` to convert the
light into the modern custom-point representation. Writing a `SHAP` tag on
a light you create yourself does nothing useful on a modern file — real
lights never have one (confirmed: neither Beatles' nor BKSOR's lights carry
a `SHAP` tag).

**Pitfall that cost real debugging time: there is no `ENDB` between the flat
properties and the first `DPNT`.** The flat property list transitions
*directly* into `DPNT` — the item's only `ENDB` before the final one is the
first point's own terminator. `BiffReader::AsObject` (the generic reader
every item type uses) stops at the very first `ENDB` it encounters, full
stop — it has no concept of "this ENDB belongs to a nested point, keep
going." Writing an extra `ENDB` right after `NAME` (as this server's
`build_light()` originally did, believing it terminated "the flat section")
silently truncates the read: the item parses fine, keeps its flat
properties, but VPX never sees any of the following `DPNT` bytes, so
`m_vdpoint` ends up empty. Symptoms were exactly consistent with that and
nothing else: the falloff-radius reference circle in `RenderOutline` still
drew fine (it reads `RADI` directly, independent of points), the item
remained selectable via marquee-select (hit-testing evidently falls back to
some other region when there's no polygon), but the fill and the actual
point-based outline/drag-handles never appeared — confirmed by comparing
byte-for-byte against a light a user placed by hand in VPX's own editor.
Every other per-item builder in this file (and any new one) must follow the
same rule: flat properties → first `DPNT` directly, no `ENDB` in between;
`_build_point_tail()` already appends the correct single final `ENDB` after
the last point and nothing needs to precede it.

This means **a light's point list is its actual rendered shape**, used for
both the editor polygon (`Sur::Polygon`) and to derive the fill/outline seen
in-game — not inert legacy data. A light with too few points (or all points
coincident) renders as a broken/invisible shape. When a real light's shape
is touched for the first time in the editor with no existing points,
VPX itself (`Light::InitShape()`) generates an **8-point octagon** centered
on the light, radius = the light's own falloff (`RADI`), with every point's
`SMTH` (smooth) flag set **true** — `DragPoint::Init(this, xx, yy, 0.f,
true)`. `SMTH=true` makes `GetRgVertex()` interpolate the 8 points as a
Catmull-Rom curve (a near-perfect circle) instead of a sharp-edged octagon —
easy to miss reading the shape-generation code, since the smooth flag is a
positional constructor argument, not a named field. `RADI` (falloff)
defaults to **50.0**, not some other pinboard-lore assumption — confirmed
straight from `Light::Load`'s defaults (`m_d.m_falloff = 50.f;`), and
`HGHT` defaults to **0.0**. `build_light()`/`_octagon_points()` now
replicate the falloff, height, and smooth-point defaults exactly.

## Named layers need a backing PartGroup item, not just a LANR string

A layer name (the `LANR` string every item can carry) is what most vpx-mcp
tooling manipulates, but as of 10.8+ a layer *also* has its own GameItem —
type 24, `PartGroup` (`src/parts/PartGroup.h`) — of the same name, holding
per-layer state (`PMSK`: player-mode visibility mask, defaulting to
`PMVM_ALL`; `SPRF`: space reference). It's a pure organizational object —
`STANDARD_EDITABLE_DECLARES_NO_RENDERABLE_NO_HITABLE` — never rendered or
clickable itself, and structurally simple: no point list, just
`NAME, VCEN, TMON, TMIN, PMSK, SPRF, LOCK, LVIS, ENDB`.

**Every layer name actually referenced by an item's `LANR` should have a
matching `PartGroup`.** A stock table's own default layers each have one
(confirmed on `BKSOR Pro.vpx`'s numeric legacy layers `"1"`..`"8"`). This
server originally had no support for creating these at all — a population
pass that invented new layer names (`Lights`, `Switches`, ...) left every
item on an *unregistered* layer. Use `VPXFile.ensure_part_group(name)`
(idempotent — checks for an existing one first) for every distinct layer
name you assign items to; `build_part_group()` is the from-scratch encoder,
matching the exact structure above. `list_part_groups()` lists the
currently-registered ones so you can spot layers referenced without one.

## Trigger shape (`SHAP`) is a real, load-bearing enum — unlike Light's

Don't confuse this with Light's `SHAP` above — for `Trigger` it's a genuine
persisted property (`TriggerShape` in `vpinball.idl`), read directly into
`m_d.m_shape` and used to pick the rendered mesh:

| Value | Enum | Looks like |
|---|---|---|
| 0 | `TriggerNone` | invisible/disabled |
| 1 | `TriggerWireA` | thin wire loop — real rollover-lane switches |
| 2 | `TriggerStar` | star-shaped rubber post switch |
| 3 | `TriggerWireB` | wire loop, alternate |
| 4 | `TriggerButton` | round button/post |
| 5 | `TriggerWireC` | wire loop, alternate |
| 6 | `TriggerWireD` | wire loop, alternate |

The manual's own Switch Reference "Type" column tells you which to use:
switches typed **"Rollover"** (outlanes, return lanes, top lanes, orbits,
shooter lanes) are real wire-loop switches and should get `TriggerWireA`
(or B/C/D), not the `TriggerStar` a cloned template may carry by default.
"Opto"/"Leaf"/"Micro" types are sensors, not wire rollovers — leave their
shape alone (they're typically invisible anyway).

## Colors are Windows COLORREF — red in the low byte, not the high byte

`COLR`/`COL2` and other color tags store a packed 32-bit value as a Windows
`COLORREF`: red in the lowest byte, green in the middle, blue in the
highest (`0x00BBGGRR`) — the **reverse** of conventional `0xRRGGBB` hex
notation. Writing `0xFF0000` intending "red" actually produces **blue**.
This bit us for real: a light meant to be red was set to `0xFF0000`, and
because a light's editor fill blends `COLR` and `COL2` as a raw integer sum
divided by two (`Light::UIRenderPass1`: `((color & 0xFEFEFE) + (color2 &
0xFEFEFE)) / 2`, not a per-channel blend), the actual blue value averaged
against a white `COL2` rendered as **purple**, not the intended pinkish-red.

Always build color values through `vpx_file.rgb(r, g, b)` (packs correctly)
or `vpx_file.light_color(name)` (looks up a Stern manual "Light Color"
column value — `White`, `Red`, `LED`, `RGB`, extend `LIGHT_COLOR_BY_NAME` as
new manuals introduce more) rather than a hand-written hex literal. This
server's own `_payload_to_str()` display function already decodes colors
correctly (low byte = R) — it's only literals written *into* a color tag
that are at risk of getting the byte order backwards.

## Item position tags, per type (`vpx_file._ITEM_POSITION_TAG`)

Confirmed by direct inspection, not assumed:

| Item type | Flat position tag |
|---|---|
| `Light`, `Kicker`, `Bumper`, `Gate`, `Spinner`, `Flipper` | `VCEN` (2 floats) |
| `Trigger` | `VCEN` — authoritative for round/star/wire shapes; a custom-polygon trigger's *real* outline is in its points instead (both get translated together by `translate_item`) |
| `Target` | `VPOS` (3 floats — x, y, z) |
| `Wall` | none — position lives entirely in the point-list polygon |

## Naming convention (community/Stern-manual style)

Real recreations (e.g. a Beatles VLM2 table inspected during this work) name
switch-numbered elements `sw<N>` and light-numbered elements `l<N>`, where
`N` is literally the switch/lamp number from the machine's own wiring
reference — **even when the VPX item type isn't literally a "switch"**
(a VUK `Kicker` with a switch ID is still `sw<N>`; a `Bumper`, `Spinner`, or
standup `Target` with a switch ID follows the same rule). A drop-target
wall pair reuses one switch number with an `a` suffix on the second member
(`sw29`/`sw29a`). Only driver-only mechanisms with **no** switch ID at all
(gates, the trough kicker itself, plunger, unsensed shields) fall back to a
plain descriptive name — matching Beatles' own `Gate1`/`Gate2` (not
`sw`-prefixed) alongside `sw15..sw20` kickers that *do* have switch IDs.
RGB lights collapse three driver channels into one physical `Light` object
(VPX doesn't model separate R/G/B item instances) — take the lowest of the
three light IDs as the name.
