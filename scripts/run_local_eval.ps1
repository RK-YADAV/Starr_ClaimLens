param(
    [ValidateRange(1, 65535)]
    [int]$ApiPort = 8002,
    [ValidateRange(1, 65535)]
    [int]$FilesPort = 8765,
    [string]$RunId = "",
    [string]$PythonPath = "python",
    [ValidateSet("mock", "http")]
    [string]$SoapMode = ""
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$apiBaseUrl = "http://127.0.0.1:$ApiPort"
$filesBaseUrl = "http://127.0.0.1:$FilesPort"

if ([string]::IsNullOrWhiteSpace($RunId)) {
    $RunId = "local-" + (Get-Date -Format "yyyyMMdd-HHmmss")
}
if ($RunId -notmatch '^[A-Za-z0-9_-]{1,30}$') {
    throw "RunId must contain 1-30 letters, digits, underscores, or hyphens."
}
if ([string]::IsNullOrWhiteSpace($SoapMode)) {
    $SoapMode = $env:SOAP_MODE
    if ([string]::IsNullOrWhiteSpace($SoapMode)) {
        $dotenvPath = Join-Path $repoRoot ".env"
        if (Test-Path -LiteralPath $dotenvPath) {
            $modeLine = Get-Content -LiteralPath $dotenvPath | Where-Object { $_ -match '^\s*SOAP_MODE\s*=' } | Select-Object -Last 1
            if ($modeLine -match '^\s*SOAP_MODE\s*=\s*["'']?(mock|http)["'']?\s*$') {
                $SoapMode = $Matches[1].ToLowerInvariant()
            }
        }
    }
    if ([string]::IsNullOrWhiteSpace($SoapMode)) { $SoapMode = "mock" }
}

$goldFile = Join-Path $repoRoot "gold_set_20.json"
$indexFile = Join-Path $repoRoot "claims_index.json"
$claimsRoot = Join-Path $repoRoot "claims"
if (!(Test-Path $goldFile) -or !(Test-Path $indexFile) -or !(Test-Path $claimsRoot)) {
    throw "Claims pack files are missing. Expected gold_set_20.json, claims_index.json, and claims\ at $repoRoot."
}

$firstClaimDir = Join-Path $claimsRoot "CLM001"
$sampleFile = Get-ChildItem -LiteralPath $firstClaimDir -File |
    Where-Object { $_.Extension -in @(".pdf", ".jpg", ".jpeg", ".png") } |
    Select-Object -First 1
if ($null -eq $sampleFile) {
    throw "No supported sample file found in claims\CLM001."
}

function Assert-PortAvailable([int]$Port) {
    $listener = [System.Net.Sockets.TcpListener]::new(
        [System.Net.IPAddress]::Loopback,
        $Port
    )
    try {
        $listener.Start()
    }
    catch {
        throw "Port $Port is already in use. Stop that service or choose another port."
    }
    finally {
        $listener.Stop()
    }
}

function Wait-ForHttp(
    [string]$Url,
    [int]$ProcessId,
    [string]$ServiceName,
    [string]$Method = "Get"
) {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline) {
        $service = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
        if ($null -eq $service) {
            throw "$ServiceName exited during startup. Check the log files under $logDir."
        }
        try {
            Invoke-WebRequest -Uri $Url -Method $Method -UseBasicParsing -TimeoutSec 3 | Out-Null
            return
        }
        catch {
            Start-Sleep -Milliseconds 500
        }
    }
    throw "$ServiceName did not become ready at $Url. Check the log files under $logDir."
}

Assert-PortAvailable $ApiPort
Assert-PortAvailable $FilesPort

$dataDir = Join-Path $env:LOCALAPPDATA "StarrHealthClaimsCopilot\local-eval"
$logDir = Join-Path $env:LOCALAPPDATA "StarrHealthClaimsCopilot\eval-logs"
New-Item -ItemType Directory -Force -Path $dataDir, $logDir | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$fileOut = Join-Path $logDir "file-server-$stamp.out.log"
$fileErr = Join-Path $logDir "file-server-$stamp.err.log"
$apiOut = Join-Path $logDir "api-$stamp.out.log"
$apiErr = Join-Path $logDir "api-$stamp.err.log"
$fileServer = $null
$apiServer = $null
$savedEnvironment = @{}
$environmentNames = @(
    "APP_ENV",
    "DATA_REGION",
    "DATA_DIR",
    "PUBLIC_API_BASE_URL",
    "EVAL_HOOK_ENABLED",
    "EVAL_FILE_BASE_URL",
    "EVAL_FILE_ALLOWED_HOSTS",
    "SOAP_MODE",
    "LLM_MODE"
)

try {
    Push-Location $repoRoot
    try {
        $fileServer = Start-Process -FilePath $PythonPath `
            -ArgumentList "scripts/serve_eval_files.py --root claims --host 127.0.0.1 --port $FilesPort" `
            -WorkingDirectory $repoRoot -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput $fileOut -RedirectStandardError $fileErr

        foreach ($name in $environmentNames) {
            $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable(
                $name,
                "Process"
            )
        }
        $env:APP_ENV = "local"
        $env:DATA_REGION = "IN"
        $env:DATA_DIR = $dataDir
        $env:PUBLIC_API_BASE_URL = $apiBaseUrl
        $env:EVAL_HOOK_ENABLED = "true"
        $env:EVAL_FILE_BASE_URL = $filesBaseUrl
        $env:EVAL_FILE_ALLOWED_HOSTS = "127.0.0.1,localhost"
        $env:SOAP_MODE = $SoapMode
        $env:LLM_MODE = "disabled"

        $apiServer = Start-Process -FilePath $PythonPath `
            -ArgumentList "-m uvicorn copilot.main:app --host 127.0.0.1 --port $ApiPort" `
            -WorkingDirectory $repoRoot -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput $apiOut -RedirectStandardError $apiErr
    }
    finally {
        Pop-Location
    }

    $sampleUrl = "$filesBaseUrl/CLM001/$([uri]::EscapeDataString($sampleFile.Name))"
    Wait-ForHttp $sampleUrl $fileServer.Id "Evaluation file server" "Head"
    Wait-ForHttp "$apiBaseUrl/healthz" $apiServer.Id "Claims API" "Get"

    $readiness = Invoke-RestMethod -Uri "$apiBaseUrl/ops/readiness" -TimeoutSec 5
    if (!$readiness.eval_hook_enabled) {
        throw "The API started, but its evaluation hook is disabled."
    }
    if ($readiness.llm -ne "disabled") {
        throw "This evaluation script is intended for the deterministic, LLM-disabled local profile."
    }

    $reportPath = "eval/reports/report-$RunId.json"
    Write-Host "Running the 20-claim evaluation against $apiBaseUrl"
    Push-Location $repoRoot
    try {
        & $PythonPath -m eval.run_eval `
            --root . `
            --api-base-url $apiBaseUrl `
            --files-base-url $filesBaseUrl `
            --out $reportPath `
            --run-id $RunId
        if ($LASTEXITCODE -ne 0) {
            throw "Evaluation failed (exit code $LASTEXITCODE). Review the per-claim errors in $reportPath."
        }
    }
    finally {
        Pop-Location
    }
    $report = Get-Content -Raw -LiteralPath (Join-Path $repoRoot $reportPath) |
        ConvertFrom-Json
    $outcomes = $report.metrics.outcomes
    $payableScored = $report.metrics.payable_error.scored
    $accuracy = $report.metrics.decision_accuracy.accuracy
    Write-Host "Evaluation completed: ready=$($outcomes.ready), failed=$($outcomes.failed), request_errors=$($outcomes.request_error)."
    Write-Host "Decision accuracy=$accuracy; payable claims scored=$payableScored. Review metrics before treating this as a pass."
    Write-Host "Report: $(Join-Path $repoRoot $reportPath)"
}
finally {
    foreach ($service in @($apiServer, $fileServer)) {
        if ($null -ne $service) {
            $running = Get-Process -Id $service.Id -ErrorAction SilentlyContinue
            if ($null -ne $running) {
                Stop-Process -Id $service.Id
            }
        }
    }
    foreach ($name in $environmentNames) {
        [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], "Process")
    }
}
