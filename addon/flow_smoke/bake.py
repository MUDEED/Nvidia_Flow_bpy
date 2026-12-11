# SPDX-License-Identifier: GPL-3.0-or-later
"""Bake operators: run flowbake.exe in the background and convert its output
to a VDB sequence while it runs."""

import glob
import os
import queue
import subprocess
import sys
import threading
import time

import bpy

from . import fbk, freeze, scene_export, volume

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
EXE_NAME = "flowbake.exe" if sys.platform == "win32" else "flowbake"


def prefs(context):
    addon = context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def flowbake_path(context):
    p = prefs(context)
    if p and p.flowbake_path:
        return bpy.path.abspath(p.flowbake_path)
    return os.path.join(ADDON_DIR, "bin", EXE_NAME)


FLOW_DLLS = ("nvflow.dll", "nvflowext.dll") if sys.platform == "win32" else ("libnvflow.so", "libnvflowext.so")


_MISSING_DLLS = ("nvflow.dll / nvflowext.dll not found next to flowbake (%s). Copy them there "
                 "or set 'Flow DLL folder' in the add-on preferences")


def _has_flow_dlls(folder):
    return bool(folder) and all(os.path.isfile(os.path.join(folder, n)) for n in FLOW_DLLS)


def flow_dll_dir(context, exe):
    """Folder holding nvflow/nvflowext for this flowbake, or None if not found.

    Checked in order: next to the exe, the folder set in the preferences, the
    add-on's bin folder, and the Flow build folder of a repo checkout (for an
    exe built by scripts/build_windows.ps1 into _build/flowbake/Release)."""
    exe_dir = os.path.dirname(exe)
    candidates = [exe_dir]
    p = prefs(context)
    if p and p.flow_dll_dir:
        candidates.insert(0, os.path.normpath(bpy.path.abspath(p.flow_dll_dir)))
    candidates.append(os.path.join(ADDON_DIR, "bin"))
    for up in (2, 3):  # <repo>/_build/flowbake[/Release]/flowbake.exe
        repo = os.path.normpath(os.path.join(exe_dir, *[".."] * up))
        candidates.append(os.path.join(repo, "_deps", "physx", "flow", "_build",
                                       "windows-x86_64" if sys.platform == "win32" else "linux-x86_64",
                                       "release"))
    for folder in candidates:
        if _has_flow_dlls(folder):
            return folder
    return None


def _abs_dir(path, fallback):
    path = bpy.path.abspath(path)
    if path.startswith("//") or not os.path.isabs(path):
        # unsaved .blend: fall back to the temp directory
        path = os.path.join(bpy.app.tempdir or os.path.expanduser("~"), fallback)
    return os.path.normpath(path)


def cache_dir(context, sim):
    """Live cache folder of one simulation: <cache root>/<simulation name>."""
    root = _abs_dir(context.scene.flow_smoke.cache_dir, "flow_cache")
    return os.path.join(root, freeze.safe_name(sim.name))


def assets_dir(context):
    return _abs_dir(context.scene.flow_smoke.assets_dir, "flow_assets")


def active_sim(context):
    return context.scene.flow_smoke.active


def ensure_active_sim(context):
    """The active simulation, creating a first one if the scene has none."""
    s = context.scene.flow_smoke
    if not s.simulations:
        sim = s.simulations.add()
        sim.name = "Smoke"
        s.active_index = 0
    return s.active


def _popen_kwargs(exe, dll_dir=None):
    kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
              cwd=os.path.dirname(exe), errors="replace")
    if dll_dir and os.path.normcase(dll_dir) != os.path.normcase(os.path.dirname(exe)):
        # Flow loads its libraries by bare name: put their folder on the search path
        env = dict(os.environ)
        var = "PATH" if sys.platform == "win32" else "LD_LIBRARY_PATH"
        env[var] = dll_dir + os.pathsep + env.get(var, "")
        kw["env"] = env
    if sys.platform == "win32":
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    return kw


# ------------------------------------------------------------------ job ----

class BakeJob:
    def __init__(self, exe, scene_path, out_dir, start, end, keep_raw, density_scale, dll_dir=None,
                 bake_id=None):
        self.messages = queue.Queue()
        self.bake_id = volume.new_bake_id() if bake_id is None else bake_id
        self.out_dir = out_dir
        self.start = start
        self.end = end
        self.keep_raw = keep_raw
        self.density_scale = density_scale
        self.cancelled = False
        self.done = False
        self.vdb = fbk.import_openvdb()
        self.gpu = ""
        self.proc = subprocess.Popen([exe, scene_path], **_popen_kwargs(exe, dll_dir))
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def cancel(self):
        self.cancelled = True
        if self.proc.poll() is None:
            self.proc.terminate()

    def _run(self):
        errors = []
        frames_done = 0
        log_path = os.path.join(self.out_dir, "flowbake.log")
        try:
            with open(log_path, "w", encoding="utf-8") as log:
                for line in self.proc.stdout:
                    log.write(line)
                    line = line.strip()
                    if line.startswith("FRAME "):
                        parts = line.split()
                        frame, total = int(parts[1]), int(parts[2])
                        src = os.path.join(self.out_dir, "flow_%06d.fbk" % frame)
                        dst = os.path.join(self.out_dir, volume.vdb_name(frame, self.bake_id))
                        try:
                            fbk.fbk_to_vdb(self.vdb, src, dst, density_scale=self.density_scale)
                            if not self.keep_raw:
                                os.remove(src)
                        except Exception as ex:  # keep baking, report once
                            errors.append("frame %d: %s" % (frame, ex))
                        frames_done += 1
                        info = " ".join(parts[3:])
                        self.messages.put(("progress", frames_done / max(total, 1),
                                           "Frame %d (%d/%d) %s" % (frame, frames_done, total, info)))
                    elif line.startswith("ERROR") or line.startswith("FLOWERROR"):
                        errors.append(line)
                        self.messages.put(("error", line))
                    elif line.startswith("GPU "):
                        self.gpu = line[4:]
                        self.messages.put(("progress", 0.0, "Using GPU " + self.gpu))
                    elif line.startswith("START"):
                        self.messages.put(("progress", 0.0, "GPU ready, simulating..."))
        except Exception as ex:
            errors.append(str(ex))
        code = self.proc.wait()
        self.messages.put(("finished", code, errors, frames_done))
        self.done = True


_job = None


def is_running():
    return _job is not None and not _job.done


# ------------------------------------------------------------ operators ----

def _redraw(context):
    wm = context.window_manager
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "PROPERTIES"}:
                area.tag_redraw()


def _clear_cache(out_dir):
    for pattern in ("flow_*.vdb", "flow_*.fbk", "flow_*.tmp", "flow_*.tmp.vdb"):
        for path in glob.glob(os.path.join(out_dir, pattern)):
            try:
                os.remove(path)
            except OSError:
                pass


class FLOW_OT_bake(bpy.types.Operator):
    bl_idname = "flow_smoke.bake"
    bl_label = "Bake"
    bl_description = "Simulate on the GPU and write a VDB sequence"

    all: bpy.props.BoolProperty(
        name="All Simulations", default=False,
        description="Bake every simulation one after another (the GPU runs one at a time)",
    )

    _timer = None

    @classmethod
    def description(cls, context, properties):
        if properties.all:
            return "Bake every simulation in the list, one after another"
        return "Bake the active simulation on the GPU and write its VDB sequence"

    @classmethod
    def poll(cls, context):
        return not is_running()

    def execute(self, context):
        scene = context.scene
        exe = flowbake_path(context)
        if not os.path.isfile(exe):
            self.report({"ERROR"}, "flowbake not found at %s. Install the Windows build of the add-on "
                                   "or set the path in the add-on preferences" % exe)
            return {"CANCELLED"}
        self._dll_dir = flow_dll_dir(context, exe)
        if self._dll_dir is None:
            self.report({"ERROR"}, _MISSING_DLLS % os.path.dirname(exe))
            return {"CANCELLED"}
        if fbk.import_openvdb() is None:
            self.report({"ERROR"}, "This Blender build has no OpenVDB Python module (openvdb/pyopenvdb)")
            return {"CANCELLED"}
        self._exe = exe

        ensure_active_sim(context)
        sims = list(scene.flow_smoke.simulations) if self.all else [scene.flow_smoke.active]
        names = [sim.name for sim in sims]
        if len(set(freeze.safe_name(n) for n in names)) != len(names):
            self.report({"ERROR"}, "Two simulations share a name; rename one so their caches don't clash")
            return {"CANCELLED"}
        self._queue = []
        for sim in sims:
            if scene_export.emitter_objects(scene, sim):
                self._queue.append(sim.name)
            elif not self.all:
                self.report({"ERROR"}, "'%s' has no Flow emitters. Add one, or set its Emitters "
                                       "collection" % sim.name)
                return {"CANCELLED"}
            else:
                sim.status = "Skipped: no emitters"
        if not self._queue:
            self.report({"ERROR"}, "No simulation has Flow emitters")
            return {"CANCELLED"}

        self._done = []
        if not self._start_next(context):
            return {"CANCELLED"}
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def _sim(self, context, name):
        return context.scene.flow_smoke.simulations.get(name)

    def _start_next(self, context):
        global _job
        while self._queue:
            name = self._queue.pop(0)
            sim = self._sim(context, name)
            if sim is None:
                continue
            out_dir = cache_dir(context, sim)
            os.makedirs(out_dir, exist_ok=True)
            _clear_cache(out_dir)
            scene_path = os.path.join(out_dir, "scene.txt")
            p = prefs(context)
            device = p.device_index if p else -1
            start, end, _ = scene_export.write_scene_file(scene_path, context.scene, sim, out_dir, device)
            try:
                _job = BakeJob(self._exe, scene_path, out_dir, start, end, sim.keep_raw, sim.density_scale,
                               dll_dir=self._dll_dir)
            except OSError as ex:
                self.report({"ERROR"}, "Could not start flowbake: %s" % ex)
                _job = None
                return False
            _job.sim_name = name
            sim.is_baking = True
            sim.progress = 0.0
            sim.status = "Starting GPU solver..."
            self._started = time.time()
            self._loaded_preview = False
            return True
        return False

    def _cancel_all(self, context):
        self._queue = []
        if _job is not None:
            _job.cancel()
            sim = self._sim(context, _job.sim_name)
            if sim is not None:
                sim.status = "Cancelling..."

    def modal(self, context, event):
        global _job
        if event.type == "ESC" and event.value == "PRESS":
            self._cancel_all(context)
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        if _job is None:  # cancelled from the Cancel button between jobs
            context.window_manager.event_timer_remove(self._timer)
            return {"FINISHED"}

        sim = self._sim(context, _job.sim_name)
        finished = None
        while True:
            try:
                msg = _job.messages.get_nowait()
            except queue.Empty:
                break
            if msg[0] == "progress" and sim is not None:
                sim.progress, sim.status = msg[1], msg[2]
            elif msg[0] == "error":
                self.report({"WARNING"}, msg[1])
            elif msg[0] == "finished":
                finished = msg

        # show the volume as soon as the first frame exists
        if sim is not None and not self._loaded_preview and sim.progress > 0.0:
            if volume.ensure_volume_object(context, sim, _job.out_dir, _job.start, _job.end, _job.bake_id):
                self._loaded_preview = True

        _redraw(context)
        if finished is None:
            return {"PASS_THROUGH"}

        _, code, errors, frames = finished
        cancelled = _job.cancelled
        if sim is not None:
            sim.is_baking = False
            volume.ensure_volume_object(context, sim, _job.out_dir, _job.start, _job.end, _job.bake_id)
            elapsed = time.time() - self._started
            if cancelled:
                sim.status = "Cancelled after %d frames" % frames
                self.report({"WARNING"}, "%s: %s" % (sim.name, sim.status))
            elif code != 0 or errors:
                detail = errors[0] if errors else "exit code %d" % code
                sim.status = "Failed: %s (see flowbake.log in the cache folder)" % detail
                self.report({"ERROR"}, "%s: %s" % (sim.name, sim.status))
            else:
                sim.progress = 1.0
                sim.status = "Baked %d frames in %.1fs" % (frames, elapsed)
                self.report({"INFO"}, "%s: %s" % (sim.name, sim.status))
        _job = None
        if not cancelled and self._start_next(context):
            _redraw(context)
            return {"PASS_THROUGH"}
        context.window_manager.event_timer_remove(self._timer)
        _redraw(context)
        return {"FINISHED"}


class FLOW_OT_cancel(bpy.types.Operator):
    bl_idname = "flow_smoke.cancel"
    bl_label = "Cancel Bake"
    bl_description = "Stop the running bake (and any simulations still queued by Bake All)"

    @classmethod
    def poll(cls, context):
        return is_running()

    def execute(self, context):
        _job.cancel()
        # the bake operator sees the cancelled job and does not start the next one
        sim = context.scene.flow_smoke.simulations.get(getattr(_job, "sim_name", ""))
        if sim is not None:
            sim.status = "Cancelling..."
        return {"FINISHED"}


class FLOW_OT_free(bpy.types.Operator):
    bl_idname = "flow_smoke.free"
    bl_label = "Free Bake"
    bl_description = "Delete the active simulation's live cache and its Volume object (frozen copies stay)"

    @classmethod
    def poll(cls, context):
        return not is_running() and active_sim(context) is not None

    def execute(self, context):
        sim = active_sim(context)
        out_dir = cache_dir(context, sim)
        removed = 0
        for pattern in ("flow_*.vdb", "flow_*.fbk"):
            for path in glob.glob(os.path.join(out_dir, pattern)):
                os.remove(path)
                removed += 1
        if sim.volume_object is not None:
            bpy.data.objects.remove(sim.volume_object)
            sim.volume_object = None
        sim.last_bake_id = ""
        sim.status = "Removed %d files" % removed
        sim.progress = 0.0
        return {"FINISHED"}


class FLOW_OT_load(bpy.types.Operator):
    bl_idname = "flow_smoke.load"
    bl_label = "Load Cache"
    bl_description = "(Re)create the active simulation's Volume object from its existing cache"

    @classmethod
    def poll(cls, context):
        return active_sim(context) is not None

    def execute(self, context):
        sim = active_sim(context)
        out_dir = cache_dir(context, sim)
        if volume.ensure_volume_object(context, sim, out_dir) is None:
            self.report({"ERROR"}, "No VDB files in %s" % out_dir)
            return {"CANCELLED"}
        return {"FINISHED"}


class FLOW_OT_freeze(bpy.types.Operator):
    bl_idname = "flow_smoke.freeze"
    bl_label = "Freeze"
    bl_description = ("Copy the active simulation's bake to a new numbered folder (Name_v001, ...) and "
                      "make a standalone Volume object from it. Re-baking never changes frozen copies")
    bl_options = {"REGISTER", "UNDO"}

    mark_asset: bpy.props.BoolProperty(
        name="Mark as Asset", default=False,
        description="Also mark the frozen object as an asset, so it shows in the Asset Browser",
    )
    hide_live: bpy.props.BoolProperty(
        name="Hide Live Object", default=True,
        description="Hide the simulation's live object so the frozen copy is not rendered twice",
    )

    @classmethod
    def poll(cls, context):
        return not is_running() and active_sim(context) is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        sim = active_sim(context)
        try:
            ob = freeze.freeze(context, sim, cache_dir(context, sim), assets_dir(context), self.mark_asset)
        except (RuntimeError, OSError) as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        if self.hide_live and sim.volume_object is not None:
            sim.volume_object.hide_set(True)
            sim.volume_object.hide_render = True
        self.report({"INFO"}, "Frozen as %s" % ob.name)
        return {"FINISHED"}


class FLOW_OT_update_material(bpy.types.Operator):
    bl_idname = "flow_smoke.update_material"
    bl_label = "Rebuild Material"
    bl_description = "Recreate the active simulation's material from the settings above"

    @classmethod
    def poll(cls, context):
        return active_sim(context) is not None

    def execute(self, context):
        sim = active_sim(context)
        mat = volume.ensure_material(sim)
        ob = sim.volume_object
        if ob is not None and not ob.data.materials:
            ob.data.materials.append(mat)
        return {"FINISHED"}


# --------------------------------------------------------- simulation list ----

def _unique_sim_name(s, base):
    names = {sim.name for sim in s.simulations}
    if base not in names:
        return base
    i = 2
    while "%s.%03d" % (base, i) in names:
        i += 1
    return "%s.%03d" % (base, i)


class FLOW_OT_sim_add(bpy.types.Operator):
    bl_idname = "flow_smoke.sim_add"
    bl_label = "Add Simulation"
    bl_description = "Add a new simulation with its own emitters, settings, cache and Volume object"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        s = context.scene.flow_smoke
        sim = s.simulations.add()
        sim.name = _unique_sim_name(s, "Smoke")
        s.active_index = len(s.simulations) - 1
        return {"FINISHED"}


class FLOW_OT_sim_duplicate(bpy.types.Operator):
    bl_idname = "flow_smoke.sim_duplicate"
    bl_label = "Duplicate Simulation"
    bl_description = "Copy the active simulation's settings into a new simulation (its cache is not copied)"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return active_sim(context) is not None

    def execute(self, context):
        s = context.scene.flow_smoke
        src = s.active
        dst = s.simulations.add()
        for prop in src.bl_rna.properties:
            key = prop.identifier
            if key in {"rna_type", "name", "volume_object", "last_bake_id", "is_baking", "progress", "status"}:
                continue
            if not prop.is_readonly:
                setattr(dst, key, getattr(src, key))
        dst.name = _unique_sim_name(s, src.name)
        s.active_index = len(s.simulations) - 1
        return {"FINISHED"}


class FLOW_OT_sim_remove(bpy.types.Operator):
    bl_idname = "flow_smoke.sim_remove"
    bl_label = "Remove Simulation"
    bl_description = "Remove the active simulation from the list (its cache files and objects are kept)"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return not is_running() and active_sim(context) is not None

    def execute(self, context):
        s = context.scene.flow_smoke
        s.simulations.remove(s.active_index)
        s.active_index = max(0, min(s.active_index, len(s.simulations) - 1))
        return {"FINISHED"}


class FLOW_OT_sim_new_collection(bpy.types.Operator):
    bl_idname = "flow_smoke.sim_new_collection"
    bl_label = "New Emitter Collection"
    bl_description = ("Create a collection for the active simulation's emitters and move the selected "
                      "Flow emitters into it")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return active_sim(context) is not None

    def execute(self, context):
        sim = active_sim(context)
        coll = bpy.data.collections.new("%s Emitters" % sim.name)
        context.scene.collection.children.link(coll)
        moved = 0
        for ob in context.selected_objects:
            if ob.flow_emitter.enabled:
                for old in list(ob.users_collection):
                    old.objects.unlink(ob)
                coll.objects.link(ob)
                moved += 1
        sim.emitter_collection = coll
        self.report({"INFO"}, "Created %s with %d emitter(s)" % (coll.name, moved))
        return {"FINISHED"}


class FLOW_OT_add_emitter(bpy.types.Operator):
    bl_idname = "flow_smoke.add_emitter"
    bl_label = "Add Flow Emitter"
    bl_description = ("Add a sphere empty at the 3D cursor. It goes into the active simulation's "
                      "Emitters collection when one is set")
    bl_options = {"REGISTER", "UNDO"}

    preset: bpy.props.EnumProperty(
        name="Type",
        items=[("FIRE", "Fire", ""), ("SMOKE", "Smoke", ""), ("FIRE_SMOKE", "Fire + Smoke", "")],
        default="FIRE",
    )

    def execute(self, context):
        sim = active_sim(context)
        ob = bpy.data.objects.new("FlowEmitter", None)
        ob.empty_display_type = "SPHERE"
        ob.empty_display_size = 0.25
        ob.location = context.scene.cursor.location
        if sim is not None and sim.emitter_collection is not None:
            sim.emitter_collection.objects.link(ob)
        else:
            context.collection.objects.link(ob)
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        ob.flow_emitter.enabled = True
        ob.flow_emitter.preset = self.preset
        return {"FINISHED"}


class FLOW_OT_check_gpu(bpy.types.Operator):
    bl_idname = "flow_smoke.check_gpu"
    bl_label = "Check GPU"
    bl_description = "Ask flowbake which Vulkan GPUs it can use"

    def execute(self, context):
        exe = flowbake_path(context)
        if not os.path.isfile(exe):
            self.report({"ERROR"}, "flowbake not found at %s" % exe)
            return {"CANCELLED"}
        dll_dir = flow_dll_dir(context, exe)
        if dll_dir is None:
            self.report({"ERROR"}, _MISSING_DLLS % os.path.dirname(exe))
            return {"CANCELLED"}
        kw = _popen_kwargs(exe, dll_dir)
        kw.pop("bufsize")
        try:
            proc = subprocess.run([exe, "--devices"], timeout=60, **kw)
        except Exception as ex:
            self.report({"ERROR"}, str(ex))
            return {"CANCELLED"}
        devices = [l for l in proc.stdout.splitlines() if l.startswith("DEVICE")]
        if proc.returncode != 0 or not devices:
            self.report({"ERROR"}, "No usable GPU: " + proc.stdout.strip()[-300:])
            return {"CANCELLED"}
        names = [d.split(" ", 1)[1] for d in devices]
        self.report({"INFO"}, "Flow GPUs: " + " ; ".join(names))
        return {"FINISHED"}


class FlowPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    flowbake_path: bpy.props.StringProperty(
        name="flowbake executable", subtype="FILE_PATH", default="",
        description="Leave empty to use the one bundled with the add-on",
    )
    flow_dll_dir: bpy.props.StringProperty(
        name="Flow DLL folder", subtype="DIR_PATH", default="",
        description="Folder with nvflow.dll and nvflowext.dll, when they are not next to "
                    "flowbake.exe (e.g. _deps\\physx\\flow\\_build\\windows-x86_64\\release)",
    )
    device_index: bpy.props.IntProperty(
        name="GPU Index", default=-1, min=-1,
        description="-1 = Auto (picks the discrete NVIDIA GPU, not the laptop's integrated one). "
                    "Use Check GPU to list devices",
    )

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "flowbake_path")
        col.prop(self, "flow_dll_dir")
        exe = flowbake_path(context)
        if os.path.isfile(exe):
            dll_dir = flow_dll_dir(context, exe)
            if dll_dir:
                col.label(text="Flow DLLs: " + dll_dir, icon="CHECKMARK")
            else:
                col.label(text="nvflow.dll / nvflowext.dll not found - set the Flow DLL folder",
                          icon="ERROR")
        elif self.flowbake_path:
            col.label(text="flowbake not found at " + exe, icon="ERROR")
        row = col.row()
        row.prop(self, "device_index")
        row.operator(FLOW_OT_check_gpu.bl_idname)
        col.label(text="Bundled solver: " + os.path.join(ADDON_DIR, "bin", EXE_NAME))


classes = (
    FLOW_OT_bake,
    FLOW_OT_cancel,
    FLOW_OT_free,
    FLOW_OT_load,
    FLOW_OT_freeze,
    FLOW_OT_update_material,
    FLOW_OT_sim_add,
    FLOW_OT_sim_duplicate,
    FLOW_OT_sim_remove,
    FLOW_OT_sim_new_collection,
    FLOW_OT_add_emitter,
    FLOW_OT_check_gpu,
    FlowPreferences,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    if _job is not None:
        _job.cancel()
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
