# Full deployment to Kubernetes in one command.
#   ./scripts/deploy.ps1                          # Minikube (starts it if needed)
#   ./scripts/deploy.ps1 -Target docker-desktop   # Kubernetes built into Docker Desktop
#   ./scripts/deploy.ps1 -SkipBuild               # reuse already built images
param(
    [ValidateSet('minikube', 'docker-desktop')] [string]$Target = 'minikube',
    [switch]$SkipBuild,
    [int]$MinikubeCpus = 4,
    [int]$MinikubeMemoryMb = 4096
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
. (Join-Path $PSScriptRoot '_common.ps1')
$ns = 'eventpass'

function Step($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }

Step 'secrets: .env'
& (Join-Path $PSScriptRoot 'new-env.ps1')

Step "cluster: $Target"
if ($Target -eq 'minikube') {
    $mk = Get-Minikube
    & $mk status *> $null
    if ($LASTEXITCODE -ne 0) {
        & $mk start --driver=docker --cpus=$MinikubeCpus --memory=$MinikubeMemoryMb
        if ($LASTEXITCODE -ne 0) { throw 'minikube start failed' }
    }
    kubectl config use-context minikube | Out-Null
} else {
    kubectl config use-context docker-desktop | Out-Null
}
kubectl get nodes

if (-not $SkipBuild) {
    Step 'images'
    & (Join-Path $PSScriptRoot 'build-images.ps1') -Target $Target
}

Step 'namespace + Secret (from .env, never stored in git)'
kubectl apply -f "$root/k8s/namespace.yaml"
kubectl -n $ns create secret generic eventpass-secrets --from-env-file="$root/.env" --dry-run=client -o yaml |
    kubectl apply -f -

Step 'manifests: kubectl apply -k k8s/'
kubectl apply -k "$root/k8s"
if ($LASTEXITCODE -ne 0) { throw 'kubectl apply failed' }

Step 'waiting for rollouts'
kubectl -n $ns rollout status statefulset/postgres --timeout=180s
kubectl -n $ns rollout status statefulset/rabbitmq --timeout=240s
foreach ($d in 'auth-service', 'event-service', 'booking-service', 'payment-service', 'notification-service', 'gateway', 'frontend') {
    kubectl -n $ns rollout status "deployment/$d" --timeout=240s
}
kubectl -n $ns get pods -o wide

Step 'done'
if ($Target -eq 'docker-desktop') {
    Write-Host "Site: http://localhost:30181   (NodePort 30181)"
    Write-Host "API:  $(Get-GatewayUrl $Target)   (NodePort 30180, Swagger: /docs)"
} else {
    Write-Host 'Site and API: run in separate windows and keep them open:'
    Write-Host "  kubectl -n $ns port-forward svc/frontend 3080:80       -> http://localhost:3080 (site)"
    Write-Host "  kubectl -n $ns port-forward svc/gateway 8080:8000      -> http://localhost:8080 (API, /docs)"
    Write-Host "  (or: minikube service gateway -n $ns --url)"
}
