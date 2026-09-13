[CmdletBinding()]
param(
    [string]$Release = "20260817.0",
    [string]$UpstreamCommit = "50e1502a95d36ad2faf2c7ef33b8bf21fe975293",
    [string]$OutputDirectory = "dist/gvisor-restore-shim"
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$patchPath = Join-Path $repoRoot "patches/gvisor-20260817-kubernetes-restore.patch"
$outputPath = Join-Path $repoRoot $OutputDirectory
$binary = Join-Path $outputPath "containerd-shim-runsc-v1"
$runscBinary = Join-Path $outputPath "runsc"
$bundle = Join-Path $outputPath "gvisor.tar.bz2"
$workPath = Join-Path ([IO.Path]::GetTempPath()) ("gvisor-restore-" + [guid]::NewGuid().ToString("N"))

New-Item -ItemType Directory -Path $workPath | Out-Null
New-Item -ItemType Directory -Force -Path $outputPath | Out-Null
if (Test-Path -LiteralPath $binary) {
    Remove-Item -LiteralPath $binary -Force
}
if (Test-Path -LiteralPath $runscBinary) {
    Remove-Item -LiteralPath $runscBinary -Force
}
if (Test-Path -LiteralPath $bundle) {
    Remove-Item -LiteralPath $bundle -Force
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
    -lc "bazel test //pkg/shim/v1/runsc:runsc_test && bazel test //runsc/container:container_test --test_filter='Test(SpecValidation|CheckpointRestoreExecKilled|CheckpointRestoreExecPreserved|CheckpointRestoreDetachedExecChildPreserved)' && bazel build //debian:gvisor-release-tar && cp -L bazel-bin/debian/gvisor.tar.bz2 /output/ && tar -xjf /output/gvisor.tar.bz2 -C /output runsc containerd-shim-runsc-v1"
if ($LASTEXITCODE -ne 0) {
    throw "gVisor test/build container failed with exit code $LASTEXITCODE"
}

if (-not (Test-Path -LiteralPath $binary)) {
    throw "gVisor build did not produce $binary"
}
if (-not (Test-Path -LiteralPath $runscBinary)) {
    throw "gVisor build did not produce $runscBinary"
}
if (-not (Test-Path -LiteralPath $bundle)) {
    throw "gVisor build did not produce $bundle"
}
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $binary).Hash.ToLowerInvariant()
$runscHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $runscBinary).Hash.ToLowerInvariant()
$bundleHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $bundle).Hash.ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $outputPath "containerd-shim-runsc-v1.sha256") -Value "$hash  containerd-shim-runsc-v1"
Set-Content -LiteralPath (Join-Path $outputPath "runsc.sha256") -Value "$runscHash  runsc"
Set-Content -LiteralPath (Join-Path $outputPath "gvisor.tar.bz2.sha256") -Value "$bundleHash  gvisor.tar.bz2"
Write-Output "Binary: $binary"
Write-Output "SHA256: $hash"
Write-Output "Runsc binary: $runscBinary"
Write-Output "Runsc SHA256: $runscHash"
Write-Output "Release bundle: $bundle"
Write-Output "Release bundle SHA256: $bundleHash"
Write-Output "Source release: $Release"
Write-Output "Upstream restore commit: $UpstreamCommit"
