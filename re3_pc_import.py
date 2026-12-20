"""Resident Evil 3 PC room import (SonicBlue).

Reads rooms straight from the Biohazard 3 / Resident Evil 3 PC release: the
ISO9660 disc image (or an extracted game folder) holds ROFS*.DAT archives.
The RDT archive has one R*.RDT per room (RE3 cameras + SCA collision) and the
BSS archive has one 640x480 JPEG background per camera (SLD masks not used).
Sixth/seventh-stage rooms are Mercenaries variations of stages 1/2 and reuse
their backgrounds.

    File > Import > Resident Evil 3 PC Room...
"""

bl_info = {
    "name": "Resident Evil 3 PC Room",
    "author": "SonicBlue",
    "version": (0, 2, 0),
    "blender": (4, 2, 0),
    "location": "File > Import > Resident Evil 3 PC Room",
    "description": "Import Resident Evil 3 PC room cameras, 640x480 camera backgrounds and "
                   "SCA collision shapes from the game ISO or folder",
    "category": "Import-Export",
}

import math
import re
import struct
import tempfile
from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, StringProperty
from mathutils import Vector

ROOT_PREFIX = "RE3"
SCREEN_W, SCREEN_H = 320, 240          # the RID fov is tuned for the 320x240 screen
BG_W, BG_H = 640, 480                  # PC backdrop JPGs
GAME_SCALE = 1.0 / 1800.0              # game units per metre
BACKDROP_DISTANCE = 100.0              # metres in front of the camera
SECTOR = 2048

# ---------------------------------------------------------------------------
# ROFS archive reader (reevengi-tools format): header -> folder -> encrypted
# key/LZSS blocks per file.
# ---------------------------------------------------------------------------

_K_BASE = (
    0x00E6, 0x01A4, 0x00E6, 0x01C5, 0x0130, 0x00E8, 0x03DB, 0x008B,
    0x0141, 0x018E, 0x03AE, 0x0139, 0x00F0, 0x027A, 0x02C9, 0x01B0,
    0x01F7, 0x0081, 0x0138, 0x0285, 0x025A, 0x015B, 0x030F, 0x0335,
    0x02E4, 0x01F6, 0x0143, 0x00D1, 0x0337, 0x0385, 0x007B, 0x00C6,
    0x0335, 0x0141, 0x0186, 0x02A1, 0x024D, 0x0342, 0x01FB, 0x03E5,
    0x01B0, 0x006D, 0x0140, 0x00C0, 0x0386, 0x016B, 0x020B, 0x009A,
    0x0241, 0x00DE, 0x015E, 0x035A, 0x025B, 0x0154, 0x0068, 0x02E8,
    0x0321, 0x0071, 0x01B0, 0x0232, 0x02D9, 0x0263, 0x0164, 0x0290,
)


def _u32(data, off):
    return struct.unpack_from("<I", data, off)[0]


class _Rofs:
    """One ROFS*.DAT archive: an ISO extent or a file on disk."""

    def __init__(self, path, base, size, label):
        self.path = str(path)
        self.base = base
        self.size = size
        self.label = label

    def _read(self, f, off, n):
        if off < 0 or n < 0 or off + n > self.size:
            raise ValueError(f"{self.label}: read outside the archive")
        f.seek(self.base + off)
        data = f.read(n)
        if len(data) != n:
            raise ValueError(f"{self.label}: short read")
        return data

    def read(self, off, n):
        with open(self.path, "rb") as f:
            return self._read(f, off, n)


def _rofs_names(arch):
    """(first folder name, second folder name, directory offset)."""
    hdr = arch.read(0, 4096)
    if _u32(hdr, 0) != 3 or _u32(hdr, 4) != 1:
        raise ValueError(f"{arch.label}: not a ROFS archive")
    p = 21
    end = hdr.find(b"\0", p)
    if end <= p:
        raise ValueError(f"{arch.label}: bad folder name")
    name1 = hdr[p:end].decode("latin1")
    p = end + 1
    if p + 8 >= 4096:
        raise ValueError(f"{arch.label}: bad header")
    dir_off = _u32(hdr, p) * 8
    p += 8
    end = hdr.find(b"\0", p)
    if end <= p:
        raise ValueError(f"{arch.label}: bad folder name")
    name2 = hdr[p:end].decode("latin1")
    return name1, name2, dir_off


def _rofs_list(arch, dir_off):
    """[(name, offset, stored size)] for the archive's file directory."""
    if dir_off + 4 > arch.size:
        raise ValueError(f"{arch.label}: directory outside the archive")
    count = _u32(arch.read(dir_off, 4), 0)
    if count > 8192:
        raise ValueError(f"{arch.label}: too many files")
    data = arch.read(dir_off, min(1 << 20, arch.size - dir_off))
    q = 4
    out = []
    for _ in range(count):
        if q + 9 > len(data):
            raise ValueError(f"{arch.label}: folder cut short")
        off = _u32(data, q) * 8
        size = _u32(data, q + 4)
        q += 8
        end = data.find(b"\0", q)
        if end < 0 or off + 16 > arch.size:
            raise ValueError(f"{arch.label}: bad file entry")
        out.append((data[q:end].decode("latin1"), off, size))
        q = end + 1
    return out


def _rofs_decrypt(buf, key):
    key &= 0xFFFFFFFF

    def nxt():
        nonlocal key
        key = (key * 0x5D588B65 + 0x8000000B) & 0xFFFFFFFF
        return key >> 24

    xor_key = nxt()
    base = nxt() % 0x3F
    run = 0
    out = bytearray(len(buf))
    for i, b in enumerate(buf):
        if run > _K_BASE[base]:
            base = nxt() % 0x3F
            xor_key = nxt()
            run = 0
        out[i] = b ^ xor_key
        run += 1
    return bytes(out)


def _rofs_depack(src, limit=32768):
    """LZSS unpack one <=32 KiB block (reevengi-tools algorithm)."""
    tmp = bytearray(4096 + 256)
    for i in range(256):
        tmp[i * 16:i * 16 + 16] = bytes([i]) * 16
    out = bytearray()
    si = ti = nbit = 0
    n = len(src)
    while si < n and len(out) < limit:
        nbit += 1
        v = (src[si] << nbit) & 0xFFFF
        si += 1
        if si < n:
            v |= src[si] >> (8 - nbit)
        if nbit == 8:
            si += 1
            nbit = 0
        if not (v & 0x100):
            b = v & 0xFF
            out.append(b)
            tmp[ti] = b
            ti += 1
        else:
            v2 = (src[si] << nbit) & 0xFF if si < n else 0
            si += 1
            if si < n:
                v2 |= src[si] >> (8 - nbit)
            ln = (v2 & 0x0F) + 2
            start = ((v2 >> 4) & 0xFFF) | ((v & 0xFF) << 4)
            if ln > limit - len(out):
                ln = limit - len(out)
            chunk = bytes(tmp[start:start + ln])
            if len(chunk) < ln:
                chunk += bytes(ln - len(chunk))
            out += chunk
            tmp[ti:ti + ln] = chunk
            ti += ln
        if ti >= 4096:
            ti = 0
    return bytes(out)


def _rofs_read(arch, off):
    """Decrypt + unpack a file from a ROFS archive."""
    with open(arch.path, "rb") as f:
        head = arch._read(f, off, 16)
        hoff, keys, length = struct.unpack_from("<HHI", head, 0)
        ident = bytes(head[8 + i] ^ head[15] for i in range(8)).split(b"\0")[0]
        packed = ident == b"Hi_Comp"
        if keys == 0 or keys > 4096 or hoff < 16 + 8 * keys or length > (64 << 20):
            raise ValueError(f"{arch.label}: bad file header")
        tab = arch._read(f, off + 16, 8 * keys)
        keys_l = struct.unpack_from("<%dI" % keys, tab, 0)
        lens_l = struct.unpack_from("<%dI" % keys, tab, 4 * keys)
        at = off + hoff
        buf = bytearray()
        for k in range(keys):
            if len(buf) >= length:
                break
            if not lens_l[k] or lens_l[k] > 65536:
                raise ValueError(f"{arch.label}: bad block size")
            blk = arch._read(f, at, lens_l[k])
            at += lens_l[k]
            dec = _rofs_decrypt(blk, keys_l[k])
            if packed:
                buf += _rofs_depack(dec, min(32768, length - len(buf)))
            else:
                take = min(len(dec), length - len(buf))
                buf += dec[:take]
    if len(buf) < length:
        raise ValueError(f"{arch.label}: packed file came out short")
    return bytes(buf[:length])


def _iso_dir_entries(f, lba, size):
    f.seek(lba * SECTOR)
    data = f.read(size)
    out = []
    pos = 0
    while pos + 34 <= len(data):
        rec_len = data[pos]
        if rec_len == 0:
            pos = (pos // SECTOR + 1) * SECTOR
            continue
        rec = data[pos:pos + rec_len]
        name_len = rec[32]
        name = rec[33:33 + name_len].decode("latin1")
        if name not in ("\x00", "\x01"):
            name = name.split(";")[0]
            out.append((name, _u32(rec, 2), _u32(rec, 10), rec[25]))
        pos += rec_len
    return out


def _iso_archives(iso_path):
    with open(iso_path, "rb") as f:
        f.seek(16 * SECTOR)
        pvd = f.read(SECTOR)
        if len(pvd) < SECTOR or pvd[1:6] != b"CD001":
            raise ValueError(f"{iso_path.name} is not an ISO9660 disc image")
        root = pvd[156:190]
        entries = _iso_dir_entries(f, _u32(root, 2), _u32(root, 10))
    archives = []
    for name, lba, size, flags in entries:
        m = re.match(r"(?i)^rofs(\d+)\.dat$", name)
        if m and not (flags & 2) and size > 0:
            while archives and archives[-1][0] == int(m.group(1)):
                archives.pop()
            archives.append((int(m.group(1)), _Rofs(iso_path, lba * SECTOR, size, name.upper())))
    return archives


def _source_archives(src):
    """ROFS archives from a disc image or game folder, plus the resolved file/folder."""
    if src.is_file():
        archives = _iso_archives(src)
        if not archives:
            raise ValueError(f"{src.name}: no ROFS*.DAT archives found on the image")
        return archives, src
    if not src.is_dir():
        raise ValueError(f"{src}: source not found")
    rofs_files = []
    for p in sorted(src.iterdir()):
        m = re.match(r"(?i)^rofs(\d+)\.dat$", p.name)
        if p.is_file() and m:
            rofs_files.append((int(m.group(1)), p))
    if rofs_files:
        archives = [
            (num, _Rofs(p, 0, p.stat().st_size, p.name.upper()))
            for num, p in sorted(rofs_files)
        ]
        return archives, src
    isos = sorted(p for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".iso")
    if len(isos) == 1:
        archives = _iso_archives(isos[0])
        if not archives:
            raise ValueError(f"{isos[0].name}: no ROFS*.DAT archives found on the image")
        return archives, isos[0]
    if len(isos) > 1:
        raise ValueError("multiple .iso files in the folder; set Source to one ISO or extract the game")
    raise ValueError("no ROFS*.DAT files or .iso image in the folder")


def _source_key(resolved, archives):
    if resolved.is_file():
        base = f"{resolved.stem}_{resolved.stat().st_size:x}"
    else:
        base = f"{resolved.name}_{sum(a.size for _n, a in archives):x}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", base)[:80] or "default"


# ---------------------------------------------------------------------------
# RDT3 parsing: cameras (RID, offset 7) and collision (SCA, offset 6)
# SCA element: s16 x1,z1,x2,z2; u16 id (shape = id & 15, ori = (id >> 4) & 3);
# u16 type; u16 levels (low byte bottom level, high byte top level); s16 top_y
# (negative up, -100 steps). Bottom Z = bottom level (1800 units = 1 m), top Z = -top_y / 1800.
# ---------------------------------------------------------------------------

def _s16(value):
    return value - 0x10000 if value >= 0x8000 else value


def _rdt_cameras(data):
    if len(data) < 0x5C:
        raise ValueError("RDT file is too short")
    ncam = data[1]
    offs = struct.unpack_from("<21I", data, 8)
    rid = offs[7]
    if ncam <= 0 or rid + ncam * 32 > len(data):
        raise ValueError(f"invalid camera table (nCam={ncam}, pRcut=0x{rid:X})")
    return [struct.unpack_from("<HHiiiiiiI", data, rid + i * 32) for i in range(ncam)]


def _rdt_sca(data):
    if len(data) < 0x5C:
        return []
    so = struct.unpack_from("<21I", data, 8)[6]
    if so == 0 or so + 16 > len(data):
        return []
    count = _u32(data, so)
    if not (2 <= count <= 10000) or so + 16 + (count - 1) * 16 > len(data):
        return []
    return [
        struct.unpack_from("<hhhhHHHH", data, so + 16 + i * 16)
        for i in range(count - 1)
    ]


# ---------------------------------------------------------------------------
# Room picker state: scan the source for RDT rooms and BSS backgrounds
# ---------------------------------------------------------------------------

_ROOMS = {}
_SCAN = {
    "source": "",
    "error": "",
    "stages": [],
    "key": "",
    "bss": None,
    "bss_files": {},
}
# Blender stores operator enum values as list indices: track the chosen codes.
_SEL = {"stage": "", "room": ""}


def _room_stage(room):
    if len(room) == 4 and room[0] == "R" and room[1] in "1234567":
        return f"STAGE{room[1]}"
    return ""


def _scan_source(source):
    source = str(source) if source else ""
    _ROOMS.clear()
    _SCAN.update({"source": source, "error": "", "stages": [], "key": "", "bss": None, "bss_files": {}})
    if not source:
        _SCAN["error"] = "set the Resident Evil 3 PC folder (with the game ISO or ROFS*.DAT files)"
        return
    try:
        src = Path(source)
        if not src.exists():
            raise ValueError(f"source not found: {source}")
        archives, resolved = _source_archives(src)
        rdt_candidates = []
        bss_candidates = []
        for num, arch in archives:
            try:
                _name1, name2, dir_off = _rofs_names(arch)
            except ValueError:
                continue
            tag = name2.upper()
            if tag == "RDT":
                rdt_candidates.append((num, arch, dir_off))
            elif tag == "BSS":
                bss_candidates.append((num, arch, dir_off))
        if not rdt_candidates:
            raise ValueError("no RDT archive (DATA_*/RDT) in the ROFS files")
        chosen = None
        rdt_files = []
        for _num, arch, dir_off in rdt_candidates:
            ents = _rofs_list(arch, dir_off)
            files = [(n, o) for n, o, _s in ents if n.upper().endswith(".RDT")]
            if chosen is None or len(files) > len(rdt_files):
                chosen, rdt_files = arch, files
        for name, off in rdt_files:
            room = name[:-4].upper()
            stage = _room_stage(room)
            if stage and (stage, room) not in _ROOMS:
                _ROOMS[(stage, room)] = {"stage": stage, "room": room, "arch": chosen, "off": off}
        if not _ROOMS:
            raise ValueError("no R*.RDT rooms found in the RDT archive")
        best_bss = None
        best_files = {}
        for _num, arch, dir_off in bss_candidates:
            ents = _rofs_list(arch, dir_off)
            files = {n.upper(): o for n, o, _s in ents if n.upper().endswith((".JPG", ".SLD"))}
            if len(files) > len(best_files):
                best_bss, best_files = arch, files
        _SCAN["bss"] = best_bss
        _SCAN["bss_files"] = best_files
        _SCAN["key"] = _source_key(resolved, archives)
        _SCAN["stages"] = sorted({row["stage"] for row in _ROOMS.values()})
    except (OSError, ValueError, struct.error) as exc:
        _ROOMS.clear()
        _SCAN["error"] = str(exc)


def _filtered_rooms(search, stage=None):
    terms = [t for t in (search or "").lower().split() if t]
    stages = _SCAN.get("stages") or []
    if not stage and stages:
        stage = stages[0]
    items = []
    for row in _ROOMS.values():
        if stage and row["stage"] != stage:
            continue
        hay = f"{row['room']} {row['stage']}".lower()
        if terms and not all(t in hay for t in terms):
            continue
        items.append((row["room"], row["room"], row["stage"]))
    items.sort(key=lambda it: it[0])
    return items


def _stage_items(self, context):
    stages = _SCAN.get("stages") or []
    return [
        (s, s, f"Stage {s[5:]}" + (" (variation of stage 1)" if s[5:] == "6" else
                                    " (variation of stage 2)" if s[5:] == "7" else ""))
        for s in stages
    ] or [("__none__", "(no stages)", "")]


def _room_items(self, context):
    items = _filtered_rooms(getattr(self, "search", ""), getattr(self, "stage", ""))
    return items or [("__none__", "(no room matches)", "")]


def _select_room(self):
    items = _filtered_rooms(getattr(self, "search", ""), getattr(self, "stage", ""))
    if not items:
        _SEL["room"] = ""
        try:
            self.room = "__none__"
        except Exception:
            pass
        return
    code = _SEL["room"]
    target = code if any(it[0] == code for it in items) else items[0][0]
    _SEL["room"] = target
    if getattr(self, "room", None) != target:
        try:
            self.room = target
        except Exception:
            pass


def _room_changed(self, context):
    value = getattr(self, "room", "")
    if value and value != "__none__":
        _SEL["room"] = value


def _search_changed(self, context):
    _select_room(self)


def _stage_changed(self, context):
    value = getattr(self, "stage", "")
    if value and value != "__none__":
        _SEL["stage"] = value
    _select_room(self)


def _pick_stage(self):
    stages = _SCAN.get("stages") or []
    if stages:
        target = _SEL["stage"] if _SEL["stage"] in stages else stages[0]
        _SEL["stage"] = target
    else:
        target = "__none__"
    if getattr(self, "stage", None) != target:
        try:
            self.stage = target
        except Exception:
            pass


def _source_changed(self, context):
    _scan_source(bpy.path.abspath(self.source) if self.source else "")
    _pick_stage(self)
    _select_room(self)


def _ensure_source(self):
    source = bpy.path.abspath(self.source) if self.source else ""
    if source != _SCAN["source"] or (not _ROOMS and not _SCAN["error"]):
        _source_changed(self, None)
    return source


# ---------------------------------------------------------------------------
# Progress / prefs
# ---------------------------------------------------------------------------

_PROGRESS_STATE = {"active": False, "factor": 0.0, "text": ""}


def _draw_status_progress(self, context):
    if not _PROGRESS_STATE["active"]:
        return
    row = self.layout.row()
    row.progress(factor=_PROGRESS_STATE["factor"], text=_PROGRESS_STATE["text"])


def _progress(wm, value, redraw=False, text=None):
    wm.progress_update(value)
    _PROGRESS_STATE["active"] = True
    _PROGRESS_STATE["factor"] = max(0.0, min(1.0, value / 100.0))
    if text is not None:
        _PROGRESS_STATE["text"] = text
        try:
            bpy.context.workspace.status_text_set(text)
        except Exception:
            pass
    if redraw and not bpy.app.background and bpy.context.window is not None:
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except Exception:
            pass


def _progress_end(wm):
    wm.progress_end()
    _PROGRESS_STATE["active"] = False
    try:
        bpy.context.workspace.status_text_set(None)
    except Exception:
        pass
    if not bpy.app.background and bpy.context.window is not None:
        try:
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        except Exception:
            pass


def _addon_prefs(context):
    entry = context.preferences.addons.get(__name__)
    return entry.preferences if entry else None


def _capture_camera_views():
    saved = []
    try:
        windows = bpy.context.window_manager.windows
    except Exception:
        return saved
    for window in windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type != "VIEW_3D" or space.region_3d is None:
                    continue
                r3d = space.region_3d
                if r3d.view_perspective == "CAMERA":
                    saved.append((area, r3d.view_camera_zoom, tuple(r3d.view_camera_offset)))
    return saved


def _restore_camera_views(saved):
    if not saved or bpy.context.scene.camera is None:
        return
    for area, zoom, offset in saved:
        for space in area.spaces:
            if space.type != "VIEW_3D" or space.region_3d is None:
                continue
            r3d = space.region_3d
            r3d.view_perspective = "CAMERA"
            r3d.view_camera_zoom = zoom
            r3d.view_camera_offset = offset
        area.tag_redraw()


# ---------------------------------------------------------------------------
# Blender scene building
# ---------------------------------------------------------------------------

def _to_blender(x, y, z):
    # PSX axes: X east, Y down, Z north -> Blender X east, Y north, Z up.
    return Vector((x * GAME_SCALE, z * GAME_SCALE, -y * GAME_SCALE))


def _action_fcurves(action):
    if action is None:
        return []
    try:
        curves = list(getattr(action, "fcurves", None) or [])
    except Exception:
        curves = []
    if curves:
        return curves
    curves = []
    for layer in getattr(action, "layers", []):
        for strip in getattr(layer, "strips", []):
            for bag in getattr(strip, "channelbags", []):
                curves.extend(bag.fcurves)
    return curves


def _remove_collection(coll):
    for child in list(coll.children):
        _remove_collection(child)
    for obj in list(coll.objects):
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if data is not None and getattr(data, "users", 0) == 0:
            if isinstance(data, bpy.types.Mesh):
                bpy.data.meshes.remove(data)
            elif isinstance(data, bpy.types.Camera):
                bpy.data.cameras.remove(data)
    bpy.data.collections.remove(coll)


def _room_root(room):
    for coll in bpy.data.collections:
        if coll.get("re3_room") == room and coll.name.startswith(f"{ROOT_PREFIX} "):
            return coll
    return None


def _jpg_entry(room, cam):
    """BSS JPEG name for a camera; Mercenaries rooms reuse stage 1/2 images."""
    files = _SCAN.get("bss_files") or {}
    if not files:
        return None
    name = f"{room}{cam:02X}.JPG"
    if name in files:
        return name
    if len(room) == 4 and room[1] in "67":
        base = ("R1" if room[1] == "6" else "R2") + room[2:]
        alt = f"{base}{cam:02X}.JPG"
        if alt in files:
            return alt
    return None


def _bg_file(jpg_name, cache_dir, key):
    """Extract a BSS JPEG to the cache folder (once per source)."""
    barch = _SCAN.get("bss")
    files = _SCAN.get("bss_files") or {}
    off = files.get(jpg_name)
    if barch is None or off is None:
        raise ValueError(f"{jpg_name}: background not in the BSS archive")
    folder = cache_dir / (key or "default")
    path = folder / jpg_name
    if not path.is_file() or path.stat().st_size == 0:
        data = _rofs_read(barch, off)
        if not data.startswith(b"\xff\xd8"):
            raise ValueError(f"{jpg_name}: not a JPEG")
        folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return path


def _bg_image(path, pack):
    img = bpy.data.images.load(str(path), check_existing=True)
    name = f"{path.stem} BG"
    if img.name != name:
        try:
            img.name = name
        except Exception:
            pass
    if pack and img.packed_file is None:
        img.pack()
    return img


def _bg_material(name, image):
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = image
    tex.interpolation = "Closest"
    tex.extension = "CLIP"
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Strength"].default_value = 1.0
    nt.links.new(tex.outputs["Color"], em.inputs["Color"])
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    return mat


def _add_backdrop(coll, cam_obj, room, index, image, screen):
    dist = BACKDROP_DISTANCE
    w = dist * SCREEN_W / screen
    h = dist * SCREEN_H / screen
    verts = [(-w / 2, -h / 2, 0), (w / 2, -h / 2, 0), (w / 2, h / 2, 0), (-w / 2, h / 2, 0)]
    mesh = bpy.data.meshes.new(f"{room} BG.{index:02d}")
    mesh.from_pydata(verts, [], [(0, 1, 2, 3)])
    mesh.update()
    uv = mesh.uv_layers.new(name="UVMap")
    for loop, co in zip(mesh.loops, [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]):
        uv.data[loop.index].uv = co
    obj = bpy.data.objects.new(mesh.name, mesh)
    coll.objects.link(obj)
    obj.parent = cam_obj
    obj.location = (0.0, 0.0, -dist)
    obj.hide_select = True
    obj["re3_room"] = room
    obj["re3_cam"] = index
    obj["re3_backdrop"] = True
    obj.data.materials.append(_bg_material(f"{mesh.name} MAT", image))
    return obj


def _keyframe_backdrops(planes, ncam):
    for obj in planes:
        ci = obj["re3_cam"]
        prev = None
        for frame in range(ncam):
            vis = frame == ci
            if vis != prev:
                obj.hide_viewport = not vis
                obj.hide_render = not vis
                obj.keyframe_insert("hide_viewport", frame=frame)
                obj.keyframe_insert("hide_render", frame=frame)
                prev = vis
        ad = obj.animation_data
        for fc in _action_fcurves(ad.action if ad else None):
            for kp in fc.keyframe_points:
                kp.interpolation = "CONSTANT"


def _make_camera(room, index, cam, cams_coll, origin):
    _end, fov, x, y, z, tx, ty, tz, _pri = cam
    pos = _to_blender(x, y, z)
    focus = bpy.data.objects.new(f"{room} Focus.{index:02d}", None)
    focus.empty_display_type = "PLAIN_AXES"
    focus.empty_display_size = 0.5
    focus.location = _to_blender(tx, ty, tz)
    focus["re3_room"] = room
    focus["re3_focus"] = True
    focus["re3_cam"] = index
    cams_coll.objects.link(focus)
    if origin is not None:
        focus.parent = origin

    cam_data = bpy.data.cameras.new(f"{room} Cam.{index:02d}")
    cam_data.sensor_fit = "HORIZONTAL"
    screen = fov >> 7
    if screen > 0:
        cam_data.angle = 2.0 * math.atan((SCREEN_W / 2.0) / screen)
    cam_data.clip_start = 0.1
    cam_data.clip_end = 1000.0
    cam_data.show_background_images = False

    cam_obj = bpy.data.objects.new(cam_data.name, cam_data)
    cam_obj.location = pos
    cam_obj.show_name = True
    cam_obj["re3_room"] = room
    cam_obj["re3_camera"] = True
    cam_obj["re3_cam"] = index
    cam_obj["re3_fov"] = fov
    cams_coll.objects.link(cam_obj)
    if origin is not None:
        cam_obj.parent = origin
    track = cam_obj.constraints.new("TRACK_TO")
    track.target = focus
    track.track_axis = "TRACK_NEGATIVE_Z"
    track.up_axis = "UP_Y"
    return cam_obj, screen


def _prism(points, z0, z1):
    """Extrude a footprint polygon [(x, y), ...] (metres) from z0 to z1."""
    n = len(points)
    verts = [(px, py, z0) for px, py in points] + [(px, py, z1) for px, py in points]
    faces = [tuple(range(n)), tuple(range(2 * n - 1, n - 1, -1))]
    for i in range(n):
        j = (i + 1) % n
        faces.append((i, j, n + j, n + i))
    return verts, faces


def _box(x0, y0, x1, y1, z0, z1):
    return _prism([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], z0, z1)


def _ellipse_points(x0, y0, x1, y1, segments=20):
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    rx, ry = (x1 - x0) / 2.0, (y1 - y0) / 2.0
    return [(cx + rx * math.cos(2.0 * math.pi * i / segments),
             cy + ry * math.sin(2.0 * math.pi * i / segments)) for i in range(segments)]


def _stadium_points_x(x0, y0, x1, y1, r, segments=10):
    cy = (y0 + y1) / 2.0
    left, right = x0 + r, x1 - r
    pts = []
    for i in range(segments + 1):
        a = -math.pi / 2.0 + math.pi * i / segments
        pts.append((right + r * math.cos(a), cy + r * math.sin(a)))
    for i in range(segments + 1):
        a = math.pi / 2.0 + math.pi * i / segments
        pts.append((left + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _stadium_points_z(x0, y0, x1, y1, r, segments=10):
    cx = (x0 + x1) / 2.0
    near, far = y0 + r, y1 - r
    pts = []
    for i in range(segments + 1):
        a = math.pi * i / segments
        pts.append((cx + r * math.cos(a), far + r * math.sin(a)))
    for i in range(segments + 1):
        a = math.pi + math.pi * i / segments
        pts.append((cx + r * math.cos(a), near + r * math.sin(a)))
    return pts


def _wedge(x0, y0, x1, y1, z0, z1, along_z, rises_negative):
    """Right-angled ramp: low at one edge (z0) rising to a ridge at the opposite edge (z1)."""
    b = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0)]
    if not along_z:
        if not rises_negative:   # high at +X (x1, y0..y1)
            r0, r1 = (x1, y0, z1), (x1, y1, z1)
            verts = b + [r0, r1]
            faces = [(0, 1, 2, 3), (1, 2, 5, 4), (0, 3, 5, 4), (0, 4, 1), (3, 2, 5)]
        else:                    # high at -X (x0, y0..y1)
            r0, r1 = (x0, y0, z1), (x0, y1, z1)
            verts = b + [r0, r1]
            faces = [(0, 1, 2, 3), (3, 0, 4, 5), (1, 2, 5, 4), (0, 1, 4), (2, 3, 5)]
    elif not rises_negative:     # high at +Y (y1, x0..x1)
        r0, r1 = (x0, y1, z1), (x1, y1, z1)
        verts = b + [r0, r1]
        faces = [(0, 1, 2, 3), (2, 3, 4, 5), (0, 1, 5, 4), (0, 4, 3), (1, 2, 5)]
    else:                        # high at -Y (y0, x0..x1)
        r0, r1 = (x0, y0, z1), (x1, y0, z1)
        verts = b + [r0, r1]
        faces = [(0, 1, 2, 3), (0, 1, 5, 4), (2, 3, 4, 5), (3, 0, 4), (1, 2, 5)]
    return verts, faces


def _diagonal(x0, y0, x1, y1, z0, z1, ori):
    """Half-box triangle: bit0 picks the X side, bit1 the Y side of the solid corner."""
    xs = x1 if (ori & 1) else x0
    ys = y1 if (ori & 2) else y0
    if (ori & 1) and (ori & 2):
        pts = [(x0, y1), (x1, y1), (x1, y0)]
    elif (ori & 2):
        pts = [(x0, y0), (x0, y1), (x1, y1)]
    elif (ori & 1):
        pts = [(x0, y0), (x1, y0), (x1, y1)]
    else:
        pts = [(x0, y0), (x1, y0), (x0, y1)]
    return _prism(pts, z0, z1)


def _sca_piece(rec):
    """One RE3 SCA element -> (verts, faces) in metres, or None if inactive/invalid."""
    x1, z1, x2, z2, ident, _typ, levels, top = rec
    shape = ident & 0xF
    ori = (ident >> 4) & 3
    bot = levels & 0xFF
    if bot > 127:
        bot -= 256
    zb = float(bot)                      # bottom level: 1800 units = 1 m
    zt = -_s16(top) * GAME_SCALE         # top: world Y (negative up) in metres
    if zt + 1e-6 < zb or zt > 64.0 or bot < 0:
        return None
    flat = abs(zt - zb) < 1e-6
    xa, xb = sorted((x1, x2))
    ya, yb = sorted((z1, z2))
    x0, x1m = xa * GAME_SCALE, xb * GAME_SCALE
    y0, y1m = ya * GAME_SCALE, yb * GAME_SCALE
    if x1m <= x0 or y1m <= y0:
        return None
    w, d = x1m - x0, y1m - y0
    poly = None
    if shape == 0:                       # circle / ellipse
        poly = _ellipse_points(x0, y0, x1m, y1m)
    elif shape == 2 and w >= d:          # koban X (oblong along X)
        poly = _stadium_points_x(x0, y0, x1m, y1m, d / 2.0)
    elif shape == 3 and d >= w:          # koban Z (oblong along Z)
        poly = _stadium_points_z(x0, y0, x1m, y1m, w / 2.0)
    elif shape in (0, 2, 3):
        poly = _ellipse_points(x0, y0, x1m, y1m)
    if flat:
        if poly is None:
            if shape in (4, 6):
                xs = x1m if (ori & 1) else x0
                ys = y1m if (ori & 2) else y0
                if (ori & 1) and (ori & 2):
                    poly = [(x0, y1m), (x1m, y1m), (x1m, y0)]
                elif (ori & 2):
                    poly = [(x0, y0), (x0, y1m), (x1m, y1m)]
                elif (ori & 1):
                    poly = [(x0, y0), (x1m, y0), (x1m, y1m)]
                else:
                    poly = [(x0, y0), (x1m, y0), (x0, y1m)]
            else:
                poly = [(x0, y0), (x1m, y0), (x1m, y1m), (x0, y1m)]
        verts = [(px, py, zb) for px, py in poly]
        return verts, [tuple(range(len(verts)))]
    if poly is not None:
        return _prism(poly, zb, zt)
    if shape in (4, 6):                  # diagonal (naname) half box
        return _diagonal(x0, y0, x1m, y1m, zb, zt, ori)
    if shape in (9, 10):                 # slope / stairs: ramp along X or Z
        return _wedge(x0, y0, x1m, y1m, zb, zt, bool(ori & 2), bool(ori & 1))
    return _box(x0, y0, x1m, y1m, zb, zt)  # box and unknown special shapes


def _collision_material():
    mat = bpy.data.materials.get("RE3 Collision")
    if mat is None:
        mat = bpy.data.materials.new("RE3 Collision")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out = nt.nodes.new("ShaderNodeOutputMaterial")
        em = nt.nodes.new("ShaderNodeEmission")
        em.inputs["Color"].default_value = (0.0, 1.0, 0.4, 1.0)
        em.inputs["Strength"].default_value = 1.5
        nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
        mat.diffuse_color = (0.0, 1.0, 0.4, 1.0)
    return mat


def _add_collision(coll, room, sca, origin):
    verts = []
    faces = []
    for rec in sca:
        piece = _sca_piece(rec)
        if piece is None:
            continue
        pv, pf = piece
        base = len(verts)
        verts.extend(pv)
        faces.extend(tuple(base + i for i in f) for f in pf)
    if not faces:
        return None, 0
    mesh = bpy.data.meshes.new(f"{room} Collision")
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    obj = bpy.data.objects.new(mesh.name, mesh)
    coll.objects.link(obj)
    if origin is not None:
        obj.parent = origin
    obj.display_type = "WIRE"
    obj.color = (0.0, 1.0, 0.4, 1.0)
    obj["re3_room"] = room
    obj["re3_collision"] = True
    obj.data.materials.append(_collision_material())
    return obj, len(faces)


def _set_wireframe_object_color():
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type != "VIEW_3D":
                continue
            for space in area.spaces:
                if space.type == "VIEW_3D":
                    try:
                        space.shading.wireframe_color_type = "OBJECT"
                    except Exception:
                        pass
            area.tag_redraw()


def import_room(row, options, context, prefs, cache_dir, progress=None):
    room = row["room"]
    stage = row["stage"]
    rdt = _rofs_read(row["arch"], row["off"])
    cams = _rdt_cameras(rdt)
    ncam = len(cams)
    sca = _rdt_sca(rdt)
    warnings = []

    for marker in list(context.scene.timeline_markers):
        cam = marker.camera
        if cam is not None and cam.get("re3_room") == room:
            context.scene.timeline_markers.remove(marker)
    old = _room_root(room)
    if old is not None:
        _remove_collection(old)

    root = bpy.data.collections.new(f"{ROOT_PREFIX} {room}")
    context.scene.collection.children.link(root)
    root["re3_room"] = room
    root["re3_stage"] = stage
    cams_coll = bpy.data.collections.new(f"{room} Cameras")
    bg_coll = bpy.data.collections.new(f"{room} Backgrounds")
    col_coll = bpy.data.collections.new(f"{room} Collisions")
    for child in (cams_coll, bg_coll, col_coll):
        root.children.link(child)
    col_coll.hide_render = True

    origin = None
    if options.get("origin"):
        origin = bpy.data.objects.new(f"{room}_ORIGIN", None)
        origin.empty_display_type = "PLAIN_AXES"
        origin.empty_display_size = 1.0
        origin["re3_room"] = room
        origin["re3_root"] = True
        root.objects.link(origin)

    key = _SCAN.get("key") or "default"
    cam_objs = []
    planes = []
    missing = []
    for i, cam in enumerate(cams):
        if progress:
            progress(i, ncam, f"RE3 {room}: camera {i + 1}/{ncam}")
        cam_obj, screen = _make_camera(room, i, cam, cams_coll, origin)
        cam_objs.append(cam_obj)
        if not options.get("backgrounds"):
            continue
        jpg = _jpg_entry(room, i)
        if jpg is None:
            missing.append(i)
            continue
        try:
            path = _bg_file(jpg, cache_dir, key)
            img = _bg_image(path, prefs.pack_backgrounds if prefs else True)
        except (OSError, ValueError) as exc:
            warnings.append(f"{room} camera {i:02X}: {exc}")
            missing.append(i)
            continue
        bg = cam_obj.data.background_images.new()
        bg.image = img
        bg.alpha = 1.0
        bg.display_depth = "BACK"
        bg.show_background_image = False
        if screen > 0:
            planes.append(_add_backdrop(bg_coll, cam_obj, room, i, img, screen))
        else:
            warnings.append(f"{room} camera {i:02X}: zero view distance, no backdrop plane")
    if planes:
        _keyframe_backdrops(planes, ncam)
    if missing:
        names = ", ".join(f"{i:02X}" for i in missing[:8])
        if len(missing) > 8:
            names += f" (+{len(missing) - 8} more)"
        warnings.append(f"{room}: no background for camera(s) {names}")

    quads = 0
    if options.get("collision"):
        _obj, quads = _add_collision(col_coll, room, sca, origin)
        if not quads:
            warnings.append(f"{room}: no SCA collision data")
        else:
            _set_wireframe_object_color()

    if options.get("markers"):
        scene = context.scene
        for i, cam_obj in enumerate(cam_objs):
            marker = scene.timeline_markers.new(f"F_{i:02d}", frame=i)
            marker.camera = cam_obj
        scene.frame_start = 0
        if scene.frame_end < ncam - 1:
            scene.frame_end = ncam - 1
        scene.frame_current = 0
        scene.camera = cam_objs[0]
    elif context.scene.camera is None and cam_objs:
        context.scene.camera = cam_objs[0]

    if options.get("backgrounds") and planes:
        sc = context.scene
        sc.render.resolution_x = BG_W
        sc.render.resolution_y = BG_H
        sc.render.resolution_percentage = 100
        sc.render.pixel_aspect_x = 1.0
        sc.render.pixel_aspect_y = 1.0
        sc.render.film_transparent = False

    root["re3_cameras"] = ncam
    root["re3_backgrounds"] = len(planes)
    root["re3_collisions"] = quads
    root["re3_opt_backgrounds"] = bool(options.get("backgrounds"))
    root["re3_opt_collision"] = bool(options.get("collision"))
    root["re3_opt_markers"] = bool(options.get("markers"))
    root["re3_origin"] = bool(origin is not None)

    return {
        "room": room,
        "stage": stage,
        "cameras": ncam,
        "backgrounds": len(planes),
        "collisions": quads,
    }, warnings


# ---------------------------------------------------------------------------
# Operators / panel
# ---------------------------------------------------------------------------

class RE3_OT_import_room(bpy.types.Operator):
    bl_idname = "import_scene.re3_pc_room"
    bl_label = "Import RE3 PC Room"
    bl_description = "Pick a Resident Evil 3 PC room from the game ISO or folder (cameras, backgrounds and SCA collision)"
    bl_options = {"REGISTER", "UNDO"}

    source: StringProperty(
        name="Source (Folder / ISO)",
        subtype="DIR_PATH",
        description="Resident Evil 3 PC folder (with the game ISO or extracted ROFS*.DAT files) or an ISO path",
        update=_source_changed,
    )
    stage: EnumProperty(name="Stage", items=_stage_items, description="Stage to list rooms from",
                        update=_stage_changed)
    search: StringProperty(
        name="Search",
        description="Filter the Room list by room name or stage (words are matched in any order)",
        options={"TEXTEDIT_UPDATE"},
        update=_search_changed,
    )
    room: EnumProperty(name="Room", items=_room_items, description="Room to import",
                       update=_room_changed)
    import_backgrounds: BoolProperty(
        name="Import Backgrounds",
        description="Load each camera's 640x480 BSS JPEG as camera background and backdrop plane",
        default=True,
    )
    import_collision: BoolProperty(
        name="Import Collision",
        description="Build the room's SCA collision shapes (boxes, cylinders, diagonals, ramps) with real heights",
        default=True,
    )
    create_markers: BoolProperty(
        name="Create Camera Markers",
        description="Add one timeline marker per camera bound to it (frames 0..N-1)",
        default=True,
    )
    create_origin: BoolProperty(
        name="Create Room Origin",
        description="Parent the room's cameras, backdrops and collision to a ROOM_ORIGIN empty",
        default=False,
    )

    def invoke(self, context, event):
        addon = _addon_prefs(context)
        if not self.source and addon and addon.source_path:
            self.source = addon.source_path
        _ensure_source(self)
        _pick_stage(self)
        _select_room(self)
        return context.window_manager.invoke_props_dialog(self, width=440)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "source", text="Source")
        if _SCAN["error"]:
            layout.label(text=_SCAN["error"], icon="ERROR")
        elif not _ROOMS:
            layout.label(text="Set the RE3 PC folder or ISO image", icon="INFO")
        stages = _SCAN.get("stages") or []
        row = layout.row()
        row.enabled = len(stages) > 1
        row.prop(self, "stage", text="Stage")
        layout.prop(self, "search", text="Search", icon="VIEWZOOM")
        layout.prop(self, "room", text="Room")
        info = _ROOMS.get((getattr(self, "stage", ""), getattr(self, "room", "")))
        if info:
            layout.label(text=f"{info['room']}  -  {info['stage']}")
        else:
            layout.label(text="No room selected", icon="INFO")
        col = layout.column(align=True)
        col.prop(self, "import_backgrounds")
        col.prop(self, "import_collision")
        col.prop(self, "create_markers")
        col.prop(self, "create_origin")

    def execute(self, context):
        _ensure_source(self)
        if _SCAN["error"]:
            self.report({"ERROR"}, _SCAN["error"])
            return {"CANCELLED"}
        row = _ROOMS.get((getattr(self, "stage", ""), getattr(self, "room", "")))
        if row is None:
            self.report({"ERROR"}, "No room selected")
            return {"CANCELLED"}
        prefs = _addon_prefs(context)
        if prefs is not None and prefs.source_path != self.source:
            prefs.source_path = self.source
        if prefs is not None and prefs.cache_folder:
            cache_dir = Path(bpy.path.abspath(prefs.cache_folder))
        else:
            cache_dir = Path(tempfile.gettempdir()) / "re3_pc_import"
        options = {
            "backgrounds": self.import_backgrounds,
            "collision": self.import_collision,
            "markers": self.create_markers,
            "origin": self.create_origin,
        }
        wm = context.window_manager
        wm.progress_begin(0, 100)
        _progress(wm, 2, True, f"RE3 {row['room']}: reading RDT...")
        views = _capture_camera_views()

        def progress(i, total, text):
            _progress(wm, 5 + int(90 * (i + 1) / max(1, total)), True, text)

        try:
            stats, warnings = import_room(row, options, context, prefs, cache_dir, progress)
        except Exception as exc:
            _progress_end(wm)
            self.report({"ERROR"}, f"{row['room']}: {exc}")
            return {"CANCELLED"}
        _progress(wm, 98, True, f"RE3 {row['room']}: done")
        _progress_end(wm)
        context.view_layer.update()
        _restore_camera_views(views)
        for line in warnings[:10]:
            self.report({"WARNING"}, line)
        self.report(
            {"INFO"},
            f"{row['room']} [{row['stage']}]: {stats['cameras']} cameras, "
            f"{stats['backgrounds']} backgrounds, {stats['collisions']} collision faces",
        )
        return {"FINISHED"}


class RE3_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    source_path: StringProperty(
        name="Source (Folder / ISO)",
        subtype="DIR_PATH",
        description="Resident Evil 3 PC folder (with the game ISO or extracted ROFS*.DAT files) or an ISO path",
    )
    cache_folder: StringProperty(
        name="Background Cache Folder",
        subtype="DIR_PATH",
        description="Where extracted BSS background JPEGs are cached; leave empty for the system temp folder",
    )
    pack_backgrounds: BoolProperty(
        name="Pack Textures into .blend",
        description="Embed background images in the .blend so it does not depend on the cache JPEGs",
        default=True,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "source_path")
        layout.prop(self, "cache_folder")
        layout.prop(self, "pack_backgrounds")
        layout.label(text="Leave the cache folder empty to use the system temp folder.", icon="INFO")


class RE3_OT_toggle_backgrounds(bpy.types.Operator):
    bl_idname = "re3.toggle_backgrounds"
    bl_label = "Toggle Background Mode"
    bl_description = "Switch between backdrop planes and camera background images"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        cam = context.scene.camera
        room = cam.get("re3_room") if cam else None
        if not room:
            roots = [c for c in bpy.data.collections if c.get("re3_room") and c.name.startswith(f"{ROOT_PREFIX} ")]
            room = roots[0]["re3_room"] if roots else None
        if not room:
            self.report({"WARNING"}, "No Resident Evil 3 PC room in the scene")
            return {"CANCELLED"}
        root = _room_root(room)
        bg_coll = root.children.get(f"{room} Backgrounds") if root else None
        cams = [o for o in bpy.data.objects if o.type == "CAMERA" and o.get("re3_room") == room]
        if bg_coll is None or not cams:
            self.report({"WARNING"}, f"{room}: no cameras/background collection")
            return {"CANCELLED"}
        if not any(o.get("re3_backdrop") for o in bg_coll.objects):
            self.report({"WARNING"}, f"{room}: no backdrop planes; re-import the room with backgrounds")
            return {"CANCELLED"}
        if not bg_coll.hide_viewport:
            shown = 0
            for c in cams:
                if not c.data.background_images:
                    continue
                for bg in c.data.background_images:
                    bg.show_background_image = True
                c.data.show_background_images = True
                shown += 1
            if not shown:
                self.report({"WARNING"}, f"{room}: no camera background images")
                return {"CANCELLED"}
            bg_coll.hide_viewport = True
            self.report({"INFO"}, "Camera background images")
        else:
            bg_coll.hide_viewport = False
            for c in cams:
                c.data.show_background_images = False
            self.report({"INFO"}, "Backdrop planes")
        if context.screen:
            for area in context.screen.areas:
                area.tag_redraw()
        return {"FINISHED"}


class RE3_OT_toggle_collision_display(bpy.types.Operator):
    bl_idname = "re3.toggle_collision_display"
    bl_label = "Toggle Collision Display"
    bl_description = "Switch the room's collision shapes between Wire and Textured display"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    room: StringProperty(name="Room")

    def execute(self, context):
        root = _room_root(self.room)
        coll = root.children.get(f"{self.room} Collisions") if root else None
        if coll is None or not len(coll.objects):
            self.report({"WARNING"}, "Collision collection not found")
            return {"CANCELLED"}
        wire = any(o.display_type != "WIRE" for o in coll.objects)
        for o in coll.objects:
            o.display_type = "WIRE" if wire else "TEXTURED"
        self.report({"INFO"}, "Collision: " + ("Wire" if wire else "Textured"))
        return {"FINISHED"}


class RE3_OT_toggle_collection(bpy.types.Operator):
    bl_idname = "re3.toggle_collection"
    bl_label = "Toggle Collection Visibility"
    bl_description = "Toggle this collection in the viewport or render"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    collection: StringProperty(name="Collection")
    mode: StringProperty(name="Mode", default="VIEW")

    def execute(self, context):
        coll = bpy.data.collections.get(self.collection)
        if coll is None:
            self.report({"WARNING"}, f"Collection not found: {self.collection}")
            return {"CANCELLED"}
        if self.mode == "RENDER":
            coll.hide_render = not coll.hide_render
        else:
            coll.hide_viewport = not coll.hide_viewport
        return {"FINISHED"}


class RE3_PT_panel(bpy.types.Panel):
    bl_label = "Resident Evil 3 PC"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RE3 PC"

    def draw(self, context):
        layout = self.layout
        layout.operator("import_scene.re3_pc_room", text="Import Room...", icon="IMPORT")
        layout.operator("re3.toggle_backgrounds", text="Toggle Background Mode", icon="IMAGE_DATA")
        roots = [
            c for c in bpy.data.collections
            if c.get("re3_room") and c.name.startswith(f"{ROOT_PREFIX} ")
        ]
        for root in roots:
            room = root["re3_room"]
            box = layout.box()
            box.label(
                text=(f"{room}  ({root.get('re3_cameras', 0)} cameras, "
                      f"{root.get('re3_backgrounds', 0)} backgrounds, "
                      f"{root.get('re3_collisions', 0)} collision faces)"),
                icon="OUTLINER_COLLECTION",
            )
            for child in root.children:
                row = box.row(align=True)
                row.label(text=child.name)
                view = row.operator(
                    "re3.toggle_collection", text="", emboss=False,
                    icon="RESTRICT_VIEW_OFF" if not child.hide_viewport else "RESTRICT_VIEW_ON")
                view.collection = child.name
                view.mode = "VIEW"
                render = row.operator(
                    "re3.toggle_collection", text="", emboss=False,
                    icon="RESTRICT_RENDER_OFF" if not child.hide_render else "RESTRICT_RENDER_ON")
                render.collection = child.name
                render.mode = "RENDER"
            coll = root.children.get(f"{room} Collisions")
            if coll is not None and len(coll.objects):
                wire = all(o.display_type == "WIRE" for o in coll.objects)
                op = box.operator(
                    "re3.toggle_collision_display",
                    text=f"Collision Display: {'Wire' if wire else 'Textured'}",
                    icon="MOD_WIREFRAME" if wire else "MATERIAL",
                )
                op.room = room
        prefs = _addon_prefs(context)
        if prefs:
            box = layout.box()
            box.label(text="Source / Background Storage")
            box.prop(prefs, "source_path")
            box.prop(prefs, "cache_folder")
            box.prop(prefs, "pack_backgrounds")


def menu_func_import(self, context):
    self.layout.operator(RE3_OT_import_room.bl_idname, text="Resident Evil 3 PC Room...")


classes = (
    RE3_AddonPreferences,
    RE3_OT_import_room,
    RE3_OT_toggle_backgrounds,
    RE3_OT_toggle_collision_display,
    RE3_OT_toggle_collection,
    RE3_PT_panel,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_func_import)
    bpy.types.STATUSBAR_HT_header.append(_draw_status_progress)


def unregister():
    bpy.types.STATUSBAR_HT_header.remove(_draw_status_progress)
    bpy.types.TOPBAR_MT_file_import.remove(menu_func_import)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
