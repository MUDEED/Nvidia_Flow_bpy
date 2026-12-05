// Builds real NanoVDB grids with the NanoVDB C++ library, runs them through
// FbkWriter.h (which parses them with Flow's PNanoVDB.h, like flowbake does
// with Flow readbacks) and writes a .fbk file for tests/test_fbk.py to check.
//
// usage: test_fbk_writer <out.fbk>
// SPDX-License-Identifier: GPL-3.0-or-later

#include "FbkWriter.h"

#include <nanovdb/NanoVDB.h>
#include <nanovdb/tools/GridBuilder.h>
#include <nanovdb/tools/CreateNanoGrid.h>

#include <cstdio>
#include <cmath>

// Deterministic test pattern shared with tests/test_fbk.py
static float densityAt(int i, int j, int k) { return 0.001f * float((i * 7 + j * 3 + k) & 1023) + 0.5f; }

int main(int argc, char** argv)
{
    if (argc < 2)
    {
        printf("usage: test_fbk_writer <out.fbk>\n");
        return 1;
    }
    const double voxel = 0.5; // Flow units (cm); scale 100 -> 0.005 Blender units

    // float grid: two separate blocks, one at negative coordinates
    nanovdb::tools::build::Grid<float> fgrid(0.0f, "smoke", nanovdb::GridClass::FogVolume);
    fgrid.setTransform(voxel);
    {
        auto acc = fgrid.getAccessor();
        for (int i = 0; i < 12; i++)
            for (int j = 0; j < 9; j++)
                for (int k = 0; k < 5; k++)
                    acc.setValue(nanovdb::Coord(i, j, k), densityAt(i, j, k));
        for (int i = -20; i < -13; i++)
            for (int j = 30; j < 33; j++)
                for (int k = -3; k < 2; k++)
                    acc.setValue(nanovdb::Coord(i, j, k), densityAt(i, j, k));
    }
    auto fhandle = nanovdb::tools::createNanoGrid(fgrid);

    // vec3 grid
    nanovdb::tools::build::Grid<nanovdb::Vec3f> vgrid(nanovdb::Vec3f(0.f), "velocity");
    vgrid.setTransform(voxel);
    {
        auto acc = vgrid.getAccessor();
        for (int i = 0; i < 4; i++)
            acc.setValue(nanovdb::Coord(i, 1, 2), nanovdb::Vec3f(100.f * i, 200.f, -300.f));
    }
    auto vhandle = nanovdb::tools::createNanoGrid(vgrid);

    std::vector<Channel> channels;
    channels.push_back({"density", (const uint8_t*)fhandle.data(), fhandle.bufferSize()});
    channels.push_back({"temperature", nullptr, 0u}); // empty channel
    channels.push_back({"velocity", (const uint8_t*)vhandle.data(), vhandle.bufferSize()});

    uint64_t leaves = 0u;
    if (!writeFrame(argv[1], 7, channels, 100.0, &leaves))
    {
        printf("writeFrame failed\n");
        return 2;
    }
    printf("ok leaves=%llu\n", (unsigned long long)leaves);
    return 0;
}
