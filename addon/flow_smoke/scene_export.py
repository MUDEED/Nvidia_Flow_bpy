# SPDX-License-Identifier: GPL-3.0-or-later
"""Samples the Blender scene and writes the text scene file read by flowbake."""

import bpy
from mathutils import Vector


def emitter_objects(scene):
    return [ob for ob in scene.objects if ob.flow_emitter.enabled]


def obstacle_objects(scene):
    return [ob for ob in scene.objects if ob.flow_obstacle.enabled]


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


def sample_objects(scene, emitters, obstacles, start, end, progress=None):
    """Returns ({emitter name: [per-frame tuple]}, {obstacle name: [per-frame tuple]})."""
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
                p = ob.matrix_world.translation.copy()
                samples[ob.name].append((
                    p, _radius(ob, em), tuple(em.velocity),
                    em.temperature, em.fuel, em.smoke, em.burn, em.active,
                ))
            for ob in obstacles:
                m = ob.matrix_world.copy()
                center, half = _obstacle_box(ob, depsgraph, voxel_size)
                obstacle_samples[ob.name].append((m, center, half, ob.flow_obstacle.active))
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


def write_scene_file(path, scene, out_dir, device_index=-1, progress=None):
    s = scene.flow_smoke
    start, end = frame_range(scene)
    fps = scene.render.fps / scene.render.fps_base
    emitters = emitter_objects(scene)
    obstacles = obstacle_objects(scene)
    samples, obstacle_samples = sample_objects(scene, emitters, obstacles, start, end, progress)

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
    ]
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
        for i, (m, center, half, active) in enumerate(frames):
            # velocity of the box centre (rotation is not passed on)
            motion = _motion(frames, i, fps, lambda fr: fr[0] @ Vector(fr[1]))
            values = [m[r][c] for r in range(4) for c in range(4)]
            values += list(center) + list(half) + [push * motion[k] for k in range(3)]
            lines.append("o " + " ".join("%.9g" % x for x in values) + " %d" % int(active))
        lines.append("end_obstacle")

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return start, end, len(emitters)
