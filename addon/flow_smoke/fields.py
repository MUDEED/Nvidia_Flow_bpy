# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender force fields (Physics > Force Field) turned into Flow velocity grids.

Flow has no force fields. Each field becomes a texture emitter: a grid of
cells around the field object, re-sampled every frame, that blends the gas
velocity toward a target. With a target speed far above anything the gas
reaches and a coupling rate of |a| / target, the blend adds `a * dt` each step
and barely damps: a plain acceleration, like Blender's own fields. Drag is the
exception: it couples toward zero velocity, which is what drag is.

Force is the other exception. A radial force is the gradient of a potential,
and the pressure solve of an incompressible gas removes exactly that: pushing
on air from all sides only builds pressure. What it does to real air is make a
source or a sink, so Force adds (or removes) gas in a small core at its
centre: positive Strength blows outward, negative sucks inward, and Strength
is the gas speed one metre from the centre. Flow's pressure solve is local
and does not carry a lasting source's effect far on its own, so the gas is
also blended toward the ideal source flow S/r^2 (which has no divergence
outside the core, so the solve does not fight it). Its falloff scales that
blend; Max Distance limits it.

The other strengths, falloffs and directions follow Blender's effector code
(blenkernel/intern/effect.cc). Not carried over: shapes other than Point and
Plane, wind noise, Flow and quadratic drag.
"""

import numpy as np
from mathutils import noise

# Target speed for the acceleration trick, in Flow units/s. Flow stores
# texture emitter arrays as half floats (max 65504), so it must stay well below
# that; the side effect, a drag of |a|/target, stays around 5% at 10 m/s.
_TARGET_SPEED_FLOW = 2.0e4

# how fast (1/s) the gas is blended toward a source/sink's ideal flow
_GUIDE_RATE = 10.0

SUPPORTED = {"WIND", "FORCE", "VORTEX", "TURBULENCE", "DRAG"}


def field_objects(scene):
    return [ob for ob in scene.objects
            if ob.field is not None and ob.field.type in SUPPORTED and ob.flow_field.use]


def _falloff_func(fac, use_min, min_dist, use_max, max_dist, power):
    """Blender's falloff_func, vectorised."""
    if not use_min:
        min_dist = 0.0
    out = np.power(1.0 + np.maximum(fac - min_dist, 0.0), -power)
    out = np.where(fac < min_dist, 1.0, out)
    if use_max:
        out = np.where(fac > max_dist, 0.0, out)
    return out


def _covered_cells(mask, res, half, R, origin, cell, radius):
    """How many world-aligned cells of the given size sample a masked grid cell."""
    lo = np.floor((origin - 2.0 * radius) / cell)
    hi = np.ceil((origin + 2.0 * radius) / cell)
    axes = [(np.arange(lo[k], hi[k] + 1) + 0.5) * cell for k in range(3)]
    pts = np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1).reshape(-1, 3)
    local = (pts - origin) @ R  # world -> field space
    idx = np.floor((local / (2.0 * half) + 0.5) * res).astype(np.int64)
    ok = np.all((idx >= 0) & (idx < res), axis=1)
    idx = idx[ok]
    flat = (idx[:, 2] * res + idx[:, 1]) * res + idx[:, 0]
    return int(mask[flat].sum())


def half_size(ob):
    fd = ob.field
    if fd.use_max_distance and fd.distance_max > 0.0:
        return fd.distance_max
    return ob.flow_field.extent


def sample(ob, force_scale, unit_scale, voxel_size, steps_per_second):
    """(resolution, matrix 4x4, half size, velocities n^3x3, rates n^3, divergences n^3 or None)
    for one frame.

    unit_scale is Flow units per Blender unit. Divergences are in Flow's units:
    per velocity cell (twice the voxel size), not per unit length."""
    target_speed = _TARGET_SPEED_FLOW / unit_scale
    fd = ob.field
    res = int(ob.flow_field.resolution)
    loc, rot, _ = ob.matrix_world.decompose()
    R = np.array([list(r) for r in rot.to_matrix()], dtype=np.float64)
    origin = np.array(loc, dtype=np.float64)
    half = half_size(ob)
    matrix = np.identity(4)
    matrix[:3, :3] = R
    matrix[:3, 3] = origin

    # cell centres; index x fastest to match Flow's row-major textures
    t = ((np.arange(res) + 0.5) / res * 2.0 - 1.0) * half
    z, y, x = np.meshgrid(t, t, t, indexing="ij")
    local = np.stack([x.ravel(), y.ravel(), z.ravel()], axis=1)
    vec = local @ R.T  # field -> cell, world orientation
    axis = R[:, 2]

    along = vec @ axis
    if fd.shape == "PLANE":
        vec_eff = np.outer(along, axis)
    else:
        vec_eff = vec
    dist = np.linalg.norm(vec_eff, axis=1)

    # effector_falloff
    falloff = np.ones(len(vec))
    if fd.z_direction == "POSITIVE":
        falloff = np.where(along < 0.0, 0.0, falloff)
    elif fd.z_direction == "NEGATIVE":
        falloff = np.where(along > 0.0, 0.0, falloff)
    dist_args = (fd.use_min_distance, fd.distance_min, fd.use_max_distance, fd.distance_max,
                 fd.falloff_power)
    rad_args = (fd.use_radial_min, fd.radial_min, fd.use_radial_max, fd.radial_max,
                fd.radial_falloff)
    if fd.falloff_type == "TUBE":
        falloff = falloff * _falloff_func(np.abs(along), *dist_args)
        radial = np.linalg.norm(vec - np.outer(along, axis), axis=1)
        falloff = falloff * _falloff_func(radial, *rad_args)
    elif fd.falloff_type == "CONE":
        falloff = falloff * _falloff_func(dist, *dist_args)
        cos = np.clip(np.abs(along) / np.maximum(dist, 1e-12), 0.0, 1.0)
        falloff = falloff * _falloff_func(np.degrees(np.arccos(cos)), *rad_args)
    else:
        falloff = falloff * _falloff_func(dist, *dist_args)

    strength = fd.strength * force_scale
    kind = fd.type
    if kind == "DRAG":
        vel = np.zeros((len(vec), 3))
        rates = falloff * max(fd.linear_drag, 0.0) * force_scale
        return res, matrix, half, vel, rates, None

    if kind == "FORCE":
        # a source/sink: flow rate Q = 4*pi*S gives speed S at 1 m (Q / 4*pi*r^2)
        grid_cell = 2.0 * half / res
        velocity_cell = 2.0 * voxel_size
        # The gas is fastest at the core's edge (S / core^2). Keep that under
        # a quarter cell per step: Flow's advection overshoots on a faster source.
        max_speed = 0.25 * velocity_cell * steps_per_second
        core = max(2.0 * velocity_cell, 1.5 * grid_cell, np.sqrt(abs(strength) / max_speed))
        in_core = np.linalg.norm(vec, axis=1) < core
        if not in_core.any():
            in_core[np.argmin(np.linalg.norm(vec, axis=1))] = True
        # Flow samples the grid at its velocity cell centres (world-aligned,
        # (i + 0.5) * cell): the source's volume is that of the cells landing in it
        covered = _covered_cells(in_core, res, half, R, origin, velocity_cell, core)
        if covered == 0:
            return res, matrix, half, np.zeros((len(vec), 3)), np.zeros(len(vec)), None
        rate = 4.0 * np.pi * strength / (covered * velocity_cell ** 3)  # 1/s
        div = np.where(in_core, rate * velocity_cell * unit_scale, 0.0)
        r = np.maximum(np.linalg.norm(vec, axis=1), core)
        guide = vec / r[:, None] * (strength / r ** 2)[:, None]
        guide_rate = np.where(in_core, 0.0, _GUIDE_RATE * falloff)
        return res, matrix, half, guide, guide_rate, div

    if kind == "WIND":
        accel = np.broadcast_to(axis, vec.shape) * strength
    elif kind == "VORTEX":
        c = np.cross(np.broadcast_to(axis, vec.shape), vec_eff)
        accel = c / np.maximum(np.linalg.norm(c, axis=1), 1e-12)[:, None] * strength
    else:  # TURBULENCE
        size = max(fd.size, 1e-4)
        pts = vec + origin if fd.use_global_coords else vec
        accel = np.empty_like(pts)
        turb = noise.turbulence
        for i, (px, py, pz) in enumerate(pts / size):
            accel[i, 0] = -1.0 + 2.0 * turb((px, py, pz), 2, False, noise_basis="BLENDER")
            accel[i, 1] = -1.0 + 2.0 * turb((py, pz, px), 2, False, noise_basis="BLENDER")
            accel[i, 2] = -1.0 + 2.0 * turb((pz, px, py), 2, False, noise_basis="BLENDER")
        accel *= strength
    accel = accel * falloff[:, None]

    mag = np.linalg.norm(accel, axis=1)
    vel = accel / np.maximum(mag, 1e-12)[:, None] * target_speed
    rates = mag / target_speed
    return res, matrix, half, vel, rates, None
