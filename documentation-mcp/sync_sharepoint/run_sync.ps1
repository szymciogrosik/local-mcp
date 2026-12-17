param (
    [string]$SharepointHost = "",
    [string]$RagMcpUrl = "http://localhost:8383/api/sync"
)

function Show-WindowsNotification {
    param (
        [string]$Title,
        [string]$Message,
        [ValidateSet("Info", "Warning", "Error")]
        [string]$Icon = "Info"
    )
    try {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $notify = New-Object System.Windows.Forms.NotifyIcon
        $notify.Icon = [System.Drawing.SystemIcons]::Information
        if ($Icon -eq "Warning") { $notify.Icon = [System.Drawing.SystemIcons]::Warning }
        if ($Icon -eq "Error") { $notify.Icon = [System.Drawing.SystemIcons]::Error }
        $notify.BalloonTipIcon = $Icon
        $notify.BalloonTipTitle = $Title
        $notify.BalloonTipText = $Message
        $notify.Visible = $true
        $notify.ShowBalloonTip(5000)
        Start-Sleep -Milliseconds 500
        $notify.Dispose()
    } catch {
        Write-Warning "Could not display Windows notification: $_"
    }
}

$ErrorActionPreference = "Continue"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$venvDir = Join-Path $scriptDir "venv"
$reqFile = Join-Path $scriptDir "requirements.txt"
$syncScript = Join-Path $scriptDir "src\run_sync.py"
$syncConfigFile = Join-Path $scriptDir "sync-config.json"
$syncConfigExampleFile = Join-Path $scriptDir "sync-config-example.json"

if (-not $SharepointHost) {
    $configPath = if (Test-Path $syncConfigFile) { $syncConfigFile } elseif (Test-Path $syncConfigExampleFile) { $syncConfigExampleFile } else { $null }
    if ($configPath) {
        try {
            $syncJson = Get-Content $configPath -Raw | ConvertFrom-Json
            if ($syncJson.your_company -and $syncJson.your_company -ne "your_company") {
                $comp = $syncJson.your_company
                $SharepointHost = if ($comp -like "*.*") { $comp } else { "$comp.sharepoint.com" }
            }
        } catch {}
    }
}
if (-not $SharepointHost) {
    $SharepointHost = "company.sharepoint.com"
}

$startTime = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Write-Host "==================================================================================="
Write-Host " Sync documents execution between local and Sharepoint started: $startTime"
Write-Host "==================================================================================="

Write-Host "Ensuring virtual environment exists..."
if (-not (Test-Path -Path $venvDir)) {
    Write-Host "Creating virtual environment..."
    py -m venv $venvDir
}

Write-Host "Activating virtual environment..."
$activateScript = Join-Path $venvDir "Scripts\Activate.ps1"
if (Test-Path $activateScript) {
    # Dot-source the activation script
    . $activateScript
} else {
    Write-Error "Could not find activation script at $activateScript"
    exit 1
}

Write-Host "Installing dependencies..."
# Use --disable-pip-version-check to prevent stderr warnings, and only display output if installation fails
$pipOutput = & pip install --disable-pip-version-check -r $reqFile 2>&1
if ($LASTEXITCODE -ne 0) {
    $pipOutput | Write-Host
    Write-Error "Failed to install dependencies (exit code $LASTEXITCODE)."
    exit $LASTEXITCODE
}

Write-Host "Running synchronization..."
& py $syncScript --host $SharepointHost 2>&1 | Write-Host
$pythonExitCode = $LASTEXITCODE

if ($pythonExitCode -eq 0) {
    Write-Host "`nAll python synchronizations completed successfully."
    Write-Host "`nTriggering RAG MCP document update at $RagMcpUrl ..."
    try {
        $ragResponse = Invoke-RestMethod -Uri $RagMcpUrl -Method Post -TimeoutSec 600
        $durationSec = [math]::Round($ragResponse.durationMs / 1000, 1)
        Write-Host "RAG MCP sync finished in ${durationSec}s: $($ragResponse.message)"
        Show-WindowsNotification -Title "Toolkit & RAG MCP Sync" -Message "Completed successfully ($($ragResponse.message))." -Icon "Info"
    } catch {
        Write-Host "`n>>> ERROR: Failed to trigger RAG MCP sync at $RagMcpUrl : $_"
        Show-WindowsNotification -Title "Toolkit & RAG MCP Sync" -Message "The Toolkit files have been synchronised, but the RAG MCP could not be updated." -Icon "Warning"
    }
} else {
    Write-Host "`nPython sync finished with errors."
    Show-WindowsNotification -Title "Toolkit & RAG MCP Sync" -Message "Synchronisation with the Toolkit failed." -Icon "Error"
}

$endTime = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Write-Host "==================================================================================="
Write-Host " Sync documents execution between local and Sharepoint finished: $endTime"
Write-Host "==================================================================================="
