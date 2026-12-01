param(
  [Parameter(Mandatory = $true)][string]$InstanceId,
  [Parameter(Mandatory = $true)][string]$Region,
  [string]$RoleName = "MultiTradingCollectorSSMRole",
  [string]$ProfileName = "MultiTradingCollectorSSMProfile"
)

$ErrorActionPreference = "Stop"
$aws = Get-Command aws.exe -ErrorAction Stop
$trustPolicy = Join-Path $PSScriptRoot "iam\ec2-ssm-trust.json"

& $aws.Source sts get-caller-identity --region $Region | Out-Null
& $aws.Source iam get-role --role-name $RoleName 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
  & $aws.Source iam create-role --role-name $RoleName --assume-role-policy-document "file://$trustPolicy" | Out-Null
  & $aws.Source iam attach-role-policy --role-name $RoleName --policy-arn "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore" | Out-Null
}

& $aws.Source iam get-instance-profile --instance-profile-name $ProfileName 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
  & $aws.Source iam create-instance-profile --instance-profile-name $ProfileName | Out-Null
  Start-Sleep -Seconds 8
}

$profileRoles = & $aws.Source iam get-instance-profile --instance-profile-name $ProfileName --query "InstanceProfile.Roles[].RoleName" --output text
if ($profileRoles -notmatch [regex]::Escape($RoleName)) {
  & $aws.Source iam add-role-to-instance-profile --instance-profile-name $ProfileName --role-name $RoleName | Out-Null
  Start-Sleep -Seconds 8
}

$profileArn = (& $aws.Source iam get-instance-profile --instance-profile-name $ProfileName --query "InstanceProfile.Arn" --output text)
& $aws.Source ec2 associate-iam-instance-profile --instance-id $InstanceId --iam-instance-profile "Arn=$profileArn" --region $Region | Out-Null
Write-Host "SSM role bound. Run bootstrap_ssm.sh once through Systems Manager Run Command, then open Session Manager."
