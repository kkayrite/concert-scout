#Requires -Version 5.1
<#
    stop.ps1 — основной сценарий корректной остановки Concert Scout.

    Останавливает только собственные процессы backend/frontend (PID из run/ с
    проверкой принадлежности и маркера в командной строке). Посторонние процессы
    и чужие занятия портов не затрагиваются. Состояние очереди и результатов
    постоянно хранится в SQLite, поэтому остановка безопасна: незавершённые
    задания при следующем старте возвращаются в очередь (recover_interrupted).
#>
$ErrorActionPreference = 'Stop'

$Root         = $PSScriptRoot
$LogsDir      = Join-Path $Root 'logs'
$RunDir       = Join-Path $Root 'run'
$MaxLogBytes  = 5MB

$BackendPidFile  = Join-Path $RunDir 'backend.pid'
$FrontendPidFile = Join-Path $RunDir 'frontend.pid'

foreach ($dir in @($LogsDir, $RunDir)) {
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
}

function Write-Log {
    param([string]$Message, [string]$Name = 'shutdown')
    $file = Join-Path $LogsDir "$Name.log"
    try {
        if ((Test-Path $file) -and ((Get-Item $file).Length -gt $MaxLogBytes)) {
            Move-Item -Force $file "$file.1"
        }
    } catch { }
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    try { Add-Content -Path $file -Value "[$ts] $Message" -Encoding UTF8 } catch { }
}

function Info { param([string]$m) Write-Log $m; Write-Host $m }
function Warn { param([string]$m) Write-Log "ПРЕДУПРЕЖДЕНИЕ: $m"; Write-Host $m -ForegroundColor Yellow }

function Test-OwnedProcess {
    param([int]$ProcessId, [string]$Marker)
    if ($ProcessId -le 0) { return $false }
    $p = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    try {
        $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
        if ($cim -and $cim.CommandLine -and $cim.CommandLine.Contains($Marker)) { return $true }
    } catch { }
    return $false
}

function Read-PidFile {
    param([string]$Path)
    if (Test-Path $Path) {
        $v = (Get-Content $Path -ErrorAction SilentlyContinue) -as [int]
        if ($v) { return $v }
    }
    return 0
}

function Stop-Owned {
    param([string]$PidFile, [string]$Marker, [string]$Label)
    $procId = Read-PidFile $PidFile
    if ($procId -eq 0) {
        Info "${Label}: PID-файл отсутствует — процесс не запускался скриптом."
        return
    }
    if (-not (Test-OwnedProcess $procId $Marker)) {
        Warn "${Label}: процесс $procId не принадлежит Concert Scout (или уже завершён) — не затрагиваю его."
        Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
        return
    }
    Info "${Label}: останавливаю процесс $procId…"
    try {
        # /T — дерево процессов (дочерние esbuild/worker), /F — принудительно.
        & taskkill /PID $procId /T /F 2>&1 | Out-Null
    } catch {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
    Info "${Label}: остановлен."
}

Info "=== Остановка Concert Scout ==="
Stop-Owned $FrontendPidFile 'vite'          'frontend'
Stop-Owned $BackendPidFile  'app.main:app'  'backend'

# Уборка устаревших PID-файлов (процесс уже завершён, а файл остался).
foreach ($f in @($BackendPidFile, $FrontendPidFile)) {
    $stalePid = Read-PidFile $f
    if ($stalePid -and -not (Get-Process -Id $stalePid -ErrorAction SilentlyContinue)) {
        Remove-Item -Force $f -ErrorAction SilentlyContinue
    }
}

Info "=== Concert Scout остановлен. Состояние очереди сохранено в SQLite. ==="
Write-Log "Остановка завершена"
exit 0
