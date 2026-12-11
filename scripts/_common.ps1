# Helpers shared by the scripts (dot-sourced).

function Get-Minikube {
    $cmd = Get-Command minikube -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $default = 'C:\Program Files\Kubernetes\Minikube\minikube.exe'   # winget install Kubernetes.minikube
    if (Test-Path $default) { return $default }
    throw 'minikube not found: winget install Kubernetes.minikube'
}

function Get-GatewayUrl([string]$Target) {
    if ($Target -eq 'docker-desktop') { return 'http://localhost:30180' }   # Docker Desktop publishes NodePorts on localhost
    return 'http://localhost:8080'                                            # via kubectl port-forward (see deploy.ps1)
}
