# SPDX-License-Identifier: GPL-3.0-or-later
"""GPU test: builds small scenes in Blender, exports them, runs the real
flowbake on the GPU and checks where the smoke ends up.

usage: blender -b --factory-startup --python tests/run_gpu.py -- <flowbake executable> [case ...]

flowbake's folder must hold nvflow/nvflowext (the build copies them there).
"""
import os
import subprocess
import sys
import tempfile

import bpy
import numpy as np

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "addon"))
import flow_smoke  # noqa: E402
from flow_smoke import fbk, scene_export  # noqa: E402

args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
EXE = os.path.abspath(args[0])
ONLY = set(args[1:])
WORK = tempfile.mkdtemp(prefix="flow_gpu_")
flow_smoke.register()


def reset(frames=10, voxel=0.05):
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob)
    for coll in (bpy.data.meshes, bpy.data.particles, bpy.data.armatures):
        for block in list(coll):
            coll.remove(block)
    scene = bpy.context.scene
    scene.frame_start, scene.frame_end = 1, frames
    scene.frame_set(1)
    s = scene.flow_smoke
    s.use_scene_range = True
    s.voxel_size = voxel
    s.vorticity = 0.0
    return scene


def smoke_emitter(ob, **kw):
    em = ob.flow_emitter
    em.enabled = True
    em.preset = "SMOKE"
    em.velocity = (0.0, 0.0, 0.0)
    for k, v in kw.items():
        setattr(em, k, v)
    return em


def bake(name, velocity_frame=None):
    """Bake the current scene; returns {frame: Nx3 world positions with smoke}.

    With velocity_frame, also returns a function giving that frame's mean gas
    velocity near a point."""
    scene = bpy.context.scene
    scene.flow_smoke.export_velocity = velocity_frame is not None
    out = os.path.join(WORK, name)
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "scene.txt")
    start, end, _ = scene_export.write_scene_file(path, scene, out)
    proc = subprocess.run([EXE, path], cwd=os.path.dirname(EXE), capture_output=True, text=True,
                          timeout=600)
    log = proc.stdout + proc.stderr
    with open(os.path.join(out, "flowbake.log"), "w") as f:
        f.write(log)
    if proc.returncode != 0 or "ERROR" in log:
        raise AssertionError("%s: flowbake failed (%d):\n%s" % (name, proc.returncode, log[-2000:]))
    result = {}
    for frame in range(start, end + 1):
        _, channels = fbk.read_fbk(os.path.join(out, "flow_%06d.fbk" % frame))
        ch = {c.name: c for c in channels}
        result[frame] = smoke_points(ch["density"])
        if frame == velocity_frame:
            vel_channel = ch["velocity"]
    if velocity_frame is None:
        return result
    return result, velocity_sampler(vel_channel)


def cell_centres(ch):
    n = np.arange(512)
    local = np.stack([n // 64, (n // 8) % 8, n % 8], axis=1)
    idx = (ch.origins[:, None, :] + local[None] + 0.5).reshape(-1, 3)
    m = np.asarray(ch.map, dtype=np.float64)
    return idx @ m[:9].reshape(3, 3).T + m[9:12]


def velocity_sampler(ch):
    pos = cell_centres(ch)
    vel = ch.values.reshape(-1, 3)
    cell = np.linalg.norm(np.asarray(ch.map[:3]))

    def at(p):
        sel = np.linalg.norm(pos - np.asarray(p), axis=1) < cell
        return vel[sel].mean(0) if sel.any() else np.zeros(3)
    return at


def smoke_points(ch, threshold=0.02):
    if ch.leaf_count == 0:
        return np.zeros((0, 3))
    vals = ch.values.reshape(ch.leaf_count, 512, -1)[..., 0]
    leaf, n = np.nonzero(vals > threshold)
    local = np.stack([n // 64, (n // 8) % 8, n % 8], axis=1)
    idx = ch.origins[leaf] + local + 0.5
    m = np.asarray(ch.map, dtype=np.float64)
    return idx @ m[:9].reshape(3, 3).T + m[9:12]


def describe(name, pts):
    if len(pts) == 0:
        print("  %-12s empty" % name)
        return
    print("  %-12s n=%6d centre=%s min=%s max=%s" % (
        name, len(pts), np.round(pts.mean(0), 2), np.round(pts.min(0), 2), np.round(pts.max(0), 2)))


# ---------------------------------------------------------------- cases ----

def case_mesh_surface():
    """A cube mesh emits from its surface, where the cube is."""
    reset()
    bpy.ops.mesh.primitive_cube_add(size=1.0, location=(2.0, 0.0, 0.0))
    smoke_emitter(bpy.context.object, source="MESH", surface_distance=0.05)
    pts = bake("mesh_surface")[3]
    describe("frame 3", pts)
    assert len(pts) > 100
    assert np.allclose(pts.mean(0)[:2], (2.0, 0.0), atol=0.15), pts.mean(0)
    inside = np.all(np.abs(pts - (2.0, 0.0, 0.0)) < 0.65, axis=1)
    assert inside.mean() > 0.9, inside.mean()


def case_mesh_vertex_group():
    """Only the top half of the cube is weighted: the smoke starts there."""
    reset()
    bpy.ops.mesh.primitive_cube_add(size=1.0)
    ob = bpy.context.object
    vg = ob.vertex_groups.new(name="top")
    vg.add([v.index for v in ob.data.vertices if v.co.z > 0.0], 1.0, "REPLACE")
    smoke_emitter(ob, source="MESH", vertex_group="top", surface_distance=0.05)
    pts = bake("mesh_vgroup")[2]
    describe("frame 2", pts)
    assert len(pts) > 50
    top, bottom = (pts[:, 2] > 0.25).sum(), (pts[:, 2] < -0.25).sum()
    assert top > 3 * max(bottom, 1), (top, bottom)


def case_sphere_velocity():
    """Reference: the sphere emitter's velocity carries the smoke up."""
    reset(frames=12)
    ob = bpy.data.objects.new("e", None)
    bpy.context.collection.objects.link(ob)
    smoke_emitter(ob, radius_mode="CUSTOM", radius=0.3, velocity=(0.0, 0.0, 3.0),
                  couple_velocity=20.0)
    pts = bake("sphere_velocity")[12]
    describe("frame 12", pts)
    assert pts[:, 2].max() > 0.6


def case_mesh_velocity():
    """The mesh emitter's constant velocity carries the smoke up."""
    reset(frames=12)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.3)
    smoke_emitter(bpy.context.object, source="MESH", velocity=(0.0, 0.0, 3.0),
                  couple_velocity=20.0, couple_smoke=20.0)
    pts = bake("mesh_velocity")[12]
    describe("frame 12", pts)
    assert pts[:, 2].max() > 0.6


def case_mesh_normal_velocity():
    """Normal velocity blows smoke outward in every direction, also down."""
    reset(frames=12)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.3)
    smoke_emitter(bpy.context.object, source="MESH", normal_velocity=3.0, couple_velocity=20.0,
                  couple_smoke=20.0)
    frames, vel = bake("mesh_normal", velocity_frame=6)
    describe("frame 12", frames[12])
    for d in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, 0, -1), (0, 0, 1)):
        v = vel(np.asarray(d) * 0.45)
        print("    velocity at", d, np.round(v, 2))
        # leaving the 0.3 sphere at 3 m/s, spreading as 1/r^2: about 1.3 m/s at 0.45
        assert 0.8 < np.dot(v, d) < 2.5, (d, v)


def case_mesh_deform():
    """A shape key moves the mesh: emission follows the deformed surface."""
    reset(frames=8)
    bpy.ops.mesh.primitive_cube_add(size=0.4)
    ob = bpy.context.object
    ob.shape_key_add(name="Basis")
    key = ob.shape_key_add(name="moved")
    for v in key.data:
        v.co.x += 2.0
    key.value = 0.0
    key.keyframe_insert("value", frame=1)
    key.value = 1.0
    key.keyframe_insert("value", frame=2)
    smoke_emitter(ob, source="MESH")
    smoke = ob.flow_emitter
    smoke.active = True
    pts = bake("mesh_deform")[8]
    describe("frame 8", pts)
    assert pts[:, 0].max() > 1.9, "smoke should reach the deformed position"


def case_particles():
    """Particles flying up emit smoke along their way."""
    reset(frames=20)
    bpy.ops.mesh.primitive_plane_add(size=1.0)
    ob = bpy.context.object
    ob.modifiers.new("psys", "PARTICLE_SYSTEM")
    ps = ob.particle_systems[0]
    st = ps.settings
    st.count, st.frame_start, st.frame_end, st.lifetime = 200, 1, 10, 100
    st.normal_factor = 3.0
    st.effector_weights.gravity = 0.0
    st.particle_size = 0.05
    smoke_emitter(ob, source="PARTICLES", particle_system=ps.name, couple_smoke=50.0)
    pts = bake("particles")[20]
    describe("frame 20", pts)
    assert len(pts) > 50
    assert pts[:, 2].max() > 1.0, "smoke should follow the particles up"


def rising_smoke(radius=0.25, z=0.0):
    ob = bpy.data.objects.new("e", None)
    bpy.context.collection.objects.link(ob)
    ob.location.z = z
    smoke_emitter(ob, radius_mode="CUSTOM", radius=radius, velocity=(0.0, 0.0, 3.0),
                  couple_velocity=20.0, couple_smoke=20.0)
    return ob


def case_rising_control():
    """Control for the obstacle cases: the same smoke with nothing in the way."""
    reset(frames=40)
    rising_smoke()
    frames = bake("rising_control")
    for f in (12, 20, 40):
        describe("frame %d" % f, frames[f])
    assert frames[40][:, 2].max() > 1.5


def case_obstacle_mesh_sphere():
    """A wide rising jet flows around a small sphere obstacle, none gets inside it."""
    reset(frames=40)
    rising_smoke(radius=0.4)
    bpy.ops.mesh.primitive_uv_sphere_add(radius=0.2, location=(0.0, 0.0, 0.8))
    obstacle = bpy.context.object
    obstacle.flow_obstacle.enabled = True
    assert scene_export.obstacle_shape(obstacle) == "MESH"
    pts = bake("obstacle_sphere")[40]
    describe("frame 40", pts)
    d = np.linalg.norm(pts - (0.0, 0.0, 0.8), axis=1)
    inside, above = (d < 0.15).sum(), (pts[:, 2] > 1.1).sum()
    print("    inside", inside, "above the sphere", above)
    assert inside < 0.005 * len(pts), inside
    assert above > 100, "smoke should pass around the sphere"


def case_obstacle_box():
    """The bounding-box shape still works: an empty's cube stays clear of smoke."""
    reset(frames=40)
    rising_smoke(radius=0.4)
    box = bpy.data.objects.new("box", None)
    bpy.context.collection.objects.link(box)
    box.empty_display_type = "CUBE"
    box.empty_display_size = 0.2
    box.location.z = 0.8
    box.flow_obstacle.enabled = True
    assert scene_export.obstacle_shape(box) == "BOX"
    pts = bake("obstacle_box")[40]
    describe("frame 40", pts)
    inside = np.all(np.abs(pts - (0.0, 0.0, 0.8)) < 0.15, axis=1).sum()
    print("    inside", inside)
    assert inside == 0 and (pts[:, 2] > 1.1).sum() > 100


def case_obstacle_open_plane():
    """An open plane is a wall: rising smoke stays below it."""
    reset(frames=20)
    rising_smoke()
    bpy.ops.mesh.primitive_plane_add(size=3.0, location=(0.0, 0.0, 0.7))
    bpy.context.object.flow_obstacle.enabled = True
    pts = bake("obstacle_plane")[20]
    describe("frame 20", pts)
    assert len(pts) > 100
    assert pts[:, 2].max() > 0.5, "smoke should rise up to the plane"
    assert (pts[:, 2] > 0.75).sum() < 0.005 * len(pts), "smoke leaked through the plane"


def case_obstacle_mesh_moving():
    """A moving mesh obstacle pushes the gas in front of it; with Push Gas 0 it does not."""
    ahead = moving_cube_push(1.0)
    still = moving_cube_push(0.0)
    assert ahead > 0.5 and abs(still) < 0.25 * ahead, (ahead, still)


def moving_cube_push(push):
    reset(frames=10)
    cloud = bpy.data.objects.new("cloud", None)
    bpy.context.collection.objects.link(cloud)
    smoke_emitter(cloud, radius_mode="CUSTOM", radius=1.0)
    bpy.ops.mesh.primitive_cube_add(size=0.3, location=(-0.6, 0.0, 0.0))
    cube = bpy.context.object
    cube.flow_obstacle.enabled = True
    cube.flow_obstacle.inherit_velocity = push
    cube.keyframe_insert("location", frame=1)
    cube.location.x = 0.6
    cube.keyframe_insert("location", frame=10)
    for fc in cube.animation_data.action.fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "LINEAR"
    speed = 1.2 / (9 / bpy.context.scene.render.fps)
    _, vel = bake("obstacle_moving_%g" % push, velocity_frame=6)
    x = -0.6 + 1.2 * 5 / 9
    ahead = vel((x + 0.25, 0.0, 0.0))
    print("    push %g, cube speed %.2f, gas just ahead %s" % (push, speed, np.round(ahead, 2)))
    return ahead[0]


def still_cloud(radius=1.0):
    """Smoke that fills a sphere without forcing any velocity."""
    cloud = bpy.data.objects.new("cloud", None)
    bpy.context.collection.objects.link(cloud)
    smoke_emitter(cloud, radius_mode="CUSTOM", radius=radius, couple_velocity=0.0,
                  temperature=0.0)
    return cloud


def add_field(kind, location=(0.0, 0.0, 0.0), rotation=(0.0, 0.0, 0.0), **settings):
    ob = bpy.data.objects.new(kind.lower(), None)
    bpy.context.collection.objects.link(ob)
    ob.location, ob.rotation_euler = location, rotation
    bpy.context.view_layer.objects.active = ob
    ob.select_set(True)
    bpy.ops.object.forcefield_toggle()
    ob.field.type = kind
    for k, v in settings.items():
        setattr(ob.field, k, v)
    return ob


def case_field_wind():
    """Wind along its Z axis (pointed at +x) accelerates the gas at Strength m/s^2."""
    reset(frames=12)
    still_cloud()
    add_field("WIND", rotation=(0.0, np.pi / 2, 0.0), strength=2.0)
    _, vel = bake("field_wind", velocity_frame=12)
    v = vel((0.0, 0.0, 0.0))
    expected = 2.0 * 12 / bpy.context.scene.render.fps
    print("    gas velocity %s, ideal %.2f along x" % (np.round(v, 2), expected))
    # the pressure solve resists the field's edges a little: ~0.85x the ideal
    assert 0.6 * expected < v[0] < 1.2 * expected and abs(v[1]) < 0.1, v


def field_velocity(name, kind, frames=12, **settings):
    reset(frames=frames)
    still_cloud()
    add_field(kind, **settings)
    return bake(name, velocity_frame=frames)[1]


def case_field_vortex():
    """Vortex: the gas turns counter-clockwise around the field's Z axis."""
    vel = field_velocity("field_vortex", "VORTEX", strength=2.0)
    vx, vy = vel((0.5, 0.0, 0.0)), vel((0.0, 0.5, 0.0))
    print("    at +x %s, at +y %s" % (np.round(vx, 2), np.round(vy, 2)))
    assert vx[1] > 0.3 and vy[0] < -0.3, (vx, vy)


def case_field_force():
    """Force is a source/sink: positive blows out, negative sucks in, Strength = speed at 1 m.

    Checked late (frame 36) too: a source used to run away over time."""
    for strength in (0.5, -0.5):
        vel = field_velocity("field_force_%g" % strength, "FORCE", frames=36, strength=strength)
        for d in ((1, 0, 0), (0, 1, 0), (0, 0, -1)):
            v = np.dot(vel(d), d)
            print("    strength %g, radial speed at 1 m %s: %.2f" % (strength, d, v))
            assert abs(v - strength) < 0.25 * abs(strength), (strength, d, v)


def case_field_max_distance():
    """Max Distance limits where the field acts."""
    vel = field_velocity("field_maxdist", "WIND", rotation=(0.0, np.pi / 2, 0.0), strength=2.0,
                         use_max_distance=True, distance_max=0.4)
    near, far = vel((0.0, 0.0, 0.0)), vel((0.0, 0.0, 0.9))
    print("    inside %s, outside %s" % (np.round(near, 2), np.round(far, 2)))
    assert near[0] > 0.3 and abs(far[0]) < 0.3 * near[0], (near, far)


def case_field_drag():
    """Drag holds back what the wind accelerates."""
    reset(frames=24)
    still_cloud()
    add_field("WIND", rotation=(0.0, np.pi / 2, 0.0), strength=2.0)
    free = bake("field_drag_off", velocity_frame=24)[1]((0.0, 0.0, 0.0))
    add_field("DRAG", linear_drag=4.0)
    held = bake("field_drag_on", velocity_frame=24)[1]((0.0, 0.0, 0.0))
    print("    wind only %s, with drag %s" % (np.round(free, 2), np.round(held, 2)))
    # terminal speed with linear drag k: a/k = 0.5 m/s
    assert held[0] < 0.6 * free[0] and held[0] < 0.75, (free, held)


def case_field_turbulence():
    """Turbulence stirs still gas in every direction."""
    vel = field_velocity("field_turbulence", "TURBULENCE", strength=4.0, size=0.5)
    samples = np.array([vel(p) for p in [(x, y, 0.0) for x in (-0.5, 0.0, 0.5)
                                         for y in (-0.5, 0.0, 0.5)]])
    print("    speeds", np.round(np.linalg.norm(samples, axis=1), 2))
    assert np.linalg.norm(samples, axis=1).mean() > 0.2
    assert samples[:, 0].std() > 0.1 and samples[:, 1].std() > 0.1


def channel_max(name, channel, frame):
    _, channels = fbk.read_fbk(os.path.join(WORK, name, "flow_%06d.fbk" % frame))
    ch = {c.name: c for c in channels}[channel]
    return float(ch.values.max()) if ch.leaf_count else 0.0


def case_combustion_toggle():
    """Combustion off: fuel never ignites, but the heat still rises. On: it burns."""
    for on in (True, False):
        reset(frames=12)
        bpy.context.scene.flow_smoke.combustion = on
        ob = bpy.data.objects.new("fire", None)
        bpy.context.collection.objects.link(ob)
        ob.flow_emitter.enabled = True
        ob.flow_emitter.preset = "FIRE"
        ob.flow_emitter.velocity = (0.0, 0.0, 0.0)
        name = "combustion_%s" % ("on" if on else "off")
        _, vel = bake(name, velocity_frame=12)
        flame = channel_max(name, "flame", 12)
        rise = vel((0.0, 0.0, 0.3))[2]
        print("    combustion %s: max flame %.3f, gas rising at %.2f m/s" % (on, flame, rise))
        if on:
            assert flame > 0.05, flame
        else:
            assert flame < 1e-3 and rise > 0.1, (flame, rise)


def run_flowbake(out, path):
    proc = subprocess.run([EXE, path], cwd=os.path.dirname(EXE), capture_output=True, text=True,
                          timeout=600)
    log = proc.stdout + proc.stderr
    if proc.returncode != 0 or "ERROR" in log:
        raise AssertionError("%s: flowbake failed (%d):\n%s" % (out, proc.returncode, log[-2000:]))
    return log


def density_cells(out, frame):
    """{voxel index: density} of one baked frame."""
    _, channels = fbk.read_fbk(os.path.join(out, "flow_%06d.fbk" % frame))
    ch = {c.name: c for c in channels}["density"]
    if ch.leaf_count == 0:
        return {}
    n = np.arange(512)
    local = np.stack([n // 64, (n // 8) % 8, n % 8], axis=1)
    idx = (ch.origins[:, None, :] + local[None]).reshape(-1, 3)
    vals = ch.values.reshape(-1)
    keep = vals > 1e-4
    return dict(zip(map(tuple, idx[keep]), vals[keep]))


def density_difference(a, b):
    """Summed |a - b| over summed a."""
    keys = set(a) | set(b)
    diff = sum(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in keys)
    return diff / max(sum(a.values()), 1e-9)


def resume_scene():
    """A moving emitter, a mesh obstacle and wind: everything that streams per frame."""
    reset(frames=24)
    bpy.context.scene.flow_smoke.vorticity = 0.3
    ob = rising_smoke(radius=0.2)
    ob.location.x = -0.4
    ob.keyframe_insert("location", frame=1)
    ob.location.x = 0.4
    ob.keyframe_insert("location", frame=24)
    bpy.ops.mesh.primitive_cube_add(size=0.4, location=(0.0, 0.0, 0.9))
    bpy.context.active_object.flow_obstacle.enabled = True
    add_field("WIND", location=(0.0, -1.0, 1.0), rotation=(-1.5708, 0.0, 0.0), strength=2.0)


def case_resume():
    """Baking 1-11 then resuming to 24 matches one bake of 1-24 (11 frames end mid-step)."""
    from flow_smoke import bake as bake_ops
    scene = bpy.context.scene
    resume_scene()
    full = os.path.join(WORK, "resume_full")
    os.makedirs(full, exist_ok=True)
    scene_export.write_scene_file(os.path.join(full, "scene.txt"), scene, full)
    run_flowbake(full, os.path.join(full, "scene.txt"))

    # same scene again: how much two identical bakes differ on this GPU
    again = os.path.join(WORK, "resume_again")
    os.makedirs(again, exist_ok=True)
    scene_export.write_scene_file(os.path.join(again, "scene.txt"), scene, again)
    run_flowbake(again, os.path.join(again, "scene.txt"))

    part = os.path.join(WORK, "resume_part")
    os.makedirs(part, exist_ok=True)
    scene.frame_end = 11
    scene_export.write_scene_file(os.path.join(part, "scene.txt"), scene, part)
    run_flowbake(part, os.path.join(part, "scene.txt"))
    assert bake_ops.saved_frame(part) == 11, bake_ops.saved_frame(part)
    scene.frame_end = 24
    assert bake_ops.resume_frame(scene, part) == 11
    scene_export.write_scene_file(os.path.join(part, "scene.txt"), scene, part,
                                  resume_state=bake_ops.state_path(part), resume_frame=11)
    log = run_flowbake(part, os.path.join(part, "scene.txt"))
    assert "RESUMED 11" in log, log[-500:]
    assert bake_ops.saved_frame(part) == 24

    # without the restore: a bake that simply starts at 11
    cold = os.path.join(WORK, "resume_cold")
    os.makedirs(cold, exist_ok=True)
    scene.flow_smoke.use_scene_range = False
    scene.flow_smoke.frame_start, scene.flow_smoke.frame_end = 11, 24
    scene_export.write_scene_file(os.path.join(cold, "scene.txt"), scene, cold)
    run_flowbake(cold, os.path.join(cold, "scene.txt"))
    scene.flow_smoke.use_scene_range = True

    for f in (12, 16, 24):
        ref = density_cells(full, f)
        noise = density_difference(ref, density_cells(again, f))
        resumed = density_difference(ref, density_cells(part, f))
        fresh = density_difference(ref, density_cells(cold, f))
        print("    frame %d: rebake %.3f, resumed %.3f, cold start %.3f (relative density difference)"
              % (f, noise, resumed, fresh))
        assert resumed < max(0.1, 3.0 * noise) and resumed < 0.25 * fresh, (resumed, noise, fresh)


CASES = [(n[5:], f) for n, f in sorted(globals().items()) if n.startswith("case_")]
failed = []
for name, fn in CASES:
    if ONLY and name not in ONLY:
        continue
    print("==", name)
    try:
        fn()
        print("   ok")
    except Exception as ex:  # report all cases
        import traceback
        traceback.print_exc()
        failed.append(name)
print("work dir:", WORK)
print("FAILED: " + ", ".join(failed) if failed else "ALL GPU CASES OK")
sys.stdout.flush()
os._exit(1 if failed else 0)
