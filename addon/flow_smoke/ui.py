# SPDX-License-Identifier: GPL-3.0-or-later
import bpy

from . import bake, properties


class FlowPanel:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Flow"


class FLOW_UL_simulations(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False,
                 icon="TIME" if item.is_baking else ("VOLUME_DATA" if item.volume_object else "PHYSICS"))
        if item.emitter_collection is not None:
            row.label(text=item.emitter_collection.name, icon="OUTLINER_COLLECTION")
        ob = item.volume_object
        if ob is not None:
            row.prop(ob, "hide_viewport", text="", emboss=False)


class FLOW_PT_main(FlowPanel, bpy.types.Panel):
    bl_label = "Flow GPU Smoke"

    def draw(self, context):
        layout = self.layout
        s = context.scene.flow_smoke

        row = layout.row()
        row.template_list("FLOW_UL_simulations", "", s, "simulations", s, "active_index", rows=3)
        col = row.column(align=True)
        col.operator("flow_smoke.sim_add", icon="ADD", text="")
        col.operator("flow_smoke.sim_remove", icon="REMOVE", text="")
        col.separator()
        col.operator("flow_smoke.sim_duplicate", icon="DUPLICATE", text="")

        sim = s.active
        if sim is None:
            layout.label(text="Add a simulation, or just press Bake", icon="INFO")
        else:
            layout.use_property_split = True
            layout.use_property_decorate = False
            row = layout.row(align=True)
            row.prop(sim, "emitter_collection", text="Emitters")
            row.operator("flow_smoke.sim_new_collection", icon="COLLECTION_NEW", text="")
            if sim.emitter_collection is None:
                layout.label(text="No collection: uses emitters not claimed by another simulation",
                             icon="INFO")
            layout.prop(sim, "use_scene_range")
            if not sim.use_scene_range:
                col = layout.column(align=True)
                col.prop(sim, "frame_start")
                col.prop(sim, "frame_end")
            layout.prop(sim, "voxel_size")
            layout.use_property_split = False

        row = layout.row(align=True)
        row.scale_y = 1.4
        if bake.is_running():
            row.operator("flow_smoke.cancel", icon="CANCEL")
        else:
            row.operator("flow_smoke.bake", icon="PHYSICS", text="Bake").all = False
            row.operator("flow_smoke.bake", icon="PHYSICS", text="Bake All").all = True
        if sim is not None:
            row = layout.row(align=True)
            row.operator("flow_smoke.load", icon="FILE_REFRESH")
            row.operator("flow_smoke.free", icon="TRASH")
            layout.operator("flow_smoke.freeze", icon="FREEZE")
            if sim.is_baking or sim.status:
                layout.progress(factor=sim.progress, type="BAR", text=sim.status or "")

        layout.use_property_split = True
        layout.use_property_decorate = False
        col = layout.column(align=True)
        col.prop(s, "cache_dir")
        col.prop(s, "assets_dir")


class SimPanel(FlowPanel):
    @classmethod
    def poll(cls, context):
        return context.scene.flow_smoke.active is not None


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
        layout.prop(em, "radius_mode")
        if em.radius_mode == "CUSTOM":
            layout.prop(em, "radius")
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


class FLOW_PT_simulation(SimPanel, bpy.types.Panel):
    bl_label = "Simulation"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke.active
        layout.prop(s, "vorticity")
        layout.prop(s, "buoyancy_per_temp")
        layout.prop(s, "buoyancy_per_smoke")
        layout.prop(s, "gravity")
        layout.separator()
        layout.prop(s, "smoke_fade")
        layout.prop(s, "smoke_damping")
        layout.prop(s, "velocity_damping")


class FLOW_PT_combustion(SimPanel, bpy.types.Panel):
    bl_label = "Combustion"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.prop(context.scene.flow_smoke.active, "combustion", text="")

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke.active
        layout.active = s.combustion
        for prop in ("ignition_temp", "burn_per_temp", "fuel_per_burn", "temp_per_burn",
                     "smoke_per_burn", "divergence_per_burn", "cooling_rate"):
            layout.prop(s, prop)


class FLOW_PT_quality(SimPanel, bpy.types.Panel):
    bl_label = "Quality & Output"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke.active
        layout.prop(s, "max_blocks")
        layout.prop(s, "steps_per_second")
        layout.prop(s, "velocity_substeps")
        layout.prop(s, "high_precision")
        layout.prop(s, "unit_scale")
        layout.separator()
        layout.prop(s, "density_scale")
        layout.prop(s, "export_velocity")
        layout.prop(s, "keep_raw")


class FLOW_PT_material(SimPanel, bpy.types.Panel):
    bl_label = "Material"
    bl_parent_id = "FLOW_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.use_property_decorate = False
        s = context.scene.flow_smoke.active
        layout.prop(s, "material_density")
        layout.prop(s, "material_flame")
        layout.prop(s, "material_temperature")
        layout.operator("flow_smoke.update_material", icon="MATERIAL")


classes = (
    FLOW_UL_simulations,
    FLOW_PT_main,
    FLOW_PT_emitter,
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
