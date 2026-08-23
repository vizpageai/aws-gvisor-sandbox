[CmdletBinding()]
param(
    [string]$ClusterName = "gvisor-eks",
    [string]$Region = "us-east-1",
    [string]$PublicAccessCidr = ""
)

$ErrorActionPreference = "Stop"
$terraformDirectory = Join-Path (Split-Path -Parent $PSScriptRoot) "terraform"
$upgradePath = @("1.32", "1.33", "1.34", "1.35", "1.36")

function Set-TerraformAwsCredentials {
    # Do not let a previously exported session override the AWS CLI login
    # provider; otherwise export-credentials can simply echo an expired token.
    Remove-Item Env:AWS_ACCESS_KEY_ID -ErrorAction SilentlyContinue
    Remove-Item Env:AWS_SECRET_ACCESS_KEY -ErrorAction SilentlyContinue
    Remove-Item Env:AWS_SESSION_TOKEN -ErrorAction SilentlyContinue
    $awsCredentials = aws configure export-credentials | Out-String | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0) { throw "Unable to export the active AWS CLI credentials. Run 'aws login' and retry." }
    $env:AWS_ACCESS_KEY_ID = $awsCredentials.AccessKeyId
    $env:AWS_SECRET_ACCESS_KEY = $awsCredentials.SecretAccessKey
    $env:AWS_SESSION_TOKEN = $awsCredentials.SessionToken
}

function Wait-EksClusterActive {
    do {
        $status = aws eks describe-cluster --name $ClusterName --region $Region --query "cluster.status" --output text
        if ($LASTEXITCODE -ne 0) { throw "Unable to read the EKS cluster status." }
        if ($status -eq "FAILED") { throw "EKS cluster $ClusterName entered the FAILED state." }
        if ($status -ne "ACTIVE") { Start-Sleep -Seconds 15 }
    } while ($status -ne "ACTIVE")
}

function Wait-EksUpdateSuccessful([string]$UpdateId) {
    do {
        $update = aws eks describe-update --name $ClusterName --region $Region --update-id $UpdateId --query "update" --output json | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0) { throw "Unable to read EKS update $UpdateId." }
        if ($update.status -eq "Failed" -or $update.status -eq "Cancelled") {
            throw "EKS update $UpdateId ended in $($update.status): $($update.errors | ConvertTo-Json -Compress)"
        }
        if ($update.status -ne "Successful") { Start-Sleep -Seconds 15 }
    } while ($update.status -ne "Successful")
}

if ([string]::IsNullOrWhiteSpace($PublicAccessCidr)) {
    $publicIp = (Invoke-RestMethod -Uri "https://checkip.amazonaws.com" -TimeoutSec 15).Trim()
    $parsedIp = $null
    if (-not [System.Net.IPAddress]::TryParse($publicIp, [ref]$parsedIp)) {
        throw "Unable to discover a valid public IP. Pass -PublicAccessCidr explicitly."
    }
    $PublicAccessCidr = "$publicIp/32"
}

# A prior invocation may have exited while EKS continued a managed update.
# Resolve that operation before calculating the remaining minor-version path.
Wait-EksClusterActive
$cluster = aws eks describe-cluster `
    --name $ClusterName `
    --region $Region `
    --query "cluster" `
    --output json | ConvertFrom-Json

if ($LASTEXITCODE -ne 0) {
    throw "Unable to read EKS cluster $ClusterName. Authenticate with 'aws login' and try again."
}

$currentVersion = $cluster.version
$publicAccessCidrs = @($cluster.resourcesVpcConfig.publicAccessCidrs) + $PublicAccessCidr |
    Sort-Object -Unique
$publicAccessCidrsJson = ConvertTo-Json -Compress @($publicAccessCidrs)
# PowerShell's native Windows argument marshalling consumes embedded quotes.
# Escape the JSON quotes so Terraform receives a valid HCL list value.
$publicAccessCidrsArgument = $publicAccessCidrsJson.Replace('"', '\"')

if ($PublicAccessCidr -notin @($cluster.resourcesVpcConfig.publicAccessCidrs)) {
    Write-Host "Adding $PublicAccessCidr to the EKS public endpoint allowlist"
    $vpcConfig = "endpointPublicAccess=true,endpointPrivateAccess=true,publicAccessCidrs=$($publicAccessCidrs -join ',')"
    aws eks update-cluster-config `
        --name $ClusterName `
        --region $Region `
        --resources-vpc-config $vpcConfig `
        --output json | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to update the EKS endpoint allowlist."
    }

    Wait-EksClusterActive
}

$currentIndex = [Array]::IndexOf($upgradePath, $currentVersion.Trim())
if ($currentIndex -lt 0) {
    throw "Cluster version $currentVersion is outside the supported 1.32-to-1.36 upgrade path."
}

terraform "-chdir=$terraformDirectory" init
if ($LASTEXITCODE -ne 0) {
    throw "terraform init failed."
}

# Reconcile the current control-plane minor first so workers are not left
# behind before advancing to the next minor.
$versionsToApply = $upgradePath[$currentIndex..($upgradePath.Count - 1)]

foreach ($version in $versionsToApply) {
    Write-Host "Reconciling EKS and Ubuntu nodes at Kubernetes $version"

    Wait-EksClusterActive
    $liveVersion = aws eks describe-cluster --name $ClusterName --region $Region --query "cluster.version" --output text
    if ($LASTEXITCODE -ne 0) { throw "Unable to read the live EKS version." }

    if ($liveVersion -ne $version) {
        Write-Host "Upgrading the EKS control plane from $liveVersion to $version"
        $updateId = aws eks update-cluster-version `
            --name $ClusterName `
            --region $Region `
            --kubernetes-version $version `
            --query "update.id" `
            --output text
        if ($LASTEXITCODE -ne 0) { throw "Unable to start the EKS $version version update." }
        Wait-EksUpdateSuccessful -UpdateId $updateId
        Wait-EksClusterActive
    }

    $commonArguments = @(
        "-chdir=$terraformDirectory",
        "apply",
        "-var=cluster_version=$version",
        "-var=cluster_endpoint_public_access_cidrs=$publicAccessCidrsArgument",
        "-var=enable_gpu_node_group=true"
    )

    # Apply the EKS module first. Root Kubernetes/Helm providers depend on
    # values that Terraform marks unknown while the control plane is changing.
    $controlPlaneArguments = $commonArguments + "-target=module.eks"
    Set-TerraformAwsCredentials
    terraform @controlPlaneArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Upgrade stopped while reconciling the EKS control plane at Kubernetes $version."
    }

    Set-TerraformAwsCredentials
    terraform @commonArguments
    if ($LASTEXITCODE -ne 0) {
        throw "Upgrade stopped while reconciling nodes and add-ons at Kubernetes $version. Resolve the Terraform error before continuing."
    }
}

Write-Host "EKS upgrade complete. The cluster, Ubuntu nodes, autoscaler, and GPU operator target Kubernetes 1.36."
