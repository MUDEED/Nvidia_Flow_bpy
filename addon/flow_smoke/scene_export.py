# SPDX-License-Identifier: GPL-3.0-or-later
"""Samples the Blender scene and writes the text scene file read by flowbake.

Meshes and particles go into binary files next to it (see geometry.py)."""

import os

import bpy
from mathutils import Vector

from . import fields, geometry

# object types that evaluate to a mesh
GEOMETRY_TYPES = {"MESH", "CURVE", "SURFACE", "META", "FONT"}


def emitter_objects(scene):
    return [ob for ob in scene.objects if ob.flow_emitter.enabled]


def emitter_source(ob):
    """What the emitter actually emits from: SPHERE, MESH or PARTICLES."""
    src = ob.flow_emitter.source
    if src == "MESH" and ob.type not in GEOMETRY_TYPES:
        return "SPHERE"
    if src == "PARTICLES" and ob.type != "MESH":
        return "SPHERE"
    return src


def mesh_band(voxel_size, inside, outside):
    """(min, max) signed distance to the surface that the emitter fills, at least a voxel wide."""
    lo, hi = -inside, outside
    if hi - lo < voxel_size:
        hi = lo + voxel_size
    return lo, hi


def obstacle_objects(scene):
    return [ob for ob in scene.objects if ob.flow_obstacle.enabled]


def obstacle_shape(ob):
    """What the obstacle actually blocks with: MESH or BOX."""
    if ob.flow_obstacle.shape == "MESH" and ob.type in GEOMETRY_TYPES:
        return "MESH"
    return "BOX"


def _obstacle_box(ob, depsgraph, voxel_size):
    """(centre, half size) of the object's bounding box in object space.

    Each side is kept at least two voxels thick in world space, so a plane
    still makes a wall the gas cannot slip through."""
    if ob.type == "EMPTY":
        size = ob.empty_display_size
        center, half = [0.0, 0.0, 0.0], [size, size, size]
    else:
        corners = [tuple(c) for c in ob.evaluated_get(depsgraph).bound_box]
        lo = [min(c[k] for c in corners) for k in range(3)]
        hi = [max(c[k] for c in corners) for k in range(3)]
        center = [0.5 * (lo[k] + hi[k]) for k in range(3)]
        half = [0.5 * (hi[k] - lo[k]) for k in range(3)]
    m = ob.matrix_world
    for k in range(3):
        axis_scale = m.col[k].xyz.length
        if axis_scale > 0.0:
            half[k] = max(half[k], voxel_size / axis_scale)
    return center, half


def _radius(ob, em):
    if em.radius_mode == "CUSTOM":
        return em.radius
    scale = max(abs(s) for s in ob.matrix_world.to_scale())
    if ob.type == "EMPTY":
        return ob.empty_display_size * scale
    dims = ob.dimensions
    r = 0.5 * max(dims.x, dims.y, dims.z)
    return r if r > 0.0 else em.radius


def frame_range(scene):
    s = scene.flow_smoke
    if s.use_scene_range:
        return scene.frame_start, scene.frame_end
    return s.frame_start, max(s.frame_start, s.frame_end)


def sample_objects(scene, emitters, obstacles, start, end, progress=None, streams=None,
                   field_obs=()):
    """Returns ({emitter name: [per-frame tuple]}, {obstacle name: [per-frame tuple]}).

    streams maps ("emitter" | "obstacle" | "field", object name) to geometry streams that get
    one record per frame."""
    streams = streams or {}
    samples = {ob.name: [] for ob in emitters}
    obstacle_samples = {ob.name: [] for ob in obstacles}
    voxel_size = scene.flow_smoke.voxel_size
    original = scene.frame_current
    try:
        for i, f in enumerate(range(start, end + 1)):
            scene.frame_set(f)
            depsgraph = bpy.context.evaluated_depsgraph_get()
            for ob in emitters:
                em = ob.flow_emitter
                stream = streams.get(("emitter", ob.name))
                if isinstance(stream, geometry.MeshStream):
                    stream.push(geometry.MeshSample(
                        ob, depsgraph, em.vertex_group, tuple(em.velocity), em.normal_velocity,
                        em.inherit_velocity))
                elif isinstance(stream, geometry.PointStream):
                    stream.push(*geometry.particle_points(
                        ob, depsgraph, em.particle_system, em.particle_size, voxel_size,
                        tuple(em.velocity), em.inherit_velocity))
                p = ob.matrix_world.translation.copy()
                samples[ob.name].append((
                    p, _radius(ob, em), tuple(em.velocity),
                    em.temperature, em.fuel, em.smoke, em.burn, em.active,
                ))
            for ob in obstacles:
                stream = streams.get(("obstacle", ob.name))
                if stream is not None:
                    stream.push(geometry.MeshSample(
                        ob, depsgraph, inherit=ob.flow_obstacle.inherit_velocity))
                m = ob.matrix_world.copy()
                center, half = _obstacle_box(ob, depsgraph, voxel_size)
                obstacle_samples[ob.name].append((m, center, half, ob.flow_obstacle.active))
            for ob in field_obs:
                fs = scene.flow_smoke
                res, matrix, half, vel, rates, div = fields.sample(
                    ob, fs.force_scale, fs.unit_scale, fs.voxel_size, fs.steps_per_second)
                enabled = bool(rates.any()) or (div is not None and bool(div.any()))
                streams[("field", ob.name)].push(res, enabled, matrix, (half,) * 3, vel, rates, div)
            if progress:
                progress(i, end - start + 1)
    finally:
        scene.frame_set(original)
    return samples, obstacle_samples


def _motion(frames, i, fps, position):
    """World velocity from the positions of the neighbouring frames (central difference)."""
    p = position(frames[i])
    prev_p = position(frames[i - 1]) if i > 0 else p
    next_p = position(frames[i + 1]) if i + 1 < len(frames) else p
    span = (1 if i > 0 else 0) + (1 if i + 1 < len(frames) else 0)
    return (next_p - prev_p) * (fps / span) if span else p * 0.0


STATE_NAME = "flow_state.bin"


def write_scene_file(path, scene, out_dir, device_index=-1, progress=None, resume_state=None,
                     resume_frame=None):
    """Writes scene.txt and the geometry files next to it; returns (start, end, emitter count).

    flowbake saves its state after every frame to STATE_NAME in out_dir. To resume, pass that
    file and the frame it holds: the export then starts at that frame."""
    s = scene.flow_smoke
    start, end = frame_range(scene)
    if resume_state:
        start = resume_frame
    fps = scene.render.fps / scene.render.fps_base
    emitters = emitter_objects(scene)
    obstacles = obstacle_objects(scene)
    field_obs = fields.field_objects(scene)
    geo_dir = os.path.dirname(os.path.abspath(path))
    streams, geo_files = {}, {}
    try:
        for i, ob in enumerate(emitters):
            src = emitter_source(ob)
            key = ("emitter", ob.name)
            if src == "MESH":
                geo_files[key] = os.path.join(geo_dir, "geo_emitter_%d.bin" % i)
                streams[key] = geometry.MeshStream(geo_files[key], fps)
            elif src == "PARTICLES":
                geo_files[key] = os.path.join(geo_dir, "geo_emitter_%d.bin" % i)
                streams[key] = geometry.PointStream(geo_files[key])
        for i, ob in enumerate(obstacles):
            if obstacle_shape(ob) == "MESH":
                key = ("obstacle", ob.name)
                geo_files[key] = os.path.join(geo_dir, "geo_obstacle_%d.bin" % i)
                streams[key] = geometry.MeshStream(geo_files[key], fps)
        for i, ob in enumerate(field_obs):
            key = ("field", ob.name)
            geo_files[key] = os.path.join(geo_dir, "geo_field_%d.bin" % i)
            streams[key] = geometry.GridStream(geo_files[key])
        samples, obstacle_samples = sample_objects(scene, emitters, obstacles, start, end, progress,
                                                   streams, field_obs)
    finally:
        for stream in streams.values():
            stream.close()

    lines = [
        "# flowbake scene, written by the Flow GPU Smoke Blender add-on",
        "out_dir %s" % out_dir,
        "frame_start %d" % start,
        "frame_end %d" % end,
        "fps %.9g" % fps,
        "scale %.9g" % s.unit_scale,
        "device_index %d" % device_index,
        "max_blocks %d" % s.max_blocks,
        "cell_size %.9g" % s.voxel_size,
        "steps_per_second %.9g" % s.steps_per_second,
        "velocity_substeps %d" % s.velocity_substeps,
        "high_precision %d" % int(s.high_precision),
        "vorticity %.9g" % s.vorticity,
        "buoyancy_per_temp %.9g" % s.buoyancy_per_temp,
        "buoyancy_per_smoke %.9g" % s.buoyancy_per_smoke,
        "gravity %.9g %.9g %.9g" % tuple(s.gravity),
        "combustion %d" % int(s.combustion),
        "ignition_temp %.9g" % s.ignition_temp,
        "burn_per_temp %.9g" % s.burn_per_temp,
        "fuel_per_burn %.9g" % s.fuel_per_burn,
        "temp_per_burn %.9g" % s.temp_per_burn,
        "smoke_per_burn %.9g" % s.smoke_per_burn,
        "divergence_per_burn %.9g" % s.divergence_per_burn,
        "cooling_rate %.9g" % s.cooling_rate,
        "smoke_fade %.9g" % s.smoke_fade,
        "smoke_damping %.9g" % s.smoke_damping,
        "velocity_damping %.9g" % s.velocity_damping,
        "export_velocity %d" % int(s.export_velocity),
        "state_file %s" % os.path.join(out_dir, STATE_NAME),
    ]
    if resume_state:
        lines.append("resume_state %s" % resume_state)
    for ob in emitters:
        em = ob.flow_emitter
        frames = samples[ob.name]
        lines += [
            "emitter",
            "couple_velocity %.9g" % em.couple_velocity,
            "couple_temperature %.9g" % em.couple_temperature,
            "couple_fuel %.9g" % em.couple_fuel,
            "couple_smoke %.9g" % em.couple_smoke,
            "couple_burn %.9g" % em.couple_burn,
            "multisample %d" % int(em.multisample),
        ]
        src = emitter_source(ob)
        if src == "MESH":
            lo, hi = mesh_band(s.voxel_size, em.volume_distance, em.surface_distance)
            lines += ["source mesh", "geometry_file %s" % geo_files[("emitter", ob.name)],
                      "mesh_band %.9g %.9g" % (lo, hi)]
        elif src == "PARTICLES":
            lines += ["source points", "geometry_file %s" % geo_files[("emitter", ob.name)]]
        for i, (p, r, vel, temp, fuel, smoke, burn, active) in enumerate(frames):
            # object motion -> gas velocity
            motion = _motion(frames, i, fps, lambda fr: fr[0])
            v = [vel[k] + em.inherit_velocity * motion[k] for k in range(3)]
            lines.append("f %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %d" % (
                p.x, p.y, p.z, r, v[0], v[1], v[2], temp, fuel, smoke, burn, int(active)))
        lines.append("end_emitter")
    for ob in obstacles:
        frames = obstacle_samples[ob.name]
        push = ob.flow_obstacle.inherit_velocity
        lines.append("obstacle")
        if obstacle_shape(ob) == "MESH":
            # flowbake deepens the band through a closed mesh's inside
            lines += ["shape mesh", "geometry_file %s" % geo_files[("obstacle", ob.name)],
                      "mesh_band %.9g 0" % -ob.flow_obstacle.thickness]
        for i, (m, center, half, active) in enumerate(frames):
            # velocity of the box centre (rotation is not passed on)
            motion = _motion(frames, i, fps, lambda fr: fr[0] @ Vector(fr[1]))
            values = [m[r][c] for r in range(4) for c in range(4)]
            values += list(center) + list(half) + [push * motion[k] for k in range(3)]
            lines.append("o " + " ".join("%.9g" % x for x in values) + " %d" % int(active))
        lines.append("end_obstacle")
    for ob in field_obs:
        lines += ["field", "geometry_file %s" % geo_files[("field", ob.name)], "end_field"]

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return start, end, len(emitters)
