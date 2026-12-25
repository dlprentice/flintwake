# Flintwake MCP Tools Reference

> Auto-generated from `AgentCommands::build_tools_list_array()` - `23/23` tools, `10490` bytes (`~2998/3000` tokens), SHA-256 `f475526cef83d4e7`.

## Tool Catalog

| # | Tool | Description | Parameters |
|---|---|---|---|
| 1 | `scene_info` | Get active scene, viewport size, frame, SimClock ticks, and CPU/GPU render ms. | _none_ |
| 2 | `scene_tree` | List scene hierarchy with classes, paths, and 3D positions. | `max_depth` (integer), `max_nodes` (integer), `root_path` (string) |
| 3 | `node_inspect` | Inspect editable properties (including transform aliases) of a node. | `include_defaults` (boolean), `path` (string, req) |
| 4 | `node_set` | Set one or more typed properties on a node. | `path` (string, req), `set` (object, req) |
| 5 | `node_create` | Create a Node or instantiate a PackedScene under parent_path. | `class_name` (string), `name` (string), `parent_path` (string), `scene_path` (string) |
| 6 | `node_delete` | Delete a node and log the transaction. | `path` (string, req) |
| 7 | `scene_save` | Save your edits to .tscn/.scn. Check shared parts that scripts change and other files that setters write into. | `force` (boolean), `live` (boolean), `path` (string) |
| 8 | `scene_load` | Load scene with fresh resources and swap current_scene. render_valid then misses autoload shaders. | `path` (string, req) |
| 9 | `snapshot_create` | Create a durable Baku storage-property snapshot in the journal. | `label` (string) |
| 10 | `snapshot_restore` | Restore a snapshot with fresh resources (render_valid: see scene_load). | `snapshot_id` (string, req) |
| 11 | `snapshot_list` | List available snapshots recorded in the durable journal. | _none_ |
| 12 | `step_frames` | Advance N deterministic frames (exact only with --mcp-paused). | `count` (integer, req) |
| 13 | `capture_frame` | Capture offscreen viewport to PNG + in-memory artifact for visual diff. | `height` (integer), `inline` (boolean), `name` (string), `save_png` (boolean), `step` (integer), `width` (integer) |
| 14 | `input_inject` | Inject synthetic keyboard, mouse, focus, resize, or gamepad event. | `action` (string), `axis` (integer), `button` (integer), `device` (integer), `guid` (string), `height` (integer), `key` (string), `kind` (string, req), `name` (string), `physical_key` (string), `position` (array), `pressed` (boolean), `value` (number), `width` (integer) |
| 15 | `errors_tail` | Read recent engine errors/warnings. | `clear` (boolean), `max` (integer), `since_seq` (integer) |
| 16 | `scene_lint` | Run structural/3D geometry & UV lint checks on the active scene. | `check_clipping` (boolean), `check_uv` (boolean), `clip_epsilon` (number), `include_hidden` (boolean), `max_findings` (integer), `root_path` (string), `skip_hierarchy` (boolean), `skip_same_instance` (boolean), `uv_stretch_threshold` (number) |
| 17 | `visual_diff` | Compare two capture artifact IDs or bare PNG names in captures/ with LDR-FLIP. | `heatmap` (string), `overwrite` (boolean), `ppd` (number), `ref` (string, req), `test` (string, req) |
| 18 | `diag_viewports` | List viewports, update modes, ViewportTexture deps, waste flags, CPU/GPU ms. | _none_ |
| 19 | `render_pixel_probe` | Sample RGBA pixel/region + 3D Mesh/MultiMesh hits, material, flintwake_source. | `camera_fov` (number), `camera_look_at` (array), `camera_pos` (array), `max_hits` (integer), `radius` (integer), `step` (integer), `viewport` (string), `x` (integer, req), `y` (integer, req) |
| 20 | `replay_tape` | Record/save/load/play .gdtape inputs and bookmark/rewind Baku snapshots. | `bookmark` (string), `from_step` (integer), `label` (string), `name` (string), `op` (string, req), `overwrite` (boolean) |
| 21 | `render_inspect` | Switch debug_draw, inspect render_info, GPU/CPU pass timings, environment, lights. | `debug_draw` (string), `max_passes` (integer), `profile` (boolean), `step` (integer), `viewport` (string) |
| 22 | `orbit_sweep` | Capture multi-angle PNGs + contact sheet + manifest.json (bypasses LRU). | `center` (array), `count` (integer), `dir` (string), `elevations` (array), `fov` (number), `height` (number), `poses` (array), `radius` (number), `settle` (integer), `tile_width` (integer), `viewport` (string) |
| 23 | `asset_reload` | Hot-reload res:// .glb/.gltf, texture, or .gdshader/.gdshaderinc live. | `lint` (boolean), `paths` (array, req) |

## Parameter Details

### `scene_info`

Get active scene, viewport size, frame, SimClock ticks, and CPU/GPU render ms.

- _No parameters._

### `scene_tree`

List scene hierarchy with classes, paths, and 3D positions.

- `max_depth` (`integer`, optional): Max depth (default 6)
- `max_nodes` (`integer`, optional): Max nodes (default 200)
- `root_path` (`string`, optional): Start node path (default current_scene)

### `node_inspect`

Inspect editable properties (including transform aliases) of a node.

- `include_defaults` (`boolean`, optional): Include default values (default false)
- `path` (`string`, required): Node path relative to current_scene or /root

### `node_set`

Set one or more typed properties on a node.

- `path` (`string`, required): Target node path inside current_scene
- `set` (`object`, required): Property map; vectors as [x,y,z], colors as [r,g,b,a]/#hex, resources as res://

### `node_create`

Create a Node or instantiate a PackedScene under parent_path.

- `class_name` (`string`, optional): Core Node class name (e.g. MeshInstance3D, OmniLight3D)
- `name` (`string`, optional): Optional node name
- `parent_path` (`string`, optional): Parent node path (default current_scene)
- `scene_path` (`string`, optional): PackedScene res:// path to instantiate

### `node_delete`

Delete a node and log the transaction.

- `path` (`string`, required): Node path inside current_scene to delete

### `scene_save`

Save your edits to .tscn/.scn. Check shared parts that scripts change and other files that setters write into.

- `force` (`boolean`, optional): May overwrite changes or lose edits
- `live` (`boolean`, optional): Save the running state instead
- `path` (`string`, optional): Optional res:// or user:// .tscn/.scn path

### `scene_load`

Load scene with fresh resources and swap current_scene. render_valid then misses autoload shaders.

- `path` (`string`, required): Confined res:// or user:// .tscn/.scn path

### `snapshot_create`

Create a durable Baku storage-property snapshot in the journal.

- `label` (`string`, optional): Optional snapshot label

### `snapshot_restore`

Restore a snapshot with fresh resources (render_valid: see scene_load).

- `snapshot_id` (`string`, required): Opaque snapshot_id from snapshot_create/snapshot_list

### `snapshot_list`

List available snapshots recorded in the durable journal.

- _No parameters._

### `step_frames`

Advance N deterministic frames (exact only with --mcp-paused).

- `count` (`integer`, required): Process frames to advance (1..600)

### `capture_frame`

Capture offscreen viewport to PNG + in-memory artifact for visual diff.

- `height` (`integer`, optional): Optional resize height (requires step>=1)
- `inline` (`boolean`, optional): Also include base64 PNG image content block
- `name` (`string`, optional): Optional bare filename.png saved under journal captures/
- `save_png` (`boolean`, optional): Write PNG file to disk (default true; false=artifact-only)
- `step` (`integer`, optional): Frames to step before capture (0=last drawn, >=1=step+draw)
- `width` (`integer`, optional): Optional resize width (requires step>=1)

### `input_inject`

Inject synthetic keyboard, mouse, focus, resize, or gamepad event.

- `action` (`string`, optional): Action name or gamepad sub-op: connect|disconnect|button|axis
- `axis` (`integer`, optional): JoyAxis index (0..9)
- `button` (`integer`, optional): Mouse (1..9) or JoyButton (0..31)
- `device` (`integer`, optional): Gamepad device index (0..15)
- `guid` (`string`, optional)
- `height` (`integer`, optional)
- `key` (`string`, optional): Key name (kind=key)
- `kind` (`string`, required, enum: `key`|`action`|`mouse_button`|`mouse_motion`|`focus_in`|`focus_out`|`window_resize`|`gamepad`)
- `name` (`string`, optional)
- `physical_key` (`string`, optional)
- `position` (`array`, optional): [x,y] for mouse or [w,h] for window_resize
- `pressed` (`boolean`, optional): Pressed state (default true)
- `value` (`number`, optional): JoyAxis value (-1..1)
- `width` (`integer`, optional)

### `errors_tail`

Read recent engine errors/warnings.

- `clear` (`boolean`, optional): Clear returned records from ring
- `max` (`integer`, optional): Max records (default 64)
- `since_seq` (`integer`, optional): Return records with seq >= since_seq (default 0)

### `scene_lint`

Run structural/3D geometry & UV lint checks on the active scene.

- `check_clipping` (`boolean`, optional): Default true
- `check_uv` (`boolean`, optional): Default true
- `clip_epsilon` (`number`, optional): 0.0001..0.5 m (default 0.002)
- `include_hidden` (`boolean`, optional): Default false
- `max_findings` (`integer`, optional): 1..256 (default 64)
- `root_path` (`string`, optional): Subtree root path (default current_scene)
- `skip_hierarchy` (`boolean`, optional): Skip ancestor pairs (default true)
- `skip_same_instance` (`boolean`, optional): Skip sibling meshes inside same instanced scene (default true)
- `uv_stretch_threshold` (`number`, optional): 1.05..100 (default 3)

### `visual_diff`

Compare two capture artifact IDs or bare PNG names in captures/ with LDR-FLIP.

- `heatmap` (`string`, optional): Optional Magma output filename.png in captures/
- `overwrite` (`boolean`, optional): Allow replacing an existing heatmap file (default false)
- `ppd` (`number`, optional): Pixels per degree, 1..500 (default 67.0206)
- `ref` (`string`, required): Reference capture artifact_id or bare filename.png in captures/
- `test` (`string`, required): Test capture artifact_id or bare filename.png in captures/

### `diag_viewports`

List viewports, update modes, ViewportTexture deps, waste flags, CPU/GPU ms.

- _No parameters._

### `render_pixel_probe`

Sample RGBA pixel/region + 3D Mesh/MultiMesh hits, material, flintwake_source.

- `camera_fov` (`number`, optional)
- `camera_look_at` (`array`, optional)
- `camera_pos` (`array`, optional)
- `max_hits` (`integer`, optional): Max hits 1..32
- `radius` (`integer`, optional): Disk radius 0..16
- `step` (`integer`, optional): Pre-probe steps 0..60
- `viewport` (`string`, optional): SubViewport path
- `x` (`integer`, required): Pixel X
- `y` (`integer`, required): Pixel Y

### `replay_tape`

Record/save/load/play .gdtape inputs and bookmark/rewind Baku snapshots.

- `bookmark` (`string`, optional): Bookmark id/label (default latest)
- `from_step` (`integer`, optional, range `0..10000000`): Play start step
- `label` (`string`, optional): Bookmark label
- `name` (`string`, optional): Bare .gdtape in tapes/
- `op` (`string`, required, enum: `record_start`|`record_stop`|`save`|`load`|`play`|`play_stop`|`status`|`bookmark`|`rewind`)
- `overwrite` (`boolean`, optional): Replace on save

### `render_inspect`

Switch debug_draw, inspect render_info, GPU/CPU pass timings, environment, lights.

- `debug_draw` (`string`, optional, enum: `disabled`|`unshaded`|`lighting`|`overdraw`|`wireframe`|`normal_buffer`|`motion_vectors`|`internal_buffer`|`decal_atlas`|`cluster_omni_lights`|`cluster_spot_lights`|`voxel_gi_albedo`|`voxel_gi_lighting`)
- `max_passes` (`integer`, optional, range `1..128`): Max passes (default 48)
- `profile` (`boolean`, optional): Capture pass timings (default true)
- `step` (`integer`, optional, range `0..60`): Steps before sample
- `viewport` (`string`, optional): SubViewport path (default root)

### `orbit_sweep`

Capture multi-angle PNGs + contact sheet + manifest.json (bypasses LRU).

- `center` (`array`, optional)
- `count` (`integer`, optional, range `1..64`)
- `dir` (`string`, optional): slug or user:// dir
- `elevations` (`array`, optional)
- `fov` (`number`, optional)
- `height` (`number`, optional)
- `poses` (`array`, optional): {name,pos,look_at,fov}
- `radius` (`number`, optional)
- `settle` (`integer`, optional, range `1..8`)
- `tile_width` (`integer`, optional, range `64..1024`)
- `viewport` (`string`, optional): SubViewport path

### `asset_reload`

Hot-reload res:// .glb/.gltf, texture, or .gdshader/.gdshaderinc live.

- `lint` (`boolean`, optional)
- `paths` (`array`, required): res:// paths

## `node_set` Compact Variant Coercion

- Arrays coerce automatically by property type: `[x,y]` -> `Vector2`/`Vector2i`, `[x,y,z]` -> `Vector3`/`Vector3i`, `[x,y,z,w]` -> `Vector4`/`Quaternion`, `[r,g,b,a]` -> `Color` (also accepts `#RRGGBB`/`#RRGGBBAA`).
- Explicit tagged form: `{"t":"Vector3","v":[1,2,3]}`, `{"t":"Color","v":[1,0.5,0,1]}`; `Resource` properties accept confined `res://` or `user://` path strings directly (e.g. `"res://mat.tres"`).
- Atomic rollback: if any property in a `node_set` batch fails validation or assignment, earlier properties in the batch are automatically restored.
