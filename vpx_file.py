"""
VPX file reader/writer.
Handles OLE compound document structure and BIFF item data.
"""
import struct
import io
import os
import re
import math
import pythoncom
import win32crypt
import win32cryptcon
from win32com import storagecon
import olefile

from biff_io import BIFF_reader, BIFF_writer

# Item type constants
ITEM_WALL        = 0
ITEM_FLIPPER     = 1
ITEM_TIMER       = 2
ITEM_PLUNGER     = 3
ITEM_TEXT        = 4
ITEM_BUMPER      = 5
ITEM_TRIGGER     = 6
ITEM_LIGHT       = 7
ITEM_KICKER      = 8
ITEM_GATE        = 10
ITEM_SPINNER     = 11
ITEM_RAMP        = 12
ITEM_TABLE       = 13
ITEM_LIGHTCENTER = 14
ITEM_DRAGPOINT   = 15
ITEM_COLLECTION  = 16
ITEM_DISPREEL    = 17
ITEM_LIGHTSEQ    = 18
ITEM_PRIMITIVE   = 19
ITEM_FLASHER     = 20
ITEM_RUBBER      = 21
ITEM_TARGET      = 22
ITEM_PART_GROUP  = 24

ITEM_TYPE_NAMES = {
    ITEM_WALL: 'Wall', ITEM_FLIPPER: 'Flipper', ITEM_TIMER: 'Timer',
    ITEM_PLUNGER: 'Plunger', ITEM_TEXT: 'Text', ITEM_BUMPER: 'Bumper',
    ITEM_TRIGGER: 'Trigger', ITEM_LIGHT: 'Light', ITEM_KICKER: 'Kicker',
    ITEM_GATE: 'Gate', ITEM_SPINNER: 'Spinner', ITEM_RAMP: 'Ramp',
    ITEM_TABLE: 'Table', ITEM_LIGHTCENTER: 'LightCenter',
    ITEM_DRAGPOINT: 'DragPoint', ITEM_COLLECTION: 'Collection',
    ITEM_DISPREEL: 'DispReel', ITEM_LIGHTSEQ: 'LightSeq',
    ITEM_PRIMITIVE: 'Primitive', ITEM_FLASHER: 'Flasher',
    ITEM_RUBBER: 'Rubber', ITEM_TARGET: 'Target',
    ITEM_PART_GROUP: 'PartGroup',
}

# Flat BIFF tag holding an item's on-table center position, per item type.
# Confirmed by inspecting real 10.8.1 items (The Beatles-Kiki VLM2 reference).
# Wall/Trigger are deliberately absent — their position lives entirely in
# their point list (see _split_points), not a flat tag. Types not listed here
# either have no meaningful single position (e.g. Ramp) or haven't been
# confirmed yet — translate_item leaves their flat properties untouched
# rather than guess.
_ITEM_POSITION_TAG = {
    ITEM_LIGHT: 'VCEN',
    ITEM_KICKER: 'VCEN',
    ITEM_BUMPER: 'VCEN',
    ITEM_GATE: 'VCEN',
    ITEM_SPINNER: 'VCEN',
    ITEM_FLIPPER: 'VCEN',
    ITEM_TRIGGER: 'VCEN',  # authoritative for round/star shapes; a custom-shape
                            # (polygon) trigger's real outline lives in its point
                            # list instead, which translate_item_data also shifts.
    ITEM_TARGET: 'VPOS',
}

# Trigger 'SHAP' tag values (src/core/vpinball.idl TriggerShape enum).
# Unlike Light's SHAP (a legacy migration-only flag), this one is a real,
# actively-used persisted enum controlling the trigger's rendered shape.
TRIGGER_SHAPE_NONE = 0
TRIGGER_SHAPE_WIRE_A = 1
TRIGGER_SHAPE_STAR = 2
TRIGGER_SHAPE_WIRE_B = 3
TRIGGER_SHAPE_BUTTON = 4
TRIGGER_SHAPE_WIRE_C = 5
TRIGGER_SHAPE_WIRE_D = 6

# Tags that store wide strings (utf-16-le) per item type
WIDE_STRING_TAGS = {'NAME'}

# Tags that are sub-streams (skip raw bytes)
SUBSTREAM_TAGS = {'JPEG', 'DPNT', 'PNTS'}


def _read_biff_tags(data):
    """Return list of (tag, raw_bytes) for all BIFF records in data.

    CODE is a special case: SIZE=4 (no data in record), but a u32 length + script bytes
    follow immediately after the record header outside the normal SIZE boundary.
    We include the script in the payload so callers see it transparently.
    """
    records = []
    pos = 0
    while pos + 8 <= len(data):
        size = struct.unpack_from('<I', data, pos)[0]
        if size < 4 or pos + 4 + size > len(data):
            break
        tag = data[pos+4:pos+8].decode('latin_1', errors='replace')
        if tag == 'CODE' and size == 4:
            # Special format: u32 script_len + script_bytes follow after the record
            extra_pos = pos + 8  # right after the 4-byte SIZE + 4-byte TAG
            if extra_pos + 4 <= len(data):
                script_len = struct.unpack_from('<I', data, extra_pos)[0]
                payload = data[extra_pos:extra_pos + 4 + script_len]
                pos = extra_pos + 4 + script_len
            else:
                payload = b''
                pos += 8
        else:
            payload = data[pos+8:pos+4+size]
            pos += 4 + size
        records.append((tag, payload))
        if tag == 'ENDB':
            break
    return records


def _get_tag_value(data, target_tag):
    """Get first occurrence of a tag's payload bytes from BIFF data."""
    for tag, payload in _read_biff_tags(data):
        if tag == target_tag:
            return payload
    return None


def _iter_biff_raw(data):
    """Yield (tag, record_start, record_end) for each BIFF record.
    record_start/end are byte offsets into data for the full on-disk record
    (including SIZE+TAG+DATA), handling the CODE special case.

    Does NOT stop at the first 'ENDB' — in on-disk item streams, 'ENDB' also
    terminates each point in a trailing drag-point list (see _split_points),
    so a real item stream can contain several 'ENDB' records before its
    actual end. Callers that want only the flat, pre-point-list properties
    should use _read_biff_tags (which does stop at the first 'ENDB').
    """
    pos = 0
    while pos + 8 <= len(data):
        size = struct.unpack_from('<I', data, pos)[0]
        if size < 4:
            break
        tag = data[pos+4:pos+8].decode('latin_1', errors='replace')
        if tag == 'CODE' and size == 4:
            # Special: extra u32 + script follow the record header
            extra = pos + 8
            if extra + 4 <= len(data):
                script_len = struct.unpack_from('<I', data, extra)[0]
                record_end = extra + 4 + script_len
            else:
                record_end = pos + 8
            yield tag, pos, record_end
            pos = record_end
        else:
            record_end = pos + 4 + size
            if record_end > len(data):
                break
            yield tag, pos, record_end
            pos = record_end


def _write_tag(tag, payload):
    """Serialize a tag + payload in the correct on-disk format."""
    if tag == 'CODE':
        # Special: SIZE=4, TAG, then payload (which is u32_len + script_bytes)
        return struct.pack('<I', 4) + b'CODE' + payload
    else:
        size = 4 + len(payload)
        return struct.pack('<I', size) + tag.encode('latin_1') + payload


def _set_tag_value(data, target_tag, new_payload):
    """Replace or append a tag's payload in BIFF data. Returns new bytes.

    Only the flat (pre-point-list) section is searched for an existing
    occurrence of target_tag, and a missing tag is inserted right before the
    first 'ENDB' (which ends that flat section). Everything from that point
    onward — including a trailing drag-point list, which itself contains
    further 'ENDB' records — is copied through byte-for-byte, never dropped.
    """
    out = io.BytesIO()
    found = False
    inserted = False
    for tag, start, end in _iter_biff_raw(data):
        if tag == target_tag and not found:
            out.write(_write_tag(target_tag, new_payload))
            found = True
            continue
        if tag == 'ENDB' and not found and not inserted:
            out.write(_write_tag(target_tag, new_payload))
            inserted = True
            found = True
        out.write(data[start:end])
    if not found:
        # No ENDB found either — append
        out.write(_write_tag(target_tag, new_payload))
    return out.getvalue()


def _delete_tag(data, target_tag):
    """Remove all occurrences of a tag from BIFF data."""
    out = io.BytesIO()
    for tag, start, end in _iter_biff_raw(data):
        if tag != target_tag:
            out.write(data[start:end])
    return out.getvalue()


# ── Point lists ──────────────────────────────────────────────────────────────
#
# Every item in a 10.8.1 file (not just polygon shapes) ends with a trailing
# "point list" after its own flat properties: a Light/Kicker/Bumper/Gate/
# Spinner carries exactly one (vestigial) point, a Wall/Trigger carries N
# points forming its outline, and a Target has none (it uses VPOS/VSIZ/ROTZ
# instead). Each point is its own mini-record: a 'DPNT' marker (empty
# payload), then 'VCEN' (x,y floats) plus 'POSZ'/'SMTH'/'SLNG'/'ATEX'/'TEXC'/
# 'LOCK'/'LVIS' (opaque per-point flags — copied verbatim from a template
# rather than re-encoded, since several of them are undocumented small-int
# enums, not simple booleans), terminated by 'ENDB'. The whole tail ends with
# one further lone 'ENDB'.

_POINT_FIELD_TAGS = ('POSZ', 'SMTH', 'SLNG', 'ATEX', 'TEXC', 'LOCK', 'LVIS')

# Safe default per-point field bytes. SMTH defaults True to match VPX's own
# Light::InitShape() (src/parts/light.cpp), which is what a real octagon
# default light shape uses (DragPoint::Init(..., smooth=true)) — confirmed
# against a real user-placed light's saved bytes, which had SMTH=1 on every
# point (a straight, non-smooth octagon still renders, but doesn't match
# what VPX itself generates). The rest are captured from a real Light item's
# vestigial single point in a VPX 10.8.1 table (Beatles VLM2 reference).
_DEFAULT_POINT_FIELDS = {
    'POSZ': struct.pack('<I', 0),
    'SMTH': struct.pack('<I', 1),
    'SLNG': struct.pack('<I', 0),
    'ATEX': struct.pack('<I', 1),
    'TEXC': struct.pack('<I', 0),
    'LOCK': struct.pack('<I', 0),
    'LVIS': struct.pack('<I', 1),
}


def _split_points(biff):
    """Split raw item BIFF (post type-header) into (flat_tail, points).

    flat_tail: bytes of every record up to (not including) the first 'DPNT'.
    points: list of dicts {tag: raw_payload_bytes} for VCEN + _POINT_FIELD_TAGS,
            one per point, in order. Empty if the item has no point list
            (e.g. a Target).
    """
    records = list(_iter_biff_raw(biff))
    first_dpnt = next((i for i, (t, s, e) in enumerate(records) if t == 'DPNT'), None)
    if first_dpnt is None:
        return biff, []

    flat_end = records[first_dpnt][1]
    flat_tail = biff[:flat_end]

    points = []
    current = None
    for tag, start, end in records[first_dpnt:]:
        if tag == 'DPNT':
            current = {}
        elif tag == 'ENDB':
            if current is not None:
                points.append(current)
                current = None
            # else: the final lone ENDB terminating the whole point list.
        elif current is not None:
            current[tag] = biff[start + 8:end]  # payload only, tag/size stripped
    return flat_tail, points


def _build_point_tail(points):
    """Serialize a points list (as produced by _split_points) back to bytes."""
    w = BIFF_writer()
    for point in points:
        w.write_tagged_data('DPNT', b'')
        if 'VCEN' in point:
            w.write_tagged_data('VCEN', point['VCEN'])
        for tag in _POINT_FIELD_TAGS:
            payload = point.get(tag, _DEFAULT_POINT_FIELDS[tag])
            w.write_tagged_data(tag, payload)
        w.write_tagged_data('ENDB', b'')
    w.write_tagged_data('ENDB', b'')
    return w.data.getvalue()


def _make_point(x, y, template=None):
    """Build a single point dict at (x, y), copying flag fields from a
    template point if given, else falling back to _DEFAULT_POINT_FIELDS."""
    point = {'VCEN': struct.pack('<ff', x, y)}
    for tag in _POINT_FIELD_TAGS:
        point[tag] = (template or {}).get(tag, _DEFAULT_POINT_FIELDS[tag])
    return point


def _octagon_points(x, y, radius, template=None):
    """8 points around (x, y) at the given radius — mirrors VPX's own
    Light::InitShape(), which is what the real editor does the first time a
    light's custom shape is populated. A Light in 10.8+ is ALWAYS
    ShapeCustom (the SHAP tag is a legacy VP9-migration-only flag, ignored
    on modern files) — its rendered shape comes entirely from this point
    list, so a light with too few/degenerate points renders as an invisible
    or broken shape rather than falling back to a plain circle.
    """
    points = []
    for i in range(8, 0, -1):
        angle = (2.0 * math.pi / 8.0) * i
        px = x + math.sin(angle) * radius
        py = y - math.cos(angle) * radius
        points.append(_make_point(px, py, template))
    return points


def _polygon_points(x, y, local_pts, angle=0.0, template=None):
    """Place a local-space polygon (a list of (lx, ly) tuples, defined with
    +ly pointing outward/away from the anchor at the origin) at (x, y),
    rotated by `angle` radians. Shared by the named-shape helpers below —
    all a "shape family" needs to define is its local outline; rotation and
    placement are handled once here.
    """
    points = []
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    for lx, ly in local_pts:
        px = x + lx * cos_a - ly * sin_a
        py = y + lx * sin_a + ly * cos_a
        points.append(_make_point(px, py, template))
    return points


# Local-space outlines (unit-scaled, pointing in +Y / "outward") for the
# non-round insert shapes recognizable playfield features commonly use.
# Not traced from real artwork — distinct, recognizable silhouettes per
# family rather than exact glyphs (e.g. real letter inserts).
_BOLT_LOCAL = [
    (-0.5, 0.0), (0.5, 0.0), (0.15, 1.15), (1.0, 1.15),
    (-0.35, 3.3), (0.05, 1.85), (-0.8, 1.85),
]
_ARROW_LOCAL = [(0.0, -1.0), (0.9, 1.2), (0.0, 0.55), (-0.9, 1.2)]
_DIAMOND_LOCAL = [(0.0, -1.0), (1.0, 0.0), (0.0, 1.0), (-1.0, 0.0)]


def bolt_points(x, y, angle=0.0, scale=10.0, template=None):
    """A lightning-bolt zigzag anchored at (x, y), pointing in `angle`
    direction (radians, 0 = +Y / "up" in table space before rotation)."""
    return _polygon_points(x, y, [(lx * scale, ly * scale) for lx, ly in _BOLT_LOCAL], angle, template)


def arrow_points(x, y, angle=0.0, scale=20.0, template=None):
    """A simple triangular arrow centered at (x, y), pointing in `angle`
    direction (radians, 0 = +Y before rotation)."""
    return _polygon_points(x, y, [(lx * scale, ly * scale) for lx, ly in _ARROW_LOCAL], angle, template)


def diamond_points(x, y, angle=0.0, scale=30.0, template=None):
    """A 4-point diamond centered at (x, y) — a simple, distinct-from-circle
    placeholder shape (not a real letter glyph)."""
    return _polygon_points(x, y, [(lx * scale, ly * scale) for lx, ly in _DIAMOND_LOCAL], angle, template)


def rgb(r, g, b):
    """Pack (r, g, b) byte values (0-255 each) into VPX's on-disk color
    encoding — a Windows COLORREF: red in the LOW byte, blue in the HIGH
    byte. This is the reverse of conventional '0xRRGGBB' hex notation —
    writing a literal like 0xFF0000 intending "red" actually produces blue
    on a real VPX color tag (COLR/COL2/etc). Always build colors through
    this helper (or light_color()) rather than a hand-written hex literal;
    getting this backwards is an easy, silent mistake — confirmed by a real
    case where an intended red light rendered purple (blended with a white
    COL2) because of exactly this byte-order confusion. Verified against a
    real user-placed light's saved COLR bytes.
    """
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)


# Stern service-manual "Light Color" column values -> a placeholder VPX
# color. Real hardware colors are named consistently across manuals (this
# set drawn from a SPIKE-era Pro manual; expect to extend it — Yellow,
# Blue, Green, Amber, Orange, Purple show up on other tables). 'RGB' is a
# programmable fixture with no fixed real color — white here is a neutral
# placeholder since its actual color is driven by script at runtime, not by
# this default. Match case-insensitively; fall back to white for anything
# unrecognized rather than guessing.
LIGHT_COLOR_BY_NAME = {
    'white': rgb(255, 255, 255),
    'red': rgb(255, 0, 0),
    'led': rgb(255, 255, 255),
    'rgb': rgb(255, 255, 255),
}


def light_color(name, default=0xFFFFFF):
    """Look up a Stern manual 'Light Color' column value (case-insensitive).
    Falls back to `default` for blank/unrecognized values rather than
    guessing at a color that isn't documented anywhere."""
    return LIGHT_COLOR_BY_NAME.get((name or '').strip().lower(), default)


# ── Item-level clone/translate helpers ────────────────────────────────────────
# Pure functions operating on raw item bytes (4-byte type header + BIFF),
# so they work uniformly whether the source item comes from self.items or
# from another, separately-opened VPXFile (see VPXFile.import_item/import_items).

def _rename_item_data(data, new_name):
    type_bytes = data[:4]
    encoded = new_name.encode('utf-16-le')
    payload = struct.pack('<I', len(encoded)) + encoded
    return type_bytes + _set_tag_value(data[4:], 'NAME', payload)


def _relayer_item_data(data, layer_name):
    type_bytes = data[:4]
    encoded = layer_name.encode('latin_1', errors='replace')
    payload = struct.pack('<I', len(encoded)) + encoded
    return type_bytes + _set_tag_value(data[4:], 'LANR', payload)


def _translate_item_data(data, dx, dy):
    """Return item bytes shifted by (dx, dy).

    Shifts the item's flat position tag (VCEN/VPOS, per _ITEM_POSITION_TAG)
    when it has one, AND every point in its trailing point list (a Wall's or
    Trigger's actual shape lives entirely in those points, not a flat tag).
    """
    if dx == 0.0 and dy == 0.0:
        return data
    item_type = struct.unpack_from('<I', data, 0)[0]
    type_bytes = data[:4]
    biff = data[4:]

    pos_tag = _ITEM_POSITION_TAG.get(item_type)
    if pos_tag:
        payload = _get_tag_value(biff, pos_tag)
        if payload and pos_tag in _VEC3_TAGS and len(payload) >= 12:
            x, y, z = struct.unpack_from('<fff', payload)
            biff = _set_tag_value(biff, pos_tag, struct.pack('<fff', x + dx, y + dy, z))
        elif payload and len(payload) >= 8:
            x, y = struct.unpack_from('<ff', payload)
            biff = _set_tag_value(biff, pos_tag, struct.pack('<ff', x + dx, y + dy))

    flat_tail, points = _split_points(biff)
    if points:
        for point in points:
            vcen = point.get('VCEN')
            if vcen and len(vcen) >= 8:
                x, y = struct.unpack_from('<ff', vcen)
                point['VCEN'] = struct.pack('<ff', x + dx, y + dy)
        biff = flat_tail + _build_point_tail(points)

    return type_bytes + biff


def _clone_item_data(data, new_name=None, dx=0.0, dy=0.0, layer=None):
    """Return a copy of item bytes with an optional rename/translate/relayer applied."""
    if new_name is not None:
        data = _rename_item_data(data, new_name)
    if dx or dy:
        data = _translate_item_data(data, dx, dy)
    if layer is not None:
        data = _relayer_item_data(data, layer)
    return data


_COLOR_TAGS = {'COLR', 'COL2', 'BCLR', 'CLRB', 'CLRF'}
_VEC2_TAGS  = {'VCEN', 'VER1', 'VER2'}
_VEC3_TAGS  = {'VPOS', 'VSIZ', 'RTV0', 'RTV3', 'RTV6'}


def _payload_to_str(tag, payload):
    """Best-effort decode of a payload for display."""
    if tag == 'NAME':
        try:
            count = struct.unpack_from('<I', payload)[0]
            return payload[4:4+count].decode('utf-16-le', errors='replace')
        except Exception:
            pass
    if tag == 'CODE':
        count = struct.unpack_from('<I', payload)[0] if len(payload) >= 4 else 0
        return f'<script {count} chars>'
    if len(payload) == 0:
        return '(empty)'
    if tag in _COLOR_TAGS and len(payload) >= 4:
        u32 = struct.unpack_from('<I', payload)[0]
        r = u32 & 0xFF
        g = (u32 >> 8) & 0xFF
        b = (u32 >> 16) & 0xFF
        return f'RGB({r},{g},{b}) #{u32:06X}'
    if tag in _VEC2_TAGS and len(payload) >= 8:
        x, y = struct.unpack_from('<ff', payload)
        return f'({x:.3f}, {y:.3f})'
    if tag in _VEC3_TAGS and len(payload) >= 12:
        x, y, z = struct.unpack_from('<fff', payload)
        return f'({x:.3f}, {y:.3f}, {z:.3f})'
    if len(payload) == 4:
        u32 = struct.unpack_from('<I', payload)[0]
        f32 = struct.unpack_from('<f', payload)[0]
        if u32 == 0xFFFFFFFF:
            return 'True'
        if u32 == 0x00000000:
            return 'False (or 0)'
        if -1e6 < f32 < 1e6 and f32 == f32:  # finite float check
            return f'{f32:.4f} (u32={u32})'
        return f'u32={u32}'
    if len(payload) >= 4:
        count = struct.unpack_from('<I', payload)[0]
        if 0 < count <= len(payload) - 4:
            try:
                s = payload[4:4+count].decode('latin_1')
                if all(32 <= ord(c) < 127 or c in '\r\n\t' for c in s):
                    return repr(s[:200])
            except Exception:
                pass
    return payload[:32].hex() + ('...' if len(payload) > 32 else '')


# ── Light builder ────────────────────────────────────────────────────────────

def build_light(name, x=0.0, y=0.0, state=0, timer_enabled=False,
                timer_interval=100, blink_pattern='10', blink_interval=125,
                intensity=1.0, fade_speed_up=0.2, fade_speed_down=0.2,
                color=None, color2=None, is_bulb=False,
                surface='', image='', image_on='', bulb_size=20.0,
                layer='', falloff_radius=50.0, shape_points=None):
    # Defaults built via rgb() rather than a hand-written hex literal — VPX
    # colors are Windows COLORREF (R in the low byte), the reverse of
    # conventional '0xRRGGBB' notation. See rgb()'s docstring.
    if color is None:
        color = rgb(255, 255, 0)   # yellow
    if color2 is None:
        color2 = rgb(255, 255, 255)  # white
    w = BIFF_writer()
    # Center position as vec2
    w.new_tag('VCEN')
    w.write_float(x)
    w.write_float(y)
    w.end_tag()
    # HGHT=0, falloff_radius=50 match VPX's own Light::Load defaults
    # (m_height implicitly 0, m_falloff = 50.f) — confirmed against a real
    # user-placed light's saved bytes.
    w.write_tagged_float('HGHT', 0.0)
    w.write_tagged_float('RADI', falloff_radius)  # falloff
    w.write_tagged_float('FAPO', 2.0)          # falloff power
    w.write_tagged_bool('TMON', timer_enabled)
    w.write_tagged_u32('TMIN', timer_interval)
    w.new_tag('COLR')
    w.write_u32(color)
    w.end_tag()
    w.new_tag('COL2')
    w.write_u32(color2)
    w.end_tag()
    w.write_tagged_u32('STAT', state)
    w.write_tagged_string('IMG1', image)
    w.write_tagged_string('IMG2', image_on)
    w.write_tagged_float('FASP', fade_speed_up)
    w.write_tagged_float('FASD', fade_speed_down)
    w.write_tagged_string('BPAT', blink_pattern)
    w.write_tagged_u32('BINT', blink_interval)
    w.write_tagged_float('BWTH', intensity)
    w.write_tagged_float('TRMS', 0.0)
    w.write_tagged_bool('BULT', is_bulb)
    w.write_tagged_bool('SHBM', is_bulb)
    w.write_tagged_bool('STBM', False)
    w.write_tagged_bool('SHRB', False)
    w.write_tagged_float('BMSC', bulb_size)
    w.write_tagged_float('BMVA', 0.0)
    w.write_tagged_float('BHHI', 0.0)
    w.write_tagged_u32('SHDW', 0)
    w.write_tagged_u32('FADE', 0)
    w.write_tagged_bool('VSBL', True)
    w.write_tagged_bool('BGLS', False)
    w.write_tagged_float('LIDB', 0.0)
    w.write_tagged_string('SURF', surface)
    # Layer assignment (modern VPX)
    if layer:
        w.write_tagged_string('LANR', layer)
        w.write_tagged_u32('LAYR', 0)
    w.write_tagged_bool('LOCK', False)
    w.write_tagged_bool('LVIS', True)
    w.write_tagged_wide_string('NAME', name)
    # No ENDB here — the flat property list transitions DIRECTLY into the
    # first DPNT record; VPX's BiffReader::AsObject stops at the FIRST ENDB
    # it sees for the whole item, so an ENDB here (rather than only the one
    # _build_point_tail appends after the last point) would terminate the
    # item before it ever reads the point list, leaving m_vdpoint empty —
    # this was a real bug here that produced exactly that symptom (falloff
    # circle draws fine since it doesn't depend on points, but the shape
    # polygon and drag-point handles never appeared, though the item was
    # still hit-testable via some other fallback region). A Light is always
    # ShapeCustom in 10.8+ (SHAP is a legacy VP9-migration flag only — see
    # docs/VPX_FILE_FORMAT_NOTES.md); its actual rendered shape comes
    # entirely from this point list. Default to the same 8-point octagon
    # VPX's own editor generates the first time a light's shape is touched
    # (Light::InitShape()), sized to the falloff radius. Pass shape_points
    # (a ready-made point list, e.g. from bolt_points/arrow_points/
    # diamond_points) to use a specific outline instead.
    points = shape_points if shape_points is not None else _octagon_points(x, y, falloff_radius)
    w.write_data(_build_point_tail(points))
    return w.data.getvalue()


# ── PartGroup (layer registry) builder ───────────────────────────────────────
#
# In 10.8+, a named layer (the LANR string every item carries) also has a
# backing 'PartGroup' GameItem (type 24) of the same name — this is what
# populates the Layers panel and stores per-layer state (visibility mask,
# etc.), separate from any item referencing that name via LANR. It's a pure
# organizational object: no point list, not rendered, not hit-testable
# (VPX declares it STANDARD_EDITABLE_DECLARES_NO_RENDERABLE_NO_HITABLE).
# Every layer name actually used by items should have one of these, mirroring
# how a stock table's own default layers each have one — see
# docs/VPX_FILE_FORMAT_NOTES.md.

def build_part_group(name):
    w = BIFF_writer()
    w.write_tagged_wide_string('NAME', name)
    w.new_tag('VCEN')
    w.write_float(0.0)
    w.write_float(0.0)
    w.end_tag()
    w.write_tagged_bool('TMON', False)
    w.write_tagged_u32('TMIN', 100)
    w.write_tagged_u32('PMSK', 0xFFFF)  # PlayerModeVisibilityMask: PMVM_ALL
    w.write_tagged_bool('SPRF', False)  # SpaceReference: SR_PLAYFIELD
    w.write_tagged_bool('LOCK', False)
    w.write_tagged_bool('LVIS', True)
    w.write_tagged_data('ENDB', b'')
    return w.data.getvalue()


# ── Collection helpers ───────────────────────────────────────────────────────

def parse_collection(data):
    name = None
    items = []
    for tag, payload in _read_biff_tags(data):
        if tag == 'NAME':
            count = struct.unpack_from('<I', payload)[0]
            name = payload[4:4+count].decode('utf-16-le', errors='replace')
        elif tag == 'ITEM':
            items.append(struct.unpack_from('<I', payload)[0])
    return name, items


def build_collection(name, items):
    w = BIFF_writer()
    w.write_tagged_wide_string('NAME', name)
    for idx in items:
        w.write_tagged_u32('ITEM', idx)
    return w.close()


# ── Image helpers ────────────────────────────────────────────────────────────

def parse_image_meta(data):
    """Return dict with name, path, width, height from an Image stream."""
    meta = {}
    pos = 0
    while pos + 8 <= len(data):
        size = struct.unpack_from('<I', data, pos)[0]
        if size < 4:
            break
        tag = data[pos+4:pos+8].decode('latin_1', errors='replace')
        payload = data[pos+8:pos+4+size]
        pos += 4 + size
        if tag == 'NAME':
            count = struct.unpack_from('<I', payload)[0]
            meta['name'] = payload[4:4+count].decode('latin_1', errors='replace')
        elif tag == 'PATH':
            count = struct.unpack_from('<I', payload)[0]
            meta['path'] = payload[4:4+count].decode('latin_1', errors='replace')
        elif tag == 'WDTH':
            meta['width'] = struct.unpack_from('<I', payload)[0]
        elif tag == 'HGHT':
            meta['height'] = struct.unpack_from('<I', payload)[0]
        elif tag == 'JPEG':
            meta['format'] = 'jpeg'
            # Extract compressed data from sub-stream
            sub = payload
            sub_pos = 0
            while sub_pos + 8 <= len(sub):
                sub_size = struct.unpack_from('<I', sub, sub_pos)[0]
                if sub_size < 4:
                    break
                sub_tag = sub[sub_pos+4:sub_pos+8].decode('latin_1', errors='replace')
                sub_payload = sub[sub_pos+8:sub_pos+4+sub_size]
                sub_pos += 4 + sub_size
                if sub_tag == 'DATA':
                    meta['data'] = sub_payload
                elif sub_tag == 'SIZE':
                    meta['data_size'] = struct.unpack_from('<I', sub_payload)[0]
        elif tag == 'BITS':
            meta['format'] = 'bits'
            meta['data'] = payload
        if tag == 'ENDB':
            break
    return meta


# ── MAC computation ──────────────────────────────────────────────────────────
#
# Reverse-engineered from vpinball's own PinTable::SaveToStorage / BiffWriter
# (src/parts/pintable.cpp, src/utils/BiffWriter.cpp) and verified byte-for-byte
# against the stored MAC of two real, independently-authored 10.8.1 files.
#
# VPX hashes, in order: the fixed key "Visual Pinball", the 4-byte version
# int, a fixed subset of TableInfo values (raw stream bytes, empty ones
# skipped), the CustomInfoTags stream, the GameData stream, and each
# Collection stream — GameItem/Sound/Image/Font contents are NOT hashed at
# all. Within a hashed BIFF stream, each record contributes only its TAG+DATA
# — the record's own leading 4-byte SIZE is written to disk but excluded from
# the hash (BiffWriter only hashes WriteBytes calls, and the leading size is
# written via the separate WriteRecordSize, which skips hashing at the top
# level) — except the CODE record, where VPX hashes 'CODE' + the raw script
# text only, skipping both the record's SIZE and the script's own internal
# length prefix.

_TABLE_INFO_HASH_KEYS = (
    'TableName', 'AuthorName', 'TableVersion', 'ReleaseDate', 'AuthorEmail',
    'AuthorWebSite', 'TableBlurb', 'TableDescription', 'TableRules',
)

# Matches a fresh CustomInfoTags stream with zero custom tags: just a lone
# ENDB record. Used as the default when a source file lacks the stream.
DEFAULT_CUSTOM_INFO_TAGS = struct.pack('<I', 4) + b'ENDB'


def _hash_biff_stream(data):
    """Return the subset of a BIFF stream's bytes VPX actually hashes:
    each record's TAG+DATA with its leading 4-byte SIZE stripped, and CODE
    special-cased to 'CODE' + raw script bytes only.
    """
    out = bytearray()
    for tag, start, end in _iter_biff_raw(data):
        if tag == 'CODE':
            payload = data[start + 8:end]  # u32 script_len + script_bytes
            script_len = struct.unpack_from('<I', payload)[0]
            out += b'CODE' + payload[4:4 + script_len]
        else:
            out += data[start + 4:end]  # skip the 4-byte SIZE, keep TAG+DATA
    return bytes(out)


def _compute_mac(version_data, table_info, custom_info_tags, game_data, collections):
    ctx = win32crypt.CryptAcquireContext(
        None, None, win32cryptcon.PROV_RSA_FULL,
        win32cryptcon.CRYPT_VERIFYCONTEXT | win32cryptcon.CRYPT_NEWKEYSET)
    h = ctx.CryptCreateHash(win32cryptcon.CALG_MD2)
    h.CryptHashData(b'Visual Pinball')
    h.CryptHashData(version_data[:4])
    for key in _TABLE_INFO_HASH_KEYS:
        val = table_info.get(key)
        if val:
            h.CryptHashData(val)
    h.CryptHashData(_hash_biff_stream(custom_info_tags))
    h.CryptHashData(_hash_biff_stream(game_data))
    for coll in collections:
        h.CryptHashData(_hash_biff_stream(coll))
    return h.CryptGetHashParam(win32cryptcon.HP_HASHVAL)


# ── VPXFile ──────────────────────────────────────────────────────────────────

class VPXFile:
    def __init__(self, path):
        self.path = path
        self._load()

    def _load(self):
        ole = olefile.OleFileIO(self.path)

        self.game_data = ole.openstream('GameStg/GameData').read()

        try:
            self.custom_info_tags = ole.openstream('GameStg/CustomInfoTags').read()
        except Exception:
            self.custom_info_tags = DEFAULT_CUSTOM_INFO_TAGS

        self.table_info = {}
        for entry in ole.listdir():
            if entry[0] == 'TableInfo' and len(entry) == 2:
                try:
                    self.table_info[entry[1]] = ole.openstream(entry).read()
                except Exception:
                    pass

        self.items = []
        i = 0
        while ole.exists(f'GameStg/GameItem{i}'):
            self.items.append(ole.openstream(f'GameStg/GameItem{i}').read())
            i += 1

        self.collections = []
        i = 0
        while ole.exists(f'GameStg/Collection{i}'):
            self.collections.append(ole.openstream(f'GameStg/Collection{i}').read())
            i += 1

        self.sounds = []
        i = 0
        while ole.exists(f'GameStg/Sound{i}'):
            self.sounds.append(ole.openstream(f'GameStg/Sound{i}').read())
            i += 1

        self.images = []
        i = 0
        while ole.exists(f'GameStg/Image{i}'):
            self.images.append(ole.openstream(f'GameStg/Image{i}').read())
            i += 1

        self.fonts = []
        i = 0
        while ole.exists(f'GameStg/Font{i}'):
            self.fonts.append(ole.openstream(f'GameStg/Font{i}').read())
            i += 1

        try:
            self.version_data = ole.openstream('GameStg/Version').read()
        except Exception:
            self.version_data = struct.pack('<I', 1060)

        ole.close()
        self.script = self._extract_script()

    # ── Script ───────────────────────────────────────────────────────────────

    def _extract_script(self):
        for tag, payload in _read_biff_tags(self.game_data):
            if tag == 'CODE':
                count = struct.unpack_from('<I', payload)[0]
                return payload[4:4+count].decode('latin_1', errors='replace')
        return ''

    def _rebuild_game_data_with_script(self, new_script):
        encoded = new_script.encode('latin_1', errors='replace')
        code_payload = struct.pack('<I', len(encoded)) + encoded
        return _set_tag_value(self.game_data, 'CODE', code_payload)

    def get_script(self):
        return self.script

    def set_script(self, new_script):
        self.script = new_script
        self.game_data = self._rebuild_game_data_with_script(new_script)

    def search_script(self, pattern, case_sensitive=False):
        flags = 0 if case_sensitive else re.IGNORECASE
        matches = []
        for i, line in enumerate(self.script.splitlines(), 1):
            if re.search(pattern, line, flags):
                matches.append((i, line))
        return matches

    def patch_script(self, find, replace, case_sensitive=False, regex=False):
        if regex:
            flags = 0 if case_sensitive else re.IGNORECASE
            new_script, count = re.subn(find, replace, self.script, flags=flags)
        else:
            if case_sensitive:
                count = self.script.count(find)
                new_script = self.script.replace(find, replace)
            else:
                pattern = re.compile(re.escape(find), re.IGNORECASE)
                count = len(pattern.findall(self.script))
                new_script = pattern.sub(replace, self.script)
        if count:
            self.set_script(new_script)
        return count

    # ── Items ─────────────────────────────────────────────────────────────────

    def _item_type(self, data):
        if len(data) < 4:
            return -1
        return struct.unpack_from('<I', data, 0)[0]

    def _item_biff(self, data):
        return data[4:]

    def _item_name(self, biff_data):
        payload = _get_tag_value(biff_data, 'NAME')
        if payload is None or len(payload) < 4:
            return None
        count = struct.unpack_from('<I', payload)[0]
        return payload[4:4+count].decode('utf-16-le', errors='replace')

    def _item_layer(self, biff_data):
        # LANR = modern named layer, LAYR = legacy numeric
        payload = _get_tag_value(biff_data, 'LANR')
        if payload and len(payload) >= 4:
            count = struct.unpack_from('<I', payload)[0]
            return payload[4:4+count].decode('latin_1', errors='replace')
        payload = _get_tag_value(biff_data, 'LAYR')
        if payload and len(payload) == 4:
            return str(struct.unpack_from('<I', payload)[0])
        return None

    def list_items(self, type_filter=None, layer_filter=None, name_pattern=None):
        result = []
        for i, data in enumerate(self.items):
            item_type = self._item_type(data)
            type_name = ITEM_TYPE_NAMES.get(item_type, f'Unknown({item_type})')
            if type_filter and type_name.lower() != type_filter.lower():
                continue
            biff = self._item_biff(data)
            name = self._item_name(biff) or f'Item{i}'
            if name_pattern and not re.search(name_pattern, name, re.IGNORECASE):
                continue
            layer = self._item_layer(biff)
            if layer_filter and layer != layer_filter:
                continue
            result.append({
                'index': i,
                'type': item_type,
                'type_name': type_name,
                'name': name,
                'layer': layer,
            })
        return result

    def get_item_properties(self, item_index):
        """Return all BIFF tags from an item as list of (tag, display_value)."""
        data = self.items[item_index]
        item_type = self._item_type(data)
        biff = self._item_biff(data)
        props = [('_type', ITEM_TYPE_NAMES.get(item_type, str(item_type)))]
        for tag, payload in _read_biff_tags(biff):
            if tag == 'ENDB':
                break
            props.append((tag, _payload_to_str(tag, payload)))
        return props

    def set_item_property_raw(self, item_index, tag, payload_bytes):
        data = self.items[item_index]
        type_bytes = data[:4]
        new_biff = _set_tag_value(data[4:], tag, payload_bytes)
        self.items[item_index] = type_bytes + new_biff

    def set_item_property(self, item_index, tag, value, value_type='string'):
        if value_type == 'string':
            encoded = str(value).encode('latin_1', errors='replace')
            payload = struct.pack('<I', len(encoded)) + encoded
        elif value_type == 'wide_string':
            encoded = str(value).encode('utf-16-le')
            payload = struct.pack('<I', len(encoded)) + encoded
        elif value_type == 'float':
            payload = struct.pack('<f', float(value))
        elif value_type == 'u32':
            payload = struct.pack('<I', int(value))
        elif value_type == 'bool':
            v = value if isinstance(value, bool) else str(value).lower() in ('1','true','yes')
            payload = struct.pack('<I', 0xFFFFFFFF if v else 0x00000000)
        else:
            raise ValueError(f'Unknown value_type: {value_type}')
        self.set_item_property_raw(item_index, tag, payload)
        return True

    def rename_item(self, item_index, new_name):
        self.items[item_index] = _rename_item_data(self.items[item_index], new_name)

    def set_item_layer(self, item_index, layer_name):
        """Set the layer of an item (modern LANR tag)."""
        self.items[item_index] = _relayer_item_data(self.items[item_index], layer_name)

    def set_item_visible(self, item_index, visible):
        self.set_item_property(item_index, 'VSBL', visible, 'bool')

    def set_item_locked(self, item_index, locked):
        self.set_item_property(item_index, 'LOCK', locked, 'bool')

    def list_layers(self):
        """Scan all items and return unique layer names with item counts."""
        layers = {}
        for data in self.items:
            biff = self._item_biff(data)
            layer = self._item_layer(biff)
            if layer:
                layers[layer] = layers.get(layer, 0) + 1
        return layers

    def list_part_groups(self):
        """Names of existing PartGroup (layer registry) items — see
        build_part_group. A layer name showing up in list_layers() but not
        here has items referencing it with no backing registry entry."""
        names = []
        for data in self.items:
            if self._item_type(data) == ITEM_PART_GROUP:
                name = self._item_name(self._item_biff(data))
                if name is not None:
                    names.append(name)
        return names

    def ensure_part_group(self, name):
        """Create a PartGroup registry item for `name` if one doesn't already
        exist. Returns its item index (existing or newly-created). Idempotent
        — safe to call once per item you assign to a new layer."""
        for i, data in enumerate(self.items):
            if self._item_type(data) == ITEM_PART_GROUP and self._item_name(self._item_biff(data)) == name:
                return i
        full_data = struct.pack('<I', ITEM_PART_GROUP) + build_part_group(name)
        self.items.append(full_data)
        return len(self.items) - 1

    def rename_layer(self, old_name, new_name):
        """Rename a layer by updating LANR on all items that reference it."""
        count = 0
        encoded = new_name.encode('latin_1', errors='replace')
        payload = struct.pack('<I', len(encoded)) + encoded
        for i, data in enumerate(self.items):
            biff = self._item_biff(data)
            if self._item_layer(biff) == old_name:
                self.set_item_property_raw(i, 'LANR', payload)
                count += 1
        return count

    def delete_layer(self, name):
        """Remove layer assignment from all items on this layer.
        Items return to the unlayered (default) state.
        """
        count = 0
        for i, data in enumerate(self.items):
            biff = self._item_biff(data)
            if self._item_layer(biff) == name:
                type_bytes = data[:4]
                new_biff = _delete_tag(data[4:], 'LANR')
                new_biff = _delete_tag(new_biff, 'LAYR')
                self.items[i] = type_bytes + new_biff
                count += 1
        return count

    def duplicate_item(self, item_index, new_name, dx=0.0, dy=0.0):
        """Clone an item with a new name, optionally offset by (dx, dy).
        Returns new item index."""
        new_data = _clone_item_data(self.items[item_index], new_name=new_name, dx=dx, dy=dy)
        self.items.append(new_data)
        return len(self.items) - 1

    def translate_item(self, item_index, dx, dy):
        """Shift an item's on-table position by (dx, dy) in place.
        Moves its flat position tag (if any) and every point in its
        trailing point list (a Wall's/Trigger's shape lives there)."""
        self.items[item_index] = _translate_item_data(self.items[item_index], dx, dy)

    def import_item(self, source_vpx, source_index, new_name=None, dx=0.0, dy=0.0, layer=None):
        """Clone an item from another open VPXFile into this one.
        Returns the new item index in this file."""
        new_data = _clone_item_data(
            source_vpx.items[source_index], new_name=new_name, dx=dx, dy=dy, layer=layer)
        self.items.append(new_data)
        return len(self.items) - 1

    def import_items(self, source_vpx, source_indices, dx=0.0, dy=0.0,
                     name_find='', name_replace='', layer=None):
        """Clone multiple items from another open VPXFile with a shared
        (dx, dy) offset and an optional substring rename (e.g. find='29',
        replace='12' turns 'sw29'/'sw29a' into 'sw12'/'sw12a').
        Returns the list of new item indices in this file."""
        new_indices = []
        for idx in source_indices:
            data = source_vpx.items[idx]
            new_name = None
            if name_find:
                old_name = self._item_name(self._item_biff(data))
                if old_name is not None:
                    new_name = old_name.replace(name_find, name_replace)
            new_data = _clone_item_data(data, new_name=new_name, dx=dx, dy=dy, layer=layer)
            self.items.append(new_data)
            new_indices.append(len(self.items) - 1)
        return new_indices

    def delete_item(self, item_index):
        """Remove an item and update all collection references."""
        self.items.pop(item_index)
        # Update collections: remove reference, shift higher indices
        for i, coll_data in enumerate(self.collections):
            name, items = parse_collection(coll_data)
            new_items = []
            for idx in items:
                if idx == item_index:
                    continue  # removed
                elif idx > item_index:
                    new_items.append(idx - 1)  # shift down
                else:
                    new_items.append(idx)
            self.collections[i] = build_collection(name or '', new_items)

    def move_items_to_layer(self, layer_name, item_indices):
        """Move multiple items to a layer. Returns count moved."""
        for idx in item_indices:
            self.set_item_layer(idx, layer_name)
        return len(item_indices)

    def bulk_set_property(self, tag, value, value_type='string',
                          type_filter=None, name_pattern=None, layer_filter=None):
        """Set a property on all matching items. Returns list of modified indices."""
        targets = self.list_items(type_filter=type_filter,
                                   name_pattern=name_pattern,
                                   layer_filter=layer_filter)
        modified = []
        for item in targets:
            self.set_item_property(item['index'], tag, value, value_type)
            modified.append(item['index'])
        return modified

    # ── Light / timer convenience ─────────────────────────────────────────────

    def add_light(self, name, x=0.0, y=0.0, **kwargs):
        biff_data = build_light(name, x, y, **kwargs)
        full_data = struct.pack('<I', ITEM_LIGHT) + biff_data
        self.items.append(full_data)
        return len(self.items) - 1

    def set_light_state(self, item_index, state):
        self.set_item_property(item_index, 'STAT', state, 'u32')

    def set_timer(self, item_index, enabled, interval_ms):
        self.set_item_property(item_index, 'TMON', enabled, 'bool')
        self.set_item_property(item_index, 'TMIN', interval_ms, 'u32')

    # ── Collections ───────────────────────────────────────────────────────────

    def list_collections(self):
        result = []
        for i, data in enumerate(self.collections):
            name, items = parse_collection(data)
            result.append({'index': i, 'name': name or f'Collection{i}', 'items': items})
        return result

    def add_collection(self, name, item_indices=None):
        biff_data = build_collection(name, item_indices or [])
        self.collections.append(biff_data)
        return len(self.collections) - 1

    def add_to_collection(self, collection_index, item_index):
        name, items = parse_collection(self.collections[collection_index])
        if item_index not in items:
            items.append(item_index)
        self.collections[collection_index] = build_collection(name or '', items)

    def remove_from_collection(self, collection_index, item_index):
        name, items = parse_collection(self.collections[collection_index])
        items = [i for i in items if i != item_index]
        self.collections[collection_index] = build_collection(name or '', items)

    def rename_collection(self, collection_index, new_name):
        _, items = parse_collection(self.collections[collection_index])
        self.collections[collection_index] = build_collection(new_name, items)

    def delete_collection(self, collection_index):
        self.collections.pop(collection_index)

    # ── Images ────────────────────────────────────────────────────────────────

    def list_images(self):
        result = []
        for i, data in enumerate(self.images):
            meta = parse_image_meta(data)
            result.append({
                'index': i,
                'name': meta.get('name', f'Image{i}'),
                'path': meta.get('path', ''),
                'width': meta.get('width', 0),
                'height': meta.get('height', 0),
                'format': meta.get('format', 'unknown'),
                'data_size': len(meta.get('data', b'')),
            })
        return result

    def extract_image(self, image_index, output_path):
        """Extract image data to a file. Returns bytes written."""
        data = self.images[image_index]
        meta = parse_image_meta(data)
        img_data = meta.get('data', b'')
        if not img_data:
            return 0
        with open(output_path, 'wb') as f:
            f.write(img_data)
        return len(img_data)

    def replace_image_data(self, image_index, new_file_path):
        """Replace image data from a file (must be JPEG). Updates data in place."""
        with open(new_file_path, 'rb') as f:
            new_data = f.read()
        data = self.images[image_index]
        # Rebuild the JPEG sub-stream
        jpeg_payload = io.BytesIO()
        # SIZE tag
        jpeg_payload.write(struct.pack('<I', 8))  # size=4+4
        jpeg_payload.write(b'SIZE')
        jpeg_payload.write(struct.pack('<I', len(new_data)))
        # DATA tag
        jpeg_payload.write(struct.pack('<I', 4 + len(new_data)))
        jpeg_payload.write(b'DATA')
        jpeg_payload.write(new_data)
        jpeg_bytes = jpeg_payload.getvalue()
        new_stream = _set_tag_value(data, 'JPEG', jpeg_bytes)
        self.images[image_index] = new_stream

    # ── Table info / GameData properties ──────────────────────────────────────

    def get_table_info(self):
        info = {}
        for key, val in self.table_info.items():
            try:
                # TableInfo values are stored as UTF-16LE strings
                info[key] = val.decode('utf-16-le', errors='replace').rstrip('\x00')
            except Exception:
                info[key] = val.hex()
        return info

    def get_game_data_property(self, tag):
        """Read a raw GameData tag value. Returns display string."""
        payload = _get_tag_value(self.game_data, tag)
        if payload is None:
            return None
        return _payload_to_str(tag, payload)

    def set_game_data_property(self, tag, value, value_type='float'):
        """Update a GameData tag (physics, rendering, etc.)."""
        if value_type == 'float':
            payload = struct.pack('<f', float(value))
        elif value_type == 'u32':
            payload = struct.pack('<I', int(value))
        elif value_type == 'bool':
            v = value if isinstance(value, bool) else str(value).lower() in ('1','true','yes')
            payload = struct.pack('<I', 0xFFFFFFFF if v else 0x00000000)
        elif value_type == 'string':
            encoded = str(value).encode('latin_1', errors='replace')
            payload = struct.pack('<I', len(encoded)) + encoded
        else:
            raise ValueError(f'Unknown value_type: {value_type}')
        self.game_data = _set_tag_value(self.game_data, tag, payload)

    def table_summary(self):
        """Return a dict summarizing counts and key properties."""
        type_counts = {}
        for data in self.items:
            t = ITEM_TYPE_NAMES.get(self._item_type(data), 'Unknown')
            type_counts[t] = type_counts.get(t, 0) + 1
        layers = self.list_layers()
        return {
            'item_count': len(self.items),
            'collection_count': len(self.collections),
            'image_count': len(self.images),
            'sound_count': len(self.sounds),
            'script_length': len(self.script),
            'item_types': type_counts,
            'layers': layers,
            'table_info': self.get_table_info(),
        }

    # ── Save ──────────────────────────────────────────────────────────────────

    def _sync_game_data_counts(self):
        """Update the element counts GameData caches (SEDT/SCOL/SIMG/SSND/SFNT).
        VPX trusts these cached counts rather than scanning for streams, so
        any add/delete of items/collections/images/sounds/fonts must update
        them here before save() — otherwise VPX only loads as many elements
        as the stale count says and considers the file corrupt.
        """
        counts = {
            'SEDT': len(self.items),
            'SCOL': len(self.collections),
            'SIMG': len(self.images),
            'SSND': len(self.sounds),
            'SFNT': len(self.fonts),
        }
        for tag, count in counts.items():
            self.game_data = _set_tag_value(self.game_data, tag, struct.pack('<I', count))

    def save(self, output_path=None):
        if output_path is None:
            output_path = self.path

        self._sync_game_data_counts()

        dst = pythoncom.StgCreateStorageEx(
            output_path,
            storagecon.STGM_TRANSACTED | storagecon.STGM_READWRITE |
            storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE,
            storagecon.STGFMT_DOCFILE, 0,
            pythoncom.IID_IStorage, None, None)

        def make_stream(storage, name, data):
            s = storage.CreateStream(name,
                storagecon.STGM_DIRECT | storagecon.STGM_READWRITE |
                storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE, 0, 0)
            s.Write(data)
            return data

        # TableInfo
        dst_info = dst.CreateStorage('TableInfo',
            storagecon.STGM_DIRECT | storagecon.STGM_READWRITE |
            storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE, 0, 0)
        for key, val in self.table_info.items():
            make_stream(dst_info, key, val)

        # GameStg
        dst_game = dst.CreateStorage('GameStg',
            storagecon.STGM_DIRECT | storagecon.STGM_READWRITE |
            storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE, 0, 0)

        make_stream(dst_game, 'Version', self.version_data)
        make_stream(dst_game, 'CustomInfoTags', self.custom_info_tags)
        make_stream(dst_game, 'GameData', self.game_data)

        for i, d in enumerate(self.items):
            make_stream(dst_game, f'GameItem{i}', d)
        for i, d in enumerate(self.collections):
            make_stream(dst_game, f'Collection{i}', d)
        for i, d in enumerate(self.sounds):
            make_stream(dst_game, f'Sound{i}', d)
        for i, d in enumerate(self.images):
            make_stream(dst_game, f'Image{i}', d)
        for i, d in enumerate(self.fonts):
            make_stream(dst_game, f'Font{i}', d)

        file_hash = _compute_mac(
            self.version_data, self.table_info, self.custom_info_tags,
            self.game_data, self.collections)
        s = dst_game.CreateStream('MAC',
            storagecon.STGM_DIRECT | storagecon.STGM_READWRITE |
            storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE, 0, 0)
        s.Write(file_hash)

        dst.Commit(storagecon.STGC_DEFAULT)
