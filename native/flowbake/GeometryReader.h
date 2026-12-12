// Reads the per-frame geometry files written by the Blender add-on
// (addon/flow_smoke/geometry.py): meshes, particle points and force-field
// grids, one record per baked frame, little endian, Blender units.
// Positions and velocities are converted to Flow units on read.
// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <stdio.h>
#include <stdint.h>
#include <string.h>

#include <string>
#include <vector>

#include "NvFlowTypes.h"

struct MeshFrame
{
    std::vector<NvFlowFloat3> positions;   // world, Flow units
    std::vector<NvFlowFloat3> velocities;  // world, Flow units / s
    std::vector<int> faceSizes;
    std::vector<int> corners;              // vertex index per face corner
    std::vector<float> cornerWeights;      // empty = all 1
    bool mirrored = false;                 // negative scale: inside and outside swap
    float innerDepth = 0.f;                // Flow units, 0 = open mesh
    float divergence = 0.f;                // 1/s
};

struct PointFrame
{
    std::vector<NvFlowFloat3> positions;
    std::vector<NvFlowFloat3> velocities;
};

struct GridFrame
{
    uint32_t resolution = 0u;
    bool enabled = false;
    float matrix[16] = {};                 // row-major object->world, Blender units
    float halfSize[3] = {};                // Blender units
    std::vector<NvFlowFloat3> velocities;  // Flow units / s, x fastest
    std::vector<float> rates;
    std::vector<float> divergences;        // empty, or per cell (Flow's per-cell units)
    std::vector<float> divergenceRates;    // built on read: hard where a divergence is set
};

class GeometryReader
{
public:
    GeometryReader() = default;
    GeometryReader(const GeometryReader&) = delete;
    GeometryReader& operator=(const GeometryReader&) = delete;
    ~GeometryReader() { close(); }

    bool open(const std::string& path, std::string* err)
    {
        close();
        m_path = path;
        m_file = fopen(path.c_str(), "rb");
        if (!m_file)
        {
            *err = "cannot open geometry file " + path;
            return false;
        }
        return true;
    }

    void close()
    {
        if (m_file)
        {
            fclose(m_file);
            m_file = nullptr;
        }
    }

    bool readMesh(MeshFrame* out, float scale, std::string* err)
    {
        uint32_t head[4];
        float extra[2];
        if (!readMagic("FMSH", err) || !readRaw(head, sizeof(head), err) || !readRaw(extra, sizeof(extra), err))
        {
            return false;
        }
        out->innerDepth = extra[0] * scale;
        out->divergence = extra[1];
        const uint32_t vertexCount = head[0], faceCount = head[1], cornerCount = head[2], flags = head[3];
        out->positions.resize(vertexCount);
        out->velocities.resize(vertexCount);
        out->faceSizes.resize(faceCount);
        out->corners.resize(cornerCount);
        out->cornerWeights.resize((flags & 1u) ? cornerCount : 0u);
        out->mirrored = (flags & 2u) != 0u;
        if (!readRaw(out->positions.data(), vertexCount * sizeof(NvFlowFloat3), err) ||
            !readRaw(out->velocities.data(), vertexCount * sizeof(NvFlowFloat3), err) ||
            !readRaw(out->faceSizes.data(), faceCount * sizeof(int), err) ||
            !readRaw(out->corners.data(), cornerCount * sizeof(int), err) ||
            !readRaw(out->cornerWeights.data(), out->cornerWeights.size() * sizeof(float), err))
        {
            return false;
        }
        for (uint32_t i = 0u; i < cornerCount; i++)
        {
            if (out->corners[i] < 0 || (uint32_t)out->corners[i] >= vertexCount)
            {
                *err = m_path + ": corner index out of range";
                return false;
            }
        }
        uint64_t sum = 0u;
        for (int n : out->faceSizes)
        {
            sum += (uint64_t)(n > 0 ? n : 0);
        }
        if (sum != cornerCount)
        {
            *err = m_path + ": face sizes do not add up to the corner count";
            return false;
        }
        scaleVectors(&out->positions, scale);
        scaleVectors(&out->velocities, scale);
        return true;
    }

    bool readPoints(PointFrame* out, float scale, std::string* err)
    {
        uint32_t count = 0u;
        if (!readMagic("FPNT", err) || !readRaw(&count, sizeof(count), err))
        {
            return false;
        }
        out->positions.resize(count);
        out->velocities.resize(count);
        if (!readRaw(out->positions.data(), count * sizeof(NvFlowFloat3), err) ||
            !readRaw(out->velocities.data(), count * sizeof(NvFlowFloat3), err))
        {
            return false;
        }
        scaleVectors(&out->positions, scale);
        scaleVectors(&out->velocities, scale);
        return true;
    }

    bool readGrid(GridFrame* out, float scale, std::string* err)
    {
        uint32_t head[2];
        if (!readMagic("FGRD", err) || !readRaw(head, sizeof(head), err))
        {
            return false;
        }
        out->resolution = head[0];
        out->enabled = (head[1] & 1u) != 0u;
        const bool hasDivergence = (head[1] & 2u) != 0u;
        if (out->resolution == 0u || out->resolution > 512u)
        {
            *err = m_path + ": bad grid resolution";
            return false;
        }
        const size_t cells = (size_t)out->resolution * out->resolution * out->resolution;
        out->velocities.resize(cells);
        out->rates.resize(cells);
        out->divergences.resize(hasDivergence ? cells : 0u);
        if (!readRaw(out->matrix, sizeof(out->matrix), err) ||
            !readRaw(out->halfSize, sizeof(out->halfSize), err) ||
            !readRaw(out->velocities.data(), cells * sizeof(NvFlowFloat3), err) ||
            !readRaw(out->rates.data(), cells * sizeof(float), err) ||
            !readRaw(out->divergences.data(), out->divergences.size() * sizeof(float), err))
        {
            return false;
        }
        // Advection resets the divergence channel every step, so it is
        // replaced outright where set. The arrays are half floats on the GPU:
        // 1e4 is in range and still far past a full replacement per step.
        out->divergenceRates.resize(out->divergences.size());
        for (size_t i = 0u; i < out->divergences.size(); i++)
        {
            out->divergenceRates[i] = out->divergences[i] != 0.f ? 1.0e4f : 0.f;
        }
        scaleVectors(&out->velocities, scale);
        return true;
    }

private:
    bool readRaw(void* dst, size_t bytes, std::string* err)
    {
        if (bytes == 0u)
        {
            return true;
        }
        if (!m_file || fread(dst, 1, bytes, m_file) != bytes)
        {
            *err = m_path + ": unexpected end of file (fewer frames than the scene?)";
            return false;
        }
        return true;
    }

    bool readMagic(const char* magic, std::string* err)
    {
        char got[4];
        if (!readRaw(got, 4u, err))
        {
            return false;
        }
        if (memcmp(got, magic, 4u) != 0)
        {
            *err = m_path + ": expected a " + magic + " record";
            return false;
        }
        return true;
    }

    static void scaleVectors(std::vector<NvFlowFloat3>* v, float s)
    {
        for (NvFlowFloat3& p : *v)
        {
            p.x *= s;
            p.y *= s;
            p.z *= s;
        }
    }

    FILE* m_file = nullptr;
    std::string m_path;
};
