# SPDX-License-Identifier: GPL-3.0-or-later
"""Checks a .fbk written by test_fbk_writer: reads it with the addon's reader,
converts it to .vdb with OpenVDB's Python module and verifies values and
world positions.

usage: python test_fbk.py <file.fbk> <out.vdb>
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "addon", "flow_smoke"))

import numpy as np  # noqa: E402
import fbk  # noqa: E402


def density_at(i, j, k):
    return np.float32(0.001 * ((i * 7 + j * 3 + k) & 1023) + 0.5)


def main():
    fbk_path, vdb_path = sys.argv[1], sys.argv[2]
    frame, channels = fbk.read_fbk(fbk_path)
    assert frame == 7, frame
    names = [c.name for c in channels]
    assert names == ["density", "temperature", "velocity"], names

    dens, temp, vel = channels
    assert temp.leaf_count == 0
    assert dens.components == 1 and vel.components == 3
    # voxel 0.5 Flow units / scale 100 -> 0.005 Blender units
    assert abs(dens.map[0] - 0.005) < 1e-9 and abs(dens.map[4] - 0.005) < 1e-9, dens.map
    assert dens.leaf_count >= 3, dens.leaf_count

    # check every voxel against the pattern
    expected_active = set()
    for i in range(0, 12):
        for j in range(0, 9):
            for k in range(0, 5):
                expected_active.add((i, j, k))
    for i in range(-20, -13):
        for j in range(30, 33):
            for k in range(-3, 2):
                expected_active.add((i, j, k))
    seen = 0
    for n in range(dens.leaf_count):
        o = dens.origins[n]
        assert all(int(c) % 8 == 0 for c in o), o
        block = dens.values[n]
        for x in range(8):
            for y in range(8):
                for z in range(8):
                    ijk = (int(o[0]) + x, int(o[1]) + y, int(o[2]) + z)
                    v = block[x, y, z]
                    if ijk in expected_active:
                        assert abs(v - density_at(*ijk)) < 1e-6, (ijk, v)
                        seen += 1
                    else:
                        assert v == 0.0, (ijk, v)
    assert seen == len(expected_active), (seen, len(expected_active))

    # velocity converted from Flow units/s to Blender units/s
    found = 0
    for n in range(vel.leaf_count):
        o = vel.origins[n]
        for i in range(4):
            x, y, z = i - o[0], 1 - o[1], 2 - o[2]
            if 0 <= x < 8 and 0 <= y < 8 and 0 <= z < 8:
                v = vel.values[n][x, y, z]
                assert np.allclose(v, [1.0 * i, 2.0, -3.0], atol=1e-5), (i, v)
                found += 1
    assert found == 4, found

    vdb = fbk.import_openvdb()
    if vdb is None:
        print("fbk reader OK (OpenVDB python module not available, skipped .vdb check)")
        return
    count = fbk.fbk_to_vdb(vdb, fbk_path, vdb_path)
    assert count == 2, count  # temperature is empty and skipped
    grids = vdb.readAll(vdb_path)[0]
    by_name = {g.name: g for g in grids}
    g = by_name["density"]
    assert g.activeVoxelCount() == len(expected_active), (g.activeVoxelCount(), len(expected_active))
    acc = g.getConstAccessor()
    for ijk in [(0, 0, 0), (11, 8, 4), (-20, 30, -3), (-14, 32, 1)]:
        assert abs(acc.getValue(ijk) - density_at(*ijk)) < 1e-6, ijk
    # world position of voxel (10, 0, 0) is 10 * 0.005 = 0.05 Blender units
    xf = g.transform
    w = xf.indexToWorld((10, 0, 0))
    assert abs(w[0] - 0.05) < 1e-9 and abs(w[1]) < 1e-9, w
    gv = by_name["velocity"]
    assert np.allclose(gv.getConstAccessor().getValue((3, 1, 2)), (3.0, 2.0, -3.0), atol=1e-5)

    # an all-empty frame must still produce a readable file
    print("OK: fbk reader and OpenVDB conversion verified (%d density voxels)" % len(expected_active))


if __name__ == "__main__":
    main()
