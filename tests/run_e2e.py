# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end test of the add-on inside Blender (pip "bpy" module or blender -b).

Copies the add-on to a temp folder, replaces flowbake with a stand-in that
writes real NanoVDB-derived .fbk files (native/tests/test_fbk_writer), then
checks scene export, the bake job, VDB conversion and the Volume object.

usage: python run_e2e.py <path to test_fbk_writer executable>
"""
import glob
import os
import shutil
import stat
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WRITER = os.path.abspath(sys.argv[1])
WORK = tempfile.mkdtemp(prefix="flow_e2e_")
ADDONS = os.path.join(WORK, "addons")
shutil.copytree(os.path.join(REPO, "addon", "flow_smoke"), os.path.join(ADDONS, "flow_smoke"))
BIN = os.path.join(ADDONS, "flow_smoke", "bin")
os.makedirs(BIN, exist_ok=True)
MOCK = os.path.join(BIN, "flowbake")
with open(MOCK, "w") as f:
    f.write("""#!/bin/bash
scene="$1"
out=$(grep '^out_dir ' "$scene" | cut -d' ' -f2-)
fs=$(grep '^frame_start ' "$scene" | cut -d' ' -f2); fe=$(grep '^frame_end ' "$scene" | cut -d' ' -f2)
echo "START frames=$((fe-fs+1))"
for ((f=fs; f<=fe; f++)); do
  "%s" "$out/flow_$(printf %%06d $f).fbk" >/dev/null || { echo "ERROR writer"; exit 4; }
  echo "FRAME $f $((fe-fs+1)) leaves=13 blocks=1 vram_mb=1"
done
echo DONE
""" % WRITER)
os.chmod(MOCK, os.stat(MOCK).st_mode | stat.S_IEXEC)
sys.path.insert(0, ADDONS)
import bpy
import flow_smoke
flow_smoke.register()
from flow_smoke import bake, scene_export, volume, fbk
print("openvdb module:", fbk.import_openvdb())
from flow_smoke import freeze
scene = bpy.context.scene
scene.frame_start, scene.frame_end = 1, 5
fs = scene.flow_smoke
fs.cache_dir = os.path.join(WORK, "cache") + os.sep
fs.assets_dir = os.path.join(WORK, "assets") + os.sep
ctx = bpy.context

# --- simulation 1 "Fire": emitters picked by collection -----------------------
assert bpy.ops.flow_smoke.sim_add() == {"FINISHED"}
fire = fs.active; fire.name = "Fire"
assert bpy.ops.flow_smoke.add_emitter(preset="SMOKE") == {"FINISHED"}
ob = ctx.view_layer.objects.active
assert ob.flow_emitter.enabled and ob.flow_emitter.smoke == 1.0 and ob.flow_emitter.fuel == 0.0
ob.location = (0, 0, 0); ob.keyframe_insert("location", frame=1)
ob.location = (1, 0, 0); ob.keyframe_insert("location", frame=5)
ob.flow_emitter.active = True; ob.flow_emitter.keyframe_insert("active", frame=1)
ob.flow_emitter.active = False; ob.flow_emitter.keyframe_insert("active", frame=4)
bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0, 2, 0))
cube = ctx.object; cube.flow_emitter.enabled = True
for o in ctx.selected_objects: o.select_set(False)
ob.select_set(True); cube.select_set(True)
assert bpy.ops.flow_smoke.sim_new_collection() == {"FINISHED"}
assert fire.emitter_collection is not None and set(fire.emitter_collection.objects) == {ob, cube}

# --- simulation 2 "Smoke": no collection -> takes the unclaimed emitter -------
assert bpy.ops.flow_smoke.sim_duplicate() == {"FINISHED"}
smoke = fs.active
assert smoke.name == "Fire.002" and smoke.emitter_collection == fire.emitter_collection
smoke.name = "Smoke"; smoke.emitter_collection = None
smoke.use_scene_range = False; smoke.frame_start, smoke.frame_end = 10, 12
assert bpy.ops.flow_smoke.add_emitter(preset="SMOKE") == {"FINISHED"}
other = ctx.view_layer.objects.active; other.location = (5, 0, 0)
fire, smoke = fs.simulations["Fire"], fs.simulations["Smoke"]
assert set(scene_export.emitter_objects(scene, fire)) == {ob, cube}
assert scene_export.emitter_objects(scene, smoke) == [other]

out = bake.cache_dir(ctx, fire); os.makedirs(out, exist_ok=True)
assert os.path.basename(out) == "Fire"
start, end, n = scene_export.write_scene_file(os.path.join(out, "scene.txt"), scene, fire, out)
print("scene:", start, end, n)
txt = open(os.path.join(out, "scene.txt")).read()
flines = [l for l in txt.splitlines() if l.startswith("f ")]
print("\n".join(flines[:5])); print(flines[5])
assert len(flines) == 10
assert flines[3].split()[-1] == "0", "active keyframe should switch off emission"
assert abs(float(flines[0].split()[1])) < 1e-6 and abs(float(flines[4].split()[1]) - 1.0) < 1e-6
assert abs(float(flines[5].split()[4]) - 0.25) < 1e-6, "cube radius"


def run_job(sim):
    out = bake.cache_dir(ctx, sim); os.makedirs(out, exist_ok=True)
    start, end, _ = scene_export.write_scene_file(os.path.join(out, "scene.txt"), scene, sim, out)
    job = bake.BakeJob(bake.flowbake_path(ctx), os.path.join(out, "scene.txt"), out, start, end, False, 1.0)
    job.thread.join(30)
    msgs = []
    while not job.messages.empty(): msgs.append(job.messages.get())
    print(sim.name, msgs[-1])
    assert msgs[-1][0] == "finished" and msgs[-1][1] == 0 and not msgs[-1][2], msgs[-1]
    assert msgs[-1][3] == end - start + 1
    vob = volume.ensure_volume_object(ctx, sim, out, start, end, job.bake_id)
    assert vob is not None and sim.volume_object == vob and sim.last_bake_id == job.bake_id
    return out, vob


out, vob = run_job(fire)
vdbs = sorted(glob.glob(os.path.join(out, "flow_*.vdb"))); print([os.path.basename(v) for v in vdbs])
assert len(vdbs) == 5 and not glob.glob(os.path.join(out, "*.fbk"))
sout, svob = run_job(smoke)
assert len(glob.glob(os.path.join(sout, "flow_*.vdb"))) == 3 and len(vdbs) == 5
assert vob.name == "Fire" and svob.name == "Smoke" and vob.data != svob.data
assert vob.data.materials[0] != svob.data.materials[0]
d = vob.data
print("volume:", d.filepath, d.is_sequence, d.frame_start, d.frame_duration, d.frame_offset)
assert svob.data.frame_start == 10 and svob.data.frame_offset == 9
mat = d.materials[0]; print("material nodes:", [n.bl_idname for n in mat.node_tree.nodes])


def grids(o, f):
    scene.frame_set(f)
    ev = o.evaluated_get(ctx.evaluated_depsgraph_get()).data
    ev.grids.load()
    return [g.name for g in ev.grids], ev.grids.error_message


for f in (1, 3, 5):
    names, err = grids(vob, f); print("frame", f, names, err)
    assert "density" in names, names
names, err = grids(svob, 11); print("smoke frame 11", names, err)
assert "density" in names, (names, err)

# --- Freeze: numbered copies survive a re-bake and Free -----------------------
fs.active_index = list(fs.simulations).index(fire)
assert bpy.ops.flow_smoke.freeze(mark_asset=True) == {"FINISHED"}
assert bpy.ops.flow_smoke.freeze() == {"FINISHED"}
f1, f2 = bpy.data.objects["Fire_v001"], bpy.data.objects["Fire_v002"]
for fo in (f1, f2):
    files = sorted(glob.glob(os.path.join(WORK, "assets", fo.name, "*.vdb")))
    assert len(files) == 5, files
    assert fo.data.frame_start == vob.data.frame_start and fo.matrix_world == vob.matrix_world
    assert fo.data.materials and fo.data.materials[0] != vob.data.materials[0]
assert f1.asset_data is not None and f2.asset_data is None
assert vob.hide_render
assert freeze.next_version(os.path.join(WORK, "assets"), "Fire") == 3

assert bpy.ops.flow_smoke.load() == {"FINISHED"}
assert bpy.ops.flow_smoke.update_material() == {"FINISHED"}
assert bpy.ops.flow_smoke.free() == {"FINISHED"}
assert not glob.glob(os.path.join(out, "flow_*.vdb")) and fire.volume_object is None
assert glob.glob(os.path.join(sout, "flow_*.vdb")), "freeing Fire must not touch Smoke"
for f in (3, 4):  # (frame 3's message can be stale: f1 was created while the scene sat at frame 11)
    names, err = grids(f1, f); print("frozen frame", f, names, repr(err))
assert "density" in names and not err, (names, err)
try:  # nothing baked any more: the operator reports an error
    bpy.ops.flow_smoke.freeze()
    raise AssertionError("freeze without a bake should fail")
except RuntimeError as ex:
    assert "bake 'Fire' first" in str(ex), ex

assert bpy.ops.flow_smoke.sim_remove() == {"FINISHED"}
assert len(fs.simulations) == 1 and fs.active.name == "Smoke"
flow_smoke.unregister()
print("E2E OK")
