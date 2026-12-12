# SPDX-License-Identifier: GPL-3.0-or-later
"""Bake operators: run flowbake.exe in the background and convert its output
to a VDB sequence while it runs."""

import glob
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time

import bpy

from . import fbk, scene_export, volume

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


def cache_dir(context):
    path = bpy.path.abspath(context.scene.flow_smoke.cache_dir)
    if path.startswith("//") or not os.path.isabs(path):
        # unsaved .blend: fall back to the temp directory
        path = os.path.join(bpy.app.tempdir or os.path.expanduser("~"), "flow_cache")
    return os.path.normpath(path)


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


def state_path(out_dir):
    return os.path.join(out_dir, scene_export.STATE_NAME)


def saved_frame(out_dir):
    """The frame the saved solver state in out_dir holds, or None."""
    try:
        with open(state_path(out_dir), "rb") as f:
            header = f.read(12)
    except OSError:
        return None
    if len(header) < 12:
        return None
    magic, version, frame = struct.unpack("<IIi", header)
    if magic != 0x54535246 or version != 1:
        return None
    return frame


def resume_frame(scene, out_dir):
    """The frame a resumed bake would continue after, or None if it cannot resume."""
    frame = saved_frame(out_dir)
    if frame is None:
        return None
    start, end = scene_export.frame_range(scene)
    return frame if start <= frame < end else None


_FBK_RE = re.compile(r"^flow_(\d{6})\.fbk$")


def _prepare_resume(out_dir, frame, keep_raw, density_scale):
    """Keeps the bake up to `frame`: converts raw frames a cancelled bake left
    unconverted and removes everything after it. Returns the bake id."""
    latest = volume.latest_bake(out_dir)
    bake_id = latest[0] if latest else volume.new_bake_id()
    vdb = fbk.import_openvdb()
    for path in glob.glob(os.path.join(out_dir, "flow_*.fbk")):
        m = _FBK_RE.match(os.path.basename(path))
        if not m:
            continue
        f = int(m.group(1))
        dst = os.path.join(out_dir, volume.vdb_name(f, bake_id))
        if f <= frame and not os.path.exists(dst):
            fbk.fbk_to_vdb(vdb, path, dst, density_scale=density_scale)
        if f > frame or not keep_raw:
            os.remove(path)
    for path in glob.glob(os.path.join(out_dir, "flow_*.vdb")):
        m = volume._VDB_RE.match(os.path.basename(path))
        if m and (m.group(1) or "") == bake_id and int(m.group(2)) > frame:
            os.remove(path)
    return bake_id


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
                    elif line.startswith("RESUMED "):
                        self.messages.put(("progress", 0.0, "Resumed after frame %s" % line.split()[1]))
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


class FLOW_OT_bake(bpy.types.Operator):
    bl_idname = "flow_smoke.bake"
    bl_label = "Bake Flow Smoke"
    bl_description = "Simulate all Flow emitters on the GPU and write a VDB sequence"

    _timer = None

    @classmethod
    def poll(cls, context):
        return not is_running()

    def execute(self, context):
        return self.start(context, resume=False)

    def start(self, context, resume):
        global _job
        scene = context.scene
        s = scene.flow_smoke

        exe = flowbake_path(context)
        if not os.path.isfile(exe):
            self.report({"ERROR"}, "flowbake not found at %s. Install the Windows build of the add-on "
                                   "or set the path in the add-on preferences" % exe)
            return {"CANCELLED"}
        dll_dir = flow_dll_dir(context, exe)
        if dll_dir is None:
            self.report({"ERROR"}, _MISSING_DLLS % os.path.dirname(exe))
            return {"CANCELLED"}
        if fbk.import_openvdb() is None:
            self.report({"ERROR"}, "This Blender build has no OpenVDB Python module (openvdb/pyopenvdb)")
            return {"CANCELLED"}
        if not scene_export.emitter_objects(scene):
            self.report({"ERROR"}, "No Flow emitters. Select an object and enable 'Flow Emitter'")
            return {"CANCELLED"}

        out_dir = cache_dir(context)
        os.makedirs(out_dir, exist_ok=True)
        for pattern in ("flow_*.tmp", "flow_*.tmp.vdb", "flow_state.bin.tmp"):
            for path in glob.glob(os.path.join(out_dir, pattern)):
                try:
                    os.remove(path)
                except OSError:
                    pass

        bake_id = None
        frame = None
        if resume:
            frame = resume_frame(scene, out_dir)
            if frame is None:
                self.report({"ERROR"}, "Nothing to resume: no saved state inside the bake range")
                return {"CANCELLED"}
            try:
                bake_id = _prepare_resume(out_dir, frame, s.keep_raw, s.density_scale)
            except Exception as ex:
                self.report({"ERROR"}, "Could not prepare the resume: %s" % ex)
                return {"CANCELLED"}
        else:
            for pattern in ("flow_*.vdb", "flow_*.fbk", scene_export.STATE_NAME):
                for path in glob.glob(os.path.join(out_dir, pattern)):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

        scene_path = os.path.join(out_dir, "scene.txt")
        p = prefs(context)
        device = p.device_index if p else -1
        start, end, count = scene_export.write_scene_file(
            scene_path, scene, out_dir, device,
            resume_state=state_path(out_dir) if resume else None, resume_frame=frame)
        # the volume object plays the whole range, resumed or not
        start = scene_export.frame_range(scene)[0]

        try:
            _job = BakeJob(exe, scene_path, out_dir, start, end, s.keep_raw, s.density_scale,
                           dll_dir=dll_dir, bake_id=bake_id)
        except OSError as ex:
            self.report({"ERROR"}, "Could not start flowbake: %s" % ex)
            return {"CANCELLED"}

        s.is_baking = True
        s.progress = 0.0
        s.status = ("Resuming after frame %d..." % frame) if resume else "Starting GPU solver..."
        self._started = time.time()
        self._loaded_preview = False
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.25, window=context.window)
        wm.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        global _job
        s = context.scene.flow_smoke
        if event.type == "ESC" and event.value == "PRESS":
            _job.cancel()
            s.status = "Cancelling..."
        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        finished = None
        while True:
            try:
                msg = _job.messages.get_nowait()
            except queue.Empty:
                break
            if msg[0] == "progress":
                s.progress, s.status = msg[1], msg[2]
            elif msg[0] == "error":
                self.report({"WARNING"}, msg[1])
            elif msg[0] == "finished":
                finished = msg

        # show the volume as soon as the first frame exists
        if not self._loaded_preview and s.progress > 0.0:
            if volume.ensure_volume_object(context, _job.out_dir, _job.start, _job.end,
                                           _job.bake_id):
                self._loaded_preview = True

        _redraw(context)
        if finished is None:
            return {"PASS_THROUGH"}

        _, code, errors, frames = finished
        context.window_manager.event_timer_remove(self._timer)
        s.is_baking = False
        volume.ensure_volume_object(context, _job.out_dir, _job.start, _job.end, _job.bake_id)
        elapsed = time.time() - self._started
        if _job.cancelled:
            s.status = "Cancelled after %d frames" % frames
            self.report({"WARNING"}, s.status)
        elif code != 0 or errors:
            detail = errors[0] if errors else "exit code %d" % code
            s.status = "Failed: %s (see flowbake.log in the cache folder)" % detail
            self.report({"ERROR"}, s.status)
        else:
            s.progress = 1.0
            s.status = "Baked %d frames in %.1fs" % (frames, elapsed)
            self.report({"INFO"}, s.status)
        _job = None
        _redraw(context)
        return {"FINISHED"}


class FLOW_OT_resume(FLOW_OT_bake):
    bl_idname = "flow_smoke.resume"
    bl_label = "Resume Bake"
    bl_description = ("Continue the bake after the last finished frame, with the current settings. "
                      "Frames up to there are kept")

    @classmethod
    def poll(cls, context):
        return not is_running() and resume_frame(context.scene, cache_dir(context)) is not None

    def execute(self, context):
        return self.start(context, resume=True)


class FLOW_OT_cancel(bpy.types.Operator):
    bl_idname = "flow_smoke.cancel"
    bl_label = "Cancel Bake"

    @classmethod
    def poll(cls, context):
        return is_running()

    def execute(self, context):
        _job.cancel()
        context.scene.flow_smoke.status = "Cancelling..."
        return {"FINISHED"}


class FLOW_OT_free(bpy.types.Operator):
    bl_idname = "flow_smoke.free"
    bl_label = "Free Bake"
    bl_description = "Delete the baked VDB files in the cache folder"

    @classmethod
    def poll(cls, context):
        return not is_running()

    def execute(self, context):
        out_dir = cache_dir(context)
        removed = 0
        for pattern in ("flow_*.vdb", "flow_*.fbk"):
            for path in glob.glob(os.path.join(out_dir, pattern)):
                os.remove(path)
                removed += 1
        if os.path.exists(state_path(out_dir)):
            os.remove(state_path(out_dir))
        ob = bpy.data.objects.get(volume.VOLUME_NAME)
        if ob is not None:
            bpy.data.objects.remove(ob)
        context.scene.flow_smoke.status = "Removed %d files" % removed
        context.scene.flow_smoke.progress = 0.0
        return {"FINISHED"}


class FLOW_OT_load(bpy.types.Operator):
    bl_idname = "flow_smoke.load"
    bl_label = "Load Cache"
    bl_description = "(Re)create the FlowSmoke volume object from the existing cache"

    def execute(self, context):
        out_dir = cache_dir(context)
        if volume.ensure_volume_object(context, out_dir) is None:
            self.report({"ERROR"}, "No VDB files in %s" % out_dir)
            return {"CANCELLED"}
        return {"FINISHED"}


class FLOW_OT_update_material(bpy.types.Operator):
    bl_idname = "flow_smoke.update_material"
    bl_label = "Rebuild Material"
    bl_description = "Recreate the FlowSmoke material from the settings above"

    def execute(self, context):
        mat = volume.ensure_material(context.scene.flow_smoke)
        ob = bpy.data.objects.get(volume.VOLUME_NAME)
        if ob is not None and not ob.data.materials:
            ob.data.materials.append(mat)
        return {"FINISHED"}


class FLOW_OT_add_emitter(bpy.types.Operator):
    bl_idname = "flow_smoke.add_emitter"
    bl_label = "Add Flow Emitter"
    bl_description = "Add a sphere empty at the 3D cursor that emits fire"
    bl_options = {"REGISTER", "UNDO"}

    preset: bpy.props.EnumProperty(
        name="Type",
        items=[("FIRE", "Fire", ""), ("SMOKE", "Smoke", ""), ("FIRE_SMOKE", "Fire + Smoke", "")],
        default="FIRE",
    )

    def execute(self, context):
        ob = bpy.data.objects.new("FlowEmitter", None)
        ob.empty_display_type = "SPHERE"
        ob.empty_display_size = 0.25
        ob.location = context.scene.cursor.location
        context.collection.objects.link(ob)
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        ob.flow_emitter.enabled = True
        ob.flow_emitter.preset = self.preset
        return {"FINISHED"}


class FLOW_OT_add_obstacle(bpy.types.Operator):
    bl_idname = "flow_smoke.add_obstacle"
    bl_label = "Add Flow Obstacle"
    bl_description = ("Make the selected objects Flow obstacles, or add a cube obstacle at the "
                      "3D cursor when nothing is selected")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        selected = [o for o in context.selected_objects if not o.flow_emitter.enabled]
        if selected:
            for o in selected:
                o.flow_obstacle.enabled = True
            return {"FINISHED"}
        ob = bpy.data.objects.new("FlowObstacle", None)
        ob.empty_display_type = "CUBE"
        ob.empty_display_size = 0.5
        ob.location = context.scene.cursor.location
        context.collection.objects.link(ob)
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        ob.flow_obstacle.enabled = True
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
    FLOW_OT_resume,
    FLOW_OT_cancel,
    FLOW_OT_free,
    FLOW_OT_load,
    FLOW_OT_update_material,
    FLOW_OT_add_emitter,
    FLOW_OT_add_obstacle,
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
