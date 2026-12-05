// FbkWriter.h - converts NanoVDB grids read back from NVIDIA Flow into the
// simple ".fbk" leaf format consumed by the Blender addon.
// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <string>
#include <vector>

#ifndef PNANOVDB_C
#define PNANOVDB_C
#endif
#include "nanovdb/PNanoVDB.h"

static const uint32_t kFbkMagic = 0x4B424C46u; // "FLBK"
static const uint32_t kFbkVersion = 1u;

// ------------------------------------------------------- NanoVDB -> .fbk ----

struct Channel
{
    const char* name;
    const uint8_t* data;
    uint64_t size;
};

// Copies the leaves of one NanoVDB grid (float or vec3f) into the output file.
// Layout per channel:
//   char name[16]
//   uint32 components (1 or 3), uint32 leafCount
//   double map[12]  (3x3 index->world matrix row-major, then translation; Blender units)
//   int32 origins[leafCount][3]
//   float values[leafCount][512][components]   (index n = x*64 + y*8 + z)
static bool writeChannel(FILE* f, const Channel& ch, double scale, uint64_t* pLeafCount)
{
    const double invScaleD = 1.0 / scale;
    const float invScale = (float)invScaleD;
    char name[16] = {};
    strncpy(name, ch.name, sizeof(name) - 1);

    uint32_t components = 0u;
    uint32_t leafCount = 0u;
    double map[12] = {1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0};
    std::vector<int32_t> origins;
    std::vector<float> values;

    if (ch.data && ch.size >= PNANOVDB_GRID_SIZE + PNANOVDB_TREE_SIZE)
    {
        pnanovdb_buf_t buf = pnanovdb_make_buf((uint32_t*)ch.data, ch.size / 4u);
        pnanovdb_grid_handle_t grid = {pnanovdb_address_null()};
        pnanovdb_grid_type_t gridType = pnanovdb_grid_get_grid_type(buf, grid);
        if (gridType == PNANOVDB_GRID_TYPE_FLOAT || gridType == PNANOVDB_GRID_TYPE_VEC3F)
        {
            components = gridType == PNANOVDB_GRID_TYPE_VEC3F ? 3u : 1u;

            pnanovdb_map_handle_t mapHandle = pnanovdb_grid_get_map(buf, grid);
            for (uint32_t i = 0u; i < 9u; i++)
            {
                map[i] = pnanovdb_map_get_matd(buf, mapHandle, i) * invScaleD;
            }
            for (uint32_t i = 0u; i < 3u; i++)
            {
                map[9u + i] = pnanovdb_map_get_vecd(buf, mapHandle, i) * invScaleD;
            }

            pnanovdb_tree_handle_t tree = pnanovdb_grid_get_tree(buf, grid);
            leafCount = pnanovdb_tree_get_node_count_leaf(buf, tree);
            uint64_t leafOffset = pnanovdb_tree_get_node_offset_leaf(buf, tree);
            uint32_t leafSize = PNANOVDB_GRID_TYPE_GET(gridType, leaf_size);

            if (leafCount > 0u && tree.address.byte_offset + leafOffset + (uint64_t)leafCount * leafSize > ch.size)
            {
                printf("WARN channel %s: leaf table exceeds readback size, skipping\n", ch.name);
                leafCount = 0u;
            }

            origins.resize((size_t)leafCount * 3u);
            values.resize((size_t)leafCount * 512u * components);
            float* dst = values.data();
            for (uint32_t leafIdx = 0u; leafIdx < leafCount; leafIdx++)
            {
                pnanovdb_leaf_handle_t leaf;
                leaf.address = pnanovdb_address_offset64(tree.address, leafOffset + (uint64_t)leafIdx * leafSize);
                pnanovdb_coord_t bboxMin = pnanovdb_leaf_get_bbox_min(buf, leaf);
                origins[leafIdx * 3u + 0u] = bboxMin.x & ~7;
                origins[leafIdx * 3u + 1u] = bboxMin.y & ~7;
                origins[leafIdx * 3u + 2u] = bboxMin.z & ~7;
                for (uint32_t n = 0u; n < 512u; n++)
                {
                    pnanovdb_address_t addr = pnanovdb_leaf_get_table_address(gridType, buf, leaf, n);
                    if (components == 1u)
                    {
                        *dst++ = pnanovdb_read_float(buf, addr);
                    }
                    else
                    {
                        pnanovdb_vec3_t v = pnanovdb_read_vec3(buf, addr);
                        // velocities are in Flow units / s, convert to Blender units / s
                        *dst++ = v.x * invScale;
                        *dst++ = v.y * invScale;
                        *dst++ = v.z * invScale;
                    }
                }
            }
        }
        else
        {
            printf("WARN channel %s: unsupported NanoVDB grid type %u\n", ch.name, (unsigned)gridType);
        }
    }

    if (components == 0u)
    {
        components = 1u;
        leafCount = 0u;
    }

    bool ok = true;
    ok = ok && fwrite(name, 1, 16, f) == 16;
    ok = ok && fwrite(&components, 4, 1, f) == 1;
    ok = ok && fwrite(&leafCount, 4, 1, f) == 1;
    ok = ok && fwrite(map, 8, 12, f) == 12;
    if (leafCount > 0u)
    {
        ok = ok && fwrite(origins.data(), 4, origins.size(), f) == origins.size();
        ok = ok && fwrite(values.data(), 4, values.size(), f) == values.size();
    }
    *pLeafCount = leafCount;
    return ok;
}

static bool writeFrame(const std::string& path, int frame, const std::vector<Channel>& channels, double scale, uint64_t* pTotalLeaves)
{
    std::string tmpPath = path + ".tmp";
    FILE* f = fopen(tmpPath.c_str(), "wb");
    if (!f)
    {
        printf("ERROR cannot write %s\n", tmpPath.c_str());
        return false;
    }
    uint32_t header[4] = {kFbkMagic, kFbkVersion, (uint32_t)frame, (uint32_t)channels.size()};
    bool ok = fwrite(header, 4, 4, f) == 4;
    uint64_t total = 0u;
    for (const Channel& ch : channels)
    {
        uint64_t leaves = 0u;
        ok = ok && writeChannel(f, ch, scale, &leaves);
        total += leaves;
    }
    ok = (fclose(f) == 0) && ok;
    if (!ok)
    {
        printf("ERROR failed writing %s (disk full?)\n", tmpPath.c_str());
        remove(tmpPath.c_str());
        return false;
    }
    // atomic-ish publish so the addon never reads a half written file
    remove(path.c_str());
    if (rename(tmpPath.c_str(), path.c_str()) != 0)
    {
        printf("ERROR cannot rename %s\n", tmpPath.c_str());
        return false;
    }
    *pTotalLeaves = total;
    return true;
}

