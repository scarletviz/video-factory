#!/usr/bin/env python3
"""Make Cast: turn a few VRoid base characters into a whole cast by recolouring parts.

    python scripts/make_cast.py <recipes.json> <models-root> <out-dir>

A recipe names a base model (.vrm or .glb) and, per part, a regex on material names plus target colours:

    "selena": {
      "base": "models/bases/hikari-3.vrm",
      "name": "Selena",
      "parts": {
        "hair": { "match": "HAIR", "base": "#2A1B2E", "hl": "#6B4A7A" },
        "eyes": { "match": "EyeIris", "base": "#4A2E1E" },
        "top":  { "match": "Tops", "base": "#FF8FB8", "min_sat": 0.12 }
      }
    }

Only texels that the matching materials actually use (found by drawing their UV triangles) are changed, so
texture atlases shared by several parts are safe. Shading detail is kept: each texel's brightness picks a point on a
shade -> base -> highlight ramp. `min_sat` leaves near-grey texels (white trims, black lines) alone.
The skeleton, face shapes, spring bones and VRM settings are untouched; only images and colour factors change.
"""
import io
import json
import re
import struct
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

COMP = {5120: np.int8, 5121: np.uint8, 5122: np.int16, 5123: np.uint16, 5125: np.uint32, 5126: np.float32}
NCOMP = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}


def read_glb(path):
    d = Path(path).read_bytes()
    if d[:4] != b"glTF":
        raise SystemExit(f"not a GLB/VRM file: {path}")
    off, js, binc = 12, None, b""
    while off < len(d):
        ln, typ = struct.unpack("<II", d[off:off + 8])
        chunk = d[off + 8:off + 8 + ln]
        if typ == 0x4E4F534A:
            js = json.loads(chunk)
        elif typ == 0x004E4942:
            binc = chunk
        off += 8 + ln
    return js, bytearray(binc)


def write_glb(path, js, views):
    """Repack every bufferView (4-byte aligned) and write the GLB."""
    blob = bytearray()
    for i, data in enumerate(views):
        blob += b"\0" * ((4 - len(blob) % 4) % 4)
        js["bufferViews"][i]["byteOffset"] = len(blob)
        js["bufferViews"][i]["byteLength"] = len(data)
        blob += data
    blob += b"\0" * ((4 - len(blob) % 4) % 4)
    js["buffers"] = [{"byteLength": len(blob)}]
    j = json.dumps(js, ensure_ascii=False, separators=(",", ":")).encode()
    j += b" " * ((4 - len(j) % 4) % 4)
    out = struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(j) + 8 + len(blob))
    out += struct.pack("<II", len(j), 0x4E4F534A) + j + struct.pack("<II", len(blob), 0x004E4942) + blob
    Path(path).write_bytes(out)


def accessor(js, binc, idx):
    a = js["accessors"][idx]
    bv = js["bufferViews"][a["bufferView"]]
    dt, n = np.dtype(COMP[a["componentType"]]), NCOMP[a["type"]]
    start = bv.get("byteOffset", 0) + a.get("byteOffset", 0)
    stride = bv.get("byteStride", 0) or dt.itemsize * n
    raw = np.frombuffer(bytes(binc), dtype=np.uint8, count=stride * (a["count"] - 1) + dt.itemsize * n, offset=start)
    arr = np.lib.stride_tricks.as_strided(raw, shape=(a["count"], dt.itemsize * n), strides=(stride, 1)).copy()
    vals = arr.view(dt).reshape(a["count"], n).astype(np.float64)
    if a.get("normalized"):
        vals /= np.iinfo(dt).max
    return vals


def hex_rgb(h):
    h = h.lstrip("#")
    return np.array([int(h[i:i + 2], 16) for i in (0, 2, 4)], dtype=np.float64) / 255.0


def material_images(js, mi):
    """All image indices a material samples for colour (glTF base colour, MToon shade, VRM0 MToon textures)."""
    m, out = js["materials"][mi], set()
    tex = lambda t: js["textures"][t]["source"] if t is not None and 0 <= t < len(js.get("textures", [])) else None
    out.add(tex(m.get("pbrMetallicRoughness", {}).get("baseColorTexture", {}).get("index")))
    mt = m.get("extensions", {}).get("VRMC_materials_mtoon", {})
    out.add(tex(mt.get("shadeMultiplyTexture", {}).get("index")))
    for p in js.get("extensions", {}).get("VRM", {}).get("materialProperties", []):
        if p.get("name") == m.get("name"):
            for k in ("_MainTex", "_ShadeTexture"):
                out.add(tex(p.get("textureProperties", {}).get(k)))
    return {i for i in out if i is not None}


def uv_mask(js, binc, mats, size):
    """Texels covered by the given materials' triangles."""
    w, h = size
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    for mesh in js["meshes"]:
        for p in mesh["primitives"]:
            if p.get("material") not in mats or "TEXCOORD_0" not in p["attributes"]:
                continue
            uv = accessor(js, binc, p["attributes"]["TEXCOORD_0"])
            idx = accessor(js, binc, p["indices"]).astype(np.int64).ravel() if "indices" in p else np.arange(len(uv))
            px = np.stack([(uv[:, 0] % 1.0) * w, (uv[:, 1] % 1.0) * h], axis=1)
            for t in idx.reshape(-1, 3):
                draw.polygon([tuple(px[t[0]]), tuple(px[t[1]]), tuple(px[t[2]])], fill=255)
    return np.asarray(mask.filter(ImageFilter.MaxFilter(5))) > 0


def recolour(img, mask, spec):
    rgba = np.asarray(img.convert("RGBA")).astype(np.float64) / 255.0
    rgb, a = rgba[..., :3], rgba[..., 3]
    lum = rgb @ np.array([0.299, 0.587, 0.114])
    mx, mn = rgb.max(-1), rgb.min(-1)
    sat = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0)
    sel = mask & (a > 0.01)
    if spec.get("min_sat"):
        sel &= sat >= float(spec["min_sat"])
    if not sel.any():
        return img, 0
    lo, hi = np.percentile(lum[sel], 3), np.percentile(lum[sel], 97)
    x = np.clip((lum - lo) / max(hi - lo, 1e-3), 0, 1)
    base = hex_rgb(spec["base"])
    shade = hex_rgb(spec["shade"]) if spec.get("shade") else base * 0.55
    hl = hex_rgb(spec["hl"]) if spec.get("hl") else np.clip(base * 0.55 + 0.45, 0, 1)
    k1 = np.clip(x / 0.55, 0, 1)[..., None]
    k2 = np.clip((x - 0.55) / 0.45, 0, 1)[..., None]
    ramp = np.where((x < 0.55)[..., None], shade + (base - shade) * k1, base + (hl - base) * k2)
    out = rgb.copy()
    out[sel] = ramp[sel]
    res = np.concatenate([out, a[..., None]], -1)
    return Image.fromarray((np.clip(res, 0, 1) * 255).round().astype(np.uint8)), int(sel.sum())


def build(recipe, models_root, out_dir, who):
    js, binc = read_glb(Path(models_root) / recipe["base"])
    views = [bytes(binc[bv.get("byteOffset", 0):bv.get("byteOffset", 0) + bv["byteLength"]]) for bv in js["bufferViews"]]
    report = {"name": recipe.get("name", who), "base": recipe["base"], "parts": {}}
    for part, spec in recipe.get("parts", {}).items():
        rx = re.compile(spec["match"], re.I)
        mats = {i for i, m in enumerate(js["materials"]) if rx.search(m.get("name", ""))}
        if not mats:
            report["parts"][part] = "no matching materials"
            continue
        changed = 0
        for ii in sorted(set().union(*(material_images(js, m) for m in mats))):
            im = js["images"][ii]
            if "bufferView" not in im:
                continue
            img = Image.open(io.BytesIO(views[im["bufferView"]]))
            users = {m for m in range(len(js["materials"])) if ii in material_images(js, m)}
            mask = uv_mask(js, binc, mats, img.size) if users - mats else np.ones(img.size[::-1], bool)
            new, n = recolour(img, mask, spec)
            if n:
                buf = io.BytesIO(); new.save(buf, "PNG", optimize=True)
                views[im["bufferView"]] = buf.getvalue(); im["mimeType"] = "image/png"; changed += n
        # neutral shade colour, so the old hue doesn't tint the shadows
        sh = (hex_rgb(spec["shade"]) if spec.get("shade") else hex_rgb(spec["base"]) * 0.55 + 0.3).clip(0, 1).tolist()
        for m in mats:
            mt = js["materials"][m].get("extensions", {}).get("VRMC_materials_mtoon")
            if mt is not None:
                mt["shadeColorFactor"] = sh
            for p in js.get("extensions", {}).get("VRM", {}).get("materialProperties", []):
                if p.get("name") == js["materials"][m].get("name") and "_ShadeColor" in p.get("vectorProperties", {}):
                    p["vectorProperties"]["_ShadeColor"] = sh + [1.0]
        report["parts"][part] = f"{len(mats)} materials, {changed} texels"
    ext = js.get("extensions", {})
    if "VRMC_vrm" in ext:
        ext["VRMC_vrm"].setdefault("meta", {})["name"] = recipe.get("name", who)
    if "VRM" in ext:
        ext["VRM"].setdefault("meta", {})["title"] = recipe.get("name", who)
    suffix = Path(recipe["base"]).suffix.lower()
    write_glb(Path(out_dir) / f"{who}{suffix}", js, views)
    return report


def main():
    recipes_path, models_root, out_dir = sys.argv[1:4]
    only = set(sys.argv[4].split(",")) if len(sys.argv) > 4 and sys.argv[4] else None
    recipes = json.loads(Path(recipes_path).read_text())
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    reports = {}
    for who, r in recipes.items():
        if who.startswith("_") or (only and who not in only):
            continue
        reports[who] = build(r, models_root, out_dir, who)
        print(f"{who}: done")
    (Path(out_dir) / "report.json").write_text(json.dumps(reports, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
