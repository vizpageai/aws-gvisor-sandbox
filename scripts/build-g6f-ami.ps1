param(
    [Parameter(Mandatory = $true)][string]$SubnetId,
    [Parameter(Mandatory = $true)][string]$SecurityGroupId,
    [Parameter(Mandatory = $true)][string]$InstanceProfileName,
    [Parameter(Mandatory = $true)][string]$BaseAmiId,
    [Parameter(Mandatory = $true)][string]$GvisorBundleS3Uri,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$GvisorBundleSha256,
    [Parameter(Mandatory = $true)][string]$ContainerdVersion,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ContainerdSha256,
    [string[]]$PreloadImages = @(),
    [string]$Region = 'us-east-1',
    [string]$InstanceType = 'g6f.large',
    [string]$RootDeviceName = '/dev/sda1',
    [ValidateRange(30, 200)][int]$RootVolumeGiB = 40,
    [string]$GridDriverVersion = '580.159.03',
    [string]$GridDriverS3Uri = 's3://ec2-linux-nvidia-drivers/grid-19.5/NVIDIA-Linux-x86_64-580.159.03-grid-aws.run',
    [ValidatePattern('^[0-9a-f]{64}$')][string]$GridDriverSha256 = '8ea16dc3c9034813a11bf52d8024f5466b48ab36cae6d91a7c95f8e77912e5dd'
)

$ErrorActionPreference = 'Stop'

function Assert-AwsSucceeded([string]$Operation) {
    if ($LASTEXITCODE -ne 0) {
        throw "AWS CLI operation failed: $Operation"
    }
}

function Wait-InstanceState([string]$InstanceId, [string]$ExpectedState, [int]$TimeoutSeconds = 1800) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $state = aws ec2 describe-instances --region $Region --instance-ids $InstanceId `
            --query 'Reservations[0].Instances[0].State.Name' --output text
        Assert-AwsSucceeded 'describe builder instance'
        if ($state -eq $ExpectedState) { return }
        if ($state -in @('shutting-down', 'terminated')) {
            throw "Builder entered unexpected state $state"
        }
        Start-Sleep -Seconds 10
    } while ((Get-Date) -lt $deadline)
    throw "Timed out waiting for builder $InstanceId to enter $ExpectedState"
}

function Wait-ImageAvailable([string]$ImageId, [int]$TimeoutSeconds = 2700) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $state = aws ec2 describe-images --region $Region --image-ids $ImageId `
            --query 'Images[0].State' --output text
        Assert-AwsSucceeded 'describe G6f AMI'
        if ($state -eq 'available') { return }
        if ($state -eq 'failed') { throw "AMI $ImageId entered failed state" }
        Start-Sleep -Seconds 15
    } while ((Get-Date) -lt $deadline)
    throw "Timed out waiting for AMI $ImageId to become available"
}

$templatePath = Join-Path $PSScriptRoot 'g6f-ami-bake.sh.tmpl'
$userData = Get-Content -Raw $templatePath
$replacements = @{
    '__GVISOR_BUNDLE_S3_URI__' = $GvisorBundleS3Uri
    '__GVISOR_BUNDLE_SHA256__' = $GvisorBundleSha256
    '__CONTAINERD_VERSION__' = $ContainerdVersion
    '__CONTAINERD_SHA256__' = $ContainerdSha256
    '__GRID_DRIVER_VERSION__' = $GridDriverVersion
    '__GRID_DRIVER_S3_URI__' = $GridDriverS3Uri
    '__GRID_DRIVER_SHA256__' = $GridDriverSha256
}
foreach ($image in $PreloadImages) {
    if ($image -notmatch '^\d{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$') {
        throw "PreloadImages must contain digest-pinned private ECR references: $image"
    }
}
$preload = if ($PreloadImages.Count -gt 0) {
    $quoted = $PreloadImages | ForEach-Object { "    '$_'" }
    "ECR_PASSWORD=`"`$(aws ecr get-login-password --region $Region)`"`nfor IMAGE in \`n$($quoted -join " \`n"); do`n  ctr -n k8s.io images pull --user `"AWS:`$ECR_PASSWORD`" `"`$IMAGE`"`ndone`nunset ECR_PASSWORD"
} else {
    ':'
}
$replacements['__PRELOAD_IMAGES__'] = $preload
foreach ($entry in $replacements.GetEnumerator()) {
    $userData = $userData.Replace($entry.Key, $entry.Value)
}
$userDataPath = [IO.Path]::GetTempFileName()
[IO.File]::WriteAllText($userDataPath, $userData, [Text.UTF8Encoding]::new($false))
$name = 'gvisor-g6f-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
try {
    $instanceId = aws ec2 run-instances --region $Region --image-id $BaseAmiId --instance-type $InstanceType `
        --subnet-id $SubnetId --security-group-ids $SecurityGroupId `
        --iam-instance-profile "Name=$InstanceProfileName" --user-data "file://$userDataPath" `
        --block-device-mappings "DeviceName=$RootDeviceName,Ebs={VolumeSize=$RootVolumeGiB,VolumeType=gp3,Encrypted=true,DeleteOnTermination=true}" `
        --instance-market-options 'MarketType=on-demand' `
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$name},{Key=Purpose,Value=g6f-ami-build}]" `
        --query 'Instances[0].InstanceId' --output text
    Assert-AwsSucceeded 'launch builder instance'
} finally {
    Remove-Item -LiteralPath $userDataPath -Force
}
if (-not $instanceId -or $instanceId -eq 'None') { throw 'EC2 did not return a builder instance ID' }
Write-Output "Builder instance: $instanceId"
try {
    Wait-InstanceState $instanceId 'running' 300
    Wait-InstanceState $instanceId 'stopped' 1800
    $amiId = aws ec2 create-image --region $Region --instance-id $instanceId --name $name `
        --description "Pre-baked G6f GRID $GridDriverVersion and gVisor $($GvisorBundleSha256.Substring(0, 12))" `
        --tag-specifications "ResourceType=image,Tags=[{Key=Name,Value=$name},{Key=Purpose,Value=gvisor-g6f-node}]" `
        --query ImageId --output text
    Assert-AwsSucceeded 'create G6f AMI'
    Wait-ImageAvailable $amiId
    Write-Output "AMI_ID=$amiId"
} finally {
    aws ec2 terminate-instances --region $Region --instance-ids $instanceId --output json | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Could not terminate builder instance $instanceId; remove it manually"
    }
}
