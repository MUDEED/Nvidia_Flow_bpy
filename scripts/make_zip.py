# SPDX-License-Identifier: GPL-3.0-or-later
"""Packages the add-on as a Blender extension zip ("Install from Disk").

Takes the Python add-on from addon/flow_smoke, the built flowbake executable and
NVIDIA Flow's libraries, and writes one zip with blender_manifest.toml at its root.
Needs only Python 3 (no Blender). Run it after building flowbake:

    python scripts/make_zip.py
    python scripts/make_zip.py --out addon/flow_smoke.zip
    python scripts/make_zip.py --no-bin        # Python files only

Output by default: dist/flow_smoke-<version>-windows-x64.zip
"""
import argparse
import os
import re
import sys
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDON = os.path.join(REPO, "addon", "flow_smoke")
WINDOWS = sys.platform == "win32"
EXE_NAME = "flowbake.exe" if WINDOWS else "flowbake"
FLOW_LIBS = ("nvflow.dll", "nvflowext.dll") if WINDOWS else ("libnvflow.so", "libnvflowext.so")
PLATFORM = "windows-x64" if WINDOWS else "linux-x64"
FLOW_BUILD = os.path.join(REPO, "_deps", "physx", "flow", "_build",
                          "windows-x86_64" if WINDOWS else "linux-x86_64", "release")
SKIP_DIRS = {"__pycache__", "bin", ".git"}
SKIP_EXT = (".pyc", ".zip")


def manifest_version():
    with open(os.path.join(ADDON, "blender_manifest.toml"), encoding="utf-8") as f:
        m = re.search(r'^version\s*=\s*"([^"]+)"', f.read(), re.M)
    if not m:
        sys.exit("no version in blender_manifest.toml")
    return m.group(1)


def default_exe():
    for path in (os.path.join(REPO, "_build", "flowbake", "Release", EXE_NAME),
                 os.path.join(REPO, "_build", "flowbake", EXE_NAME),
                 os.path.join(REPO, "_build", EXE_NAME)):
        if os.path.isfile(path):
            return path
    return None


def find_flow_libs(exe, flow_bin):
    for folder in [flow_bin, os.path.dirname(exe), FLOW_BUILD]:
        if folder and all(os.path.isfile(os.path.join(folder, n)) for n in FLOW_LIBS):
            return folder
    return None


def newest_source_mtime():
    newest = 0.0
    for root, _, files in os.walk(os.path.join(REPO, "native", "flowbake")):
        for name in files:
            newest = max(newest, os.path.getmtime(os.path.join(root, name)))
    return newest


def addon_files():
    for root, dirs, files in os.walk(ADDON):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in sorted(files):
            if not name.endswith(SKIP_EXT):
                path = os.path.join(root, name)
                yield path, os.path.relpath(path, ADDON).replace(os.sep, "/")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--exe", help="flowbake executable (default: the one in _build)")
    ap.add_argument("--flow-bin", help="folder with %s (default: next to the exe, then Flow's build)"
                    % " and ".join(FLOW_LIBS))
    ap.add_argument("--out", help="zip to write (default: dist/flow_smoke-<version>-%s.zip)" % PLATFORM)
    ap.add_argument("--no-bin", action="store_true",
                    help="leave out flowbake and Flow's libraries (set their path in the add-on preferences)")
    args = ap.parse_args()

    version = manifest_version()
    out = os.path.abspath(args.out or os.path.join(REPO, "dist", "flow_smoke-%s-%s.zip" % (version, PLATFORM)))
    entries = list(addon_files())

    if not args.no_bin:
        exe = os.path.abspath(args.exe) if args.exe else default_exe()
        if not exe or not os.path.isfile(exe):
            sys.exit("flowbake not found%s. Build it first (scripts/build_windows.ps1), pass --exe, "
                     "or use --no-bin" % (" at " + exe if exe else ""))
        if os.path.getmtime(exe) < newest_source_mtime():
            print("WARNING: %s is older than native/flowbake sources: rebuild it first" % exe)
        lib_dir = find_flow_libs(exe, args.flow_bin)
        if not lib_dir:
            sys.exit("%s not found (looked next to flowbake and in %s): pass --flow-bin"
                     % (" / ".join(FLOW_LIBS), FLOW_BUILD))
        entries.append((exe, "bin/" + EXE_NAME))
        entries += [(os.path.join(lib_dir, n), "bin/" + n) for n in FLOW_LIBS]
        physx_license = os.path.join(REPO, "_deps", "physx", "LICENSE.md")
        if os.path.isfile(physx_license):
            entries.append((physx_license, "bin/NVIDIA_PhysX_LICENSE.md"))
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        path = os.path.join(REPO, name)
        if os.path.isfile(path):
            entries.append((path, name))

    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for src, arc in entries:
            z.write(src, arc)
    os.replace(tmp, out)

    print("Flow GPU Smoke %s -> %s (%.1f MB)" % (version, out, os.path.getsize(out) / 1e6))
    for src, arc in entries:
        print("  %-32s %s" % (arc, os.path.relpath(src, REPO) if src.startswith(REPO) else src))
    print("Install: Blender > Edit > Preferences > Get Extensions > (v menu) > Install from Disk...")


if __name__ == "__main__":
    main()
