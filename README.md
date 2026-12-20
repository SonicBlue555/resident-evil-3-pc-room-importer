# Resident Evil 3 PC Room Importer for Blender

Blender importer for Resident Evil 3 PC / Biohazard 3 rooms: RID cameras, the 640x480 BSS camera backgrounds and SCA collision shapes, read straight from the game ISO or an extracted game folder.

No game data is included: you need your own copy of Resident Evil 3 PC /
Biohazard 3 PC to use the importer.

Supported source: Resident Evil 3 PC / Biohazard 3 PC disc image (`.iso` with
`ROFS*.DAT` archives), or a folder containing the ISO or the extracted
`ROFS*.DAT` files.

## Features

- **Import Room picker** (floating dialog): set the **Source** (game folder or ISO), the source folder may contain the `.iso` or the extracted/installed `ROFS*.DAT` files; an ISO path can also be pasted directly.
- Pick a **Stage** (`STAGE1`..`STAGE7`; stages 6 and 7 are the RDT-only variations of stages 1 and 2), filter the **Room** dropdown with **Search**, choose the room and OK.
- Lists all **170 rooms** (`R100`..`R71B`) from the RDT archive inside the ISO (`DATA_J/RDT` / `DATA_AJ/RDT`; the archive with the most rooms wins).
- Imports the room's RID cameras with focus empties, `TRACK_TO` constraints and the real FOV (`fov >> 7`, 320x240 screen distance).
- **Import Backgrounds** loads each camera's 640x480 JPEG from the BSS archive (`DATA_A/ROFS8`), caches it as `<temp>\re3_pc_import\<source key>\ROOMCC.JPG`, creates a camera background image and one backdrop plane per camera (keyframed by camera index). Textures can be packed into the `.blend`.
- Stages 6/7 rooms reuse the stage 1/2 background JPEGs when their own are not present (the RID cameras match the base room).
- **Import Collision** builds the SCA collision shapes as a green wire mesh in metres: boxes, circles/ellipses (cylinders), Koban X/Z (stadium prisms), diagonal (Naname) half-boxes, slope/stairs ramps and flat floor markers. Each element uses its real bottom level (bottom-level byte x 1800 units) and top height (top Y in -100 steps, 1800 units = 1 m).
- **Create Camera Markers** adds one timeline marker `F_00`.. per camera; frames `0..N-1` select camera/background N.
- **Create Room Origin** (off by default) parents cameras, focus empties, backdrops and collision to a `ROOM_ORIGIN` empty.
- Per-room collections under `RE3 <ROOM>`: `<ROOM> Cameras`, `<ROOM> Backgrounds`, `<ROOM> Collisions`. Re-importing a room replaces its old collection and markers.
- N-panel **RE3 PC** tab: import button, **Toggle Background Mode** (backdrop planes vs camera background images), Viewport/Render visibility toggles per collection, **Collision Display: Wire / Textured** toggle.
- Preferences: default **Source**, **Background Cache Folder**, **Pack Textures into .blend**.

## Requirements

- Resident Evil 3 PC / Biohazard 3 PC data: a disc image (`.iso`) or a folder with `ROFS*.DAT` files (installed or extracted with a ROFS extractor). The RDT and BSS archives are found automatically; nothing else is needed.

## Installation

1. Open Blender.
2. `Edit > Preferences > Add-ons`.
3. Use `Install from Disk...` and select `re3_pc_import-0.2.0.zip` (from the Releases page).
4. Enable **Resident Evil 3 PC Room**.

## Usage

- `File > Import > Resident Evil 3 PC Room...` (or the **RE3 PC** tab in the 3D View N-panel -> **Import Room...**).
- Set **Source** to the game folder (the folder holding the game `.iso` or the extracted `ROFS*.DAT` files), to the ISO file itself, or to a folder with extracted `ROFS*.DAT` files.
- Choose the **Stage**, optionally type in **Search** (room code or stage), pick the **Room**, choose the toggles and press OK.
- The scene is set to 640x480 for the backdrop planes; use frame 0..N-1 (or the `F_xx` markers) to view each camera.

### Controls

- **Toggle Background Mode** - switches between backdrop planes (renderable) and camera background images (viewport only). Works on the active room.
- **Collision Display** - switches the room's collision shapes between green wire display and the emission material (textured display). The Collisions collection is hidden from renders by default; toggle its render icon to render the overlay.
- Collection rows in the panel toggle Viewport and Render visibility.
- Preferences:
  - `Source (Folder / ISO)` - saved automatically after an import.
  - `Background Cache Folder` - where extracted BSS JPEGs are cached; empty uses `<system temp>\re3_pc_import`.
  - `Pack Textures into .blend` - embeds the background images (default on).

## Data Notes

- Scale: **1800 game units = 1 metre**. PSX axes map to Blender as `(X, Z, -Y)`.
- RID cameras (RDT offset 7): 32-byte records `end u16, fov u16, pos s32 x3, target s32 x3, pri u32`; camera count is byte 1 of the RDT header.
- Backgrounds: `R<stage><room><camera>.JPG` in the BSS archive, 640x480, camera index in hex. 1527 JPEGs + 169 SLD mask files.
- SCA collision (RDT offset 6): 16-byte header `count u32, Cx s16, Cz s16, Cx s16, Cz s16, unknown u32` (the centroids feed the area masks in the element `type` word), then `count-1` 16-byte elements: `s16 x1,z1,x2,z2` rectangle corners; `u16 id` (shape = low 4 bits, orientation = bits 4-5, flag bit 6); `u16 type` (two 4-bit area masks for the main/copy centroid, plus shape flags); `u16 levels` (low byte bottom level in 1800-unit blocks, high byte top block); `s16 top_y` (collision top, negative up, multiples of 100). 5351 elements; 5271 render as shapes (44 flat zero-height floor markers, 80 inactive with a negative bottom level).
- Shape ids: 0 circle/ellipse, 1 box, 2 Koban X, 3 Koban Z, 4/6 diagonal half-box (orientation picks the solid corner), 9 slope and 10 stairs (ramp; orientation bit 1 = Z axis, bit 0 = rises toward negative axis), 5/7/8/11/12 fall back to boxes (rare: 3/17/26/3/5 elements).
- Verification: vertical extents and shapes were projected and rendered over R100 (boxes, ellipse cylinders, cabinet/crate heights), R102 (stairs ramp, trash-can cylinders) and R10A (diagonal half-box matching the shop-stoop corner); camera/background alignment was checked separately by projecting onto the real JPEGs and by rendering the backdrop planes over the collision overlay.

## Known Limits

- **SLD masks** (foreground mask TIMs per camera) are not imported yet; only the base JPG backgrounds are used.
- 20 rooms have cameras without a BSS JPEG (55 cameras in total; e.g. R416 has none, R219 misses 4, R117 misses 5). Those cameras still import and a warning lists them.
- R600 has no SCA collision elements in its RDT (its SCA header count is 1); a warning is reported.
- 80 SCA elements with a negative bottom level (in R118, R30A, R30B, R40E, R50A, R50B) are skipped as inactive/malformed. Shape ids 5, 7, 8, 11 and 12 are drawn as boxes because their exact primitives are not documented; they account for 54 of 5351 elements.
- Background JPGs are loaded as-is at 640x480; no upscaling, no mask compositing.
- Room names are plain codes (`R100` etc.); there is no friendly-name table.
- Only 2048-byte-per-sector `.iso` images are read directly (not 2352-byte `.bin`/`.cue`); extract the game or use an ISO.
- Stages 6/7 background fallback assumes the same trailing room digits as the base stage (verified for all 39 rooms: camera positions match R1xx/R2xx).

## License

GPL-3.0 — see [LICENSE](LICENSE).

The ROFS archive reader and LZSS unpacking follow the reevengi-tools format
[pmandin/reevengi-tools](https://github.com/pmandin/reevengi-tools) (GPL-2.0) and
the ROFS importer in [khasinski/parasite-eve-pc](https://github.com/khasinski/parasite-eve-pc);
the RE3 room formats (RDT/RID cameras, SCA collision, BSS backgrounds) follow the
format notes in [pmandin/reevengi](https://github.com/pmandin/reevengi) (GPL-2.0).

Resident Evil is a trademark of Capcom. This project is not affiliated with or
endorsed by Capcom and ships no game data.
