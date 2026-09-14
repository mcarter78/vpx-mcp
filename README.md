# VPX MCP Server

An implementation of the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) that enables AI assistants (like Claude) to directly read, analyze, and edit Visual Pinball X (`.vpx`) table files.

This tool unlocks the ability to inspect a pinball table's script, elements, layers, collections, and images, and perform programmatic modifications (such as changing light states, moving items to layers, bulk-updating physics properties, or patching scripts) without opening the GUI editor.

---

## Features

### 🔍 Table Inspection
- **Summary statistics**: Get counts of items, collections, images, sounds, and VBScript characters.
- **Table Info Metadata**: Read details such as table name, author, version, description, and release date.
- **Item listing**: List all table elements (Lights, Primitives, Flippers, Bumpers, Walls, etc.) with regex search and filtering by type or layer.
- **Property inspection**: Dump all low-level BIFF tags and raw/decoded values for any specific item.

### 📝 Script Management
- **Script Extraction**: Read the complete VBScript embedded inside the table.
- **Script Search**: Search the script using regular expressions with line number reporting.
- **Script Patching**: Search and replace text/code patterns (supporting plain text or regex substitutions).
- **Script Replacement**: Write an entirely new VBScript to the file.

### 💡 Element & Property Editing
- **Property modification**: Read and write 4-character BIFF properties on individual items (e.g., light states, visibility, locked status, timers).
- **Bulk updates**: Set properties across multiple elements matching specific filters (type, layer, name pattern).
- **Structural modifications**: Rename, duplicate (clone), or delete table elements.

### 📂 Layers & Collections
- **Layer Management**: List existing layers, create new layers, rename layers, delete layers, or move specific elements onto a layer.
- **Collection Management**: List, create, rename, delete collections, and add/remove element indices.

### 🖼️ Asset Manipulation
- **Image Listing**: List embedded textures/images with dimensions, format, and data sizes.
- **Image Extraction**: Save embedded images directly to disk.
- **Image Replacement**: Swap textures/images inside the `.vpx` file (supports JPEG).

### 🕹️ Simulation & Persist
- **Save changes**: Save modifications safely to a new `.vpx` file, or overwrite the original.
- **Integrity Validation**: Computes the required cryptographic signature (MAC) so Visual Pinball loads modified files successfully.
- **Launch capability**: Open Visual Pinball X directly in Edit mode or Play mode to test your changes instantly.

---

## Architecture & How It Works

Visual Pinball X (`.vpx`) files are **OLE compound files** (structured storage documents), containing a hierarchy of streams. This server leverages Python libraries to manipulate these files directly:

1. **Structured Storage Parsing**: Uses [`olefile`](https://github.com/decalage2/olefile) to read the internal file structure and `win32com.client` / `pythoncom` (via `pywin32`) to write and commit structured storage streams.
2. **BIFF Serializer (`biff_io.py`)**: VPX elements are serialized in a Binary Interchange File Format (BIFF), consisting of Tag-Length-Value (TLV) records. This component handles low-level reading and writing of integers, floats, booleans, strings, and wide strings.
3. **Cryptographic MAC Hashing**: Visual Pinball checks a custom MD2 hash ("MAC") of the table's streams to prevent corruption/tampering. `vpx_file.py` computes this hash using the Windows CryptoAPI (`win32crypt`) during saves to ensure the resulting table is recognized as valid by Visual Pinball.
4. **Point lists**: every item in a VPX 10.8.1 file (not just polygon shapes) ends with a trailing "point list" after its own flat properties — a `Light`/`Kicker`/`Bumper`/`Gate`/`Spinner` carries one or more (largely vestigial) points, a `Wall`/`Trigger` carries the points that actually define its outline, and a `Target` has none (it uses `VPOS`/`VSIZ`/`ROTZ` instead). `vpx_file.py`'s `_split_points`/`_build_point_tail` parse and re-serialize this so edits never truncate it off.

### A note on item creation strategy

Several item types (`Wall`, `Trigger`, `Kicker`, `Bumper`, `Gate`, `Spinner`, ...) have BIFF property sets with undocumented small-int enum flags and, for `Wall`/`Trigger`, an arbitrary drag-point polygon — not practical to author correctly from scratch. Rather than guess at those encodings, this server's primary way to populate non-`Light` items is to **clone real, working items out of a reference table** (`list_reference_items` / `import_item` / `import_items`) and reposition/rename them, reusing verified geometry and physics materials instead of re-deriving them.

This also documents a convention worth knowing if you're using a Stern-style table as a reference: **drop targets are not built from `Target`/`HitTarget` items** — they're a pair of `Wall` items (e.g. `sw29`/`sw29a`) sharing a physics material (`MAPH='zCol_DropTarget'`), each with its own small polygon. Layers named `VLM*` in a reference table are Blender/VPX-Light-Mapper bake output, not gameplay elements, and are excluded by default when browsing for cloneable components.

---

## Prerequisites

Because VPX uses OLE Structured Storage and computes file integrity hashes using the Windows CryptoAPI, **this server must run on Windows**.

### Installation Requirements
- Python 3.10+
- A working Visual Pinball X installation (default path assumed: `C:\VirtualPinball\VisualPinball\VPinballX_GL.exe`)
- The following python packages:
  - `olefile`
  - `pywin32`
  - `mcp` (or `fastmcp`)

### Setup Environment
Install dependencies:
```powershell
pip install olefile pywin32 "mcp<2"
```
> `mcp` 2.x renamed `FastMCP` to `MCPServer` and changed the import path this
> server relies on (`from mcp.server.fastmcp import FastMCP`) — pin `mcp<2`
> or `server.py` will fail to import.

Ensure your VPX executable and tables folder are correctly path-mapped in [server.py](file:///n:/dev/vpx-mcp/server.py#L12-L13):
```python
VPX_EXE = r"C:\VirtualPinball\VisualPinball\VPinballX_GL.exe"
TABLES_DIR = r"C:\VirtualPinball\VisualPinball\tables"
```

---

## Configuration

To add this server to your Claude Desktop client, edit your `claude_desktop_config.json` (typically located at `%APPDATA%\Roaming\Claude\claude_desktop_config.json` or `%USERPROFILE%\.config\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "vpx-mcp": {
      "command": "python",
      "args": [
        "N:/dev/vpx-mcp/server.py"
      ]
    }
  }
}
```

Make sure to adjust the directory path to match where this repository is checked out on your system.

---

## Exposed MCP Tools

The server registers the following tools under the `vpx` namespace:

### Table Summary & Discovery
- `table_summary(path)`: High-level overview of elements, layers, collections, and metadata.
- `list_items(path, type_filter, layer_filter, name_pattern)`: Search and list elements.
- `get_item_properties(path, item_index)`: View all BIFF tags and values of a single item.

### Element Editing
- `set_item_property(path, item_index, tag, value, value_type)`: Modify a specific BIFF tag on an item.
- `bulk_set_property(path, tag, value, value_type, type_filter, name_pattern, layer_filter)`: Apply property change to filtered items.
- `rename_item(path, item_index, new_name)`: Change an item's editor name.
- `duplicate_item(path, item_index, new_name, dx, dy)`: Clone an item, optionally offset by (dx, dy).
- `delete_item(path, item_index)`: Remove an item and update collection references.
- `set_item_visible(path, item_index, visible)`: Show/hide an item.
- `set_item_locked(path, item_index, locked)`: Lock/unlock an item in the editor view.
- `translate_item(path, item_index, dx, dy)`: Shift an item's on-table position (moves its flat position tag and/or its drag-point shape, whichever apply).

### Layer Control
- `list_layers(path)`: List all layers and active item counts.
- `set_item_layer(path, item_index, layer_name)`: Move an item to a layer.
- `move_items_to_layer(path, layer_name, item_indices, type_filter, name_pattern, from_layer)`: Bulk move items to a layer.
- `create_layer(path, name, item_indices)`: Define a new editor layer (registers its PartGroup item — required for the layer to behave correctly, see docs/VPX_FILE_FORMAT_NOTES.md).
- `delete_layer(path, name)`: Delete a layer (items are moved to the default/unlayered state).
- `rename_layer(path, old_name, new_name)`: Rename a layer.
- `list_part_groups(path)`: List registered layer names (PartGroup items) — a layer in `list_layers` but missing here has items with no backing registry entry.

### Reference Tables & Component Cloning
- `list_reference_items(source_path, type_filter, layer_filter, name_pattern, exclude_vlm)`: Browse items in another `.vpx` file (opened read-only, never saved) to find cloneable components. `exclude_vlm` (default true) skips Blender/lightmapper bake layers.
- `import_item(dest_path, source_path, source_item, new_name, dx, dy, layer, collection)`: Clone one item from a reference table into the currently-edited table, with optional rename/reposition/re-layer.
- `import_items(dest_path, source_path, source_items, dx, dy, name_find, name_replace, layer, collection)`: Clone several items at once (e.g. a drop-target wall pair) with one shared offset and a substring rename.

### Collections & Groups
- `list_collections(path)`: List collections and their member indices.
- `create_collection(path, name, item_indices)`: Group items into a new collection.
- `add_to_collection(path, collection_name, item_index)`: Add an item index to a collection.
- `remove_from_collection(path, collection_name, item_index)`: Remove an item from a collection.
- `rename_collection(path, collection_name, new_name)`: Rename a collection.
- `delete_collection(path, collection_name)`: Dissolve a collection (retains individual items).

### Embedded Script Editing
- `get_script(path)`: Retrieve the VBScript of a table.
- `set_script(path, script)`: Replace the VBScript.
- `search_script(path, pattern, case_sensitive)`: Run regex search on VBScript.
- `patch_script(path, find, replace, case_sensitive, regex)`: Perform search-and-replace edits.

### Embedded Image Assets
- `list_images(path)`: List textures/images embedded in the table.
- `extract_image(path, image_index, output_path)`: Extract raw image data to disk.
- `replace_image(path, image_index, source_file)`: Replace image data with a new JPEG file.

### Engine Operations
- `save_vpx(path, output_path)`: Save the current state to disk.
- `reload_vpx(path)`: Revert in-memory changes to the disk state.
- `launch_vpx(path, play)`: Load the table directly inside Visual Pinball X (Play or Edit mode).

---

## File Structure

```
vpx-mcp/
│
├── biff_io.py        # Stream-based Reader/Writer for BIFF (Binary Interchange File Format)
├── vpx_file.py       # Core VPXFile class handling OLE containers, MAC generation, and element helpers
├── server.py         # FastMCP Server exposing functions as standard tool endpoints
└── docs/
    ├── VPX_FILE_FORMAT_NOTES.md  # Reverse-engineered format details: GameData count caching,
    │                             # the real MAC algorithm, point-list/shape semantics per item
    │                             # type, TriggerShape enum, naming convention
    └── BLUEPRINT_WORKFLOW.md     # How to populate a blank table from a Stern service manual
```

---

## Safety & Backups

> [!WARNING]
> Editing `.vpx` binary files directly can result in table corruption if BIFF layouts mismatch or stream sizes are corrupted. 
> Always save your edits to a **separate output path** or keep backups of your original `.vpx` tables before overwriting them.

---

## License

The parser and serialization modules include logic adapted from GPL-licensed projects (such as `vpx-lightmapper` by Vincent Bousquet). Please review license notices inside [biff_io.py](file:///n:/dev/vpx-mcp/biff_io.py) and related files for compliance details.
