# SPDX-License-Identifier: GPL-3.0-or-later
"""Samples the Blender scene and writes the text scene file read by flowbake."""

import bpy


def _sim_collections(scene):
    return {sim.emitter_collection for sim in scene.flow_smoke.simulations if sim.emitter_collection}


def emitter_objects(scene, sim):
    """Enabled emitters of one simulation: the objects in its emitter collection, or,
    with no collection set, every emitter that is not in another simulation's collection."""
    if sim.emitter_collection is not None:
        return [ob for ob in sim.emitter_collection.all_objects if ob.flow_emitter.enabled]
    claimed = set()
    for coll in _sim_collections(scene):
        claimed.update(o.name for o in coll.all_objects)
    return [ob for ob in scene.objects if ob.flow_emitter.enabled and ob.name not in claimed]


def _radius(ob, em):
    if em.radius_mode == "CUSTOM":
        return em.radius
    scale = max(abs(s) for s in ob.matrix_world.to_scale())
    if ob.type == "EMPTY":
        return ob.empty_display_size * scale
    dims = ob.dimensions
    r = 0.5 * max(dims.x, dims.y, dims.z)
    return r if r > 0.0 else em.radius


def frame_range(scene, s):
    if s.use_scene_range:
        return scene.frame_start, scene.frame_end
    return s.frame_start, max(s.frame_start, s.frame_end)


def sample_emitters(scene, emitters, start, end, progress=None):
    """Returns {object name: [per-frame tuple]} with world positions and values."""
    samples = {ob.name: [] for ob in emitters}
    original = scene.frame_current
    try:
        for i, f in enumerate(range(start, end + 1)):
            scene.frame_set(f)
            for ob in emitters:
                em = ob.flow_emitter
                p = ob.matrix_world.translation.copy()
                samples[ob.name].append((
                    p, _radius(ob, em), tuple(em.velocity),
                    em.temperature, em.fuel, em.smoke, em.burn, em.active,
                ))
            if progress:
                progress(i, end - start + 1)
    finally:
        scene.frame_set(original)
    return samples


def write_scene_file(path, scene, s, out_dir, device_index=-1, progress=None):
    """Writes the flowbake scene file for simulation ``s``."""
    start, end = frame_range(scene, s)
    fps = scene.render.fps / scene.render.fps_base
    emitters = emitter_objects(scene, s)
    samples = sample_emitters(scene, emitters, start, end, progress)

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
            # object motion -> gas velocity (central difference where possible)
            prev_p = frames[i - 1][0] if i > 0 else p
            next_p = frames[i + 1][0] if i + 1 < len(frames) else p
            span = (1 if i > 0 else 0) + (1 if i + 1 < len(frames) else 0)
            motion = (next_p - prev_p) * (fps / span) if span else p * 0.0
            v = [vel[k] + em.inherit_velocity * motion[k] for k in range(3)]
            lines.append("f %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %.9g %d" % (
                p.x, p.y, p.z, r, v[0], v[1], v[2], temp, fuel, smoke, burn, int(active)))
        lines.append("end_emitter")

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return start, end, len(emitters)
