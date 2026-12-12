# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-frame geometry for flowbake: meshes, particles and force-field grids.

Each object gets one binary file next to scene.txt holding one record per
baked frame, in frame order, so flowbake can stream them without keeping the
whole animation in memory. Everything is little endian, world space, Blender
units; flowbake converts to Flow units.

  mesh   "FMSH" u32 vertices, u32 faces, u32 corners, u32 flags,
         f32 inner depth (how deep the inside reaches, 0 = open mesh),
         f32 divergence (1/s, gas expansion from the normal velocity),
         f32 positions[3V], f32 velocities[3V], i32 face sizes[F],
         i32 corner vertex indices[C], f32 corner weights[C] (flags & 1)
         flags & 2: winding is mirrored (negative scale)
  points "FPNT" u32 count, f32 positions[3N], f32 velocities[3N]
  grid   "FGRD" u32 resolution n, u32 flags, f32 matrix[16] (row major),
         f32 half size[3], f32 velocities[3n^3], f32 coupling rates[n^3],
         f32 divergences[n^3] (flags & 2), x varies fastest
         flags & 1: enabled
"""

import struct

import bpy
import numpy as np

MESH_HAS_WEIGHTS = 1
MESH_MIRRORED = 2


def _matrix(m):
    return np.array([list(row) for row in m], dtype=np.float64)


def _vertex_normals(me):
    n = np.empty(len(me.vertices) * 3, dtype=np.float32)
    normals = getattr(me, "vertex_normals", None)
    if normals is not None and len(normals) == len(me.vertices):
        normals.foreach_get("vector", n)
    else:
        me.vertices.foreach_get("normal", n)
    return n.reshape(-1, 3).astype(np.float64)


def _vertex_weights(ob, me, group_name):
    group = ob.vertex_groups.get(group_name) if group_name else None
    if group is None:
        return None
    gi = group.index
    w = np.zeros(len(me.vertices), dtype=np.float32)
    for v in me.vertices:
        for g in v.groups:
            if g.group == gi:
                w[v.index] = g.weight
                break
    return w


class MeshSample:
    """One frame of an evaluated mesh, world space."""

    __slots__ = ("positions", "normals", "face_sizes", "corners", "corner_weights", "mirrored",
                 "velocity", "normal_speed", "inherit")

    def __init__(self, ob, depsgraph, vertex_group="", velocity=(0.0, 0.0, 0.0), normal_speed=0.0,
                 inherit=0.0):
        ob_eval = ob.evaluated_get(depsgraph)
        me = ob_eval.to_mesh()
        try:
            nv = len(me.vertices)
            co = np.empty(nv * 3, dtype=np.float32)
            me.vertices.foreach_get("co", co)
            m = _matrix(ob_eval.matrix_world)
            rot = m[:3, :3]
            self.positions = co.reshape(-1, 3).astype(np.float64) @ rot.T + m[:3, 3]
            if normal_speed != 0.0:
                try:
                    normal_matrix = np.linalg.inv(rot).T
                except np.linalg.LinAlgError:
                    normal_matrix = rot
                nrm = _vertex_normals(me) @ normal_matrix.T
                length = np.linalg.norm(nrm, axis=1, keepdims=True)
                self.normals = nrm / np.maximum(length, 1e-12)
            else:
                self.normals = None
            sizes = np.empty(len(me.polygons), dtype=np.int32)
            me.polygons.foreach_get("loop_total", sizes)
            corners = np.empty(len(me.loops), dtype=np.int32)
            me.loops.foreach_get("vertex_index", corners)
            self.face_sizes = sizes
            self.corners = corners
            weights = _vertex_weights(ob, me, vertex_group)
            self.corner_weights = weights[corners] if weights is not None else None
            self.mirrored = np.linalg.det(rot) < 0.0
        finally:
            ob_eval.to_mesh_clear()
        self.velocity = np.array(velocity, dtype=np.float64)
        self.normal_speed = normal_speed
        self.inherit = inherit


class MeshStream:
    """Writes mesh records; each frame's vertex motion comes from its neighbours,
    so a record is written one frame late."""

    def __init__(self, path, fps):
        self.file = open(path, "wb")
        self.fps = fps
        self.prev = None
        self.cur = None
        self.records = 0

    def push(self, sample):
        if self.cur is not None:
            self._write(self.cur, self.prev, sample)
        self.prev, self.cur = self.cur, sample

    def close(self):
        if self.cur is not None:
            self._write(self.cur, self.prev, None)
        self.prev = self.cur = None
        self.file.close()

    def _motion(self, cur, prev, nxt):
        """Per-vertex world velocity, central difference where the topology matches."""
        n = len(cur.positions)
        prev_ok = prev is not None and len(prev.positions) == n
        next_ok = nxt is not None and len(nxt.positions) == n
        if prev_ok and next_ok:
            return (nxt.positions - prev.positions) * (0.5 * self.fps)
        if next_ok:
            return (nxt.positions - cur.positions) * self.fps
        if prev_ok:
            return (cur.positions - prev.positions) * self.fps
        return np.zeros_like(cur.positions)

    def _write(self, cur, prev, nxt):
        area, volume = _area_volume(cur)
        # a closed mesh's inside: 3V/A is the radius for a sphere, half the thickness for a slab
        depth = 3.0 * volume / area if area > 0.0 and volume > 0.0 else 0.0
        # gas leaving a closed surface at speed u expands the inside by u*A/V per second
        divergence = cur.normal_speed * area / volume if cur.normals is not None and volume > 0.0 else 0.0
        vel = np.broadcast_to(cur.velocity, cur.positions.shape).copy()
        if cur.inherit != 0.0:
            vel += cur.inherit * self._motion(cur, prev, nxt)
        if cur.normals is not None:
            vel += cur.normal_speed * cur.normals
        flags = 0
        if cur.corner_weights is not None:
            flags |= MESH_HAS_WEIGHTS
        if cur.mirrored:
            flags |= MESH_MIRRORED
        f = self.file
        f.write(struct.pack("<4sIIIIff", b"FMSH", len(cur.positions), len(cur.face_sizes),
                            len(cur.corners), flags, depth, divergence))
        f.write(cur.positions.astype("<f4").tobytes())
        f.write(vel.astype("<f4").tobytes())
        f.write(cur.face_sizes.astype("<i4").tobytes())
        f.write(cur.corners.astype("<i4").tobytes())
        if cur.corner_weights is not None:
            f.write(cur.corner_weights.astype("<f4").tobytes())
        self.records += 1


def _area_volume(sample):
    """Surface area and enclosed volume (0 when the mesh is open or inside out)."""
    sizes, corners, pos = sample.face_sizes, sample.corners, sample.positions
    if len(sizes) == 0:
        return 0.0, 0.0
    starts = np.concatenate(([0], np.cumsum(sizes)[:-1]))
    area = volume = 0.0
    for k in range(int(sizes.max()) - 2):  # fan triangles (0, k+1, k+2)
        sel = sizes > k + 2
        a = pos[corners[starts[sel]]]
        b = pos[corners[starts[sel] + k + 1]]
        c = pos[corners[starts[sel] + k + 2]]
        cr = np.cross(b - a, c - a)
        area += 0.5 * np.linalg.norm(cr, axis=1).sum()
        volume += np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0
    if sample.mirrored:
        volume = -volume
    # the volume formula only means something for a closed mesh; a nearly flat
    # or inside-out result is treated as open too
    if not _is_closed(sample) or volume <= 1e-9 or volume < 1e-4 * area ** 1.5:
        volume = 0.0
    return area, volume


def _is_closed(sample):
    """Every edge is shared by exactly two faces."""
    sizes, corners = sample.face_sizes, sample.corners
    starts = np.repeat(np.concatenate(([0], np.cumsum(sizes)[:-1])), sizes)
    nxt = np.arange(len(corners)) + 1
    wrap = nxt == starts + np.repeat(sizes, sizes)  # last corner of each face
    nxt[wrap] = starts[wrap]
    a, b = corners, corners[nxt]
    keys = np.minimum(a, b).astype(np.int64) * (int(len(sample.positions)) + 1) + np.maximum(a, b)
    _, counts = np.unique(keys, return_counts=True)
    return bool(len(counts)) and bool(np.all(counts == 2))


# ------------------------------------------------------------- particles ----

def _alive_value():
    """foreach_get returns an enum's internal value, not its position in the list."""
    return bpy.types.Particle.bl_rna.properties["alive_state"].enum_items["ALIVE"].value

_offset_cache = {}


def _sphere_offsets(radius_cells):
    """Integer lattice offsets (in cells) inside a sphere of the given radius."""
    k = int(np.ceil(radius_cells))
    key = (k, round(radius_cells, 2))
    offsets = _offset_cache.get(key)
    if offsets is None:
        r = np.arange(-k, k + 1, dtype=np.float64)
        grid = np.stack(np.meshgrid(r, r, r, indexing="ij"), axis=-1).reshape(-1, 3)
        offsets = grid[np.einsum("ij,ij->i", grid, grid) <= radius_cells * radius_cells + 1e-9]
        _offset_cache[key] = offsets
    return offsets


MAX_POINTS_PER_PARTICLE = 4189  # a sphere 10 cells across


def particle_points(ob, depsgraph, system_name, size_scale, cell_size, velocity, inherit):
    """(positions Nx3, velocities Nx3) of the live particles of one particle system.

    Flow splats each point into the 2x2x2 cells around it, so a particle wider
    than a cell is filled with extra points one cell apart."""
    empty = (np.zeros((0, 3)), np.zeros((0, 3)))
    psys = ob.evaluated_get(depsgraph).particle_systems.get(system_name)
    if psys is None or len(psys.particles) == 0:
        return empty
    parts = psys.particles
    n = len(parts)
    loc = np.empty(n * 3, dtype=np.float32)
    vel = np.empty(n * 3, dtype=np.float32)
    size = np.empty(n, dtype=np.float32)
    alive = np.empty(n, dtype=np.int32)
    parts.foreach_get("location", loc)
    parts.foreach_get("velocity", vel)
    parts.foreach_get("size", size)
    parts.foreach_get("alive_state", alive)
    keep = alive == _alive_value()
    if not keep.any():
        return empty
    loc = loc.reshape(-1, 3)[keep].astype(np.float64)
    vel = vel.reshape(-1, 3)[keep].astype(np.float64) * inherit + np.asarray(velocity, dtype=np.float64)
    radius_cells = np.round(size[keep].astype(np.float64) * size_scale / cell_size * 2.0) / 2.0
    out_pos, out_vel = [], []
    small = radius_cells <= 1.0
    if small.any():
        out_pos.append(loc[small])
        out_vel.append(vel[small])
    for rc in np.unique(radius_cells[~small]):
        sel = radius_cells == rc
        offsets = _sphere_offsets(rc)
        if len(offsets) > MAX_POINTS_PER_PARTICLE:
            offsets = offsets[np.linspace(0, len(offsets) - 1, MAX_POINTS_PER_PARTICLE).astype(int)]
        offsets = offsets * cell_size
        p = (loc[sel][:, None, :] + offsets[None, :, :]).reshape(-1, 3)
        v = np.repeat(vel[sel], len(offsets), axis=0)
        out_pos.append(p)
        out_vel.append(v)
    return np.concatenate(out_pos), np.concatenate(out_vel)


class PointStream:
    def __init__(self, path):
        self.file = open(path, "wb")
        self.records = 0

    def push(self, positions, velocities):
        self.file.write(struct.pack("<4sI", b"FPNT", len(positions)))
        self.file.write(np.asarray(positions).astype("<f4").tobytes())
        self.file.write(np.asarray(velocities).astype("<f4").tobytes())
        self.records += 1

    def close(self):
        self.file.close()


class GridStream:
    def __init__(self, path):
        self.file = open(path, "wb")
        self.records = 0

    def push(self, resolution, enabled, matrix, half_size, velocities, rates, divergences=None):
        f = self.file
        flags = (1 if enabled else 0) | (2 if divergences is not None else 0)
        f.write(struct.pack("<4sII", b"FGRD", resolution, flags))
        f.write(np.asarray(matrix, dtype="<f4").reshape(16).tobytes())
        f.write(np.asarray(half_size, dtype="<f4").reshape(3).tobytes())
        f.write(np.asarray(velocities, dtype="<f4").reshape(-1).tobytes())
        f.write(np.asarray(rates, dtype="<f4").reshape(-1).tobytes())
        if divergences is not None:
            f.write(np.asarray(divergences, dtype="<f4").reshape(-1).tobytes())
        self.records += 1

    def close(self):
        self.file.close()
