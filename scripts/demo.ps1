# Step-by-step demo for the defense (section 14 of the assignment). Press Enter between steps.
#   ./scripts/demo.ps1                                  # Docker Desktop Kubernetes (NodePort 30180)
#   ./scripts/demo.ps1 -Url http://localhost:8080       # Minikube with kubectl port-forward running
param([string]$Url = 'http://localhost:30180')
$ErrorActionPreference = 'Stop'
$ns = 'eventpass'

function Step($title) {
    Write-Host ''
    Read-Host "---- $title  [Enter]" | Out-Null
}
function Show($cmd) {
    Write-Host "PS> $cmd" -ForegroundColor Yellow
    Invoke-Expression $cmd | Out-Host
}
function Api($method, $path, $body = $null, $token = $null) {
    $headers = @{}
    if ($token) { $headers.Authorization = "Bearer $token" }
    $params = @{ Method = $method; Uri = "$Url$path"; Headers = $headers; ContentType = 'application/json'
                 SkipHttpErrorCheck = $true; ResponseHeadersVariable = 'h' }
    if ($body) { $params.Body = ($body | ConvertTo-Json) }
    $r = Invoke-RestMethod @params
    $script:lastPod = "$($h['X-Upstream-Pod'])"
    Write-Host "$method $path  -> answered by $($script:lastPod)" -ForegroundColor Green
    return $r
}

Step '1. Pods'
Show "kubectl -n $ns get pods -o wide"

Step '2. Services (ClusterIP inside, NodePort for the gateway)'
Show "kubectl -n $ns get services"

Step '3. Deployments, StatefulSets, ConfigMap, Secret'
Show "kubectl -n $ns get deployments,statefulsets"
Show "kubectl -n $ns get configmap eventpass-config -o yaml"
Show "kubectl -n $ns describe secret eventpass-secrets"

Step '4. Real API requests through the gateway'
Show "Invoke-RestMethod $Url/api/status | ConvertTo-Json -Depth 4"
$events = Api GET '/api/events'
$events | Select-Object id, title, city, price, available | Format-Table | Out-Host
$email = "demo-$(Get-Random)@eventpass.md"
Api POST '/api/auth/register' @{ email = $email; password = 'demo-password-1'; full_name = 'Demo User' } | Out-Host
$token = (Api POST '/api/auth/login' @{ email = $email; password = 'demo-password-1' }).access_token
$event = $events | Where-Object { $_.price -le 600 -and $_.available -gt 2 } | Select-Object -First 1
Api POST '/api/bookings' @{ event_id = $event.id; quantity = 2 } $token | Out-Host
$expensive = $events | Where-Object { $_.price -gt 2500 } | Select-Object -First 1
if ($expensive) {
    Write-Host "Booking 2 x $($expensive.price) MDL (> 5000 MDL limit): payment is declined, seats are released"
    Api POST '/api/bookings' @{ event_id = $expensive.id; quantity = 2 } $token | Out-Host
}
Start-Sleep 1
Api GET '/api/notifications' $null $token | Format-Table kind, message | Out-Host

Step '5. Logs (one request id travels gateway -> booking -> event/payment)'
$bookingPod = kubectl -n $ns get pods -l app=booking-service -o jsonpath='{.items[0].metadata.name}'
Show "kubectl -n $ns logs $bookingPod --tail=15"
Show "kubectl -n $ns logs deployment/notification-service --tail=6"

Step '6. Scaling: event-service 2 -> 4 replicas'
Show "kubectl -n $ns scale deployment event-service --replicas=4"
Show "kubectl -n $ns rollout status deployment/event-service"
Show "kubectl -n $ns get pods -l app=event-service"
Start-Sleep 5     # kube-proxy needs a few seconds to add the new endpoints to its rules
Write-Host 'Which pod answered 40 requests:'
1..40 | ForEach-Object { Invoke-WebRequest "$Url/api/events" -UseBasicParsing | ForEach-Object { "$($_.Headers['X-Upstream-Pod'])" } } |
    Group-Object | Select-Object Count, Name | Format-Table | Out-Host
Show "kubectl -n $ns scale deployment event-service --replicas=2"

Step '7. Self-healing: delete a pod, the Deployment creates a new one'
$victim = kubectl -n $ns get pods -l app=booking-service -o jsonpath='{.items[0].metadata.name}'
Show "kubectl -n $ns delete pod $victim --wait=false"
Show "kubectl -n $ns get pods -l app=booking-service"
Start-Sleep 6
Show "kubectl -n $ns get pods -l app=booking-service"

Step '8. Failure of one service: payment-service scaled to 0'
Show "kubectl -n $ns scale deployment payment-service --replicas=0"
Start-Sleep 5
Api POST '/api/bookings' @{ event_id = $event.id; quantity = 1 } $token | Out-Host
Write-Host 'Booking failed gracefully, seats were released; the rest of the API works:'
(Api GET '/api/events') | Select-Object -First 2 | Format-Table id, title, available | Out-Host
Show "kubectl -n $ns scale deployment payment-service --replicas=1"
Show "kubectl -n $ns rollout status deployment/payment-service"

Write-Host "`nDemo finished." -ForegroundColor Cyan
