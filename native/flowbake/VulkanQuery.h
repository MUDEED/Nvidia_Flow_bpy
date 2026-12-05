// VulkanQuery.h - lists Vulkan GPUs in the same order NVIDIA Flow numbers them
// (vkEnumeratePhysicalDevices order) and checks the Vulkan loader exists before
// Flow tries to use it (Flow does not handle a missing vulkan-1.dll).
// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#include <stdint.h>
#include <string>
#include <vector>

#ifndef VK_NO_PROTOTYPES
#define VK_NO_PROTOTYPES
#endif
#include "vulkan_core.h"

#if defined(_WIN32)
#include <Windows.h>
static void* vkqLoad() { return (void*)LoadLibraryA("vulkan-1.dll"); }
static void* vkqSym(void* m, const char* n) { return (void*)GetProcAddress((HMODULE)m, n); }
static void vkqFree(void* m) { FreeLibrary((HMODULE)m); }
#else
#include <dlfcn.h>
static void* vkqLoad() { void* m = dlopen("libvulkan.so.1", RTLD_NOW); return m ? m : dlopen("libvulkan.so", RTLD_NOW); }
static void* vkqSym(void* m, const char* n) { return dlsym(m, n); }
static void vkqFree(void* m) { dlclose(m); }
#endif

struct VulkanGpu
{
    std::string name;
    uint32_t vendorId;
    uint32_t type; // VkPhysicalDeviceType
    uint64_t deviceLocalBytes;
};

static const char* vulkanGpuTypeName(uint32_t type)
{
    switch (type)
    {
    case VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU: return "discrete";
    case VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU: return "integrated";
    case VK_PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU: return "virtual";
    case VK_PHYSICAL_DEVICE_TYPE_CPU: return "cpu";
    default: return "other";
    }
}

// Returns false (with *err set) if no usable Vulkan loader/driver exists.
static bool queryVulkanGpus(std::vector<VulkanGpu>* gpus, std::string* err)
{
    gpus->clear();
    void* module = vkqLoad();
    if (!module)
    {
        *err = "Vulkan loader (vulkan-1.dll) not found - install/update the NVIDIA graphics driver";
        return false;
    }
    PFN_vkGetInstanceProcAddr getProc = (PFN_vkGetInstanceProcAddr)vkqSym(module, "vkGetInstanceProcAddr");
    PFN_vkCreateInstance createInstance = getProc ? (PFN_vkCreateInstance)getProc(nullptr, "vkCreateInstance") : nullptr;
    if (!createInstance)
    {
        *err = "Vulkan loader is broken (vkCreateInstance missing)";
        vkqFree(module);
        return false;
    }
    VkApplicationInfo app = {};
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "flowbake";
    app.apiVersion = VK_API_VERSION_1_1;
    VkInstanceCreateInfo ci = {};
    ci.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    ci.pApplicationInfo = &app;
    VkInstance instance = VK_NULL_HANDLE;
    if (createInstance(&ci, nullptr, &instance) != VK_SUCCESS)
    {
        *err = "could not create a Vulkan instance - update the graphics driver";
        vkqFree(module);
        return false;
    }
    PFN_vkEnumeratePhysicalDevices enumDevices = (PFN_vkEnumeratePhysicalDevices)getProc(instance, "vkEnumeratePhysicalDevices");
    PFN_vkGetPhysicalDeviceProperties getProps = (PFN_vkGetPhysicalDeviceProperties)getProc(instance, "vkGetPhysicalDeviceProperties");
    PFN_vkGetPhysicalDeviceMemoryProperties getMem = (PFN_vkGetPhysicalDeviceMemoryProperties)getProc(instance, "vkGetPhysicalDeviceMemoryProperties");
    PFN_vkDestroyInstance destroyInstance = (PFN_vkDestroyInstance)getProc(instance, "vkDestroyInstance");
    uint32_t count = 0u;
    if (enumDevices && getProps && getMem)
    {
        enumDevices(instance, &count, nullptr);
        std::vector<VkPhysicalDevice> devices(count);
        if (count)
        {
            enumDevices(instance, &count, devices.data());
        }
        for (uint32_t i = 0u; i < count; i++)
        {
            VkPhysicalDeviceProperties props = {};
            getProps(devices[i], &props);
            VkPhysicalDeviceMemoryProperties mem = {};
            getMem(devices[i], &mem);
            uint64_t local = 0u;
            for (uint32_t h = 0u; h < mem.memoryHeapCount; h++)
            {
                if (mem.memoryHeaps[h].flags & VK_MEMORY_HEAP_DEVICE_LOCAL_BIT)
                {
                    local += mem.memoryHeaps[h].size;
                }
            }
            gpus->push_back({props.deviceName, props.vendorID, (uint32_t)props.deviceType, local});
        }
    }
    if (destroyInstance)
    {
        destroyInstance(instance, nullptr);
    }
    vkqFree(module);
    if (gpus->empty())
    {
        *err = "no Vulkan GPU found";
        return false;
    }
    return true;
}

// Auto selection: prefer a discrete NVIDIA GPU, then any discrete GPU, then 0.
static int pickVulkanGpu(const std::vector<VulkanGpu>& gpus)
{
    for (size_t i = 0u; i < gpus.size(); i++)
        if (gpus[i].type == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU && gpus[i].vendorId == 0x10DEu) return (int)i;
    for (size_t i = 0u; i < gpus.size(); i++)
        if (gpus[i].type == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU) return (int)i;
    return 0;
}
