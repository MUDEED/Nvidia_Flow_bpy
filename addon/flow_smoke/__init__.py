# SPDX-License-Identifier: GPL-3.0-or-later
"""Flow GPU Smoke: bakes smoke and fire with the open-source NVIDIA Flow
sparse GPU solver (via the bundled flowbake.exe) and plays the result back as
a VDB volume sequence.

Unofficial project, not affiliated with or endorsed by NVIDIA.
"""

from . import properties, bake, ui

_modules = (properties, bake, ui)


def register():
    for m in _modules:
        m.register()


def unregister():
    for m in reversed(_modules):
        m.unregister()
