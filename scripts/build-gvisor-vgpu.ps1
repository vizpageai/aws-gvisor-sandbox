[CmdletBinding()]
param(
    [string]$Release = "20260831.0",
    [string]$UpstreamCommit = "fd2f6b2674208086e324c2f739155eb7e1b48ff2",
    [string]$OutputDirectory = "dist/gvisor-vgpu"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$patchPath = Join-Path $repoRoot "patches/gvisor-20260831-nvproxy-vgpu.patch"
$outputPath = Join-Path $repoRoot $OutputDirectory
$runscBinary = Join-Path $outputPath "runsc"
$shimBinary = Join-Path $outputPath "containerd-shim-runsc-v1"
$bundleArchive = Join-Path $outputPath "gvisor.tar.bz2"
$workPath = Join-Path ([IO.Path]::GetTempPath()) ("gvisor-vgpu-" + [guid]::NewGuid().ToString("N"))

New-Item -ItemType Directory -Path $workPath | Out-Null
New-Item -ItemType Directory -Force -Path $outputPath | Out-Null
if (Test-Path -LiteralPath $runscBinary) {
    Remove-Item -LiteralPath $runscBinary -Force
}
if (Test-Path -LiteralPath $shimBinary) {
    Remove-Item -LiteralPath $shimBinary -Force
}
if (Test-Path -LiteralPath $bundleArchive) {
    Remove-Item -LiteralPath $bundleArchive -Force
}

git -c core.autocrlf=false clone --filter=blob:none --branch "release-$Release" https://github.com/google/gvisor.git $workPath
if ($LASTEXITCODE -ne 0) {
    throw "gVisor clone failed with exit code $LASTEXITCODE"
}
$actualCommit = (git -C $workPath rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $actualCommit -ne $UpstreamCommit) {
    throw "gVisor release-$Release resolved to $actualCommit, expected reviewed commit $UpstreamCommit"
}

git -C $workPath apply --check $patchPath
if ($LASTEXITCODE -ne 0) {
    throw "gVisor patch validation failed with exit code $LASTEXITCODE"
}
git -C $workPath apply $patchPath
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
    -v gvisor-vgpu-bazel-cache:/root/.cache/bazel `
    -v "${workPath}:/workspace" `
    -v "${outputPath}:/output" `
    -w /workspace `
    us-central1-docker.pkg.dev/gvisor-presubmit/gvisor-presubmit-images/default_x86_64:142db8837b915139 `
    -lc "bazel test //pkg/sentry/devices/nvproxy:nvproxy_test && bazel build //debian:gvisor-release-tar-bz2 && cp -L bazel-bin/runsc/runsc_/runsc /output/runsc && cp -L bazel-bin/shim/containerd-shim-runsc-v1_/containerd-shim-runsc-v1 /output/containerd-shim-runsc-v1 && cp -L bazel-bin/debian/gvisor.tar.bz2 /output/gvisor.tar.bz2"
if ($LASTEXITCODE -ne 0) {
    throw "gVisor nvproxy test/build container failed with exit code $LASTEXITCODE"
}

if (-not (Test-Path -LiteralPath $runscBinary)) {
    throw "gVisor build did not produce $runscBinary"
}
if (-not (Test-Path -LiteralPath $shimBinary)) {
    throw "gVisor build did not produce $shimBinary"
}
if (-not (Test-Path -LiteralPath $bundleArchive)) {
    throw "gVisor build did not produce $bundleArchive"
}
$runscHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $runscBinary).Hash.ToLowerInvariant()
$shimHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $shimBinary).Hash.ToLowerInvariant()
$bundleHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $bundleArchive).Hash.ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $outputPath "runsc.sha256") -Value "$runscHash  runsc"
Set-Content -LiteralPath (Join-Path $outputPath "containerd-shim-runsc-v1.sha256") -Value "$shimHash  containerd-shim-runsc-v1"
Set-Content -LiteralPath (Join-Path $outputPath "gvisor.tar.bz2.sha256") -Value "$bundleHash  gvisor.tar.bz2"
Write-Output "Runsc binary: $runscBinary"
Write-Output "Runsc SHA256: $runscHash"
Write-Output "Shim binary: $shimBinary"
Write-Output "Shim SHA256: $shimHash"
Write-Output "Release bundle: $bundleArchive"
Write-Output "Release bundle SHA256: $bundleHash"
Write-Output "Source release: $Release"
Write-Output "Reviewed upstream commit: $UpstreamCommit"
