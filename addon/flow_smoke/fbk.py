# SPDX-License-Identifier: GPL-3.0-or-later
"""Reader for the per-frame ``.fbk`` files written by ``flowbake`` and
conversion of their contents to OpenVDB grids.

This module does not import ``bpy`` so it can be tested outside Blender.

File layout (little endian)::

    uint32 magic 'FLBK', uint32 version, uint32 frame, uint32 channel_count
    per channel:
        char[16] name
        uint32 components (1 = float, 3 = vec3)
        uint32 leaf_count
        float64[12] map   (row-major 3x3 index->world matrix, then translation)
        int32[leaf_count][3] leaf origins (index space, multiples of 8)
        float32[leaf_count][512][components] values, voxel n = x*64 + y*8 + z
"""

import os
import struct

import numpy as np

MAGIC = 0x4B424C46
VERSION = 1


class Channel:
    __slots__ = ("name", "components", "origins", "values", "map")

    def __init__(self, name, components, origins, values, map_):
        self.name = name
        self.components = components
        self.origins = origins      # (N, 3) int32
        self.values = values        # (N, 8, 8, 8) or (N, 8, 8, 8, 3) float32
        self.map = map_             # (12,) float64

    @property
    def leaf_count(self):
        return int(self.origins.shape[0])

    def openvdb_matrix(self):
        """4x4 matrix in OpenVDB's row-vector convention (translation in last row)."""
        m = self.map
        return [
            [m[0], m[3], m[6], 0.0],
            [m[1], m[4], m[7], 0.0],
            [m[2], m[5], m[8], 0.0],
            [m[9], m[10], m[11], 1.0],
        ]


class FbkError(Exception):
    pass


def read_fbk(path):
    """Return ``(frame, [Channel, ...])`` for one ``.fbk`` file."""
    with open(path, "rb") as f:
        data = bytearray(f.read())  # writable: OpenVDB 12 rejects read-only arrays
    if len(data) < 16:
        raise FbkError("%s: file too small" % path)
    magic, version, frame, count = struct.unpack_from("<4I", data, 0)
    if magic != MAGIC:
        raise FbkError("%s: not a flowbake file" % path)
    if version != VERSION:
        raise FbkError("%s: unsupported version %d" % (path, version))
    offset = 16
    channels = []
    for _ in range(count):
        if offset + 16 + 8 + 96 > len(data):
            raise FbkError("%s: truncated channel header" % path)
        name = data[offset:offset + 16].split(b"\0", 1)[0].decode("ascii", "replace")
        offset += 16
        components, leaf_count = struct.unpack_from("<2I", data, offset)
        offset += 8
        map_ = np.frombuffer(data, dtype="<f8", count=12, offset=offset).copy()
        offset += 96
        n_orig = leaf_count * 3
        n_vals = leaf_count * 512 * components
        need = n_orig * 4 + n_vals * 4
        if offset + need > len(data):
            raise FbkError("%s: truncated data for channel %s" % (path, name))
        origins = np.frombuffer(data, dtype="<i4", count=n_orig, offset=offset).reshape(leaf_count, 3)
        offset += n_orig * 4
        values = np.frombuffer(data, dtype="<f4", count=n_vals, offset=offset)
        offset += n_vals * 4
        if components == 1:
            values = values.reshape(leaf_count, 8, 8, 8)
        else:
            values = values.reshape(leaf_count, 8, 8, 8, components)
        channels.append(Channel(name, components, origins, values, map_))
    return frame, channels


def import_openvdb():
    """Blender bundles OpenVDB's Python module as ``openvdb`` (newer builds)
    or ``pyopenvdb`` (older builds)."""
    try:
        import openvdb as vdb  # noqa: F401
        return vdb
    except ImportError:
        pass
    try:
        import pyopenvdb as vdb  # noqa: F401
        return vdb
    except ImportError:
        return None


def _set_fog_volume(vdb, grid):
    try:
        grid.gridClass = vdb.GridClass.FOG_VOLUME
    except Exception:
        try:
            grid.gridClass = "fog volume"
        except Exception:
            pass


def channel_to_grid(vdb, ch, tolerance=1e-4):
    """Build an OpenVDB grid from one channel. Returns None if empty."""
    if ch.leaf_count == 0:
        return None
    if ch.components == 1:
        grid = vdb.FloatGrid()
        peak = np.abs(ch.values).reshape(ch.leaf_count, -1).max(axis=1)
    else:
        grid = vdb.Vec3SGrid()
        peak = np.abs(ch.values).reshape(ch.leaf_count, -1).max(axis=1)
    keep = np.nonzero(peak > tolerance)[0]
    if keep.size == 0:
        return None
    tol = tolerance if ch.components == 1 else (tolerance,) * ch.components
    for i in keep:
        o = ch.origins[i]
        grid.copyFromArray(ch.values[i], (int(o[0]), int(o[1]), int(o[2])), tol)
    grid.transform = vdb.createLinearTransform(ch.openvdb_matrix())
    grid.name = ch.name
    if ch.components == 1:
        _set_fog_volume(vdb, grid)
    return grid


def fbk_to_vdb(vdb, fbk_path, vdb_path, tolerance=1e-4, density_scale=1.0):
    """Convert one ``.fbk`` file to ``.vdb``. Returns the number of grids written."""
    frame, channels = read_fbk(fbk_path)
    grids = []
    for ch in channels:
        if density_scale != 1.0 and ch.name == "density":
            ch.values = ch.values * np.float32(density_scale)
        grid = channel_to_grid(vdb, ch, tolerance)
        if grid is not None:
            grids.append(grid)
    if not grids:
        # Blender needs a readable file for every frame of a sequence; write an
        # empty density grid so the frame simply renders as empty space.
        grid = vdb.FloatGrid()
        grid.name = "density"
        if channels:
            grid.transform = vdb.createLinearTransform(channels[0].openvdb_matrix())
        _set_fog_volume(vdb, grid)
        grids.append(grid)
    tmp = vdb_path + ".tmp.vdb"
    vdb.write(tmp, grids)
    os.replace(tmp, vdb_path)
    return len(grids)
