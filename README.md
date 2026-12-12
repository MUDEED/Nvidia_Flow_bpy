# Flow GPU Smoke for Blender

Bake smoke and fire in Blender 5.2+ with **NVIDIA Flow**, NVIDIA's open-source
sparse GPU gas solver (BSD-3, part of the
[PhysX SDK](https://github.com/NVIDIA-Omniverse/PhysX/tree/main/flow)), and
render the result as a normal VDB volume in Cycles or EEVEE.

> Unofficial project, not affiliated with or endorsed by NVIDIA.
> **Status: early alpha.** The parts that don't need a GPU (scene export,
> data conversion and the Blender side) are tested automatically. The GPU
> bake itself has not yet been run on real hardware. See [Status](#status).

## Why

Blender's Mantaflow runs on the CPU inside a fixed box. Flow runs on the GPU
and uses a **sparse grid**: it only allocates cells where there is smoke, so
there is no domain to size and plumes can travel anywhere.

## How it works

```
Blender add-on ──scene.txt──▶ flowbake.exe ──▶ NVIDIA Flow (Vulkan, your RTX GPU)
      ▲                            │ NanoVDB readback, one .fbk file per frame
      └──── flow_000001.vdb ◀──────┘ converted with Blender's bundled OpenVDB module
```

* `flowbake.exe` is a small command-line program built on Flow's headless
  "standalone" mode. It runs as a **separate process**, so a GPU or driver
  problem cannot crash Blender.
* The add-on samples emitters on every frame, so animated position, size
  and values (including keyframed on/off) are all supported. It runs the
  baker in the background, converts each frame to `.vdb` as it arrives, and
  creates a `FlowSmoke` volume object with a fire and smoke material.

## Install (Windows x64, NVIDIA RTX)

1. Download `flow_smoke-<version>-windows-x64.zip` from the
   [Actions artifacts](../../actions) or [Releases](../../releases).
2. Blender → *Edit ▸ Preferences ▸ Get Extensions* → `⌄` menu → **Install from Disk…** → pick the zip.
3. In the add-on preferences, click **Check GPU**. It should list your RTX
   card and mark it `auto`.

You need an up-to-date NVIDIA driver, which provides Vulkan. Nothing else
needs installing.

## Use

1. 3D View sidebar (`N`) → **Flow** tab → **Add Flow Emitter** (Fire, Smoke or
   Fire + Smoke). Any object can also be an emitter: tick *is a Flow Emitter*
   and pick what it **Emits From**:
   * **Sphere**: a sphere around the object's origin, sized from the object.
   * **Mesh**: the evaluated mesh, so modifiers, armatures and shape keys
     count. It emits within *Surface Thickness* outside the surface and
     *Volume Depth* inside it (a closed mesh is needed for that). A *Vertex
     Group* scales emission per vertex. *Normal Velocity* blows the gas out
     along the normals. *Inherit Motion* passes the surface's own motion,
     deformation included, to the gas.
   * **Particles**: the live particles of one of the object's particle
     systems. *Size Scale* turns each particle's size into an emission
     radius. Particles cross a voxel quickly, so they usually need a higher
     *Emission Strength* (try 20 to 50).
2. Optional: select objects the gas should flow around and click
   **Add Flow Obstacle**, or click it with nothing selected to add a cube
   obstacle. An obstacle's **Shape** is either:
   * **Mesh** (default): the evaluated mesh, following animation and
     deformation (armatures, shape keys, modifiers). A closed mesh is solid
     all the way in. An open one, such as a plane, is a wall four voxels
     thick centred on its surface (or *Wall Thickness*).
   * **Bounding Box**: cheaper, and what empties always use.

   Either way the obstacle pushes the gas as it moves (*Push Gas*).
3. Optional: add Blender force fields (*Add ▸ Force Field*). They push the
   gas with their animated strength, falloff and Max Distance. A field
   without a Max Distance acts in a box of *Extent* around it (Force Fields
   panel). Supported types:
   * **Wind**, **Vortex**, **Turbulence**: Strength is an acceleration in
     m/s².
   * **Drag**: *Linear* slows the gas down.
   * **Force**: a blower (+) or vacuum (−). Strength is the gas speed 1 m
     from the centre. A radial push on air only builds pressure, so Force
     adds or removes gas at its centre instead.

   *Force Field Strength* in the panel scales them all.
4. Choose a cache folder and a **Voxel Size**. Start around 0.02 m, then go
   smaller for more detail.
5. **Bake Flow Smoke**. You can keep working while it runs; press `Esc` or
   **Cancel** to stop. The volume shows up after the first frame.
   After a cancelled bake, or after raising the end frame, **Resume from N**
   continues where the bake stopped and keeps the frames before it. Settings
   you change before resuming apply from frame N on. Only the last finished
   frame is saved, so a finished bake can be extended but not restarted from
   an earlier frame.
6. Render. Use the **Material** panel to adjust density, flame strength and
   temperature.

### Laptop tips

* GPU **Auto** (index -1) picks the discrete NVIDIA GPU rather than the
  integrated Intel/AMD one.
* VRAM is the limit. **Max Blocks** caps how much the sparse grid can grow.
  4096 is a safe start for 6–8 GB cards. If you get "device lost", lower it
  or use a larger voxel size.
* Keep the laptop plugged in and set to its performance power mode.

## Build from source (Windows)

Requirements: Visual Studio 2022 with C++, Git, CMake and internet access.
Flow's build downloads its shader compilers from NVIDIA's package server.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
# -> dist\flow_smoke-0.1.0-windows-x64.zip
```

To repackage after changing only the Python files, or after rebuilding
`flowbake` yourself:

```powershell
python scripts\make_zip.py                          # -> dist\flow_smoke-<version>-windows-x64.zip
python scripts\make_zip.py --out addon\flow_smoke.zip
python scripts\make_zip.py --no-bin                 # Python files only
```

Every push builds this zip on GitHub Actions (`windows-2022`) and also runs
the Linux tests.

## Repository layout

| Path | What |
|------|------|
| `addon/flow_smoke/` | Blender extension (Python) |
| `native/flowbake/` | `flowbake` C++ source: Flow driver, NanoVDB → `.fbk` writer, Vulkan GPU query |
| `native/tests/` | Builds real NanoVDB grids, writes them to `.fbk`, converts to `.vdb` and checks every voxel |
| `tests/run_e2e.py` | Full add-on test inside Blender (`pip install bpy`) with a stand-in solver |
| `tests/run_gpu.py` | Bakes small scenes with the real `flowbake` on the GPU and checks where the smoke and gas go |
| `scripts/build_windows.ps1` | Fetches and builds Flow (pinned commit) and `flowbake`, then packages the zip |
| `scripts/make_zip.py` | Packages the add-on, `flowbake` and Flow's DLLs into the extension zip |

## Status

**Tested automatically (Linux CI, no GPU):**
- The NanoVDB → `.fbk` → OpenVDB path. Real NanoVDB grids are built, read
  with Flow's `PNanoVDB.h` and converted with Blender 5.0's bundled
  OpenVDB 12 module. Voxel values, leaf positions, world transform and
  velocity units are all checked.
- The add-on inside Blender 5.0: registering it, adding emitters, keyframed
  motion and on/off, writing the scene file, the bake job, the VDB sequence
  (including frame offsets), the Volume object and material, and the
  Free/Load buttons.

**Tested on a GPU (`tests/run_gpu.py`, run by hand):** sphere, mesh surface,
vertex group, deforming mesh, mesh velocity, normal velocity and particle
emitters; closed-mesh, open-plane, bounding-box and moving obstacles; wind,
vortex, force (blow and suck), max distance, drag and turbulence fields;
the combustion switch; resuming a bake (a bake resumed halfway matches an
uninterrupted one to within 0.5% of the smoke). Each case bakes a small scene and checks where the smoke ends up
or how fast the gas moves. How the default physics values *feel* is not
tested. If something looks wrong, send `flowbake.log` from the cache folder.

**Not done yet:** a live viewport preview and Linux packaging.

## License

GPL-3.0-or-later. NVIDIA Flow is BSD-3-Clause. See `THIRD_PARTY_NOTICES.md`.
