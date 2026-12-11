# SPDX-License-Identifier: GPL-3.0-or-later
"""Freeze: copy a simulation's current bake to a permanent, versioned folder and
make a standalone Volume object from it, so later re-bakes cannot change it."""

import glob
import os
import re
import shutil

import bpy

from . import volume

_SAFE = re.compile(r"[^0-9A-Za-z_\-]+")


def safe_name(name):
    """File-system friendly version of a simulation name."""
    return _SAFE.sub("_", name).strip("_") or "Simulation"


def _version_re(base):
    return re.compile(r"^%s_v(\d{3,})$" % re.escape(base))


def next_version(assets_root, base):
    """1 + the highest existing <base>_vNNN folder or object."""
    pattern = _version_re(base)
    highest = 0
    if os.path.isdir(assets_root):
        for entry in os.listdir(assets_root):
            m = pattern.match(entry)
            if m:
                highest = max(highest, int(m.group(1)))
    for ob in bpy.data.objects:
        m = pattern.match(ob.name)
        if m:
            highest = max(highest, int(m.group(1)))
    return highest + 1


def bake_files(cache_dir, bake_id):
    """{frame: path} of one bake's VDB files."""
    files = {}
    for path in glob.glob(os.path.join(cache_dir, "flow_*.vdb")):
        m = volume._VDB_RE.match(os.path.basename(path))
        if m and (m.group(1) or "") == bake_id:
            files[int(m.group(2))] = path
    return files


def freeze(context, sim, cache_dir, assets_root, mark_asset=False):
    """Returns the new frozen object. Raises RuntimeError with a user message."""
    found = volume.latest_bake(cache_dir)
    if found is None:
        raise RuntimeError("Nothing to freeze: bake '%s' first" % sim.name)
    bake_id = sim.last_bake_id if bake_files(cache_dir, sim.last_bake_id) else found[0]
    files = bake_files(cache_dir, bake_id)
    if not files:
        raise RuntimeError("Nothing to freeze: no VDB files in %s" % cache_dir)
    frames = sorted(files)
    start, end = frames[0], frames[-1]
    missing = [f for f in range(start, end + 1) if f not in files]
    if missing:
        raise RuntimeError("Bake is incomplete (missing frame %d). Bake again before freezing" % missing[0])

    base = safe_name(sim.name)
    version = next_version(assets_root, base)
    label = "%s_v%03d" % (base, version)
    target = os.path.join(assets_root, label)
    os.makedirs(target, exist_ok=False)
    for frame in frames:
        shutil.copy2(files[frame], os.path.join(target, "%s_%06d.vdb" % (label, frame)))

    ob = volume.new_volume_object(context, label, volume.FROZEN_COLLECTION)
    volume.setup_sequence(ob.data, os.path.join(target, "%s_%06d.vdb" % (label, start)), start, end)

    live = sim.volume_object
    if live is not None:
        ob.matrix_world = live.matrix_world.copy()
        # keep any timing change made on the live object (e.g. shifted start frame)
        ob.data.frame_start = live.data.frame_start
    src_mat = live.data.materials[0] if live is not None and live.data.materials else None
    mat = src_mat.copy() if src_mat is not None else volume.ensure_material(sim, label + " Material")
    mat.name = label + " Material"
    ob.data.materials.append(mat)

    if mark_asset:
        ob.asset_mark()
        if not bpy.app.background:  # rendering a preview needs a GPU context
            try:
                ob.asset_generate_preview()
            except Exception:
                pass
    return ob
