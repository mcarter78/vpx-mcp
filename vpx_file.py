"""
VPX file reader/writer.
Handles OLE compound document structure and BIFF item data.
"""
import struct
import io
import os
import re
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
}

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
        if tag == 'ENDB':
            break


def _write_tag(tag, payload):
    """Serialize a tag + payload in the correct on-disk format."""
    if tag == 'CODE':
        # Special: SIZE=4, TAG, then payload (which is u32_len + script_bytes)
        return struct.pack('<I', 4) + b'CODE' + payload
    else:
        size = 4 + len(payload)
        return struct.pack('<I', size) + tag.encode('latin_1') + payload


def _set_tag_value(data, target_tag, new_payload):
    """Replace or append a tag's payload in BIFF data. Returns new bytes."""
    out = io.BytesIO()
    found = False
    for tag, start, end in _iter_biff_raw(data):
        if tag == 'ENDB':
            if not found:
                out.write(_write_tag(target_tag, new_payload))
            out.write(data[start:end])
            break
        elif tag == target_tag and not found:
            out.write(_write_tag(target_tag, new_payload))
            found = True
        else:
            out.write(data[start:end])
    else:
        # No ENDB found — append
        if not found:
            out.write(_write_tag(target_tag, new_payload))
    return out.getvalue()


def _delete_tag(data, target_tag):
    """Remove all occurrences of a tag from BIFF data."""
    out = io.BytesIO()
    for tag, start, end in _iter_biff_raw(data):
        if tag != target_tag:
            out.write(data[start:end])
    return out.getvalue()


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
                color=0xFFFF00, color2=0xFFFFFF, is_bulb=False,
                surface='', image='', image_on='', bulb_size=20.0,
                layer=''):
    w = BIFF_writer()
    # Center position as vec2
    w.new_tag('VCEN')
    w.write_float(x)
    w.write_float(y)
    w.end_tag()
    w.write_tagged_float('HGHT', 20.0)
    w.write_tagged_float('RADI', 25.0)         # falloff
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
    return w.close()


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

def _compute_mac(streams_data):
    ctx = win32crypt.CryptAcquireContext(
        None, None, win32cryptcon.PROV_RSA_FULL,
        win32cryptcon.CRYPT_VERIFYCONTEXT | win32cryptcon.CRYPT_NEWKEYSET)
    h = ctx.CryptCreateHash(win32cryptcon.CALG_MD2)
    h.CryptHashData(b'Visual Pinball')
    for data in streams_data:
        if data:
            h.CryptHashData(data)
    return h.CryptGetHashParam(win32cryptcon.HP_HASHVAL)


# ── VPXFile ──────────────────────────────────────────────────────────────────

class VPXFile:
    def __init__(self, path):
        self.path = path
        self._load()

    def _load(self):
        ole = olefile.OleFileIO(self.path)

        self.game_data = ole.openstream('GameStg/GameData').read()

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
        encoded = new_name.encode('utf-16-le')
        payload = struct.pack('<I', len(encoded)) + encoded
        self.set_item_property_raw(item_index, 'NAME', payload)

    def set_item_layer(self, item_index, layer_name):
        """Set the layer of an item (modern LANR tag)."""
        encoded = layer_name.encode('latin_1', errors='replace')
        payload = struct.pack('<I', len(encoded)) + encoded
        self.set_item_property_raw(item_index, 'LANR', payload)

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

    def duplicate_item(self, item_index, new_name):
        """Clone an item with a new name. Returns new item index."""
        data = self.items[item_index]
        type_bytes = data[:4]
        biff = data[4:]
        encoded = new_name.encode('utf-16-le')
        name_payload = struct.pack('<I', len(encoded)) + encoded
        new_biff = _set_tag_value(biff, 'NAME', name_payload)
        self.items.append(type_bytes + new_biff)
        return len(self.items) - 1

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

    def save(self, output_path=None):
        if output_path is None:
            output_path = self.path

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

        mac_data = []
        mac_data.append(make_stream(dst_game, 'Version', self.version_data))
        mac_data.append(make_stream(dst_game, 'GameData', self.game_data))

        for i, d in enumerate(self.items):
            mac_data.append(make_stream(dst_game, f'GameItem{i}', d))
        for i, d in enumerate(self.collections):
            mac_data.append(make_stream(dst_game, f'Collection{i}', d))
        for i, d in enumerate(self.sounds):
            mac_data.append(make_stream(dst_game, f'Sound{i}', d))
        for i, d in enumerate(self.images):
            mac_data.append(make_stream(dst_game, f'Image{i}', d))
        for i, d in enumerate(self.fonts):
            make_stream(dst_game, f'Font{i}', d)

        file_hash = _compute_mac(mac_data)
        s = dst_game.CreateStream('MAC',
            storagecon.STGM_DIRECT | storagecon.STGM_READWRITE |
            storagecon.STGM_SHARE_EXCLUSIVE | storagecon.STGM_CREATE, 0, 0)
        s.Write(file_hash)

        dst.Commit(storagecon.STGC_DEFAULT)
