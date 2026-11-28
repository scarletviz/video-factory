# Run inside Blender: blender -b <file.blend> -P blend_to_glb.py -- <out.glb> <report.json>
# Exports a rigged character with its skeleton, shape keys and packed textures to one GLB,
# and writes a short report (armatures, meshes, shape key names) next to it.
import bpy, json, sys

out_glb, out_report = sys.argv[sys.argv.index("--") + 1:][:2]

try:
    bpy.ops.file.unpack_all(method="USE_LOCAL")
except Exception:
    pass

report = {"armatures": [], "meshes": [], "images_missing": []}
for ob in bpy.data.objects:
    if ob.type == "ARMATURE":
        report["armatures"].append({"name": ob.name, "bones": len(ob.data.bones)})
    elif ob.type == "MESH":
        keys = ob.data.shape_keys.key_blocks.keys() if ob.data.shape_keys else []
        report["meshes"].append({"name": ob.name, "verts": len(ob.data.vertices), "shape_keys": list(keys)})
for im in bpy.data.images:
    if im.source == "FILE" and not im.packed_file and not im.has_data:
        try:
            im.reload()
        except Exception:
            pass
        if not im.has_data:
            report["images_missing"].append(im.name)

bpy.ops.export_scene.gltf(
    filepath=out_glb,
    export_format="GLB",
    export_skins=True,
    export_morph=True,
    export_morph_normal=False,
    export_animations=False,
    export_apply=False,
    export_yup=True,
    use_visible=False,
)
json.dump(report, open(out_report, "w"), indent=1, ensure_ascii=False)
print("exported", len(report["meshes"]), "meshes,", sum(len(m["shape_keys"]) for m in report["meshes"]), "shape keys")
