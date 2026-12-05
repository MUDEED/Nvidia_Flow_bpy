# Third-party notices

This project (the Blender add-on and `flowbake`) is licensed under
GPL-3.0-or-later, see `LICENSE`. It is an unofficial project and is not
affiliated with, sponsored or endorsed by NVIDIA. "NVIDIA" and "NVIDIA Flow"
are trademarks of NVIDIA Corporation.

The Windows package also contains, or was built using, the following:

| Component | Use | License |
|-----------|-----|---------|
| NVIDIA Flow SDK 2.2 (`nvflow.dll`, `nvflowext.dll`, headers), from [NVIDIA-Omniverse/PhysX](https://github.com/NVIDIA-Omniverse/PhysX) | GPU solver, shipped as DLLs | BSD-3-Clause, Copyright (c) 2008-2025 NVIDIA Corporation, full text in `bin/NVIDIA_PhysX_LICENSE.md` |
| PNanoVDB.h (part of OpenVDB/NanoVDB, shipped inside the Flow SDK) | Reading Flow's NanoVDB output in `flowbake` | Apache-2.0 / MPL-2.0, Contributors to the OpenVDB Project |
| Vulkan headers (Khronos, shipped inside the Flow SDK) | GPU listing in `flowbake` | Apache-2.0 |
| Slang, DXC, premake (downloaded by Flow's build) | Build time only, not shipped | See the Flow SDK README |

`flowbake.cpp` is based on `StandaloneTest.cpp` from the NVIDIA Flow SDK
(BSD-3-Clause).
