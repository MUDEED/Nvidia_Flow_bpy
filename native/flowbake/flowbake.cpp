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
#include "GeometryReader.h"
#include "StateFile.h"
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

enum EmitterSource
{
    eSourceSphere = 0,
    eSourceMesh = 1,
    eSourcePoints = 2,
};

struct Emitter
{
    int source = eSourceSphere;
    std::string geometryFile;     // mesh / points: one record per frame
    float bandMin = 0.f;          // mesh: signed distance range to fill, Blender units
    float bandMax = 0.05f;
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
    bool meshShape = false;       // false: the box in each frame; true: geometryFile
    std::string geometryFile;
    float bandMin = 0.f;          // mesh: signed distance range that is solid, Blender units
    float bandMax = 0.f;
    std::vector<ObstacleFrame> frames; // one per baked frame
};

// A Blender force field, sampled by the add-on on a grid every frame
// (velocity targets and coupling rates, see addon/flow_smoke/fields.py).
struct Field
{
    std::string geometryFile;
};

struct Scene
{
    std::string outDir = ".";
    std::string stateFile;         // solver state written after every frame (empty = none)
    std::string resumeState;       // state to restore at frame_start (empty = fresh bake)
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
    std::vector<Field> fields;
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
    Field* curField = nullptr;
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
        else if (!strcmp(key, "state_file")) { scene->stateFile = rest; }
        else if (!strcmp(key, "resume_state")) { scene->resumeState = rest; }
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
            curField = nullptr;
            scene->emitters.emplace_back();
            cur = &scene->emitters.back();
        }
        EF1("couple_velocity", coupleRateVelocity)
        EF1("couple_temperature", coupleRateTemperature)
        EF1("couple_fuel", coupleRateFuel)
        EF1("couple_smoke", coupleRateSmoke)
        EF1("couple_burn", coupleRateBurn)
        else if (!strcmp(key, "multisample") && cur) { cur->multisample = atoi(rest); }
        else if (!strcmp(key, "source") && cur)
        {
            if (!strcmp(rest, "mesh")) cur->source = eSourceMesh;
            else if (!strcmp(rest, "points")) cur->source = eSourcePoints;
            else if (!strcmp(rest, "sphere")) cur->source = eSourceSphere;
            else
            {
                *err = std::string("unknown emitter source '") + rest + "'";
                fclose(f);
                return false;
            }
        }
        else if (!strcmp(key, "geometry_file") && cur) { cur->geometryFile = rest; }
        else if (!strcmp(key, "mesh_band") && cur) { sscanf(rest, "%f %f", &cur->bandMin, &cur->bandMax); }
        else if (!strcmp(key, "shape") && curObstacle)
        {
            if (!strcmp(rest, "mesh")) curObstacle->meshShape = true;
            else if (!strcmp(rest, "box")) curObstacle->meshShape = false;
            else
            {
                *err = std::string("unknown obstacle shape '") + rest + "'";
                fclose(f);
                return false;
            }
        }
        else if (!strcmp(key, "geometry_file") && curObstacle) { curObstacle->geometryFile = rest; }
        else if (!strcmp(key, "mesh_band") && curObstacle)
        {
            sscanf(rest, "%f %f", &curObstacle->bandMin, &curObstacle->bandMax);
        }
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
            curField = nullptr;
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
        else if (!strcmp(key, "field"))
        {
            cur = nullptr;
            curObstacle = nullptr;
            scene->fields.emplace_back();
            curField = &scene->fields.back();
        }
        else if (!strcmp(key, "geometry_file") && curField) { curField->geometryFile = rest; }
        else if (!strcmp(key, "end_field")) { curField = nullptr; }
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
    for (const Emitter& em : scene->emitters)
    {
        if (em.source != eSourceSphere && em.geometryFile.empty())
        {
            *err = "mesh / points emitter without a geometry_file";
            return false;
        }
    }
    for (const Obstacle& ob : scene->obstacles)
    {
        if (ob.meshShape && ob.geometryFile.empty())
        {
            *err = "mesh obstacle without a geometry_file";
            return false;
        }
    }
    for (const Field& fd : scene->fields)
    {
        if (fd.geometryFile.empty())
        {
            *err = "field without a geometry_file";
            return false;
        }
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

// Geometry streamed from the add-on's per-object files, plus the per-corner
// coupling rates built from a mesh's vertex-group weights.
struct EmitterRuntime
{
    GeometryReader reader;
    MeshFrame mesh;
    PointFrame points;
    std::vector<float> rateVelocity, rateTemperature, rateFuel, rateBurn, rateSmoke;
};

static void weightRates(const std::vector<float>& weights, float rate, std::vector<float>* out)
{
    out->resize(weights.size());
    for (size_t i = 0u; i < weights.size(); i++)
    {
        (*out)[i] = rate * weights[i];
    }
}

// A mesh emitter is submitted twice: once for density with the band the user
// set, once for velocity. A zero coupling makes Flow skip the other pass.
// The velocity band reaches through the inside of a closed mesh, so the gas
// in it moves like an inflow object (forcing only a thin shell is undone by
// the pressure solve), and is at least two velocity cells wide (Flow's
// velocity grid is half the density resolution).
static void fillMeshEmitter(NvFlowEmitterMeshParams* mp, const Emitter& em, const EmitterFrame& fr,
    EmitterRuntime* rt, float s, float cellSize, bool velocityPass, NvFlowUint64 luid, NvFlowUint64 version)
{
    MeshFrame& m = rt->mesh;
    *mp = NvFlowEmitterMeshParams_default;
    mp->luid = luid;
    mp->enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    mp->layer = 0;
    mp->numSubSteps = 1u;
    mp->velocityIsWorldSpace = NV_FLOW_TRUE;
    float lo = em.bandMin * s, hi = em.bandMax * s;
    if (velocityPass)
    {
        const float cell = cellSize * s;
        const float pad = fmaxf(0.f, 0.5f * (4.f * cell - (hi - lo)));
        lo -= pad;
        hi += pad;
        lo = fminf(lo, -fminf(m.innerDepth, 32.f * cell));
    }
    mp->minDistance = lo;
    mp->maxDistance = hi;
    mp->allocateMask = NV_FLOW_TRUE;
    mp->orientationLeftHanded = m.mirrored ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    mp->velocity = NvFlowFloat3{0.f, 0.f, 0.f};  // per vertex below
    // Flow's pressure solve takes divergence per cell, not per unit length:
    // scale by the velocity cell, twice the density cell. Advection resets the
    // channel every step, so it is replaced outright (hard coupling) rather
    // than blended toward, or only a fraction of it would take effect.
    // The source covers the band's outside shell too, not only the volume V the
    // expansion rate was worked out for: spread it over V + A*shell instead
    // (V/A = depth/3).
    const float volumePerArea = m.innerDepth / 3.f;
    const float spread = volumePerArea > 0.f ? volumePerArea / (volumePerArea + fmaxf(hi, 0.f)) : 0.f;
    mp->divergence = m.divergence * spread * 2.f * cellSize * s;
    mp->temperature = fr.temperature;
    mp->fuel = fr.fuel;
    mp->burn = fr.burn;
    mp->smoke = fr.smoke;
    mp->coupleRateVelocity = velocityPass ? em.coupleRateVelocity : 0.f;
    mp->coupleRateDivergence = velocityPass && m.divergence != 0.f ? 1.0e5f : 0.f;
    mp->coupleRateTemperature = velocityPass ? 0.f : em.coupleRateTemperature;
    mp->coupleRateFuel = velocityPass ? 0.f : em.coupleRateFuel;
    mp->coupleRateBurn = velocityPass ? 0.f : em.coupleRateBurn;
    mp->coupleRateSmoke = velocityPass ? 0.f : em.coupleRateSmoke;

    mp->meshPositions = m.positions.data();
    mp->meshPositionCount = m.positions.size();
    mp->meshPositionVersion = version;
    mp->meshFaceVertexIndices = m.corners.data();
    mp->meshFaceVertexIndexCount = m.corners.size();
    mp->meshFaceVertexIndexVersion = version;
    mp->meshFaceVertexCounts = m.faceSizes.data();
    mp->meshFaceVertexCountCount = m.faceSizes.size();
    mp->meshFaceVertexCountVersion = version;
    mp->meshVelocities = m.velocities.data();
    mp->meshVelocityCount = m.velocities.size();
    mp->meshVelocityVersion = version;

    if (m.cornerWeights.empty())
    {
        return;
    }
    if (velocityPass)
    {
        weightRates(m.cornerWeights, em.coupleRateVelocity, &rt->rateVelocity);
        mp->meshCoupleRateVelocities = rt->rateVelocity.data();
        mp->meshCoupleRateVelocityCount = rt->rateVelocity.size();
        mp->meshCoupleRateVelocityVersion = version;
    }
    else
    {
        weightRates(m.cornerWeights, em.coupleRateTemperature, &rt->rateTemperature);
        weightRates(m.cornerWeights, em.coupleRateFuel, &rt->rateFuel);
        weightRates(m.cornerWeights, em.coupleRateBurn, &rt->rateBurn);
        weightRates(m.cornerWeights, em.coupleRateSmoke, &rt->rateSmoke);
        mp->meshCoupleRateTemperatures = rt->rateTemperature.data();
        mp->meshCoupleRateTemperatureCount = rt->rateTemperature.size();
        mp->meshCoupleRateTemperatureVersion = version;
        mp->meshCoupleRateFuels = rt->rateFuel.data();
        mp->meshCoupleRateFuelCount = rt->rateFuel.size();
        mp->meshCoupleRateFuelVersion = version;
        mp->meshCoupleRateBurns = rt->rateBurn.data();
        mp->meshCoupleRateBurnCount = rt->rateBurn.size();
        mp->meshCoupleRateBurnVersion = version;
        mp->meshCoupleRateSmokes = rt->rateSmoke.data();
        mp->meshCoupleRateSmokeCount = rt->rateSmoke.size();
        mp->meshCoupleRateSmokeVersion = version;
    }
}

// A mesh obstacle: like the box ones, it replaces the gas inside it with
// nothing moving at the surface's own velocity, once before the pressure
// solve (so the solve steers the gas around it) and once after. A closed
// mesh is solid down through its inside; an open one (a plane) is a wall
// centred on its surface. Either way at least two velocity cells thick.
static void fillMeshObstacle(NvFlowEmitterMeshParams* mp, const Obstacle& ob, const ObstacleFrame& fr,
    const MeshFrame& m, float s, float cellSize, bool postPressure, NvFlowUint64 luid, NvFlowUint64 version)
{
    *mp = NvFlowEmitterMeshParams_default;
    mp->luid = luid;
    mp->enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    mp->layer = 0;
    mp->numSubSteps = 1u;
    mp->velocityIsWorldSpace = NV_FLOW_TRUE;
    const float cell = cellSize * s;
    const float thickness = -ob.bandMin * s;  // 0 = automatic
    float lo, hi;
    if (m.innerDepth <= 0.f)  // open mesh
    {
        hi = 0.5f * fmaxf(thickness, 4.f * cell);
        lo = -hi;
    }
    else
    {
        hi = ob.bandMax * s;
        lo = thickness > 0.f ? -thickness : -fminf(m.innerDepth, 32.f * cell);
        lo = fminf(lo, hi - 4.f * cell);
    }
    mp->minDistance = lo;
    mp->maxDistance = hi;
    mp->allocateMask = NV_FLOW_FALSE;  // only act where gas already is
    mp->orientationLeftHanded = m.mirrored ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    mp->applyPostPressure = postPressure ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    mp->velocity = NvFlowFloat3{0.f, 0.f, 0.f};
    mp->divergence = 0.f;
    mp->temperature = 0.f;
    mp->fuel = 0.f;
    mp->burn = 0.f;
    mp->smoke = 0.f;
    const float hard = 1.0e5f;  // replaces the value outright each step
    mp->coupleRateVelocity = hard;
    mp->coupleRateDivergence = 0.f;
    mp->coupleRateTemperature = hard;
    mp->coupleRateFuel = hard;
    mp->coupleRateBurn = hard;
    mp->coupleRateSmoke = hard;
    // Flow only reads the arrays, the const_casts do not write through
    mp->meshPositions = const_cast<NvFlowFloat3*>(m.positions.data());
    mp->meshPositionCount = m.positions.size();
    mp->meshPositionVersion = version;
    mp->meshFaceVertexIndices = const_cast<int*>(m.corners.data());
    mp->meshFaceVertexIndexCount = m.corners.size();
    mp->meshFaceVertexIndexVersion = version;
    mp->meshFaceVertexCounts = const_cast<int*>(m.faceSizes.data());
    mp->meshFaceVertexCountCount = m.faceSizes.size();
    mp->meshFaceVertexCountVersion = version;
    mp->meshVelocities = const_cast<NvFlowFloat3*>(m.velocities.data());
    mp->meshVelocityCount = m.velocities.size();
    mp->meshVelocityVersion = version;
}

// Flow multiplies row vectors (p * M, translation in the last row): the
// transpose of Blender's row-major column-vector matrix, scaled to Flow units.
static NvFlowFloat4x4 flowMatrix(const float* m, float s)
{
    return NvFlowFloat4x4{
        m[0] * s, m[4] * s, m[8] * s, 0.f,
        m[1] * s, m[5] * s, m[9] * s, 0.f,
        m[2] * s, m[6] * s, m[10] * s, 0.f,
        m[3] * s, m[7] * s, m[11] * s, 1.f};
}

// A force field: a texture emitter over the field's box that only touches
// velocity (and, for a source/sink, divergence), with a target and a coupling
// rate per cell. Where it does not reach, the rate is 0. It never allocates
// blocks of its own.
static void fillFieldTexture(NvFlowEmitterTextureParams* tp, GridFrame* g, float s, NvFlowUint64 luid,
    NvFlowUint64 version)
{
    *tp = NvFlowEmitterTextureParams_default;
    tp->luid = luid;
    tp->enabled = g->enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    tp->layer = 0;
    tp->localToWorld = flowMatrix(g->matrix, s);
    tp->localToWorldVelocity = tp->localToWorld;
    tp->velocityIsWorldSpace = NV_FLOW_TRUE;
    tp->position = NvFlowFloat3{0.f, 0.f, 0.f};
    tp->halfSize = NvFlowFloat3{g->halfSize[0], g->halfSize[1], g->halfSize[2]};
    tp->allocationScale = 0.f;
    tp->velocity = NvFlowFloat3{0.f, 0.f, 0.f};
    tp->divergence = 0.f;
    tp->temperature = 0.f;
    tp->fuel = 0.f;
    tp->burn = 0.f;
    tp->smoke = 0.f;
    tp->coupleRateVelocity = 0.f;  // per cell below
    tp->coupleRateDivergence = 0.f;
    tp->coupleRateTemperature = 0.f;
    tp->coupleRateFuel = 0.f;
    tp->coupleRateBurn = 0.f;
    tp->coupleRateSmoke = 0.f;
    tp->textureWidth = g->resolution;
    tp->textureHeight = g->resolution;
    tp->textureDepth = g->resolution;
    tp->textureFirstElement = 0u;
    tp->textureIsColumnMajor = NV_FLOW_FALSE;
    tp->textureVelocities = g->velocities.data();
    tp->textureVelocityCount = g->velocities.size();
    tp->textureVelocityVersion = version;
    tp->textureCoupleRateVelocities = g->rates.data();
    tp->textureCoupleRateVelocityCount = g->rates.size();
    tp->textureCoupleRateVelocityVersion = version;
    if (!g->divergences.empty())
    {
        tp->textureDivergences = g->divergences.data();
        tp->textureDivergenceCount = g->divergences.size();
        tp->textureDivergenceVersion = version;
        tp->textureCoupleRateDivergences = g->divergenceRates.data();
        tp->textureCoupleRateDivergenceCount = g->divergenceRates.size();
        tp->textureCoupleRateDivergenceVersion = version;
    }
    tp->applyPostPressure = NV_FLOW_FALSE;
}

static void fillPointEmitter(NvFlowEmitterPointParams* pp, const Emitter& em, const EmitterFrame& fr,
    PointFrame* pts, NvFlowUint64 luid, NvFlowUint64 version)
{
    *pp = NvFlowEmitterPointParams_default;
    pp->luid = luid;
    pp->enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    pp->layer = 0;
    pp->numSubSteps = 1u;
    pp->velocityIsWorldSpace = NV_FLOW_TRUE;
    pp->allocateMask = NV_FLOW_TRUE;
    pp->velocity = NvFlowFloat3{0.f, 0.f, 0.f};  // per point below
    pp->divergence = 0.f;
    pp->temperature = fr.temperature;
    pp->fuel = fr.fuel;
    pp->burn = fr.burn;
    pp->smoke = fr.smoke;
    pp->coupleRateVelocity = em.coupleRateVelocity;
    pp->coupleRateDivergence = 0.f;
    pp->coupleRateTemperature = em.coupleRateTemperature;
    pp->coupleRateFuel = em.coupleRateFuel;
    pp->coupleRateBurn = em.coupleRateBurn;
    pp->coupleRateSmoke = em.coupleRateSmoke;
    pp->pointPositions = pts->positions.data();
    pp->pointPositionCount = pts->positions.size();
    pp->pointPositionVersion = version;
    pp->pointVelocities = pts->velocities.data();
    pp->pointVelocityCount = pts->velocities.size();
    pp->pointVelocityVersion = version;
}

// Mirrors Flow's TimeStepper (Grid.cpp) so the leftover time can be saved with
// the state: a resumed bake then takes its steps at the same moments.
struct StepMirror
{
    float timeError = 0.f;

    void update(float dt, float stepsPerSecond, unsigned maxSteps, bool active)
    {
        // with no active blocks Flow votes 1 step per second, at most 1 step
        const float fixedDt = 1.f / (active ? stepsPerSecond : 1.f);
        const float maxTimeError = 4.f / (active ? stepsPerSecond : 1.f);
        const int limit = active ? (int)maxSteps : 1;
        timeError += dt;
        int numSteps = (int)floorf(timeError / fixedDt);
        if (numSteps < 0) numSteps = 0;
        if (numSteps > limit) numSteps = limit;
        timeError -= fixedDt * (float)numSteps;
        if (timeError > maxTimeError) timeError = maxTimeError;
    }
};

// Restores a saved state: one NanoVDB emitter pass sets smoke, temperature,
// fuel and burn and the velocity before the pressure solve, a second sets the
// velocity again after it, so the step reproduces the saved frame.
static void fillRestoreEmitter(NvFlowEmitterNanoVdbParams* p, const SimState& state, bool postPressure,
    NvFlowUint64 luid, NvFlowUint64 version)
{
    *p = NvFlowEmitterNanoVdbParams_default;
    p->luid = luid;
    p->enabled = NV_FLOW_TRUE;
    p->layer = 0;
    p->allocationScale = 1.f;
    p->allocateActiveLeaves = NV_FLOW_TRUE;
    p->velocityIsWorldSpace = NV_FLOW_TRUE;
    p->applyPostPressure = postPressure ? NV_FLOW_TRUE : NV_FLOW_FALSE;
    p->minDistance = -NV_FLOW_INFINITY;
    p->maxDistance = NV_FLOW_INFINITY;
    const float hard = 1.0e5f;
    p->coupleRateVelocity = hard;
    p->coupleRateDivergence = 0.f;
    p->coupleRateTemperature = postPressure ? 0.f : hard;
    p->coupleRateFuel = postPressure ? 0.f : hard;
    p->coupleRateBurn = postPressure ? 0.f : hard;
    p->coupleRateSmoke = postPressure ? 0.f : hard;
    p->temperature = 0.f;
    p->fuel = 0.f;
    p->burn = 0.f;
    p->smoke = 0.f;

    auto bind = [&](const char* name, NvFlowUint** data, NvFlowUint64* count, NvFlowUint64* ver)
    {
        const StateChannel* ch = state.find(name);
        if (ch && !ch->words.empty())
        {
            *data = (NvFlowUint*)ch->words.data();
            *count = ch->words.size();
            *ver = version;
        }
    };
    bind("velocity", &p->nanoVdbVelocities, &p->nanoVdbVelocityCount, &p->nanoVdbVelocityVersion);
    if (!postPressure)
    {
        bind("smoke", &p->nanoVdbSmokes, &p->nanoVdbSmokeCount, &p->nanoVdbSmokeVersion);
        bind("temperature", &p->nanoVdbTemperatures, &p->nanoVdbTemperatureCount, &p->nanoVdbTemperatureVersion);
        bind("fuel", &p->nanoVdbFuels, &p->nanoVdbFuelCount, &p->nanoVdbFuelVersion);
        bind("burn", &p->nanoVdbBurns, &p->nanoVdbBurnCount, &p->nanoVdbBurnVersion);
    }
}

static int bake(const Scene& scene)
{
    const float s = scene.scale;

    SimState resume;
    const bool resuming = !scene.resumeState.empty();
    if (resuming)
    {
        std::string stateErr;
        if (!readState(scene.resumeState, &resume, &stateErr))
        {
            printf("ERROR %s\n", stateErr.c_str());
            return 1;
        }
        if (resume.frame != scene.frameStart)
        {
            printf("ERROR resume state is for frame %d, the scene starts at frame %d\n", resume.frame, scene.frameStart);
            return 1;
        }
    }

    // open the geometry files first: a missing one should fail before the GPU starts
    std::vector<EmitterRuntime> emitterRt(scene.emitters.size());
    size_t meshEmitterCount = 0u, pointEmitterCount = 0u;
    for (size_t e = 0u; e < scene.emitters.size(); e++)
    {
        const Emitter& em = scene.emitters[e];
        if (em.source == eSourceSphere)
        {
            continue;
        }
        std::string geoErr;
        if (!emitterRt[e].reader.open(em.geometryFile, &geoErr))
        {
            printf("ERROR %s\n", geoErr.c_str());
            return 1;
        }
        (em.source == eSourceMesh ? meshEmitterCount : pointEmitterCount)++;
    }
    struct ObstacleRuntime
    {
        GeometryReader reader;
        MeshFrame mesh;
    };
    std::vector<ObstacleRuntime> obstacleRt(scene.obstacles.size());
    size_t meshObstacleCount = 0u;
    for (size_t o = 0u; o < scene.obstacles.size(); o++)
    {
        if (!scene.obstacles[o].meshShape)
        {
            continue;
        }
        std::string geoErr;
        if (!obstacleRt[o].reader.open(scene.obstacles[o].geometryFile, &geoErr))
        {
            printf("ERROR %s\n", geoErr.c_str());
            return 1;
        }
        meshObstacleCount++;
    }
    struct FieldRuntime
    {
        GeometryReader reader;
        GridFrame grid;
    };
    std::vector<FieldRuntime> fieldRt(scene.fields.size());
    for (size_t i = 0u; i < scene.fields.size(); i++)
    {
        std::string geoErr;
        if (!fieldRt[i].reader.open(scene.fields[i].geometryFile, &geoErr))
        {
            printf("ERROR %s\n", geoErr.c_str());
            return 1;
        }
    }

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

    // Flow's combustion switch also gates heat buoyancy, cooling and the reset
    // of the divergence channel (emitters' expansion would otherwise pile up).
    // So it stays on, and "no combustion" means nothing reaches ignition:
    // temperatures are clamped to [-1, 1].
    simParams.advection.combustionEnabled = NV_FLOW_TRUE;
    simParams.advection.ignitionTemp = scene.combustion ? scene.ignitionTemp : 2.f;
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
    // the velocity is always read back: the saved state needs it
    simParams.nanoVdbExport.velocityEnabled = NV_FLOW_TRUE;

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

    std::vector<NvFlowEmitterMeshParams> meshes(2u * (meshEmitterCount + meshObstacleCount),
        NvFlowEmitterMeshParams_default);
    std::vector<NvFlowEmitterMeshParams*> meshPtrs(meshes.size());
    std::vector<NvFlowEmitterPointParams> points(pointEmitterCount, NvFlowEmitterPointParams_default);
    std::vector<NvFlowEmitterPointParams*> pointPtrs(points.size());
    std::vector<NvFlowEmitterTextureParams> textures(scene.fields.size(), NvFlowEmitterTextureParams_default);
    std::vector<NvFlowEmitterTextureParams*> texturePtrs(textures.size());
    NvFlowEmitterNanoVdbParams restores[2];
    NvFlowEmitterNanoVdbParams* restorePtrs[2] = {&restores[0], &restores[1]};
    StepMirror stepper;
    double simTime = 0.0;
    std::string geoErr;

    NvFlowGridParams* paramSrc = inst.loader.gridParamsInterface.mapGridParamsNamed(inst.paramSrcNamed);
    NvFlowGridParams* gridParams = inst.loader.gridParamsInterface.mapGridParamsNamed(inst.gridParamsNamed);

    // frame_start is the frame the state was saved at: it is restored, not written
    const int outputFrames = resuming ? frameCount - 1 : frameCount;
    printf("START frames=%d emitters=%zu (mesh %zu, particles %zu) obstacles=%zu fields=%zu cell=%g\n",
        outputFrames, scene.emitters.size(), meshEmitterCount, pointEmitterCount, scene.obstacles.size(),
        scene.fields.size(), scene.cellSize);
    fflush(stdout);

    int result = 0;
    NvFlowUint64 version = 1u;
    for (int frameIdx = 0; frameIdx < frameCount && !g_cancel; frameIdx++)
    {
        const int frame = scene.frameStart + frameIdx;
        version++;

        // update emitters from this frame's samples
        uint64_t activeEmitters = 0u, activeMeshes = 0u, activePoints = 0u;
        bool geoFailed = false;
        for (size_t e = 0u; e < scene.emitters.size(); e++)
        {
            const Emitter& em = scene.emitters[e];
            if (em.frames.empty())
            {
                continue;
            }
            const EmitterFrame& fr = em.frames[(size_t)frameIdx < em.frames.size() ? (size_t)frameIdx : em.frames.size() - 1u];
            EmitterRuntime& rt = emitterRt[e];
            if (em.source == eSourceMesh)
            {
                if (!rt.reader.readMesh(&rt.mesh, s, &geoErr))
                {
                    geoFailed = true;
                    break;
                }
                if (!rt.mesh.positions.empty() && !rt.mesh.faceSizes.empty())
                {
                    for (int pass = 0; pass < 2; pass++)
                    {
                        fillMeshEmitter(&meshes[activeMeshes], em, fr, &rt, s, scene.cellSize, pass == 1,
                            200000u + 2u * e + (NvFlowUint64)pass, version);
                        meshPtrs[activeMeshes] = &meshes[activeMeshes];
                        activeMeshes++;
                    }
                }
                continue;
            }
            if (em.source == eSourcePoints)
            {
                if (!rt.reader.readPoints(&rt.points, s, &geoErr))
                {
                    geoFailed = true;
                    break;
                }
                if (!rt.points.positions.empty())
                {
                    fillPointEmitter(&points[activePoints], em, fr, &rt.points, 300000u + e, version);
                    pointPtrs[activePoints] = &points[activePoints];
                    activePoints++;
                }
                continue;
            }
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
            if (ob.meshShape)
            {
                ObstacleRuntime& rt = obstacleRt[o];
                if (!rt.reader.readMesh(&rt.mesh, s, &geoErr))
                {
                    geoFailed = true;
                    break;
                }
                if (rt.mesh.positions.empty() || rt.mesh.faceSizes.empty())
                {
                    continue;
                }
                for (int pass = 0; pass < 2; pass++)
                {
                    fillMeshObstacle(&meshes[activeMeshes], ob, fr, rt.mesh, s, scene.cellSize, pass == 1,
                        400000u + 2u * o + (NvFlowUint64)pass, version);
                    meshPtrs[activeMeshes] = &meshes[activeMeshes];
                    activeMeshes++;
                }
                continue;
            }
            for (int pass = 0; pass < 2; pass++)
            {
                NvFlowEmitterBoxParams& bp = boxes[activeBoxes];
                bp = NvFlowEmitterBoxParams_default;
                bp.luid = 100000u + 2u * o + (NvFlowUint64)pass;
                bp.enabled = fr.enabled ? NV_FLOW_TRUE : NV_FLOW_FALSE;
                bp.layer = 0;
                bp.localToWorld = flowMatrix(fr.matrix, s);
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

        uint64_t activeTextures = 0u;
        for (size_t i = 0u; i < scene.fields.size() && !geoFailed; i++)
        {
            FieldRuntime& rt = fieldRt[i];
            if (!rt.reader.readGrid(&rt.grid, s, &geoErr))
            {
                geoFailed = true;
                break;
            }
            if (rt.grid.enabled)
            {
                fillFieldTexture(&textures[activeTextures], &rt.grid, s, 500000u + i, version);
                texturePtrs[activeTextures] = &textures[activeTextures];
                activeTextures++;
            }
        }

        if (geoFailed)
        {
            printf("ERROR %s\n", geoErr.c_str());
            result = 5;
            break;
        }

        // Restoring: only the saved state acts, for exactly one step, with
        // Flow's leftover time carried over (this frame's geometry was still
        // read above, to keep the streams in step).
        const bool restoring = resuming && frameIdx == 0;
        uint64_t activeRestores = 0u;
        float frameDt = dt;
        if (restoring)
        {
            activeEmitters = activeBoxes = activeMeshes = activePoints = activeTextures = 0u;
            fillRestoreEmitter(&restores[0], resume, false, 600000u, version);
            fillRestoreEmitter(&restores[1], resume, true, 600001u, version);
            activeRestores = 2u;
            const float fixedDt = 1.f / scene.stepsPerSecond;
            frameDt = fixedDt + resume.timeError;
            if (floorf(frameDt / fixedDt) < 1.f)
            {
                frameDt = fixedDt * 1.0001f;
            }
        }

        NvFlowGridSimulateLayerParams* pSim = &simParams;
        NvFlowGridOffscreenLayerParams* pOffscreen = &offscreenParams;
        NvFlowGridRenderLayerParams* pRender = &renderParams;

        NvFlowDatabaseTypeSnapshot typeSnapshots[] = {
            {version, &NvFlowGridSimulateLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pSim, 1u},
            {version, &NvFlowGridEmitterSphereParams_NvFlowReflectDataType, (NvFlowUint8**)spherePtrs.data(), activeEmitters},
            {version, &NvFlowGridEmitterBoxParams_NvFlowReflectDataType, (NvFlowUint8**)boxPtrs.data(), activeBoxes},
            {version, &NvFlowGridEmitterMeshParams_NvFlowReflectDataType, (NvFlowUint8**)meshPtrs.data(), activeMeshes},
            {version, &NvFlowGridEmitterPointParams_NvFlowReflectDataType, (NvFlowUint8**)pointPtrs.data(), activePoints},
            {version, &NvFlowGridEmitterTextureParams_NvFlowReflectDataType, (NvFlowUint8**)texturePtrs.data(), activeTextures},
            {version, &NvFlowGridEmitterNanoVdbParams_NvFlowReflectDataType, (NvFlowUint8**)restorePtrs, activeRestores},
            {version, &NvFlowGridOffscreenLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pOffscreen, 1u},
            {version, &NvFlowGridRenderLayerParams_NvFlowReflectDataType, (NvFlowUint8**)&pRender, 1u}
        };
        NvFlowDatabaseSnapshot snapshot = {version, typeSnapshots, sizeof(typeSnapshots) / sizeof(typeSnapshots[0])};
        simTime += (double)frameDt;
        const double absoluteSimTime = simTime;
        NvFlowGridParamsDescSnapshot descSnapshot = {snapshot, absoluteSimTime, frameDt, NV_FLOW_FALSE, nullptr, 0u};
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

        const bool active = inst.loader.gridInterface.getActiveBlockCount(inst.grid) > 0u;
        if (restoring)
        {
            // Flow is left with exactly the saved leftover time
            stepper.timeError = resume.timeError;
            printf("RESUMED %d blocks=%u\n", frame, inst.loader.gridInterface.getActiveBlockCount(inst.grid));
            fflush(stdout);
            continue;
        }
        stepper.update(dt, scene.stepsPerSecond, simParams.maxStepsPerSimulate, active);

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
        if (!scene.stateFile.empty())
        {
            std::vector<StateSource> state;
            state.push_back({"smoke", readback ? readback->smokeNanoVdbReadback : nullptr, readback ? readback->smokeNanoVdbReadbackSize : 0u});
            state.push_back({"temperature", readback ? readback->temperatureNanoVdbReadback : nullptr, readback ? readback->temperatureNanoVdbReadbackSize : 0u});
            state.push_back({"fuel", readback ? readback->fuelNanoVdbReadback : nullptr, readback ? readback->fuelNanoVdbReadbackSize : 0u});
            state.push_back({"burn", readback ? readback->burnNanoVdbReadback : nullptr, readback ? readback->burnNanoVdbReadbackSize : 0u});
            state.push_back({"velocity", readback ? readback->velocityNanoVdbReadback : nullptr, readback ? readback->velocityNanoVdbReadbackSize : 0u});
            if (!writeState(scene.stateFile, frame, stepper.timeError, scene.cellSize, scene.scale, state))
            {
                result = 4;
                break;
            }
        }

        NvFlowDeviceMemoryStats mem = {};
        inst.loader.deviceInterface.getMemoryStats(inst.device, &mem);
        printf("FRAME %d %d leaves=%llu blocks=%u vram_mb=%llu\n",
            frame, outputFrames, (unsigned long long)totalLeaves,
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
