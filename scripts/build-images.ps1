# Builds all service images.
#   ./scripts/build-images.ps1                     # into the local Docker (Docker Desktop Kubernetes sees them)
#   ./scripts/build-images.ps1 -Target minikube    # straight into Minikube's Docker daemon (no image load needed)
param(
    [ValidateSet('docker-desktop', 'minikube')] [string]$Target = 'docker-desktop',
    [string]$Tag = '1.0.0'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
. (Join-Path $PSScriptRoot '_common.ps1')

$loadIntoMinikube = $false
if ($Target -eq 'minikube') {
    $mk = Get-Minikube
    $runtime = (& $mk -p minikube profile list -o json | ConvertFrom-Json).valid |
        Where-Object Name -eq 'minikube' | ForEach-Object { $_.Config.KubernetesConfig.ContainerRuntime }
    if ($runtime -eq 'docker') {
        # point the docker CLI of this PowerShell session at the Docker daemon inside Minikube
        & $mk -p minikube docker-env --shell powershell | Out-String | Invoke-Expression
    } else {
        # containerd runtime (default since minikube 1.36): build locally, then copy the images in
        $loadIntoMinikube = $true
    }
}

$services = Get-ChildItem "$root/services" -Directory | Select-Object -ExpandProperty Name
foreach ($svc in $services) {
    Write-Host "==> eventpass/${svc}:$Tag" -ForegroundColor Cyan
    docker build --build-context "common=$root/libs/common" -t "eventpass/${svc}:$Tag" "$root/services/$svc"
    if ($LASTEXITCODE -ne 0) { throw "build of $svc failed" }
    if ($loadIntoMinikube) {
        & $mk -p minikube image load "eventpass/${svc}:$Tag"
        if ($LASTEXITCODE -ne 0) { throw "minikube image load of $svc failed" }
    }
}
Write-Host "==> eventpass/frontend:$Tag" -ForegroundColor Cyan
docker build -t "eventpass/frontend:$Tag" "$root/frontend"
if ($LASTEXITCODE -ne 0) { throw 'build of frontend failed' }
if ($loadIntoMinikube) {
    & $mk -p minikube image load "eventpass/frontend:$Tag"
    if ($LASTEXITCODE -ne 0) { throw 'minikube image load of frontend failed' }
}
docker image ls "eventpass/*"
