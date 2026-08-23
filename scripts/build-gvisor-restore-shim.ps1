[CmdletBinding()]
param(
    [string]$Release = "20260817.0",
    [string]$UpstreamCommit = "7a438259cb425e4c973ca789a5175eb7812c828b",
    [string]$OutputDirectory = "dist/gvisor-restore-shim"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$patchPath = Join-Path $repoRoot "patches/gvisor-20260817-kubernetes-restore.patch"
$outputPath = Join-Path $repoRoot $OutputDirectory
$binary = Join-Path $outputPath "containerd-shim-runsc-v1"
$workPath = Join-Path ([IO.Path]::GetTempPath()) ("gvisor-restore-" + [guid]::NewGuid().ToString("N"))

New-Item -ItemType Directory -Path $workPath | Out-Null
New-Item -ItemType Directory -Force -Path $outputPath | Out-Null
if (Test-Path -LiteralPath $binary) {
    Remove-Item -LiteralPath $binary -Force
}
git -c core.autocrlf=false clone --filter=blob:none --branch "release-$Release" https://github.com/google/gvisor.git $workPath
if ($LASTEXITCODE -ne 0) {
    throw "gVisor clone failed with exit code $LASTEXITCODE"
}
git -C $workPath apply --unidiff-zero --check $patchPath
if ($LASTEXITCODE -ne 0) {
    throw "gVisor patch validation failed with exit code $LASTEXITCODE"
}
git -C $workPath apply --unidiff-zero $patchPath
if ($LASTEXITCODE -ne 0) {
    throw "gVisor patch application failed with exit code $LASTEXITCODE"
}
git -C $workPath diff --check
if ($LASTEXITCODE -ne 0) {
    throw "gVisor patched tree validation failed with exit code $LASTEXITCODE"
}

docker run --rm `
    --user 0:0 `
    --entrypoint bash `
    -v gvisor-restore-bazel-cache:/root/.cache/bazel `
    -v "${workPath}:/workspace" `
    -v "${outputPath}:/output" `
    -w /workspace `
    us-central1-docker.pkg.dev/gvisor-presubmit/gvisor-presubmit-images/default_x86_64:142db8837b915139 `
    -lc "bazel test //pkg/shim/v1/runsc:runsc_test && bazel build //shim:containerd-shim-runsc-v1 && cp -L bazel-bin/shim/containerd-shim-runsc-v1_/containerd-shim-runsc-v1 /output/"
if ($LASTEXITCODE -ne 0) {
    throw "gVisor test/build container failed with exit code $LASTEXITCODE"
}

if (-not (Test-Path -LiteralPath $binary)) {
    throw "gVisor build did not produce $binary"
}
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $binary).Hash.ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $outputPath "containerd-shim-runsc-v1.sha256") -Value "$hash  containerd-shim-runsc-v1"
Write-Output "Binary: $binary"
Write-Output "SHA256: $hash"
Write-Output "Source release: $Release"
Write-Output "Upstream restore commit: $UpstreamCommit"
