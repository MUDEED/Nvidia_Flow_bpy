# SPDX-License-Identifier: GPL-3.0-or-later
"""Creates/updates the Volume object that plays back the baked VDB sequence."""

import glob
import os
import re
import time

import bpy

VOLUME_NAME = "FlowSmoke"
MATERIAL_NAME = "FlowSmoke Material"

# Each bake gets its own file names (flow_<bake id>_<frame>.vdb): Blender keeps
# VDB grids cached by file path, so a re-bake written to the same names would
# keep showing the previous bake until Blender is restarted.
_VDB_RE = re.compile(r"^flow_(?:([0-9a-z]+)_)?(\d{6})\.vdb$")


def new_bake_id():
    return "%x" % int(time.time() * 1000)


def vdb_name(frame, bake_id=""):
    if bake_id:
        return "flow_%s_%06d.vdb" % (bake_id, frame)
    return "flow_%06d.vdb" % frame


def latest_bake(cache_dir):
    """Returns (bake id, first frame, last frame) of the newest VDB sequence, or None."""
    bakes = {}
    for path in glob.glob(os.path.join(cache_dir, "flow_*.vdb")):
        m = _VDB_RE.match(os.path.basename(path))
        if m:
            frames, mtime = bakes.setdefault(m.group(1) or "", ([], 0.0))
            frames.append(int(m.group(2)))
            bakes[m.group(1) or ""] = (frames, max(mtime, os.path.getmtime(path)))
    if not bakes:
        return None
    bake_id, (frames, _) = max(bakes.items(), key=lambda kv: kv[1][1])
    return bake_id, min(frames), max(frames)


def _node_tree(mat):
    if mat.node_tree is None:
        try:
            mat.use_nodes = True
        except AttributeError:
            pass
    return mat.node_tree


def ensure_material(settings):
    mat = bpy.data.materials.get(MATERIAL_NAME)
    if mat is None:
        mat = bpy.data.materials.new(MATERIAL_NAME)
    tree = _node_tree(mat)
    nodes, links = tree.nodes, tree.links
    nodes.clear()

    out = nodes.new("ShaderNodeOutputMaterial")
    out.location = (500, 0)
    vol = nodes.new("ShaderNodeVolumePrincipled")
    vol.location = (200, 0)
    flame = nodes.new("ShaderNodeAttribute")
    flame.location = (-300, -250)
    flame.attribute_name = "flame"
    flame.attribute_type = "GEOMETRY"
    mul = nodes.new("ShaderNodeMath")
    mul.location = (-60, -250)
    mul.operation = "MULTIPLY"
    mul.label = "Flame Strength"
    mul.inputs[1].default_value = settings.material_flame

    vol.inputs["Density"].default_value = settings.material_density
    vol.inputs["Density Attribute"].default_value = "density"
    vol.inputs["Temperature Attribute"].default_value = "temperature"
    vol.inputs["Temperature"].default_value = settings.material_temperature
    links.new(flame.outputs["Fac"], mul.inputs[0])
    links.new(mul.outputs["Value"], vol.inputs["Blackbody Intensity"])
    links.new(vol.outputs["Volume"], out.inputs["Volume"])
    return mat


def ensure_volume_object(context, cache_dir, start=None, end=None, bake_id=None):
    if bake_id is None:  # newest sequence in the folder
        found = latest_bake(cache_dir)
        if found is None:
            return None
        bake_id = found[0]
        start = found[1] if start is None else start
        end = found[2] if end is None else end
    first = os.path.join(cache_dir, vdb_name(start, bake_id))
    if not os.path.exists(first):
        return None

    settings = context.scene.flow_smoke
    ob = bpy.data.objects.get(VOLUME_NAME)
    if ob is None or ob.type != "VOLUME":
        data = bpy.data.volumes.new(VOLUME_NAME)
        ob = bpy.data.objects.new(VOLUME_NAME, data)
        context.scene.collection.objects.link(ob)
    data = ob.data

    try:
        path = bpy.path.relpath(first) if bpy.data.filepath else first
    except ValueError:  # different drive on Windows
        path = first
    data.filepath = path
    data.is_sequence = True
    data.frame_start = start
    data.frame_duration = end - start + 1
    # files are numbered by scene frame: file = frame - start + 1 + offset
    data.frame_offset = start - 1
    data.sequence_mode = "CLIP"

    if not data.materials:
        data.materials.append(ensure_material(settings))
    return ob
