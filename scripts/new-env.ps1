# Creates .env with random secrets (only if it does not exist yet).
# Usage: ./scripts/new-env.ps1 [-Force]
param([switch]$Force)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$envFile = Join-Path $root '.env'

if ((Test-Path $envFile) -and -not $Force) {
    Write-Host ".env already exists - keeping it (use -Force to regenerate; existing volumes keep the old DB passwords)"
    return
}

function New-Secret([int]$bytes = 24) {
    $buffer = [byte[]]::new($bytes)
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($buffer)
    # URL-safe base64 without padding: no characters that need escaping in URLs or YAML
    [Convert]::ToBase64String($buffer).TrimEnd('=').Replace('+', '-').Replace('/', '_')
}

$lines = (Get-Content (Join-Path $root '.env.example')) | ForEach-Object {
    if ($_ -match '^(?<key>[A-Z_]+)=change-me$') {
        $size = if ($Matches.key -in 'JWT_SECRET', 'INTERNAL_API_KEY') { 48 } else { 18 }
        "$($Matches.key)=$(New-Secret $size)"
    } else { $_ }
}
$lines | Set-Content -Encoding utf8NoBOM $envFile
Write-Host "created $envFile with random secrets"
