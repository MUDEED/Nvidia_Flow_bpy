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
scene = bpy.context.scene
scene.frame_start, scene.frame_end = 1, 5
scene.flow_smoke.cache_dir = os.path.join(WORK, "cache") + os.sep
# add emitter via operator and animate it
assert bpy.ops.flow_smoke.add_emitter(preset="SMOKE") == {"FINISHED"}
ob = bpy.context.view_layer.objects.active
assert ob.flow_emitter.enabled and ob.flow_emitter.smoke == 1.0 and ob.flow_emitter.fuel == 0.0
ob.location = (0, 0, 0); ob.keyframe_insert("location", frame=1)
ob.location = (1, 0, 0); ob.keyframe_insert("location", frame=5)
ob.flow_emitter.active = True; ob.flow_emitter.keyframe_insert("active", frame=1)
ob.flow_emitter.active = False; ob.flow_emitter.keyframe_insert("active", frame=4)
# mesh emitter too
bpy.ops.mesh.primitive_cube_add(size=0.5, location=(0, 2, 0))
cube = bpy.context.object; cube.flow_emitter.enabled = True
# obstacles: the operator adds a cube empty when only emitters are selected...
assert bpy.ops.flow_smoke.add_obstacle() == {"FINISHED"}
box = bpy.context.view_layer.objects.active
assert box.type == "EMPTY" and box.flow_obstacle.enabled and not cube.flow_obstacle.enabled
# ...and marks selected objects: a flat plane, moving up
bpy.ops.mesh.primitive_plane_add(size=2.0, location=(3, 0, 0))
plane = bpy.context.object
assert bpy.ops.flow_smoke.add_obstacle() == {"FINISHED"} and plane.flow_obstacle.enabled
plane.keyframe_insert("location", frame=1)
plane.location = (3, 0, 2); plane.keyframe_insert("location", frame=5)
out = bake.cache_dir(bpy.context); os.makedirs(out, exist_ok=True)
start, end, n = scene_export.write_scene_file(os.path.join(out, "scene.txt"), scene, out)
print("scene:", start, end, n)
txt = open(os.path.join(out, "scene.txt")).read()
flines = [l for l in txt.splitlines() if l.startswith("f ")]
print("\n".join(flines[:5])); print(flines[5])
assert len(flines) == 10
assert flines[3].split()[-1] == "0", "active keyframe should switch off emission"
assert abs(float(flines[0].split()[1])) < 1e-6 and abs(float(flines[4].split()[1]) - 1.0) < 1e-6
assert abs(float(flines[5].split()[4]) - 0.25) < 1e-6, "cube radius"
olines = [[float(v) for v in l.split()[1:]] for l in txt.splitlines() if l.startswith("o ")]
assert txt.count("\nobstacle\n") == 2 and len(olines) == 10 and all(len(o) == 26 for o in olines)
box_frame, plane_frames = olines[0], olines[5:]
assert box_frame[19:22] == [0.5, 0.5, 0.5], "empty obstacle half size = display size"
p = plane_frames[2]
assert abs(p[3] - 3.0) < 1e-6 and p[19:21] == [1.0, 1.0], "plane matrix / half size"
assert abs(p[21] - scene.flow_smoke.voxel_size) < 1e-6, "flat plane is thickened to one voxel each side"
assert p[22] == 0.0 and p[23] == 0.0 and p[24] > 0.0, "moving plane pushes the gas up"
assert all(o[25] == 1 for o in olines)
# run the job like the modal operator does
job = bake.BakeJob(bake.flowbake_path(bpy.context), os.path.join(out, "scene.txt"), out, start, end, False, 1.0)
job.thread.join(30)
msgs = []
while not job.messages.empty(): msgs.append(job.messages.get())
print(msgs[-1])
assert msgs[-1][0] == "finished" and msgs[-1][1] == 0 and not msgs[-1][2] and msgs[-1][3] == 5, msgs[-1]
vdbs = sorted(glob.glob(os.path.join(out, "flow_*.vdb"))); print([os.path.basename(v) for v in vdbs])
assert len(vdbs) == 5 and not glob.glob(os.path.join(out, "*.fbk"))
vob = volume.ensure_volume_object(bpy.context, out, start, end)
d = vob.data
print("volume:", d.filepath, d.is_sequence, d.frame_start, d.frame_duration, d.frame_offset)
mat = d.materials[0]; print("material nodes:", [n.bl_idname for n in mat.node_tree.nodes])
# load grids through Blender itself
for f in (1, 3, 5):
    scene.frame_set(f)
    dg = bpy.context.evaluated_depsgraph_get()
    ev = vob.evaluated_get(dg).data
    ev.grids.load()
    names = [g.name for g in ev.grids]
    print("frame", f, "file", ev.grids.frame_filepath if hasattr(ev.grids, "frame_filepath") else "", "grids", names, ev.grids.error_message)
    assert "density" in names, names
assert bpy.ops.flow_smoke.load() == {"FINISHED"}
assert bpy.ops.flow_smoke.update_material() == {"FINISHED"}
assert bpy.ops.flow_smoke.free() == {"FINISHED"}
assert not glob.glob(os.path.join(out, "flow_*.vdb"))
flow_smoke.unregister()
print("E2E OK")
