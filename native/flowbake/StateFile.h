// StateFile.h - the solver state saved after every frame so a bake can be
// resumed: the raw NanoVDB grids Flow reads back (smoke, temperature, fuel,
// burn and velocity, in Flow units) plus the time stepper's leftover time.
// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <string>
#include <vector>

static const uint32_t kStateMagic = 0x54535246u; // "FRST"
static const uint32_t kStateVersion = 1u;

// Layout (little endian):
//   uint32 magic, uint32 version, int32 frame, float timeError,
//   float cellSize, float scale, uint32 channelCount
//   per channel: char name[16], uint64 byteCount, uint8 data[byteCount]
// byteCount is a multiple of 4; an empty channel has byteCount 0.

struct StateChannel
{
    std::string name;
    std::vector<uint32_t> words;
};

struct SimState
{
    int frame = 0;
    float timeError = 0.f;
    float cellSize = 0.f;
    float scale = 0.f;
    std::vector<StateChannel> channels;

    const StateChannel* find(const char* name) const
    {
        for (const StateChannel& ch : channels)
        {
            if (ch.name == name)
            {
                return &ch;
            }
        }
        return nullptr;
    }
};

struct StateSource
{
    const char* name;
    const uint8_t* data;
    uint64_t size;  // bytes
};

static bool writeState(const std::string& path, int frame, float timeError, float cellSize, float scale,
    const std::vector<StateSource>& channels)
{
    std::string tmpPath = path + ".tmp";
    FILE* f = fopen(tmpPath.c_str(), "wb");
    if (!f)
    {
        printf("ERROR cannot write %s\n", tmpPath.c_str());
        return false;
    }
    uint32_t count = (uint32_t)channels.size();
    bool ok = fwrite(&kStateMagic, 4, 1, f) == 1;
    ok = ok && fwrite(&kStateVersion, 4, 1, f) == 1;
    ok = ok && fwrite(&frame, 4, 1, f) == 1;
    ok = ok && fwrite(&timeError, 4, 1, f) == 1;
    ok = ok && fwrite(&cellSize, 4, 1, f) == 1;
    ok = ok && fwrite(&scale, 4, 1, f) == 1;
    ok = ok && fwrite(&count, 4, 1, f) == 1;
    for (const StateSource& ch : channels)
    {
        char name[16] = {};
        strncpy(name, ch.name, sizeof(name) - 1);
        uint64_t size = ch.data ? (ch.size & ~(uint64_t)3u) : 0u;
        ok = ok && fwrite(name, 1, 16, f) == 16;
        ok = ok && fwrite(&size, 8, 1, f) == 1;
        if (size > 0u)
        {
            ok = ok && fwrite(ch.data, 1, (size_t)size, f) == (size_t)size;
        }
    }
    ok = (fclose(f) == 0) && ok;
    if (!ok)
    {
        printf("ERROR failed writing %s (disk full?)\n", tmpPath.c_str());
        remove(tmpPath.c_str());
        return false;
    }
    remove(path.c_str());
    if (rename(tmpPath.c_str(), path.c_str()) != 0)
    {
        printf("ERROR cannot rename %s\n", tmpPath.c_str());
        return false;
    }
    return true;
}

static bool readState(const std::string& path, SimState* state, std::string* err)
{
    FILE* f = fopen(path.c_str(), "rb");
    if (!f)
    {
        *err = "cannot open resume state " + path;
        return false;
    }
    uint32_t magic = 0u, version = 0u, count = 0u;
    bool ok = fread(&magic, 4, 1, f) == 1 && fread(&version, 4, 1, f) == 1 &&
        fread(&state->frame, 4, 1, f) == 1 && fread(&state->timeError, 4, 1, f) == 1 &&
        fread(&state->cellSize, 4, 1, f) == 1 && fread(&state->scale, 4, 1, f) == 1 &&
        fread(&count, 4, 1, f) == 1;
    if (!ok || magic != kStateMagic || version != kStateVersion || count > 64u)
    {
        fclose(f);
        *err = "resume state " + path + " is not a flowbake state file";
        return false;
    }
    state->channels.resize(count);
    for (uint32_t i = 0u; i < count && ok; i++)
    {
        char name[17] = {};
        uint64_t size = 0u;
        ok = fread(name, 1, 16, f) == 16 && fread(&size, 8, 1, f) == 1 && (size & 3u) == 0u &&
            size < ((uint64_t)1u << 36);
        if (!ok)
        {
            break;
        }
        state->channels[i].name = name;
        state->channels[i].words.resize((size_t)(size / 4u));
        if (size > 0u)
        {
            ok = fread(state->channels[i].words.data(), 1, (size_t)size, f) == (size_t)size;
        }
    }
    fclose(f);
    if (!ok)
    {
        *err = "resume state " + path + " is truncated";
        return false;
    }
    return true;
}
