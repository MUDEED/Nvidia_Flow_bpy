# SPDX-License-Identifier: GPL-3.0-or-later
"""Creates/updates the Volume object that plays back the baked VDB sequence."""

import os

import bpy

VOLUME_NAME = "FlowSmoke"
MATERIAL_NAME = "FlowSmoke Material"


def vdb_name(frame):
    return "flow_%06d.vdb" % frame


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


def ensure_volume_object(context, cache_dir, start, end):
    first = os.path.join(cache_dir, vdb_name(start))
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
