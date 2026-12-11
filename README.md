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
   Fire + Smoke). Any mesh can also be an emitter: tick *is a Flow Emitter*.
   Emitters are spheres sized from the object.
2. Choose a cache folder and a **Voxel Size**. Start around 0.02 m, then go
   smaller for more detail.
3. **Bake**. You can keep working while it runs; press `Esc` or **Cancel**
   to stop. The volume shows up after the first frame.
4. Render. Use the **Material** panel to adjust density, flame strength and
   temperature.

### Several simulations, assembled later

The list at the top of the panel holds any number of simulations. Each one has
its own settings, frame range, voxel size, cache sub-folder
(`flow_cache/<name>/`), material and Volume object (in the **Flow
Simulations** collection), so a chimney, a campfire and a background plume can
each get the resolution they need and still render together in one scene.

* **Emitters**: pick a collection per simulation. The button next to it makes
  a new collection from the selected emitters. A simulation with no
  collection uses every emitter that no other simulation has claimed, so a
  single-simulation scene needs no setup at all.
* **Bake** bakes the selected simulation; **Bake All** bakes every one in
  turn (the GPU runs one at a time). **Free** only touches the selected one.
* **Freeze** copies the current bake to a numbered folder in the assets
  folder (`flow_assets/Chimney_v001/`, then `_v002`, ...) and makes a
  standalone Volume object with its own material in the **Flow Frozen**
  collection. Re-baking or freeing the simulation never changes a frozen
  copy, so you can freeze a take you like, change settings, bake again and
  compare. Tick **Mark as Asset** to also put it in the Asset Browser.

Files saved with version 0.1 kept their settings directly on the scene; those
settings are not carried over, so set them again in a new simulation.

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

Every push builds this zip on GitHub Actions (`windows-2022`) and also runs
the Linux tests.

## Repository layout

| Path | What |
|------|------|
| `addon/flow_smoke/` | Blender extension (Python) |
| `native/flowbake/` | `flowbake` C++ source: Flow driver, NanoVDB → `.fbk` writer, Vulkan GPU query |
| `native/tests/` | Builds real NanoVDB grids, writes them to `.fbk`, converts to `.vdb` and checks every voxel |
| `tests/run_e2e.py` | Full add-on test inside Blender (`pip install bpy`) with a stand-in solver |
| `scripts/build_windows.ps1` | Fetches and builds Flow (pinned commit) and `flowbake`, then packages the zip |

## Status

**Tested automatically (Linux CI, no GPU):**
- The NanoVDB → `.fbk` → OpenVDB path. Real NanoVDB grids are built, read
  with Flow's `PNanoVDB.h` and converted with Blender 5.0's bundled
  OpenVDB 12 module. Voxel values, leaf positions, world transform and
  velocity units are all checked.
- The add-on inside Blender 5.0: registering it, adding emitters, keyframed
  motion and on/off, writing the scene file, the bake job, the VDB sequence
  (including frame offsets), the Volume object and material, the
  Free/Load buttons, and several simulations with their own collections,
  caches and objects, plus Freeze (numbered copies that survive Free).

**Not tested yet (needs a real RTX GPU):** the Flow simulation itself. That
includes how emitter settings, units and the default physics values feel. If
something looks wrong, send `flowbake.log` from the cache folder.

**Not done yet:** mesh-shaped emitters (Flow has mesh, box and texture
emitters; only spheres are wired up), collisions, a live viewport preview,
and Linux packaging.

## License

GPL-3.0-or-later. NVIDIA Flow is BSD-3-Clause. See `THIRD_PARTY_NOTICES.md`.
