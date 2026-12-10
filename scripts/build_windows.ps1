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
$Stage = Join-Path $Repo "_build\package\flow_smoke"
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
Copy-Item -Recurse (Join-Path $Repo "addon\flow_smoke") $Stage
Get-ChildItem -Recurse -Directory -Filter "__pycache__" $Stage | Remove-Item -Recurse -Force
$Bin = Join-Path $Stage "bin"
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
Copy-Item $Exe $Bin
Copy-Item (Join-Path $FlowBin "nvflow.dll") $Bin
Copy-Item (Join-Path $FlowBin "nvflowext.dll") $Bin
Copy-Item (Join-Path $PhysX "LICENSE.md") (Join-Path $Bin "NVIDIA_PhysX_LICENSE.md")
Copy-Item (Join-Path $Repo "LICENSE") (Join-Path $Stage "LICENSE")
Copy-Item (Join-Path $Repo "THIRD_PARTY_NOTICES.md") (Join-Path $Stage "THIRD_PARTY_NOTICES.md")

$Version = (Select-String -Path (Join-Path $Stage "blender_manifest.toml") -Pattern '^version = "(.+)"').Matches[0].Groups[1].Value
$Dist = Join-Path $Repo "dist"
New-Item -ItemType Directory -Force -Path $Dist | Out-Null
$Zip = Join-Path $Dist "flow_smoke-$Version-windows-x64.zip"
if (Test-Path $Zip) { Remove-Item -Force $Zip }
# manifest must sit at the root of the zip for "Install from Disk". Written
# with .NET directly: Windows PowerShell's Compress-Archive stores entry names
# with backslashes, which the zip format does not allow.
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$Archive = [System.IO.Compression.ZipFile]::Open($Zip, [System.IO.Compression.ZipArchiveMode]::Create)
try {
    foreach ($File in Get-ChildItem -Recurse -File $Stage) {
        $Entry = $File.FullName.Substring($Stage.Length + 1).Replace("\", "/")
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($Archive, $File.FullName, $Entry,
            [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
} finally { $Archive.Dispose() }
Write-Host "== Done: $Zip"
