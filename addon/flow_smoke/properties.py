# SPDX-License-Identifier: GPL-3.0-or-later
import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)

EMITTER_PRESETS = {
    "FIRE": dict(temperature=2.0, fuel=0.8, smoke=0.0, burn=0.0,
                 couple_temperature=2.0, couple_fuel=2.0, couple_smoke=0.0, couple_burn=0.0),
    "SMOKE": dict(temperature=1.0, fuel=0.0, smoke=1.0, burn=0.0,
                  couple_temperature=2.0, couple_fuel=0.0, couple_smoke=2.0, couple_burn=0.0),
    "FIRE_SMOKE": dict(temperature=2.0, fuel=0.8, smoke=0.6, burn=0.0,
                       couple_temperature=2.0, couple_fuel=2.0, couple_smoke=2.0, couple_burn=0.0),
}


# Flow only applies an emitter value when its coupling rate is above zero, so
# a value typed in while its "Emission Strength" is 0 would be ignored.
EMITTED_CHANNELS = ("temperature", "fuel", "smoke", "burn")
DEFAULT_COUPLE_RATE = 2.0
_applying_preset = False


def _apply_preset(self, context):
    global _applying_preset
    values = EMITTER_PRESETS.get(self.preset)
    if values:
        _applying_preset = True
        try:
            for key, value in values.items():
                setattr(self, key, value)
        finally:
            _applying_preset = False


def _value_edited(channel):
    def update(self, context):
        if _applying_preset:
            return
        if getattr(self, channel) > 0.0 and getattr(self, "couple_" + channel) <= 0.0:
            setattr(self, "couple_" + channel, DEFAULT_COUPLE_RATE)
        if self.preset != "CUSTOM":
            self.preset = "CUSTOM"
    return update


def ignored_channels(em):
    """Channels with a value set that Flow ignores because their coupling is 0."""
    return [c for c in EMITTED_CHANNELS
            if getattr(em, c) > 0.0 and getattr(em, "couple_" + c) <= 0.0]


class FlowEmitterSettings(bpy.types.PropertyGroup):
    enabled: BoolProperty(
        name="Flow Emitter",
        description="Emit smoke/fire from this object (a sphere around its origin)",
        default=False,
    )
    active: BoolProperty(
        name="Emitting",
        description="Keyframe this to start and stop emission",
        default=True,
        options={"ANIMATABLE"},
    )
    preset: EnumProperty(
        name="Type",
        items=[
            ("FIRE", "Fire", "Fuel that ignites and produces smoke by burning"),
            ("SMOKE", "Smoke", "Smoke only, no combustion"),
            ("FIRE_SMOKE", "Fire + Smoke", "Burning fuel plus extra smoke"),
            ("CUSTOM", "Custom", "Keep the values below"),
        ],
        default="FIRE",
        update=_apply_preset,
    )
    radius_mode: EnumProperty(
        name="Radius",
        items=[
            ("AUTO", "From Object", "Half the largest dimension (meshes) or the empty display size"),
            ("CUSTOM", "Custom", "Use the radius below"),
        ],
        default="AUTO",
    )
    radius: FloatProperty(name="Radius", default=0.25, min=0.001, unit="LENGTH", options={"ANIMATABLE"})
    temperature: FloatProperty(name="Temperature", default=2.0, min=0.0, soft_max=10.0, options={"ANIMATABLE"},
                               update=_value_edited("temperature"))
    fuel: FloatProperty(name="Fuel", default=0.8, min=0.0, soft_max=5.0, options={"ANIMATABLE"},
                        update=_value_edited("fuel"))
    smoke: FloatProperty(name="Smoke", default=0.0, min=0.0, soft_max=5.0, options={"ANIMATABLE"},
                         update=_value_edited("smoke"))
    burn: FloatProperty(name="Burn", default=0.0, min=0.0, soft_max=5.0, options={"ANIMATABLE"},
                        description="Directly inject flame", update=_value_edited("burn"))
    velocity: FloatVectorProperty(
        name="Velocity", subtype="VELOCITY", size=3, default=(0.0, 0.0, 4.0),
        description="Initial velocity in world space (m/s)", options={"ANIMATABLE"},
    )
    inherit_velocity: FloatProperty(
        name="Inherit Motion", default=1.0, min=0.0, soft_max=2.0,
        description="How much of the object's own motion is passed to the gas",
    )
    couple_velocity: FloatProperty(name="Velocity", default=2.0, min=0.0, soft_max=20.0,
                                   description="How strongly the emitter forces its velocity (per second)")
    couple_temperature: FloatProperty(name="Temperature", default=2.0, min=0.0, soft_max=20.0,
                                      description="How strongly Temperature is forced (per second). 0 = ignored")
    couple_fuel: FloatProperty(name="Fuel", default=2.0, min=0.0, soft_max=20.0,
                               description="How strongly Fuel is forced (per second). 0 = ignored")
    couple_smoke: FloatProperty(name="Smoke", default=0.0, min=0.0, soft_max=20.0,
                                description="How strongly Smoke is forced (per second). 0 = ignored")
    couple_burn: FloatProperty(name="Burn", default=0.0, min=0.0, soft_max=20.0,
                               description="How strongly Burn is forced (per second). 0 = ignored")
    multisample: BoolProperty(name="Multisample", default=False,
                              description="Smoother emitter edges, slightly slower")


def _emitter_collection_poll(self, collection):
    return True


class FlowSimulation(bpy.types.PropertyGroup):
    """One independent Flow simulation: its own emitters, settings, cache folder
    and Volume object. Several can be baked separately and assembled in the shot."""

    name: StringProperty(name="Name", default="Simulation",
                         description="Also names the cache sub-folder and the Volume object")
    emitter_collection: PointerProperty(
        name="Emitters", type=bpy.types.Collection, poll=_emitter_collection_poll,
        description="Collection holding this simulation's emitters. Empty = every Flow emitter "
                    "in the scene that is not in another simulation's collection",
    )
    volume_object: PointerProperty(name="Volume Object", type=bpy.types.Object,
                                   description="Object that plays back this simulation's live cache")
    last_bake_id: StringProperty(default="")

    # frames
    use_scene_range: BoolProperty(name="Use Scene Frame Range", default=True)
    frame_start: IntProperty(name="Start", default=1)
    frame_end: IntProperty(name="End", default=120)

    # resolution
    voxel_size: FloatProperty(
        name="Voxel Size", default=0.02, min=0.0005, soft_max=0.2, precision=4, unit="LENGTH",
        description="Size of one simulation cell. Smaller = more detail, more VRAM",
    )
    max_blocks: IntProperty(
        name="Max Blocks", default=4096, min=64, soft_max=32768,
        description="Upper limit of active sparse blocks; raise for big sims if you have VRAM to spare",
    )
    steps_per_second: FloatProperty(name="Steps per Second", default=60.0, min=10.0, soft_max=240.0,
                                    description="Simulation sub-steps per second of animation")
    velocity_substeps: IntProperty(name="Velocity Substeps", default=1, min=1, max=8)
    high_precision: BoolProperty(name="High Precision", default=False,
                                 description="32 bit density and velocity. Uses more VRAM")
    unit_scale: FloatProperty(
        name="Flow Units per Meter", default=100.0, min=1.0, soft_max=1000.0,
        description="Flow's tuned defaults use centimetres. Leave at 100 unless you know why",
    )

    # forces
    vorticity: FloatProperty(name="Vorticity", default=0.6, min=0.0, soft_max=5.0,
                             description="Swirl / turbulence strength")
    buoyancy_per_temp: FloatProperty(name="Heat Buoyancy", default=2.0, soft_min=0.0, soft_max=10.0)
    buoyancy_per_smoke: FloatProperty(name="Smoke Buoyancy", default=0.0, soft_min=-5.0, soft_max=5.0)
    gravity: FloatVectorProperty(name="Gravity", subtype="ACCELERATION", size=3, default=(0.0, 0.0, -1.0),
                                 description="Flow's own gas gravity, much weaker than real gravity")

    # combustion
    combustion: BoolProperty(name="Combustion", default=True)
    ignition_temp: FloatProperty(name="Ignition Temperature", default=0.05, min=0.0)
    burn_per_temp: FloatProperty(name="Burn per Temperature", default=4.0, min=0.0)
    fuel_per_burn: FloatProperty(name="Fuel per Burn", default=0.25, min=0.0)
    temp_per_burn: FloatProperty(name="Heat per Burn", default=5.0, min=0.0)
    smoke_per_burn: FloatProperty(name="Smoke per Burn", default=3.0, min=0.0)
    divergence_per_burn: FloatProperty(name="Expansion", default=0.0, min=0.0, soft_max=5.0)
    cooling_rate: FloatProperty(name="Cooling Rate", default=1.5, min=0.0, soft_max=10.0)

    # dissipation
    smoke_fade: FloatProperty(name="Smoke Fade", default=0.65, min=0.0, soft_max=5.0,
                              description="How fast smoke disappears")
    smoke_damping: FloatProperty(name="Smoke Damping", default=0.3, min=0.0, soft_max=5.0)
    velocity_damping: FloatProperty(name="Velocity Damping", default=0.01, min=0.0, soft_max=2.0)

    # output
    export_velocity: BoolProperty(name="Velocity Grid", default=False,
                                  description="Also export velocity (for motion blur). Bigger files")
    keep_raw: BoolProperty(name="Keep Raw Files", default=False,
                           description="Keep the intermediate .fbk files after converting to .vdb")
    density_scale: FloatProperty(name="Density Scale", default=1.0, min=0.0, soft_max=10.0,
                                 description="Multiply exported smoke density")

    # material
    material_density: FloatProperty(name="Density", default=5.0, min=0.0, soft_max=50.0)
    material_flame: FloatProperty(name="Flame Strength", default=10.0, min=0.0, soft_max=100.0)
    material_temperature: FloatProperty(name="Temperature (K)", default=1500.0, min=0.0, soft_max=6000.0)

    # bake status (runtime)
    is_baking: BoolProperty(default=False, options={"SKIP_SAVE"})
    progress: FloatProperty(default=0.0, min=0.0, max=1.0, subtype="FACTOR", options={"SKIP_SAVE"})
    status: StringProperty(default="", options={"SKIP_SAVE"})



class FlowSceneSettings(bpy.types.PropertyGroup):
    simulations: CollectionProperty(type=FlowSimulation)
    active_index: IntProperty(name="Active Simulation", default=0)
    cache_dir: StringProperty(
        name="Cache", subtype="DIR_PATH", default="//flow_cache/",
        description="Root folder for live bakes; each simulation uses a sub-folder named after it",
    )
    assets_dir: StringProperty(
        name="Frozen", subtype="DIR_PATH", default="//flow_assets/",
        description="Where Freeze copies baked sequences (one folder per frozen version)",
    )

    @property
    def active(self):
        if 0 <= self.active_index < len(self.simulations):
            return self.simulations[self.active_index]
        return None


classes = (FlowEmitterSettings, FlowSimulation, FlowSceneSettings)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.flow_emitter = bpy.props.PointerProperty(type=FlowEmitterSettings)
    bpy.types.Scene.flow_smoke = bpy.props.PointerProperty(type=FlowSceneSettings)


def unregister():
    del bpy.types.Scene.flow_smoke
    del bpy.types.Object.flow_emitter
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
