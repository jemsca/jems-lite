<#
  Start-jems.ps1 - start an AI CLI in this repository, pointed at a client.

  Sets JEMS_CLIENTS_ROOT and JEMS_CLIENT for the session, gives the AI CLI
  the repository and the client's folder, and starts it from the repository
  root, where it reads AGENTS.md. jems-lite has no secrets, so nothing else
  is loaded.

    .\Start-jems.ps1                         # Claude, demo client acme
    .\Start-jems.ps1 -AI Gemini
    .\Start-jems.ps1 -Client mine -ClientsRoot C:\my-clients
    .\Start-jems.ps1 -AI Claude --continue   # extra arguments go to the AI CLI
#>

[CmdletBinding()]
param(
    [ValidateSet('Claude', 'Gemini', 'Copilot', 'ChatGPT')]
    [string]$AI = 'Claude',

    [string]$Client = 'acme',

    [string]$ClientsRoot,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AgentArgs
)

$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
if (-not $ClientsRoot) { $ClientsRoot = Join-Path $Root 'demo' }
$ClientsRoot = (Resolve-Path -LiteralPath $ClientsRoot).Path
$ClientDir = Join-Path $ClientsRoot $Client
if (-not (Test-Path -LiteralPath (Join-Path $ClientDir 'jems.json'))) {
    throw "No jems.json for client '$Client' in $ClientsRoot."
}

$commandName = @{ Claude = 'claude'; Gemini = 'gemini'; Copilot = 'copilot'; ChatGPT = 'codex' }[$AI]
$agent = (Get-Command $commandName -ErrorAction SilentlyContinue).Source
if (-not $agent -and $AI -eq 'Claude' -and $HOME) {
    # The native installer puts claude in ~/.local/bin, which may not be on PATH.
    $agent = @('claude.exe', 'claude') | ForEach-Object { Join-Path $HOME ".local/bin/$_" } |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
}
if (-not $agent) { throw "The $AI CLI ('$commandName') was not found on PATH." }

$env:JEMS_CLIENTS_ROOT = $ClientsRoot
$env:JEMS_CLIENT = $Client

$dirFlag = if ($AI -eq 'Gemini') { '--include-directories' } else { '--add-dir' }
$launchArgs = @($dirFlag, $Root)
if ($ClientDir -notlike "$Root*") { $launchArgs += @($dirFlag, $ClientDir) }
$launchArgs += $AgentArgs

Set-Location $Root
Write-Host "Starting jems-lite with $AI for client '$Client' ($ClientsRoot)..." -ForegroundColor Green
& $agent @launchArgs
exit $LASTEXITCODE
