<#
.SYNOPSIS
Bakes a full-GPU gVisor node AMI with the sandbox images already resident.

.DESCRIPTION
A cold GPU node spends about six minutes pulling and unpacking the ~9.6 GB CUDA
sandbox image, which dominates the time a Spot evacuation is unavailable. This
builds an AMI with that image already in containerd's k8s.io namespace, plus the
pinned gVisor runtime, the patched containerd and the containerd configuration.

The NVIDIA driver is left to the GPU Operator, which pins the ABI nvproxy
supports; nodes from this AMI keep nvidia.com/gpu.deploy.driver=true.

Blocks of a baked image are faulted in from the snapshot on first read, so raise
the node's gp3 throughput as well or the lazy load simply replaces the pull.
#>
param(
    [Parameter(Mandatory = $true)][string]$SubnetId,
    [Parameter(Mandatory = $true)][string]$SecurityGroupId,
    [Parameter(Mandatory = $true)][string]$InstanceProfileName,
    [Parameter(Mandatory = $true)][string]$BaseAmiId,
    [Parameter(Mandatory = $true)][string]$GvisorBundleS3Uri,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$GvisorBundleSha256,
    [Parameter(Mandatory = $true)][string]$ContainerdVersion,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ContainerdSha256,
    [Parameter(Mandatory = $true)][string]$GpuDriverVersion,
    [string[]]$PreloadImages = @(),
    [string]$PatchedContainerdS3Uri = '',
    [ValidatePattern('^([0-9a-f]{64})?$')][string]$PatchedContainerdSha256 = '',
    [string]$NvproxyCapabilities = 'utility,compute',
    [string]$Region = 'us-east-1',
    # The bake installs binaries and pulls images; it builds no kernel modules
    # and never touches a GPU, so it does not need GPU capacity. A CPU builder
    # is cheaper and avoids InsufficientInstanceCapacity, which g6 hits often.
    # The AMI is a root-filesystem snapshot and is not instance-type specific.
    [string]$InstanceType = 'c6i.2xlarge',
    [string]$RootDeviceName = '/dev/sda1',
    [ValidateRange(60, 400)][int]$RootVolumeGiB = 120
)

$ErrorActionPreference = 'Stop'

function Assert-AwsSucceeded([string]$Operation) {
    if ($LASTEXITCODE -ne 0) { throw "AWS CLI operation failed: $Operation" }
}

function Wait-InstanceState([string]$InstanceId, [string]$ExpectedState, [int]$TimeoutSeconds = 3600) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $state = aws ec2 describe-instances --region $Region --instance-ids $InstanceId `
            --query 'Reservations[0].Instances[0].State.Name' --output text
        Assert-AwsSucceeded 'describe builder instance'
        if ($state -eq $ExpectedState) { return }
        if ($ExpectedState -ne 'terminated' -and $state -eq 'terminated') {
            throw "Builder entered unexpected state $state"
        }
        Start-Sleep -Seconds 15
    } while ((Get-Date) -lt $deadline)
    throw "Timed out waiting for builder $InstanceId to enter $ExpectedState"
}

function Wait-ImageAvailable([string]$ImageId, [int]$TimeoutSeconds = 3600) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $state = aws ec2 describe-images --region $Region --image-ids $ImageId `
            --query 'Images[0].State' --output text
        Assert-AwsSucceeded 'describe baked AMI'
        if ($state -eq 'available') { return }
        if ($state -eq 'failed') { throw "AMI $ImageId entered state failed" }
        Start-Sleep -Seconds 20
    } while ((Get-Date) -lt $deadline)
    throw "Timed out waiting for AMI $ImageId"
}

if (($PatchedContainerdS3Uri -ne '') -ne ($PatchedContainerdSha256 -ne '')) {
    throw 'PatchedContainerdS3Uri and PatchedContainerdSha256 must be supplied together'
}
foreach ($image in $PreloadImages) {
    if ($image -notmatch '^\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$') {
        throw "PreloadImages must contain digest-pinned private ECR references: $image"
    }
}

$templatePath = Join-Path $PSScriptRoot 'gpu-node-ami-bake.sh.tmpl'
$userData = [IO.File]::ReadAllText($templatePath)

# The bake keeps the verified release build on any failure, exactly as the node
# user data does, so a bad object cannot produce an AMI that will not boot.
$patched = if ($PatchedContainerdS3Uri -ne '') {
@"
if aws s3 cp "$PatchedContainerdS3Uri" /tmp/containerd-patched \
  && echo "$PatchedContainerdSha256  /tmp/containerd-patched" | sha256sum -c - \
  && chmod 0755 /tmp/containerd-patched \
  && /tmp/containerd-patched --version | grep -F -- " v$ContainerdVersion "; then
  install -o root -g root -m 0755 /tmp/containerd-patched /usr/local/bin/containerd
  touch /etc/containerd/.runsc-nodiff-installed
else
  echo "patched containerd rejected; keeping the verified release build" >&2
  exit 1
fi
rm -f /tmp/containerd-patched
"@
} else { ':' }

$preload = if ($PreloadImages.Count -gt 0) {
    $lines = @('ECR_PASSWORD="$(aws ecr get-login-password --region ' + $Region + ')"')
    foreach ($image in $PreloadImages) {
        $lines += "ctr -n k8s.io images pull --user `"AWS:`$ECR_PASSWORD`" '$image'"
    }
    $lines += 'unset ECR_PASSWORD'
    $lines += 'ctr -n k8s.io images ls -q | sed -n "1,20p"'
    $lines -join "`n"
} else { ':' }

$replacements = @{
    '__GVISOR_BUNDLE_S3_URI__' = $GvisorBundleS3Uri
    '__GVISOR_BUNDLE_SHA256__' = $GvisorBundleSha256
    '__CONTAINERD_VERSION__'   = $ContainerdVersion
    '__CONTAINERD_SHA256__'    = $ContainerdSha256
    '__GPU_DRIVER_VERSION__'   = $GpuDriverVersion
    '__NVPROXY_CAPABILITIES__' = $NvproxyCapabilities
    '__PATCHED_CONTAINERD__'   = $patched
    '__PRELOAD_IMAGES__'       = $preload
}
foreach ($entry in $replacements.GetEnumerator()) {
    $userData = $userData.Replace($entry.Key, $entry.Value)
}
if ($userData -match '__[A-Z_]+__') {
    throw "Unsubstituted placeholder remains: $($Matches[0])"
}

$userDataPath = [IO.Path]::GetTempFileName()
[IO.File]::WriteAllText($userDataPath, $userData, [Text.UTF8Encoding]::new($false))
$name = 'gvisor-gpu-node-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
try {
    $instanceId = aws ec2 run-instances --region $Region --image-id $BaseAmiId --instance-type $InstanceType `
        --subnet-id $SubnetId --security-group-ids $SecurityGroupId `
        --iam-instance-profile "Name=$InstanceProfileName" --user-data "file://$userDataPath" `
        --block-device-mappings "DeviceName=$RootDeviceName,Ebs={VolumeSize=$RootVolumeGiB,VolumeType=gp3,Throughput=750,Iops=6000,Encrypted=true,DeleteOnTermination=true}" `
        --instance-initiated-shutdown-behavior stop `
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$name},{Key=Purpose,Value=gvisor-gpu-ami-build}]" `
        --query 'Instances[0].InstanceId' --output text
    Assert-AwsSucceeded 'launch builder instance'
} finally {
    Remove-Item -LiteralPath $userDataPath -Force
}
if (-not $instanceId -or $instanceId -eq 'None') { throw 'EC2 did not return a builder instance ID' }
Write-Output "Builder instance: $instanceId"

try {
    Wait-InstanceState $instanceId 'running' 600
    Write-Output 'Builder running; baking (gVisor, containerd, sandbox images)...'
    Wait-InstanceState $instanceId 'stopped' 3600
    $amiId = aws ec2 create-image --region $Region --instance-id $instanceId --name $name `
        --description "gVisor full-GPU node: containerd $ContainerdVersion, gVisor $($GvisorBundleSha256.Substring(0,12)), $($PreloadImages.Count) preloaded image(s)" `
        --tag-specifications "ResourceType=image,Tags=[{Key=Name,Value=$name},{Key=Purpose,Value=gvisor-gpu-node}]" `
        --query ImageId --output text
    Assert-AwsSucceeded 'create GPU node AMI'
    Wait-ImageAvailable $amiId
    Write-Output "AMI_ID=$amiId"
} finally {
    aws ec2 terminate-instances --region $Region --instance-ids $instanceId --output json | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Could not terminate builder instance $instanceId; remove it manually"
    }
}
