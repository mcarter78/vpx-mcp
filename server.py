"""
VPX MCP Server — read/write VPX pinball table files via Claude.
"""
import os
import json
import subprocess
from mcp.server.fastmcp import FastMCP
from vpx_file import VPXFile

mcp = FastMCP("vpx")

VPX_EXE = r"C:\VirtualPinball\VisualPinball\VPinballX_GL.exe"
TABLES_DIR = r"C:\VirtualPinball\VisualPinball\tables"

_open_files: dict[str, VPXFile] = {}
_reference_files: dict[str, VPXFile] = {}


def _resolve(path: str) -> str:
    if os.path.isabs(path) and os.path.exists(path):
        return path
    candidate = os.path.join(TABLES_DIR, path)
    if os.path.exists(candidate):
        return candidate
    return path


def _get(path: str) -> tuple[VPXFile, str]:
    resolved = _resolve(path)
    if resolved not in _open_files:
        _open_files[resolved] = VPXFile(resolved)
    return _open_files[resolved], resolved


def _get_reference(path: str) -> VPXFile:
    """Open a VPX file read-only for use as a component source (never saved).
    Kept separate from _open_files so it's never mistaken for an editing target.
    """
    resolved = _resolve(path)
    if resolved not in _reference_files:
        _reference_files[resolved] = VPXFile(resolved)
    return _reference_files[resolved]


def _resolve_item(vpx: VPXFile, item: str) -> int:
    """Resolve an item name or index string to an integer item index.
    Raises ValueError with a helpful message on ambiguity or not-found.
    """
    if item.lstrip('-').isdigit():
        return int(item)
    matches = [it for it in vpx.list_items() if it['name'].lower() == item.lower()]
    if not matches:
        raise ValueError(f"No item named '{item}'. Use list_items to see available names.")
    if len(matches) > 1:
        detail = ', '.join(f"{m['name']} (idx {m['index']})" for m in matches)
        raise ValueError(f"Multiple items named '{item}': {detail}. Use the index instead.")
    return matches[0]['index']


# ── Overview ────────────────────────────────────────────────────────────────

@mcp.tool()
def table_summary(path: str) -> str:
    """High-level summary of a VPX file: item counts, layers, collections, images, table info."""
    vpx, _ = _get(path)
    s = vpx.table_summary()
    lines = [
        f"Items: {s['item_count']}  Collections: {s['collection_count']}  "
        f"Images: {s['image_count']}  Sounds: {s['sound_count']}  "
        f"Script: {s['script_length']} chars",
        '',
        'Item types:',
    ]
    for t, count in sorted(s['item_types'].items()):
        lines.append(f"  {t:<15s} {count}")
    if s['layers']:
        lines.append('')
        lines.append('Layers:')
        for name, count in sorted(s['layers'].items()):
            lines.append(f"  {name:<30s} {count} items")
    info = s['table_info']
    if info:
        lines.append('')
        lines.append('Table info:')
        for k, v in info.items():
            if v:
                lines.append(f"  {k}: {v}")
    return '\n'.join(lines)


# ── Item listing ─────────────────────────────────────────────────────────────

@mcp.tool()
def list_items(
    path: str,
    type_filter: str = '',
    layer_filter: str = '',
    name_pattern: str = '',
) -> str:
    """List items in a VPX file with optional filters.
    type_filter: item type name (e.g. 'Light', 'Primitive', 'Bumper')
    layer_filter: exact layer name
    name_pattern: regex pattern to match item names
    """
    vpx, _ = _get(path)
    items = vpx.list_items(
        type_filter=type_filter or None,
        layer_filter=layer_filter or None,
        name_pattern=name_pattern or None,
    )
    lines = [f"{'Idx':>4}  {'Type':<14}  {'Layer':<20}  Name"]
    lines.append('-' * 70)
    for it in items:
        layer = it['layer'] or ''
        lines.append(f"{it['index']:4d}  {it['type_name']:<14}  {layer:<20}  {it['name']}")
    lines.append(f"\n{len(items)} items")
    return '\n'.join(lines)


@mcp.tool()
def get_item_properties(path: str, item_index: int) -> str:
    """Dump all BIFF tags and values for a specific item."""
    vpx, _ = _get(path)
    props = vpx.get_item_properties(item_index)
    lines = [f"Item {item_index} properties:"]
    for tag, val in props:
        lines.append(f"  {tag:6s}  {val}")
    return '\n'.join(lines)


# ── Item editing ─────────────────────────────────────────────────────────────

@mcp.tool()
def set_item_property(
    path: str,
    item_index: int,
    tag: str,
    value: str,
    value_type: str = 'string',
) -> str:
    """Set a BIFF property on an item.
    tag: 4-char BIFF tag (e.g. 'TMIN' timer interval, 'STAT' light state, 'VSBL' visible)
    value_type: 'string' | 'wide_string' | 'float' | 'u32' | 'bool'
    Common tags: VSBL (visible bool), LOCK (locked bool), LAYR (layer u32 legacy),
                 LANR (layer name string), TMON (timer enabled bool), TMIN (timer ms u32),
                 STAT (light state u32: 0=off 1=on 2=blink), BWTH (intensity float),
                 FASP/FASD (fade up/down float), BPAT (blink pattern string)
    """
    vpx, _ = _get(path)
    vpx.set_item_property(item_index, tag, value, value_type)
    return f"Item {item_index} [{tag}] = {value!r}. Call save_vpx to persist."


@mcp.tool()
def bulk_set_property(
    path: str,
    tag: str,
    value: str,
    value_type: str = 'string',
    type_filter: str = '',
    name_pattern: str = '',
    layer_filter: str = '',
) -> str:
    """Set a property on all items matching filters (type, name pattern, layer).
    Useful for e.g. hiding all items on a layer, or setting all lights to state 0.
    """
    vpx, _ = _get(path)
    modified = vpx.bulk_set_property(
        tag, value, value_type,
        type_filter=type_filter or None,
        name_pattern=name_pattern or None,
        layer_filter=layer_filter or None,
    )
    return f"Set [{tag}]={value!r} on {len(modified)} items: {modified}. Call save_vpx."


@mcp.tool()
def rename_item(path: str, item_index: int, new_name: str) -> str:
    """Rename an item (updates its NAME tag)."""
    vpx, _ = _get(path)
    vpx.rename_item(item_index, new_name)
    return f"Item {item_index} renamed to '{new_name}'. Call save_vpx to persist."


@mcp.tool()
def duplicate_item(path: str, item_index: int, new_name: str, dx: float = 0.0, dy: float = 0.0) -> str:
    """Clone an item with a new name, optionally offset by (dx, dy) so the
    copy doesn't land exactly on top of the original. Returns new item index."""
    vpx, _ = _get(path)
    new_idx = vpx.duplicate_item(item_index, new_name, dx=dx, dy=dy)
    return f"Item {item_index} duplicated as '{new_name}' at index {new_idx}. Call save_vpx."


@mcp.tool()
def delete_item(path: str, item_index: int) -> str:
    """Delete an item and update all collection references."""
    vpx, _ = _get(path)
    items = vpx.list_items()
    item = next((i for i in items if i['index'] == item_index), None)
    name = item['name'] if item else '?'
    vpx.delete_item(item_index)
    return f"Deleted item {item_index} ('{name}'). Collection refs updated. Call save_vpx."


@mcp.tool()
def set_item_visible(path: str, item_index: int, visible: bool) -> str:
    """Show or hide an item (sets VSBL tag)."""
    vpx, _ = _get(path)
    vpx.set_item_visible(item_index, visible)
    return f"Item {item_index} {'shown' if visible else 'hidden'}. Call save_vpx."


@mcp.tool()
def set_item_locked(path: str, item_index: int, locked: bool) -> str:
    """Lock or unlock an item in the editor (sets LOCK tag)."""
    vpx, _ = _get(path)
    vpx.set_item_locked(item_index, locked)
    return f"Item {item_index} {'locked' if locked else 'unlocked'}. Call save_vpx."


@mcp.tool()
def translate_item(path: str, item_index: int, dx: float, dy: float) -> str:
    """Shift an item's on-table position by (dx, dy). Moves its flat position
    tag (Light/Kicker/Bumper/Gate/Spinner/Target) and/or every point in its
    drag-point shape (Wall/Trigger), whichever apply to that item type."""
    vpx, _ = _get(path)
    vpx.translate_item(item_index, dx, dy)
    return f"Item {item_index} moved by ({dx}, {dy}). Call save_vpx."


# ── Layers ───────────────────────────────────────────────────────────────────

@mcp.tool()
def list_layers(path: str) -> str:
    """List all layer names found across all items, with item counts."""
    vpx, _ = _get(path)
    layers = vpx.list_layers()
    if not layers:
        return 'No layer assignments found (all items on default layer).'
    lines = [f"{'Layer':<30}  Items"]
    lines.append('-' * 40)
    for name, count in sorted(layers.items()):
        lines.append(f"{name:<30}  {count}")
    return '\n'.join(lines)


@mcp.tool()
def set_item_layer(path: str, item_index: int, layer_name: str) -> str:
    """Move a single item to a named layer (sets LANR tag)."""
    vpx, _ = _get(path)
    vpx.set_item_layer(item_index, layer_name)
    return f"Item {item_index} moved to layer '{layer_name}'. Call save_vpx."


@mcp.tool()
def move_items_to_layer(
    path: str,
    layer_name: str,
    item_indices: str = '',
    type_filter: str = '',
    name_pattern: str = '',
    from_layer: str = '',
) -> str:
    """Move items to a layer. Specify items by index list OR by filters.
    item_indices: comma-separated list of item indices, OR leave empty to use filters.
    type_filter/name_pattern/from_layer: filter which items to move.
    """
    vpx, _ = _get(path)
    if item_indices.strip():
        indices = [int(x.strip()) for x in item_indices.split(',') if x.strip()]
    else:
        matched = vpx.list_items(
            type_filter=type_filter or None,
            name_pattern=name_pattern or None,
            layer_filter=from_layer or None,
        )
        indices = [i['index'] for i in matched]
    count = vpx.move_items_to_layer(layer_name, indices)
    return f"Moved {count} items to layer '{layer_name}'. Call save_vpx."


@mcp.tool()
def create_layer(path: str, name: str, item_indices: str = '') -> str:
    """Create a named layer: registers a PartGroup item for it (required for
    the layer to behave correctly in 10.8+ — see VPX_FILE_FORMAT_NOTES.md)
    and optionally assigns items to it.
    item_indices: optional comma-separated list of item indices to assign.
    """
    vpx, _ = _get(path)
    existing = vpx.list_layers()
    already_registered = name in vpx.list_part_groups()
    vpx.ensure_part_group(name)
    if item_indices.strip():
        indices = [int(x.strip()) for x in item_indices.split(',') if x.strip()]
        count = vpx.move_items_to_layer(name, indices)
        return f"Layer '{name}' registered with {count} items assigned. Call save_vpx."
    if name in existing:
        return f"Layer '{name}' already had {existing[name]} items; registered its PartGroup. Call save_vpx."
    if already_registered:
        return f"Layer '{name}' already exists."
    return (
        f"Layer '{name}' registered (empty). "
        "Use move_items_to_layer or set_item_layer to assign items to it. Call save_vpx."
    )


@mcp.tool()
def list_part_groups(path: str) -> str:
    """List registered layer names (PartGroup items). A layer returned by
    list_layers() but missing here has items on it with no backing registry
    entry — see VPX_FILE_FORMAT_NOTES.md."""
    vpx, _ = _get(path)
    return '\n'.join(vpx.list_part_groups()) or '(no PartGroup items)'


@mcp.tool()
def delete_layer(path: str, name: str) -> str:
    """Delete a layer by removing its assignment from all items.
    Items become unlayered (default layer). The layer disappears from
    the editor once no items reference it.
    """
    vpx, _ = _get(path)
    count = vpx.delete_layer(name)
    if count == 0:
        return f"Layer '{name}' not found (no items on it)."
    return f"Removed layer '{name}' from {count} items. Call save_vpx."


@mcp.tool()
def rename_layer(path: str, old_name: str, new_name: str) -> str:
    """Rename a layer across all items that reference it."""
    vpx, _ = _get(path)
    count = vpx.rename_layer(old_name, new_name)
    if count == 0:
        return f"Layer '{old_name}' not found."
    return f"Renamed layer '{old_name}' → '{new_name}' on {count} items. Call save_vpx."


# ── Lights ───────────────────────────────────────────────────────────────────

@mcp.tool()
def create_light(
    path: str,
    name: str,
    x: float = 0.0,
    y: float = 0.0,
    state: int = 0,
    timer_enabled: bool = False,
    timer_interval: int = 100,
    blink_pattern: str = '10',
    blink_interval: int = 125,
    intensity: float = 1.0,
    color: int = 0x00FFFF,  # yellow — see color encoding note below
    color2: int = 0xFFFFFF,
    is_bulb: bool = False,
    surface: str = '',
    layer: str = '',
    collection: str = '',
) -> str:
    """Add a new Light item to a VPX file.
    collection: if given, add to collection (creates collection if needed).
    layer: if given, assign to this layer (LANR tag).
    color/color2: VPX stores colors as a Windows COLORREF — red in the LOW
    byte, blue in the HIGH byte, the REVERSE of conventional '0xRRGGBB' hex.
    0xFF0000 is BLUE here, not red. Build values via vpx_file.rgb(r, g, b)
    (or vpx_file.light_color('Red'/'White'/...) for a Stern-manual color
    name) rather than writing a hex literal directly.
    """
    vpx, _ = _get(path)
    idx = vpx.add_light(
        name, x=x, y=y, state=state,
        timer_enabled=timer_enabled, timer_interval=timer_interval,
        blink_pattern=blink_pattern, blink_interval=blink_interval,
        intensity=intensity, color=color, color2=color2,
        is_bulb=is_bulb, surface=surface, layer=layer,
    )
    result = f"Light '{name}' at item index {idx}."
    if collection:
        colls = vpx.list_collections()
        coll_idx = next((c['index'] for c in colls if c['name'] == collection), None)
        if coll_idx is None:
            coll_idx = vpx.add_collection(collection, [idx])
            result += f" Created collection '{collection}'."
        else:
            vpx.add_to_collection(coll_idx, idx)
            result += f" Added to '{collection}'."
    return result + ' Call save_vpx to persist.'


@mcp.tool()
def create_lights_bulk(path: str, lights_json: str, collection: str = '') -> str:
    """Add multiple lights at once from a JSON array.
    lights_json: JSON array of objects with keys matching create_light parameters.
                 Required: name. Optional: x, y, state, timer_enabled, timer_interval,
                 blink_pattern, blink_interval, intensity, color, color2, is_bulb,
                 surface, layer.
    collection: if provided, all lights are added to this collection.
    """
    vpx, _ = _get(path)
    lights = json.loads(lights_json)

    coll_idx = None
    if collection:
        colls = vpx.list_collections()
        coll_idx = next((c['index'] for c in colls if c['name'] == collection), None)
        if coll_idx is None:
            coll_idx = vpx.add_collection(collection, [])

    created = []
    for light_def in lights:
        light_def = dict(light_def)
        name = light_def.pop('name')
        idx = vpx.add_light(name, **light_def)
        if coll_idx is not None:
            vpx.add_to_collection(coll_idx, idx)
        created.append(f"  {idx:4d}  {name}")

    return f"Created {len(created)} lights:\n" + '\n'.join(created) + '\nCall save_vpx to persist.'


# ── Reference tables & component cloning ──────────────────────────────────────
#
# Most item types (Wall, Trigger, Kicker, Bumper, Gate, Spinner, Target, ...)
# have BIFF property sets that are impractical to author from scratch — some
# flags are undocumented small-int enums, and Wall/Trigger shapes live in a
# nested drag-point polygon (see vpx_file.py's point-list helpers). The
# reliable way to populate these is to clone real, working items out of a
# reference table and reposition/rename them, rather than hand-building them.
#
# Convention note: drop targets are NOT built from Target/HitTarget items —
# they're a pair of Wall items (e.g. 'sw29'/'sw29a') sharing a physics
# material (MAPH='zCol_DropTarget'). Layers named 'VLM*' in a reference table
# are Blender/VPX-lightmapper bake output, not gameplay elements — excluded
# by default when browsing for cloneable components.

@mcp.tool()
def list_reference_items(
    source_path: str,
    type_filter: str = '',
    layer_filter: str = '',
    name_pattern: str = '',
    exclude_vlm: bool = True,
) -> str:
    """List items in another VPX file to use as cloneable components
    (opened read-only — never modified or saved).
    exclude_vlm: skip items on any layer starting with 'VLM' (Blender/
                 lightmapper bake output), which is almost always what you want.
    """
    vpx = _get_reference(source_path)
    items = vpx.list_items(
        type_filter=type_filter or None,
        layer_filter=layer_filter or None,
        name_pattern=name_pattern or None,
    )
    if exclude_vlm:
        items = [it for it in items if not (it['layer'] or '').upper().startswith('VLM')]
    lines = [f"{'Idx':>4}  {'Type':<14}  {'Layer':<20}  Name"]
    lines.append('-' * 70)
    for it in items:
        layer = it['layer'] or ''
        lines.append(f"{it['index']:4d}  {it['type_name']:<14}  {layer:<20}  {it['name']}")
    lines.append(f"\n{len(items)} items")
    return '\n'.join(lines)


@mcp.tool()
def import_item(
    dest_path: str,
    source_path: str,
    source_item: str,
    new_name: str = '',
    dx: float = 0.0,
    dy: float = 0.0,
    layer: str = '',
    collection: str = '',
) -> str:
    """Clone one item from a reference VPX file into the currently-edited
    table, optionally renaming, repositioning (dx, dy), and moving to a
    layer/collection. source_item: item name or index in the source file.
    """
    dest, _ = _get(dest_path)
    source = _get_reference(source_path)
    src_idx = _resolve_item(source, source_item)
    new_idx = dest.import_item(
        source, src_idx,
        new_name=new_name or None, dx=dx, dy=dy, layer=layer or None,
    )
    result = f"Imported item {src_idx} from '{source_path}' as index {new_idx}."
    if collection:
        colls = dest.list_collections()
        coll_idx = next((c['index'] for c in colls if c['name'] == collection), None)
        if coll_idx is None:
            coll_idx = dest.add_collection(collection, [new_idx])
            result += f" Created collection '{collection}'."
        else:
            dest.add_to_collection(coll_idx, new_idx)
            result += f" Added to '{collection}'."
    return result + ' Call save_vpx to persist.'


@mcp.tool()
def import_items(
    dest_path: str,
    source_path: str,
    source_items: str,
    dx: float = 0.0,
    dy: float = 0.0,
    name_find: str = '',
    name_replace: str = '',
    layer: str = '',
    collection: str = '',
) -> str:
    """Clone multiple items from a reference VPX file at once, sharing one
    (dx, dy) offset and an optional substring rename — e.g. a drop-target
    pair 'sw29'/'sw29a' with name_find='29', name_replace='12' becomes
    'sw12'/'sw12a'. source_items: comma-separated item names or indices.
    """
    dest, _ = _get(dest_path)
    source = _get_reference(source_path)
    src_indices = [_resolve_item(source, s.strip()) for s in source_items.split(',') if s.strip()]
    new_indices = dest.import_items(
        source, src_indices, dx=dx, dy=dy,
        name_find=name_find, name_replace=name_replace, layer=layer or None,
    )
    lines = []
    for old_idx, new_idx in zip(src_indices, new_indices):
        name = dest._item_name(dest._item_biff(dest.items[new_idx]))
        lines.append(f"  {old_idx} -> {new_idx}  {name}")
        if collection:
            colls = dest.list_collections()
            coll_idx = next((c['index'] for c in colls if c['name'] == collection), None)
            if coll_idx is None:
                coll_idx = dest.add_collection(collection, [])
            dest.add_to_collection(coll_idx, new_idx)
    result = f"Imported {len(new_indices)} items from '{source_path}':\n" + '\n'.join(lines)
    if collection:
        result += f"\nAll added to collection '{collection}'."
    return result + '\nCall save_vpx to persist.'


# ── Collections ──────────────────────────────────────────────────────────────

@mcp.tool()
def list_collections(path: str) -> str:
    """List all collections and their member item indices."""
    vpx, _ = _get(path)
    colls = vpx.list_collections()
    lines = [f"{'Idx':>3}  {'Name':<30}  Members"]
    lines.append('-' * 70)
    for c in colls:
        members = ', '.join(str(i) for i in c['items']) or '(empty)'
        lines.append(f"{c['index']:3d}  {c['name']:<30}  [{members}]")
    return '\n'.join(lines)


@mcp.tool()
def create_collection(path: str, name: str, item_indices: str = '') -> str:
    """Create a new collection. item_indices: comma-separated item indices."""
    vpx, _ = _get(path)
    indices = [int(x.strip()) for x in item_indices.split(',') if x.strip()]
    idx = vpx.add_collection(name, indices)
    return f"Collection '{name}' created at index {idx}. Call save_vpx."


@mcp.tool()
def add_to_collection(path: str, collection_name: str, item_index: int) -> str:
    """Add an item to a collection by collection name."""
    vpx, _ = _get(path)
    colls = vpx.list_collections()
    coll = next((c for c in colls if c['name'] == collection_name), None)
    if coll is None:
        return f"Error: collection '{collection_name}' not found."
    vpx.add_to_collection(coll['index'], item_index)
    return f"Item {item_index} added to '{collection_name}'. Call save_vpx."


@mcp.tool()
def remove_from_collection(path: str, collection_name: str, item_index: int) -> str:
    """Remove an item from a collection."""
    vpx, _ = _get(path)
    colls = vpx.list_collections()
    coll = next((c for c in colls if c['name'] == collection_name), None)
    if coll is None:
        return f"Error: collection '{collection_name}' not found."
    vpx.remove_from_collection(coll['index'], item_index)
    return f"Item {item_index} removed from '{collection_name}'. Call save_vpx."


@mcp.tool()
def rename_collection(path: str, collection_name: str, new_name: str) -> str:
    """Rename a collection."""
    vpx, _ = _get(path)
    colls = vpx.list_collections()
    coll = next((c for c in colls if c['name'] == collection_name), None)
    if coll is None:
        return f"Error: collection '{collection_name}' not found."
    vpx.rename_collection(coll['index'], new_name)
    return f"Collection '{collection_name}' renamed to '{new_name}'. Call save_vpx."


@mcp.tool()
def delete_collection(path: str, collection_name: str) -> str:
    """Delete a collection (does not delete items, only the grouping)."""
    vpx, _ = _get(path)
    colls = vpx.list_collections()
    coll = next((c for c in colls if c['name'] == collection_name), None)
    if coll is None:
        return f"Error: collection '{collection_name}' not found."
    vpx.delete_collection(coll['index'])
    return f"Collection '{collection_name}' deleted. Call save_vpx."


# ── Script ───────────────────────────────────────────────────────────────────

@mcp.tool()
def get_script(path: str) -> str:
    """Return the full VBScript embedded in the VPX file."""
    vpx, _ = _get(path)
    return vpx.get_script()


@mcp.tool()
def set_script(path: str, script: str) -> str:
    """Replace the VBScript in the VPX file (call save_vpx to persist)."""
    vpx, _ = _get(path)
    vpx.set_script(script)
    return 'Script updated (not yet saved).'


@mcp.tool()
def search_script(path: str, pattern: str, case_sensitive: bool = False) -> str:
    """Search the VBScript using a regex pattern. Returns matching lines with line numbers."""
    vpx, _ = _get(path)
    matches = vpx.search_script(pattern, case_sensitive)
    if not matches:
        return 'No matches found.'
    lines = [f"{lineno:5d}: {line}" for lineno, line in matches]
    return f"{len(matches)} matches:\n" + '\n'.join(lines)


@mcp.tool()
def patch_script(
    path: str,
    find: str,
    replace: str,
    case_sensitive: bool = False,
    regex: bool = False,
) -> str:
    """Find and replace text in the VBScript.
    regex: if True, treat find/replace as regex patterns.
    """
    vpx, _ = _get(path)
    count = vpx.patch_script(find, replace, case_sensitive, regex)
    if count == 0:
        return 'Pattern not found — no changes made.'
    return f"Replaced {count} occurrence(s). Call save_vpx to persist."


# ── Images ───────────────────────────────────────────────────────────────────

@mcp.tool()
def list_images(path: str) -> str:
    """List all images embedded in the VPX file."""
    vpx, _ = _get(path)
    images = vpx.list_images()
    lines = [f"{'Idx':>4}  {'Name':<30}  {'W':>5}  {'H':>5}  {'Fmt':<6}  {'Bytes':>8}  Path"]
    lines.append('-' * 90)
    for img in images:
        lines.append(
            f"{img['index']:4d}  {img['name']:<30}  {img['width']:5d}  {img['height']:5d}  "
            f"{img['format']:<6}  {img['data_size']:8d}  {img['path']}"
        )
    return '\n'.join(lines)


@mcp.tool()
def extract_image(path: str, image_index: int, output_path: str) -> str:
    """Extract an embedded image to a file on disk."""
    vpx, _ = _get(path)
    n = vpx.extract_image(image_index, output_path)
    if n == 0:
        return f"No data extracted for image {image_index}."
    return f"Extracted {n} bytes to '{output_path}'."


@mcp.tool()
def replace_image(path: str, image_index: int, source_file: str) -> str:
    """Replace an embedded image's data from a JPEG file on disk."""
    vpx, _ = _get(path)
    vpx.replace_image_data(image_index, source_file)
    return f"Image {image_index} data replaced from '{source_file}'. Call save_vpx."


# ── Table properties ──────────────────────────────────────────────────────────

@mcp.tool()
def get_table_property(path: str, tag: str) -> str:
    """Read a GameData property by 4-char BIFF tag.
    Useful tags: GAVT (gravity float), FRCT (friction float),
                 LEFT/TOPX/RGHT/BOTM (boundaries float),
                 GLES (global emission scale float),
                 LZAM/LZDI (ambient light colors).
    """
    vpx, _ = _get(path)
    val = vpx.get_game_data_property(tag)
    if val is None:
        return f"Tag '{tag}' not found in GameData."
    return f"{tag} = {val}"


@mcp.tool()
def set_table_property(
    path: str,
    tag: str,
    value: str,
    value_type: str = 'float',
) -> str:
    """Set a GameData property (table physics, rendering, etc.).
    value_type: 'float' | 'u32' | 'bool' | 'string'
    Examples: GAVT=0.97 (gravity), GLES=1.0 (emission scale)
    """
    vpx, _ = _get(path)
    vpx.set_game_data_property(tag, value, value_type)
    return f"GameData [{tag}] = {value!r}. Call save_vpx."


# ── Save / reload / launch ────────────────────────────────────────────────────

@mcp.tool()
def save_vpx(path: str, output_path: str = '') -> str:
    """Save the modified VPX file to disk.
    output_path: if empty, overwrites the original. Provide a path for safe testing.
    """
    vpx, resolved = _get(path)
    out = _resolve(output_path) if output_path.strip() else resolved
    vpx.save(out)
    _open_files.pop(resolved, None)
    return f"Saved to '{out}'."


@mcp.tool()
def reload_vpx(path: str) -> str:
    """Discard in-memory changes and reload the VPX file from disk."""
    _, resolved = _get(path)
    _open_files.pop(resolved, None)
    VPXFile(resolved)
    _open_files[resolved] = VPXFile(resolved)
    return f"Reloaded '{resolved}'."


@mcp.tool()
def launch_vpx(path: str, play: bool = True) -> str:
    """Launch VPX to play or edit a table.
    play=True: play mode (-Play). play=False: open in editor (-Edit).
    """
    resolved = _resolve(path)
    flag = '-Play' if play else '-Edit'
    subprocess.Popen([VPX_EXE, flag, resolved])
    return f"Launched VPX {flag} '{resolved}'."


if __name__ == '__main__':
    mcp.run()
