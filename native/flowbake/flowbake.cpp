// flowbake - headless NVIDIA Flow baker for the Blender addon.
//
// Reads a plain-text scene description written by the Blender addon, runs the
// NVIDIA Flow sparse GPU smoke/fire solver frame by frame, and writes one
// ".fbk" file per frame containing the active leaf voxels of each channel.
// The addon converts those files to OpenVDB for rendering in Blender.
//
// Runs as a separate process so that a GPU/driver failure can never take
// Blender down with it.
//
// Based on NVIDIA Flow's StandaloneTest.cpp (BSD-3-Clause, NVIDIA CORPORATION).
// SPDX-License-Identifier: GPL-3.0-or-later

#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdarg.h>
#include <string.h>
#include <math.h>

#include <string>
#include <vector>

#include "NvFlowLoader.h"
#include "FbkWriter.h"
#include "VulkanQuery.h"

// ------------------------------------------------------------------ Scene ----

struct EmitterFrame
{
    float pos[3] = {0.f, 0.f, 0.f};
    float radius = 0.25f;
    float vel[3] = {0.f, 0.f, 0.f};
    float temperature = 2.f;
    float fuel = 0.8f;
    float smoke = 0.f;
    float burn = 0.f;
    int enabled = 1;
};

struct Emitter
{
    float coupleRateVelocity = 2.f;
    float coupleRateTemperature = 2.f;
    float coupleRateFuel = 2.f;
    float coupleRateSmoke = 2.f;
    float coupleRateBurn = 0.f;
    int multisample = 0;
    std::vector<EmitterFrame> frames; // one per baked frame
};

// A solid box the gas flows around. Blender units, Blender's column-vector
// matrix convention; converted to Flow's when the box params are built.
struct ObstacleFrame
{
    float matrix[16] = {1.f, 0.f, 0.f, 0.f, 0.f, 1.f, 0.f, 0.f, 0.f, 0.f, 1.f, 0.f, 0.f, 0.f, 0.f, 1.f}; // row-major object->world
    float center[3] = {0.f, 0.f, 0.f};    // box centre, object space
    float halfSize[3] = {1.f, 1.f, 1.f};  // object space
    float vel[3] = {0.f, 0.f, 0.f};       // world space
    int enabled = 1;
};

struct Obstacle
{
    std::vector<ObstacleFrame> frames; // one per baked frame
};

struct Scene
{
    std::string outDir = ".";
    int frameStart = 1;
    int frameEnd = 100;
    float fps = 24.f;
    float scale = 100.f;          // Flow units per Blender unit
    int deviceIndex = -1;          // -1 = auto (discrete NVIDIA GPU first)
    int maxBlocks = 4096;

    float cellSize = 0.02f;        // Blender units
    float stepsPerSecond = 60.f;
    int velocitySubSteps = 1;
    float vorticity = 0.6f;
    float buoyancyPerTemp = 2.f;
    float buoyancyPerSmoke = 0.f;
    float coolingRate = 1.5f;
    float gravity[3] = {0.f, 0.f, -1.f}; // Blender units / s^2
    float ignitionTemp = 0.05f;
    float burnPerTemp = 4.f;
    float fuelPerBurn = 0.25f;
    float tempPerBurn = 5.f;
    float smokePerBurn = 3.f;
    float divergencePerBurn = 0.f;
    float velocityDamping = 0.01f;
    float smokeDamping = 0.3f;
    float smokeFade = 0.65f;
    int combustion = 1;
    int highPrecision = 0;
    int exportVelocity = 0;

    std::vector<Emitter> emitters;
    std::vector<Obstacle> obstacles;
};

static bool parseScene(const char* path, Scene* scene, std::string* err)
{
    FILE* f = fopen(path, "rb");
    if (!f)
    {
        *err = std::string("cannot open scene file: ") + path;
        return false;
    }
    char line[4096];
    int lineNo = 0;
    Emitter* cur = nullptr;
    Obstacle* curObstacle = nullptr;
    while (fgets(line, sizeof(line), f))
    {
        lineNo++;
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r'))
        {
            line[--len] = '\0';
        }
        char key[64] = {};
        if (sscanf(line, "%63s", key) != 1 || key[0] == '#')
        {
            continue;
        }
        const char* rest = line + strlen(key);
        while (*rest == ' ' || *rest == '\t') rest++;

#define F1(name, field) else if (!strcmp(key, name)) { scene->field = (float)atof(rest); }
#define I1(name, field) else if (!strcmp(key, name)) { scene->field = atoi(rest); }
#define EF1(name, field) else if (!strcmp(key, name) && cur) { cur->field = (float)atof(rest); }
        if (!strcmp(key, "out_dir")) { scene->outDir = rest; }
        I1("frame_start", frameStart)
        I1("frame_end", frameEnd)
        F1("fps", fps)
        F1("scale", scale)
        I1("device_index", deviceIndex)
        I1("max_blocks", maxBlocks)
        F1("cell_size", cellSize)
        F1("steps_per_second", stepsPerSecond)
        I1("velocity_substeps", velocitySubSteps)
        F1("vorticity", vorticity)
        F1("buoyancy_per_temp", buoyancyPerTemp)
        F1("buoyancy_per_smoke", buoyancyPerSmoke)
        F1("cooling_rate", coolingRate)
        F1("ignition_temp", ignitionTemp)
        F1("burn_per_temp", burnPerTemp)
        F1("fuel_per_burn", fuelPerBurn)
        F1("temp_per_burn", tempPerBurn)
        F1("smoke_per_burn", smokePerBurn)
        F1("divergence_per_burn", divergencePerBurn)
        F1("velocity_damping", velocityDamping)
        F1("smoke_damping", smokeDamping)
        F1("smoke_fade", smokeFade)
        I1("combustion", combustion)
        I1("high_precision", highPrecision)
        I1("export_velocity", exportVelocity)
        else if (!strcmp(key, "gravity"))
        {
            sscanf(rest, "%f %f %f", &scene->gravity[0], &scene->gravity[1], &scene->gravity[2]);
        }
        else if (!strcmp(key, "emitter"))
        {
            curObstacle = nullptr;
            scene->emitters.emplace_back();
            cur = &scene->emitters.back();
        }
        EF1("couple_velocity", coupleRateVelocity)
        EF1("couple_temperature", coupleRateTemperature)
        EF1("couple_fuel", coupleRateFuel)
        EF1("couple_smoke", coupleRateSmoke)
        EF1("couple_burn", coupleRateBurn)
        else if (!strcmp(key, "multisample") && cur) { cur->multisample = atoi(rest); }
        else if (!strcmp(key, "f") && cur)
        {
            EmitterFrame fr;
            int n = sscanf(rest, "%f %f %f %f %f %f %f %f %f %f %f %d",
                &fr.pos[0], &fr.pos[1], &fr.pos[2], &fr.radius,
                &fr.vel[0], &fr.vel[1], &fr.vel[2],
                &fr.temperature, &fr.fuel, &fr.smoke, &fr.burn, &fr.enabled);
            if (n != 12)
            {
                char buf[128];
                snprintf(buf, sizeof(buf), "scene line %d: expected 12 values after 'f', got %d", lineNo, n);
                *err = buf;
                fclose(f);
                return false;
            }
            cur->frames.push_back(fr);
        }
        else if (!strcmp(key, "end_emitter")) { cur = nullptr; }
        else if (!strcmp(key, "obstacle"))
        {
            cur = nullptr;
            scene->obstacles.emplace_back();
            curObstacle = &scene->obstacles.back();
        }
        else if (!strcmp(key, "o") && curObstacle)
        {
            ObstacleFrame fr;
            float* m = fr.matrix;
            int n = sscanf(rest,
                // 4x4 matrix, centre, half size, velocity, enabled
                "%f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %f %d",
                &m[0], &m[1], &m[2], &m[3], &m[4], &m[5], &m[6], &m[7],
                &m[8], &m[9], &m[10], &m[11], &m[12], &m[13], &m[14], &m[15],
                &fr.center[0], &fr.center[1], &fr.center[2],
                &fr.halfSize[0], &fr.halfSize[1], &fr.halfSize[2],
                &fr.vel[0], &fr.vel[1], &fr.vel[2], &fr.enabled);
            if (n != 26)
            {
                char buf[128];
                snprintf(buf, sizeof(buf), "scene line %d: expected 26 values after 'o', got %d", lineNo, n);
                *err = buf;
                fclose(f);
                return false;
            }
            curObstacle->frames.push_back(fr);
        }
        else if (!strcmp(key, "end_obstacle")) { curObstacle = nullptr; }
        else
        {
            fprintf(stderr, "WARN unknown scene key '%s' on line %d\n", key, lineNo);
        }
#undef F1
#undef I1
#undef EF1
    }
    fclose(f);

    if (scene->frameEnd < scene->frameStart)
    {
        *err = "frame_end is before frame_start";
        return false;
    }
    if (scene->cellSize <= 0.f || scene->fps <= 0.f || scene->scale <= 0.f)
    {
        *err = "cell_size, fps and scale must be positive";
        return false;
    }
    return true;
}

// ------------------------------------------------------------ Flow setup ----

static void flowLoaderError(const char* str, void* userdata)
{
    printf("ERROR failed to load Flow library: %s\n", str);
    fflush(stdout);
}

static void logPrint(NvFlowLogLevel level, const char* format, ...)
{
    char buf[512u];
    va_list args;
    va_start(args, format);
    vsnprintf(buf, sizeof(buf), format, args);
    va_end(args);
    const char* prefix = level == eNvFlowLogLevel_error ? "FLOWERROR" :
        level == eNvFlowLogLevel_warning ? "FLOWWARN" : "FLOWINFO";
    printf("%s %s\n", prefix, buf);
    fflush(stdout);
}

struct FlowInstance
{
    NvFlowLoader loader = {};
    NvFlowContextInterface contextInterface = {};
    NvFlowDeviceManager* deviceManager = nullptr;
    NvFlowDevice* device = nullptr;
    NvFlowDeviceQueue* deviceQueue = nullptr;
    NvFlowGrid* grid = nullptr;
    NvFlowGridParamsNamed* gridParamsNamed = nullptr;  // consumer side
    NvFlowGridParamsNamed* paramSrcNamed = nullptr;    // producer side
};

static bool flowInit(FlowInstance* ptr, uint32_t deviceIdx, uint32_t maxBlocks)
{
    NvFlowLoaderInit(&ptr->loader, flowLoaderError, nullptr);
    if (!ptr->loader.module_nvflow || !ptr->loader.module_nvflowext)
    {
        printf("ERROR nvflow/nvflowext libraries not found next to flowbake\n");
        return false;
    }

    ptr->deviceManager = ptr->loader.deviceInterface.createDeviceManager(NV_FLOW_FALSE, nullptr, 0u);
    if (!ptr->deviceManager)
    {
        printf("ERROR could not create Vulkan device manager (is the GPU driver installed?)\n");
        return false;
    }

    NvFlowPhysicalDeviceDesc physDesc = {};
    if (!ptr->loader.deviceInterface.enumerateDevices(ptr->deviceManager, deviceIdx, &physDesc))
    {
        printf("ERROR GPU device index %u not found\n", deviceIdx);
        return false;
    }

    NvFlowDeviceDesc deviceDesc = {};
    deviceDesc.deviceIndex = deviceIdx;
    deviceDesc.enableExternalUsage = NV_FLOW_FALSE;
    deviceDesc.logPrint = logPrint;
    ptr->device = ptr->loader.deviceInterface.createDevice(ptr->deviceManager, &deviceDesc);
    if (!ptr->device)
    {
        printf("ERROR could not create Vulkan device %u\n", deviceIdx);
        return false;
    }
    ptr->deviceQueue = ptr->loader.deviceInterface.getDeviceQueue(ptr->device);
    NvFlowContextInterface_duplicate(&ptr->contextInterface, ptr->loader.deviceInterface.getContextInterface(ptr->deviceQueue));

    NvFlowContext* context = ptr->loader.deviceInterface.getContext(ptr->deviceQueue);

    NvFlowGridDesc gridDesc = NvFlowGridDesc_default;
    if (maxBlocks > 0u)
    {
        gridDesc.maxLocations = maxBlocks;
    }
    ptr->grid = ptr->loader.gridInterface.createGrid(&ptr->contextInterface, context, ptr->loader.opList_orig, ptr->loader.extOpList_orig, &gridDesc);
    if (!ptr->grid)
    {
        printf("ERROR could not create Flow grid\n");
        return false;
    }
    ptr->gridParamsNamed = ptr->loader.gridParamsInterface.createGridParamsNamed("flowBake");
    ptr->paramSrcNamed = ptr->loader.gridParamsInterface.createGridParamsNamed("flowBake");
    return true;
}

static void flowDestroy(FlowInstance* ptr)
{
    if (ptr->deviceQueue)
    {
        ptr->loader.deviceInterface.waitIdle(ptr->deviceQueue);
        NvFlowContext* context = ptr->loader.deviceInterface.getContext(ptr->deviceQueue);
        if (ptr->grid)
        {
            ptr->loader.gridInterface.destroyGrid(context, ptr->grid);
        }
        NvFlowUint64 flushedFrameID = 0u;
        ptr->loader.deviceInterface.flush(ptr->deviceQueue, &flushedFrameID, nullptr, nullptr);
        ptr->loader.deviceInterface.waitIdle(ptr->deviceQueue);
    }
    if (ptr->paramSrcNamed)
    {
        ptr->loader.gridParamsInterface.destroyGridParamsNamed(ptr->paramSrcNamed);
    }
    if (ptr->gridParamsNamed)
    {
        ptr->loader.gridParamsInterface.destroyGridParamsNamed(ptr->gridParamsNamed);
    }
    if (ptr->device)
    {
        ptr->loader.deviceInterface.destroyDevice(ptr->deviceManager, ptr->device);
    }
    if (ptr->deviceManager)
    {
        ptr->loader.deviceInterface.destroyDeviceManager(ptr->deviceManager);
    }
    if (ptr->loader.module_nvflow || ptr->loader.module_nvflowext)
    {
        NvFlowLoaderDestroy(&ptr->loader);
    }
}

// ------------------------------------------------------------------ Bake ----

static bool g_cancel = false;

static std::string framePath(const Scene& scene, int frame)
{
    char name[64];
    snprintf(name, sizeof(name), "flow_%06d.fbk", frame);
    std::string dir = scene.outDir;
    if (!dir.empty() && dir.back() != '/' && dir.back() != '\\')
    {
        dir += "/";
    }
    return dir + name;
}

static int bake(const Scene& scene)
{
    std::vector<VulkanGpu> gpus;
    std::string vkErr;
    if (!queryVulkanGpus(&gpus, &vkErr))
    {
        printf("ERROR %s\n", vkErr.c_str());
        return 2;
    }
    int deviceIndex = scene.deviceIndex < 0 ? pickVulkanGpu(gpus) : scene.deviceIndex;
    if (deviceIndex >= (int)gpus.size())
    {
        printf("ERROR GPU index %d does not exist (found %zu GPUs, use --devices)\n", deviceIndex, gpus.size());
        return 2;
    }
    printf("GPU %d %s (%s, %llu MB)\n", deviceIndex, gpus[deviceIndex].name.c_str(),
        vulkanGpuTypeName(gpus[deviceIndex].type), (unsigned long long)(gpus[deviceIndex].deviceLocalBytes >> 20u));
    fflush(stdout);

    FlowInstance inst;
    if (!flowInit(&inst, (uint32_t)deviceIndex, (uint32_t)scene.maxBlocks))
    {
        flowDestroy(&inst);
        return 2;
    }

    const float s = scene.scale;
    const int frameCount = scene.frameEnd - scene.frameStart + 1;
    const float dt = 1.f / scene.fps;

    // Simulation layer
    NvFlowGridSimulateLayerParams simParams = NvFlowGridSimulateLayerParams_default;
    simParams.luid = 1u;
    simParams.layer = 0;
    simParams.densityCellSize = scene.cellSize * s;
    simParams.stepsPerSecond = scene.stepsPerSecond;
    simParams.maxStepsPerSimulate = (NvFlowUint)ceilf(scene.stepsPerSecond / scene.fps) + 2u;
    simParams.velocitySubSteps = scene.velocitySubSteps > 0 ? (NvFlowUint)scene.velocitySubSteps : 1u;
    simParams.enableHighPrecisionDensity = scene.highPrecision ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    simParams.enableHighPrecisionVelocity = scene.highPrecision ? NV_FLOW_TRUE : NV_FLOW_FALSE;

    simParams.advection.combustionEnabled = scene.combustion ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    simParams.advection.ignitionTemp = scene.ignitionTemp;
    simParams.advection.burnPerTemp = scene.burnPerTemp;
    simParams.advection.fuelPerBurn = scene.fuelPerBurn;
    simParams.advection.tempPerBurn = scene.tempPerBurn;
    simParams.advection.smokePerBurn = scene.smokePerBurn;
    simParams.advection.divergencePerBurn = scene.divergencePerBurn;
    simParams.advection.buoyancyPerTemp = scene.buoyancyPerTemp;
    simParams.advection.buoyancyPerSmoke = scene.buoyancyPerSmoke;
    simParams.advection.coolingRate = scene.coolingRate;
    simParams.advection.gravity.x = scene.gravity[0] * s;
    simParams.advection.gravity.y = scene.gravity[1] * s;
    simParams.advection.gravity.z = scene.gravity[2] * s;
    simParams.advection.velocity.damping = scene.velocityDamping;
    simParams.advection.smoke.damping = scene.smokeDamping;
    simParams.advection.smoke.fade = scene.smokeFade;

    simParams.vorticity.enabled = scene.vorticity > 0.f ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    simParams.vorticity.forceScale = scene.vorticity;

    simParams.nanoVdbExport.enabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.readbackEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.statisticsEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.smokeEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.temperatureEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.fuelEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.burnEnabled = NV_FLOW_TRUE;
    simParams.nanoVdbExport.velocityEnabled = scene.exportVelocity ? NV_FLOW_TRUE : NV_FLOW_FALSE;

    NvFlowGridOffscreenLayerParams offscreenParams = NvFlowGridOffscreenLayerParams_default;
    offscreenParams.luid = 2u;
    NvFlowGridRenderLayerParams renderParams = NvFlowGridRenderLayerParams_default;
    renderParams.luid = 3u;

    std::vector<NvFlowEmitterSphereParams> spheres(scene.emitters.size(), NvFlowEmitterSphereParams_default);
    std::vector<NvFlowEmitterSphereParams*> spherePtrs(scene.emitters.size());

    // Each obstacle is two boxes: one forces the velocity inside it before the
    // pressure solve (so the solve steers the gas around it), one after it (so
    // nothing the solve leaves behind leaks through). Both clear the gas inside.
    std::vector<NvFlowEmitterBoxParams> boxes(scene.obstacles.size() * 2u, NvFlowEmitterBoxParams_default);
    std::vector<NvFlowEmitterBoxParams*> boxPtrs(boxes.size());

    NvFlowGridParams* paramSrc = inst.loader.gridParamsInterface.mapGridParamsNamed(inst.paramSrcNamed);
    NvFlowGridParams* gridParams = inst.loader.gridParamsInterface.mapGridParamsNamed(inst.gridParamsNamed);

    printf("START frames=%d emitters=%zu obstacles=%zu cell=%g\n", frameCount, scene.emitters.size(),
        scene.obstacles.size(), scene.cellSize);
    fflush(stdout);

    int result = 0;
    NvFlowUint64 version = 1u;
    for (int frameIdx = 0; frameIdx < frameCount && !g_cancel; frameIdx++)
    {
        const int frame = scene.frameStart + frameIdx;
        version++;

        // update emitters from this frame's samples
        uint64_t activeEmitters = 0u;
        for (size_t e = 0u; e < scene.emitters.size(); e++)
        {
            const Emitter& em = scene.emitters[e];
            if (em.frames.empty())
            {
                continue;
            }
            const EmitterFrame& fr = em.frames[(size_t)frameIdx < em.frames.size() ? (size_t)frameIdx : em.frames.size() - 1u];
            NvFlowEmitterSphereParams& sp = spheres[activeEmitters];
            sp = NvFlowEmitterSphereParams_default;
            sp.luid = 100u + e;
            sp.enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
            sp.layer = 0;
            sp.position.x = fr.pos[0] * s;
            sp.position.y = fr.pos[1] * s;
            sp.position.z = fr.pos[2] * s;
            sp.radius = fr.radius * s;
            sp.radiusIsWorldSpace = NV_FLOW_TRUE;
            sp.velocity.x = fr.vel[0] * s;
            sp.velocity.y = fr.vel[1] * s;
            sp.velocity.z = fr.vel[2] * s;
            sp.velocityIsWorldSpace = NV_FLOW_TRUE;
            sp.temperature = fr.temperature;
            sp.fuel = fr.fuel;
            sp.smoke = fr.smoke;
            sp.burn = fr.burn;
            sp.coupleRateVelocity = em.coupleRateVelocity;
            sp.coupleRateTemperature = em.coupleRateTemperature;
            sp.coupleRateFuel = em.coupleRateFuel;
            sp.coupleRateSmoke = em.coupleRateSmoke;
            sp.coupleRateBurn = em.coupleRateBurn;
            sp.multisample = em.multisample ? NV_FLOW_TRUE : NV_FLOW_FALSE;
            spherePtrs[activeEmitters] = &sp;
            activeEmitters++;
        }

        uint64_t activeBoxes = 0u;
        for (size_t o = 0u; o < scene.obstacles.size(); o++)
        {
            const Obstacle& ob = scene.obstacles[o];
            if (ob.frames.empty())
            {
                continue;
            }
            const ObstacleFrame& fr = ob.frames[(size_t)frameIdx < ob.frames.size() ? (size_t)frameIdx : ob.frames.size() - 1u];
            for (int pass = 0; pass < 2; pass++)
            {
                NvFlowEmitterBoxParams& bp = boxes[activeBoxes];
                bp = NvFlowEmitterBoxParams_default;
                bp.luid = 100000u + 2u * o + (NvFlowUint64)pass;
                bp.enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
                bp.layer = 0;
                // Flow multiplies row vectors (p * M, translation in the last
                // row): the transpose of Blender's matrix, scaled to Flow units.
                const float* m = fr.matrix;
                bp.localToWorld = NvFlowFloat4x4{
                    m[0] * s, m[4] * s, m[8] * s, 0.f,
                    m[1] * s, m[5] * s, m[9] * s, 0.f,
                    m[2] * s, m[6] * s, m[10] * s, 0.f,
                    m[3] * s, m[7] * s, m[11] * s, 1.f};
                bp.position = NvFlowFloat3{fr.center[0], fr.center[1], fr.center[2]};
                bp.halfSize = NvFlowFloat3{fr.halfSize[0], fr.halfSize[1], fr.halfSize[2]};
                bp.allocationScale = 0.f;  // only act where gas already is
                bp.velocity = NvFlowFloat3{fr.vel[0] * s, fr.vel[1] * s, fr.vel[2] * s};
                bp.velocityIsWorldSpace = NV_FLOW_TRUE;
                bp.applyPostPressure = pass == 1 ? NV_FLOW_TRUE : NV_FLOW_FALSE;
                // a rate this high replaces the value outright each step
                const float hard = 1.0e5f;
                bp.coupleRateVelocity = hard;
                bp.coupleRateDivergence = 0.f;
                bp.temperature = 0.f;
                bp.fuel = 0.f;
                bp.burn = 0.f;
                bp.smoke = 0.f;
                bp.coupleRateTemperature = hard;
                bp.coupleRateFuel = hard;
                bp.coupleRateBurn = hard;
                bp.coupleRateSmoke = hard;
                boxPtrs[activeBoxes] = &bp;
                activeBoxes++;
            }
        }

        NvFlowGridSimulateLayerParams* pSim = &simParams;
        NvFlowGridOffscreenLayerParams* pOffscreen = &offscreenParams;
        NvFlowGridRenderLayerParams* pRender = &renderParams;

        NvFlowDatabaseTypeSnapshot typeSnapshots[5u] = {
            {version, &NvFlowGridSimulateLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pSim, 1u},
            {version, &NvFlowGridEmitterSphereParams_NvFlowReflectDataType, (NvFlowUint8**)spherePtrs.data(), activeEmitters},
            {version, &NvFlowGridEmitterBoxParams_NvFlowReflectDataType, (NvFlowUint8**)boxPtrs.data(), activeBoxes},
            {version, &NvFlowGridOffscreenLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pOffscreen, 1u},
            {version, &NvFlowGridRenderLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pRender, 1u}
        };
        NvFlowDatabaseSnapshot snapshot = {version, typeSnapshots, 5u};
        const double absoluteSimTime = (double)(frameIdx + 1) * (double)dt;
        NvFlowGridParamsDescSnapshot descSnapshot = {snapshot, absoluteSimTime, dt, NV_FLOW_FALSE, nullptr, 0u};
        inst.loader.gridParamsInterface.commitParams(paramSrc, &descSnapshot);

        // simulate
        NvFlowContext* context = inst.loader.deviceInterface.getContext(inst.deviceQueue);
        NvFlowGridRenderData renderData = {};
        NvFlowGridParamsDesc gridParamsDesc = {};
        NvFlowGridParamsSnapshot* paramsSnapshot = inst.loader.gridParamsInterface.getParamsSnapshot(gridParams, absoluteSimTime, 0llu);
        if (inst.loader.gridParamsInterface.mapParamsDesc(gridParams, paramsSnapshot, &gridParamsDesc))
        {
            inst.loader.gridInterface.simulate(context, inst.grid, &gridParamsDesc, NV_FLOW_FALSE);
            inst.loader.gridInterface.getRenderData(context, inst.grid, &renderData);
            inst.loader.gridParamsInterface.unmapParamsDesc(gridParams, paramsSnapshot);
        }

        NvFlowUint64 flushedFrameID = 0llu;
        if (inst.loader.deviceInterface.flush(inst.deviceQueue, &flushedFrameID, nullptr, nullptr))
        {
            printf("ERROR GPU device lost (driver reset / out of memory?) at frame %d\n", frame);
            result = 3;
            break;
        }
        inst.loader.deviceInterface.waitForFrame(inst.deviceQueue, flushedFrameID);
        NvFlowUint64 lastCompletedFrame = inst.contextInterface.getLastFrameCompleted(context);

        // pick latest readback that is safe to access
        const NvFlowGridRenderDataNanoVdbReadback* readback = nullptr;
        for (NvFlowUint64 idx = renderData.nanoVdb.readbackCount - 1u; idx < renderData.nanoVdb.readbackCount; idx--)
        {
            if (lastCompletedFrame >= renderData.nanoVdb.readbacks[idx].globalFrameCompleted)
            {
                readback = renderData.nanoVdb.readbacks + idx;
                break;
            }
        }

        std::vector<Channel> channels;
        channels.push_back({"density", readback ? readback->smokeNanoVdbReadback : nullptr, readback ? readback->smokeNanoVdbReadbackSize : 0u});
        channels.push_back({"temperature", readback ? readback->temperatureNanoVdbReadback : nullptr, readback ? readback->temperatureNanoVdbReadbackSize : 0u});
        channels.push_back({"flame", readback ? readback->burnNanoVdbReadback : nullptr, readback ? readback->burnNanoVdbReadbackSize : 0u});
        channels.push_back({"fuel", readback ? readback->fuelNanoVdbReadback : nullptr, readback ? readback->fuelNanoVdbReadbackSize : 0u});
        if (scene.exportVelocity)
        {
            channels.push_back({"velocity", readback ? readback->velocityNanoVdbReadback : nullptr, readback ? readback->velocityNanoVdbReadbackSize : 0u});
        }

        uint64_t totalLeaves = 0u;
        if (!writeFrame(framePath(scene, frame), frame, channels, (double)scene.scale, &totalLeaves))
        {
            result = 4;
            break;
        }

        NvFlowDeviceMemoryStats mem = {};
        inst.loader.deviceInterface.getMemoryStats(inst.device, &mem);
        printf("FRAME %d %d leaves=%llu blocks=%u vram_mb=%llu\n",
            frame, frameCount, (unsigned long long)totalLeaves,
            inst.loader.gridInterface.getActiveBlockCount(inst.grid),
            (unsigned long long)(mem.deviceMemoryBytes >> 20u));
        fflush(stdout);
    }

    flowDestroy(&inst);
    if (result == 0)
    {
        printf("DONE\n");
        fflush(stdout);
    }
    return result;
}

// ------------------------------------------------------------------ Main ----

static int listDevices()
{
    std::vector<VulkanGpu> gpus;
    std::string err;
    if (!queryVulkanGpus(&gpus, &err))
    {
        printf("ERROR %s\n", err.c_str());
        return 2;
    }
    const int autoIdx = pickVulkanGpu(gpus);
    for (size_t i = 0u; i < gpus.size(); i++)
    {
        printf("DEVICE %zu %s | %s | %llu MB%s\n", i, gpus[i].name.c_str(), vulkanGpuTypeName(gpus[i].type),
            (unsigned long long)(gpus[i].deviceLocalBytes >> 20u), (int)i == autoIdx ? " | auto" : "");
    }
    return 0;
}

int main(int argc, char** argv)
{
    if (argc >= 2 && !strcmp(argv[1], "--devices"))
    {
        return listDevices();
    }
    if (argc < 2)
    {
        printf("usage: flowbake <scene.txt> | --devices\n");
        return 1;
    }
    Scene scene;
    std::string err;
    if (!parseScene(argv[1], &scene, &err))
    {
        printf("ERROR %s\n", err.c_str());
        return 1;
    }
    return bake(scene);
}
