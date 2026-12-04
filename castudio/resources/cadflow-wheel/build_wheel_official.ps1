# 在已加载 MSVC 的终端中构建 Windows wheel；外部 SDK 由环境变量指定。
param(
    [string]$BuildRoot = $(if ($env:CADFLOW_BUILD_ROOT) { $env:CADFLOW_BUILD_ROOT } else { Join-Path $PSScriptRoot '.build' }),
    [string]$Python = $(if ($env:CAD_PYTHON) { $env:CAD_PYTHON } else { 'python' })
)
$ErrorActionPreference = 'Stop'
$BuildRoot = [System.IO.Path]::GetFullPath($BuildRoot)
$Source = Join-Path $BuildRoot 'official/src'
if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
    throw "CadFlow source directory does not exist: $Source"
}
if (-not $env:CADFLOW_OCCT_LIB_DIR) {
    throw 'Set CADFLOW_OCCT_LIB_DIR to the OCCT SDK library directory.'
}
$OcctSource = (Join-Path $Source 'third_party/occt').Replace('\', '/')
$PreviousCmakeArgs = $env:CMAKE_ARGS
$PreviousGenerator = $env:CMAKE_GENERATOR
try {
    $env:CMAKE_GENERATOR = 'Ninja'
    $env:CMAKE_ARGS = "$PreviousCmakeArgs `"-DCADFLOW_OCCT_SOURCE=$OcctSource`"".Trim()
    Push-Location -LiteralPath $Source
    try {
        & $Python -m pip wheel . --no-deps --no-build-isolation -w (Join-Path $BuildRoot 'dist/wheel')
        if ($LASTEXITCODE -ne 0) { throw "CadFlow wheel build failed: $LASTEXITCODE" }
    } finally {
        Pop-Location
    }
} finally {
    $env:CMAKE_ARGS = $PreviousCmakeArgs
    $env:CMAKE_GENERATOR = $PreviousGenerator
}
