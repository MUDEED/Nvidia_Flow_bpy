# SPDX-License-Identifier: GPL-3.0-or-later
import bpy

from . import bake, fields, properties, scene_export


class FlowPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Flow"


class FLOW_PT_main(FlowPanel, bpy.types.Panel):
    bl_label = "Flow GPU Smoke"

    def draw(self, context):
        layout = self.layout
        s = context.scene.flow_smoke
        layout.use_property_split = True
        layout.use_property_decorate = False

        layout.prop(s, "cache_dir")
        layout.prop(s, "use_scene_range")
        if not s.use_scene_range:
            col = layout.column(align=True)
            col.prop(s, "frame_start")
            col.prop(s, "frame_end")
        layout.prop(s, "voxel_size")

        layout.use_property_split = False
        row = layout.row(align=True)
        row.scale_y = 1.4
        if bake.is_running():
            row.operator("flow_smoke.cancel", icon="CANCEL")
        else:
            row.operator("flow_smoke.bake", icon="PHYSICS")
            frame = bake.resume_frame(context.scene, bake.cache_dir(context))
            if frame is not None:
                row.operator("flow_smoke.resume", text="Resume from %d" % (frame + 1), icon="PLAY")
        row = layout.row(align=True)
        row.operator("flow_smoke.load", icon="FILE_REFRESH")
        row.operator("flow_smoke.free", icon="TRASH")
        if s.is_baking or s.status:
            layout.progress(factor=s.progress, type="BAR", text=s.status or "")


class FLOW_PT_emitter(FlowPanel, bpy.types.Panel):
    bl_label = "Emitter"
    bl_parent_id = "FLOW_PT_main"

    def draw(self, context):
        layout = self.layout
        ob = context.object
        layout.operator("flow_smoke.add_emitter", icon="ADD")
        if ob is None:
            return
        em = ob.flow_emitter
        layout.prop(em, "enabled", text="%s is a Flow Emitter" % ob.name)
        if not em.enabled:
            return
        layout.use_property_split = True
        layout.use_property_decorate = True
        layout.prop(em, "active")
        layout.prop(em, "preset")
        layout.prop(em, "source")
        source = scene_export.emitter_source(ob)
        if source != em.source:
            layout.label(text="Not a mesh object: emits from a sphere", icon="ERROR")
        if source == "SPHERE":
            layout.prop(em, "radius_mode")
            if em.radius_mode == "CUSTOM":
                layout.prop(em, "radius")
        elif source == "MESH":
            col = layout.column(align=True)
            col.prop(em, "surface_distance")
            col.prop(em, "volume_distance")
            if ob.type == "MESH":
                layout.prop_search(em, "vertex_group", ob, "vertex_groups")
            layout.prop(em, "normal_velocity")
        else:
            layout.prop_search(em, "particle_system", ob, "particle_systems")
            if not em.particle_system or ob.particle_systems.get(em.particle_system) is None:
                layout.label(text="Pick a particle system: nothing is emitted", icon="ERROR")
            layout.prop(em, "particle_size")
        col = layout.column(align=True)
        col.prop(em, "temperature")
        col.prop(em, "fuel")
        col.prop(em, "smoke")
        col.prop(em, "burn")
        for channel in properties.ignored_channels(em):
            layout.label(text="%s is ignored: its Emission Strength is 0" % channel.title(), icon="ERROR")
        layout.prop(em, "velocity")
        layout.prop(em, "inherit_velocity")
        layout.prop(em, "multisample")
        box = layout.box()
        box.label(text="Emission Strength (coupling)")
        col = box.column(align=True)
        col.prop(em, "couple_velocity")
        col.prop(em, "couple_temperature")
        col.prop(em, "couple_fuel")
        col.prop(em, "couple_smoke")
        col.prop(em, "couple_burn")


class FLOW_PT_obstacle(FlowPanel, bpy.types.Panel):
    bl_label = "Obstacle"
    bl_parent_id = "FLOW_PT_main"

    def draw(self, context):
        layout = self.layout
        ob = context.object
        layout.operator("flow_smoke.add_obstacle", icon="ADD")
        if ob is None:
            return
        obs = ob.flow_obstacle
        layout.prop(obs, "enabled", text="%s is a Flow Obstacle" % ob.name)
        if not obs.enabled:
            return
        layout.use_property_split = True
        layout.use_property_decorate = True
        layout.prop(obs, "active")
        layout.prop(obs, "shape")
        if scene_export.obstacle_shape(ob) != obs.shape:
            layout.label(text="Not a mesh object: uses its bounding box", icon="INFO")
        elif obs.shape == "MESH":
            layout.prop(obs, "thickness")
        layout.prop(obs, "inherit_velocity")
        col = layout.column(align=True)
        if ob.flow_emitter.enabled:
            col.label(text="Also an emitter: the obstacle clears its own smoke", icon="ERROR")


class FLOW_PT_fields(FlowPanel, bpy.types.Panel):
    bl_label = "Force Fields"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        layout.use_property_split = True
        layout.use_property_decorate = False
        layout.prop(scene.flow_smoke, "force_scale")
        found = [ob for ob in scene.objects
                 if ob.field is not None and ob.field.type in fields.SUPPORTED]
        if not found:
            layout.label(text="Add one with Add > Force Field", icon="INFO")
            layout.label(text="Supported: Wind, Force, Vortex, Turbulence, Drag")
            return
        col = layout.column(align=True)
        for ob in found:
            col.prop(ob.flow_field, "use", text="%s (%s)" % (ob.name, ob.field.type.title()))
        ob = context.object
        if ob is not None and ob in found:
            box = layout.box()
            box.label(text=ob.name, icon="FORCE_" + ob.field.type)
            fd = ob.field
            if fd.use_max_distance and fd.distance_max > 0.0:
                box.label(text="Acts within its Max Distance (%.2f)" % fd.distance_max)
            else:
                box.prop(ob.flow_field, "extent")
            box.prop(ob.flow_field, "resolution")
            if fd.type == "FORCE":
                box.label(text="Blows out (+) or sucks in (-): Strength = m/s at 1 m",
                          icon="INFO")
        layout.label(text="Supported: Wind, Force, Vortex, Turbulence, Drag", icon="INFO")


class FLOW_PT_simulation(FlowPanel, bpy.types.Panel):
    bl_label = "Simulation"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke
        layout.prop(s, "vorticity")
        layout.prop(s, "buoyancy_per_temp")
        layout.prop(s, "buoyancy_per_smoke")
        layout.prop(s, "gravity")
        layout.separator()
        layout.prop(s, "smoke_fade")
        layout.prop(s, "smoke_damping")
        layout.prop(s, "velocity_damping")


class FLOW_PT_combustion(FlowPanel, bpy.types.Panel):
    bl_label = "Combustion"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.prop(context.scene.flow_smoke, "combustion", text="")

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke
        layout.active = s.combustion
        for prop in ("ignition_temp", "burn_per_temp", "fuel_per_burn", "temp_per_burn",
                     "smoke_per_burn", "divergence_per_burn", "cooling_rate"):
            layout.prop(s, prop)


class FLOW_PT_quality(FlowPanel, bpy.types.Panel):
    bl_label = "Quality & Output"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke
        layout.prop(s, "max_blocks")
        layout.prop(s, "steps_per_second")
        layout.prop(s, "velocity_substeps")
        layout.prop(s, "high_precision")
        layout.prop(s, "unit_scale")
        layout.separator()
        layout.prop(s, "density_scale")
        layout.prop(s, "export_velocity")
        layout.prop(s, "keep_raw")


class FLOW_PT_material(FlowPanel, bpy.types.Panel):
    bl_label = "Material"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke
        layout.prop(s, "material_density")
        layout.prop(s, "material_flame")
        layout.prop(s, "material_temperature")
        layout.operator("flow_smoke.update_material", icon="MATERIAL")


classes = (
    FLOW_PT_main,
    FLOW_PT_emitter,
    FLOW_PT_obstacle,
    FLOW_PT_fields,
    FLOW_PT_simulation,
    FLOW_PT_combustion,
    FLOW_PT_quality,
    FLOW_PT_material,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
