param(
  [string]$OutputDirectory = "dist/checkpoint-criu-bundle"
)

$ErrorActionPreference = "Stop"
$output = New-Item -ItemType Directory -Force -Path $OutputDirectory
$resolvedOutput = $output.FullName

$buildScript = @'
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends ca-certificates curl
workdir="$(mktemp -d)"
cd "${workdir}"
curl -fsSLo criu_3.16.1-2_amd64.deb \
  https://archive.ubuntu.com/ubuntu/pool/universe/c/criu/criu_3.16.1-2_amd64.deb
echo "fb2c91af6bdccfca12aaa1b36673082b2bd654ac3a02ef67826f6bcb28c02a5f  criu_3.16.1-2_amd64.deb" | sha256sum -c -
apt-get install -y --download-only --no-install-recommends ./criu_3.16.1-2_amd64.deb
cp /var/cache/apt/archives/*.deb .
packages="$(for deb in ./*.deb; do dpkg-deb -f "${deb}" Package; done)"
for package in criu libbsd0 libnet1 libnftables1 libnl-3-200 libprotobuf-c1 libprotobuf32t64 python3-protobuf; do
  grep -qx "${package}" <<<"${packages}"
done
SOURCE_DATE_EPOCH=0 tar --sort=name --mtime='@0' --owner=0 --group=0 --numeric-owner \
  -czf /out/checkpoint-criu-3.16.1-noble-amd64.tar.gz ./*.deb
'@
$buildScript = $buildScript -replace "`r`n", "`n"
$encodedScript = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($buildScript))
$dockerArgs = @(
  "run",
  "--rm",
  "--mount", "type=bind,source=$resolvedOutput,target=/out",
  "ubuntu@sha256:33ceb71981b602c1a7443a53469e4dba065f7503eab3078a2d7a57a2ab987517",
  "bash", "-c", "echo '$encodedScript' | base64 -d | bash -euo pipefail"
)
& docker $dockerArgs
if ($LASTEXITCODE -ne 0) {
  throw "CRIU bundle build failed with exit code $LASTEXITCODE"
}

$artifact = Join-Path $resolvedOutput "checkpoint-criu-3.16.1-noble-amd64.tar.gz"
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $artifact).Hash.ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $resolvedOutput "checkpoint-criu-3.16.1-noble-amd64.tar.gz.sha256") `
  -Value "$hash  checkpoint-criu-3.16.1-noble-amd64.tar.gz"
Write-Output $hash
