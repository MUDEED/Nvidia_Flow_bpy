# Builds NVIDIA Flow + flowbake and packages the Blender extension zip.
#
# Requirements: Windows 10/11 x64, Visual Studio 2022 (Desktop development
# with C++), Git, CMake (bundled with VS is fine), internet access (Flow's
# build downloads its tools from NVIDIA's packman server).
#
# usage (from the repo root, in "Developer PowerShell for VS 2022" or plain PowerShell):
#   powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
#
# Output: dist\flow_smoke-<version>-windows-x64.zip  -> Blender: Edit > Preferences >
#         Get Extensions > (v menu) Install from Disk...
param(
    # NVIDIA-Omniverse/PhysX commit with Flow 2.2 that this add-on was written against
    [string]$FlowRef = "f87feb8a733d81fe168e427656bdcc11be104187",
    [string]$Work = "",
    [switch]$SkipFlowBuild
)

$ErrorActionPreference = "Stop"
$Repo = Resolve-Path (Join-Path $PSScriptRoot "..")
if (-not $Work) { $Work = Join-Path $Repo "_deps" }
New-Item -ItemType Directory -Force -Path $Work | Out-Null

function Invoke-Checked([scriptblock]$Block, [string]$What) {
    & $Block
    if ($LASTEXITCODE -ne 0) { throw "$What failed with exit code $LASTEXITCODE" }
}

# ---------------------------------------------------------------- Flow source
$PhysX = Join-Path $Work "physx"
$Flow = Join-Path $PhysX "flow"
if (-not (Test-Path (Join-Path $Flow "build.bat"))) {
    Write-Host "== Fetching NVIDIA Flow source ($FlowRef)"
    if (Test-Path $PhysX) { Remove-Item -Recurse -Force $PhysX }
    Invoke-Checked { git clone --filter=blob:none --no-checkout https://github.com/NVIDIA-Omniverse/PhysX.git $PhysX } "git clone"
    Invoke-Checked { git -C $PhysX sparse-checkout set flow } "sparse-checkout"
    Invoke-Checked { git -C $PhysX checkout $FlowRef } "git checkout"
}

# Newer MSVC (14.4x) emits C4756 "overflow in constant arithmetic" for Flow's
# use of INFINITY, and Flow builds with warnings-as-errors. Silence just that
# warning; the Flow source itself is not modified.
$Premake = Join-Path $Flow "premake5.lua"
$PremakeText = Get-Content -Raw $Premake
if ($PremakeText -notmatch '"4756"') {
    $Patched = $PremakeText.Replace('disablewarnings { "4550" }', 'disablewarnings { "4550", "4756" }')
    if ($Patched -eq $PremakeText) { throw "premake5.lua layout changed, cannot add /wd4756" }
    Set-Content -NoNewline -Path $Premake -Value $Patched
    Write-Host "== Patched premake5.lua: disabled MSVC warning C4756"
}

# ----------------------------------------------------------------- Flow build
$FlowBin = Join-Path $Flow "_build\windows-x86_64\release"
if (-not $SkipFlowBuild -or -not (Test-Path (Join-Path $FlowBin "nvflowext.dll"))) {
    Write-Host "== Building NVIDIA Flow (debug + release, this takes a while)"
    Push-Location $Flow
    # full path: cmd won't find build.bat in the current folder when
    # NoDefaultCurrentDirectoryInExePath is set
    $FlowBuildBat = Join-Path $Flow "build.bat"
    try { Invoke-Checked { cmd /c "`"$FlowBuildBat`"" } "Flow build.bat" } finally { Pop-Location }
}
foreach ($dll in "nvflow.dll", "nvflowext.dll") {
    if (-not (Test-Path (Join-Path $FlowBin $dll))) { throw "Flow build did not produce $dll in $FlowBin" }
}

# ------------------------------------------------------------ flowbake build
Write-Host "== Building flowbake"
$BuildDir = Join-Path $Repo "_build\flowbake"
Invoke-Checked { cmake -S (Join-Path $Repo "native") -B $BuildDir -G "Visual Studio 17 2022" -A x64 "-DFLOW_SDK_DIR=$Flow" } "cmake configure"
Invoke-Checked { cmake --build $BuildDir --config Release } "cmake build"
$Exe = Join-Path $BuildDir "Release\flowbake.exe"

# --------------------------------------------------------------- package zip
Write-Host "== Packaging"
# scripts\make_zip.py writes dist\flow_smoke-<version>-windows-x64.zip
$Python = Get-Command python -ErrorAction SilentlyContinue
if (-not $Python) { $Python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $Python) { throw "Python 3 is needed to package the zip (scripts\make_zip.py)" }
Invoke-Checked { & $Python.Source (Join-Path $Repo "scripts\make_zip.py") --exe $Exe --flow-bin $FlowBin } "make_zip.py"
