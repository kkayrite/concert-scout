#Requires -Version 5.1
<#
    start.ps1 — основной сценарий запуска Concert Scout.

    Запускает backend (uvicorn) и frontend (Vite) как независимые скрытые
    процессы, ведёт журнал в logs/, хранит PID в run/ с проверкой
    принадлежности, не создаёт дублей и не завершает посторонние процессы.
    Путь к проекту определяется относительно этого файла — без абсолютных
    путей конкретного компьютера.

    Переменные окружения (для тестового окружения на других портах):
      CONCERT_SCOUT_BACKEND_PORT   порт backend   (по умолчанию 8000)
      CONCERT_SCOUT_FRONTEND_PORT  порт frontend  (по умолчанию 5173)
      CONCERT_SCOUT_NO_BROWSER=1   не открывать браузер
#>
$ErrorActionPreference = 'Stop'

$Root         = $PSScriptRoot
$BackendDir   = Join-Path $Root 'backend'
$FrontendDir  = Join-Path $Root 'frontend'
$LogsDir      = Join-Path $Root 'logs'
$RunDir       = Join-Path $Root 'run'
$BackendPort  = if ($env:CONCERT_SCOUT_BACKEND_PORT)  { [int]$env:CONCERT_SCOUT_BACKEND_PORT }  else { 8000 }
$FrontendPort = if ($env:CONCERT_SCOUT_FRONTEND_PORT) { [int]$env:CONCERT_SCOUT_FRONTEND_PORT } else { 5173 }
$Loopback     = '127.0.0.1'
$MaxLogBytes  = 5MB
$ReadyTimeoutSec = 90

$BackendPidFile  = Join-Path $RunDir 'backend.pid'
$FrontendPidFile = Join-Path $RunDir 'frontend.pid'

foreach ($dir in @($LogsDir, $RunDir)) {
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
}

function Write-Log {
    param([string]$Message, [string]$Name = 'startup')
    $file = Join-Path $LogsDir "$Name.log"
    try {
        if ((Test-Path $file) -and ((Get-Item $file).Length -gt $MaxLogBytes)) {
            Move-Item -Force $file "$file.1"
        }
    } catch { }
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    try { Add-Content -Path $file -Value "[$ts] $Message" -Encoding UTF8 } catch { }
}

function Info  { param([string]$m) Write-Log $m; Write-Host $m }
function Warn  { param([string]$m) Write-Log "ПРЕДУПРЕЖДЕНИЕ: $m"; Write-Host $m -ForegroundColor Yellow }
function Fail  { param([string]$m) Write-Log "ОШИБКА: $m"; Write-Host "Ошибка: $m" -ForegroundColor Red; exit 1 }

# --- проверка принадлежности процесса (чтобы не завершить чужой) -----------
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

function Get-PortOwnerPid {
    param([int]$Port)
    try {
        $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
             Select-Object -First 1
        if ($c) { return [int]$c.OwningProcess }
    } catch { }
    return 0
}

function Read-PidFile {
    param([string]$Path)
    if (Test-Path $Path) {
        $v = (Get-Content $Path -ErrorAction SilentlyContinue) -as [int]
        if ($v) { return $v }
    }
    return 0
}

function Test-EndpointReady {
    param([string]$Url, [int]$TimeoutSec = $ReadyTimeoutSec)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
            if ($r.StatusCode -lt 500) { return $true }
        } catch {
            Start-Sleep -Milliseconds 1500
        }
    }
    return $false
}

# --- запуск полностью изолированного процесса с журналом -------------------
# WMI Win32_Process.Create создаёт процесс без наследования дескрипторов
# вызывающего: консоль/пайт launcher'а не удерживается дочерними процессами и
# закрывается сразу (важно для node/vite, который иначе держит stdout).
# Команда оборачивается в `cmd /S /c ""...""`: ключ /S заставляет cmd снять
# только внешнюю пару кавычек, сохраняя внутреннее цитирование путей и
# перенаправление вывода в файл журнала. Возвращает PID оболочки cmd (её дерево
# убивает taskkill /T при остановке).
function Start-Detached {
    param([string]$InnerCommand, [string]$WorkingDir)
    try {
        $cmdLine = "cmd /S /c ""$InnerCommand"""
        $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine      = $cmdLine
            CurrentDirectory = $WorkingDir
        }
        if ($r.ReturnValue -eq 0 -and $r.ProcessId) { return [int]$r.ProcessId }
    } catch { }
    return 0
}

# --- проверка версий Python и Node.js --------------------------------------
function Resolve-Python {
    foreach ($cand in @('py', 'python')) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) {
            try {
                $out = & $cmd.Source -3 --version 2>&1 | Out-String
                if ($out -notmatch '\d') { $out = & $cmd.Source --version 2>&1 | Out-String }
                if ($out -match 'Python (\d+)\.(\d+)') {
                    $major = [int]$Matches[1]; $minor = [int]$Matches[2]
                    if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                        return @{ Exe = $cmd.Source; Version = "$major.$minor" }
                    }
                    Warn "Python $major.$minor старее 3.11 — установите актуальную версию."
                }
            } catch { }
        }
    }
    return $null
}

function Resolve-Node {
    $cmd = Get-Command node -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) { return $null }
    try {
        $out = (& $cmd.Source --version 2>&1 | Out-String).Trim()
        if ($out -match 'v?(\d+)') {
            $major = [int]$Matches[1]
            if ($major -ge 20) { return @{ Exe = $cmd.Source; Version = $major } }
            Warn "Node.js $major старее 20 — установите актуальную версию."
        }
    } catch { }
    return $null
}

# --- установка зависимостей по изменению файла (хеш) -----------------------
function Update-IfChanged {
    param([string]$SourceFile, [string]$HashFile, [scriptblock]$Install)
    if (-not (Test-Path $SourceFile)) { return }
    $hash = (Get-FileHash -Path $SourceFile -Algorithm SHA256).Hash
    $prev = if (Test-Path $HashFile) { (Get-Content $HashFile -ErrorAction SilentlyContinue) } else { $null }
    if ($prev -eq $hash) { return }   # уже установлен этот состав — не переустанавливаем
    & $Install
    if ($LASTEXITCODE -ne 0) { Fail "Установка зависимостей завершилась с ошибкой (код $LASTEXITCODE)." }
    Set-Content -Path $HashFile -Value $hash -Encoding UTF8
}

Info "=== Запуск Concert Scout ==="
Info "Каталог проекта: $Root"
Info "Порты: backend=$BackendPort frontend=$FrontendPort"

# --- уже запущено? не создавать дублей -------------------------------------
$backendRunning  = (Test-OwnedProcess (Read-PidFile $BackendPidFile) 'app.main:app')
$frontendRunning = (Test-OwnedProcess (Read-PidFile $FrontendPidFile) 'vite')

if ($backendRunning -and $frontendRunning) {
    Info "Приложение уже запущено — открываю браузер."
    if (-not $env:CONCERT_SCOUT_NO_BROWSER) { Start-Process "http://localhost:$FrontendPort" }
    exit 0
}

# --- проверки окружения ----------------------------------------------------
$python = Resolve-Python
if (-not $python) { Fail "Python 3.11+ не найден. Установите Python и повторите запуск." }
Info "Python: $($python.Version)"

$node = Resolve-Node
if (-not $node) { Fail "Node.js 20+ не найден. Установите Node.js и повторите запуск." }
Info "Node.js: $($node.Version)"

# --- виртуальное окружение backend -----------------------------------------
$VenvPython = Join-Path $BackendDir '.venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
    Info "Создаю виртуальное окружение backend…"
    Push-Location $BackendDir
    try { & $python.Exe -3 -m venv .venv } catch { }
    Pop-Location
    if (-not (Test-Path $VenvPython)) { Fail "Не удалось создать виртуальное окружение в $BackendDir." }
}

Info "Проверяю зависимости backend…"
Update-IfChanged (Join-Path $BackendDir 'requirements.txt') (Join-Path $RunDir 'deps-backend.hash') {
    & $VenvPython -m pip install -r (Join-Path $BackendDir 'requirements.txt')
}

Info "Проверяю зависимости frontend…"
$feHashSrc = Join-Path $FrontendDir 'package-lock.json'
if (-not (Test-Path $feHashSrc)) { $feHashSrc = Join-Path $FrontendDir 'package.json' }
Update-IfChanged $feHashSrc (Join-Path $RunDir 'deps-frontend.hash') {
    Push-Location $FrontendDir
    try { & npm ci } finally { Pop-Location }
}

# --- состояние базы --------------------------------------------------------
$DbPath = Join-Path $Root 'concert_scout.db'
if (Test-Path $DbPath) {
    Info "База данных найдена: $DbPath (миграции применяются при старте backend)."
} else {
    Info "База будет создана при первом старте backend."
}

# --- запуск backend ---------------------------------------------------------
if (-not $backendRunning) {
    $owner = Get-PortOwnerPid $BackendPort
    if ($owner -ne 0 -and -not (Test-OwnedProcess $owner 'app.main:app')) {
        Fail "Порт backend $BackendPort занят посторонним процессом (PID $owner). Освободите порт — чужие процессы не завершаются."
    }
    $bOut = Join-Path $LogsDir 'backend.log'
    Info "Запускаю backend на $($Loopback):$BackendPort…"
    # -u — вывод без буферизации, чтобы логи uvicorn попадали в backend.log сразу.
    $bInner = "`"$VenvPython`" -u -m uvicorn app.main:app --host $Loopback --port $BackendPort >> `"$bOut`" 2>&1"
    $bPid = Start-Detached $bInner $BackendDir
    if ($bPid -eq 0) { Fail "Не удалось запустить backend. Подробности: logs/startup.log." }
    Set-Content -Path $BackendPidFile -Value $bPid -Encoding UTF8
    Info "Ожидаю готовности backend…"
    if (-not (Test-EndpointReady "http://${Loopback}:$BackendPort/api/health")) {
        Fail "Backend не ответил на /api/health за $ReadyTimeoutSec с. См. logs/backend.log."
    }
    Info "Backend готов."
}

# --- запуск frontend --------------------------------------------------------
if (-not $frontendRunning) {
    $owner = Get-PortOwnerPid $FrontendPort
    if ($owner -ne 0 -and -not (Test-OwnedProcess $owner 'vite')) {
        Fail "Порт frontend $FrontendPort занят посторонним процессом (PID $owner). Освободите порт — чужие процессы не завершаются."
    }
    $viteBin = Join-Path $FrontendDir 'node_modules\vite\bin\vite.js'
    if (-not (Test-Path $viteBin)) { Fail "Vite не установлен в $FrontendDir. Выполните npm install." }
    $fOut = Join-Path $LogsDir 'frontend.log'
    Info "Запускаю frontend на $($Loopback):$FrontendPort…"
    # Прокси Vite должен указывать на фактический порт backend (в т.ч. тестовый).
    # Процесс, созданный через WMI, не наследует окружение launcher'а, поэтому
    # BACKEND_URL задаётся внутри cmd-обёртки.
    $backendUrl = "http://${Loopback}:$BackendPort"
    $fInner = "set `"BACKEND_URL=$backendUrl`" && `"$($node.Exe)`" `"$viteBin`" --port $FrontendPort --host $Loopback --strictPort >> `"$fOut`" 2>&1"
    $fPid = Start-Detached $fInner $FrontendDir
    if ($fPid -eq 0) { Fail "Не удалось запустить frontend. Подробности: logs/startup.log." }
    Set-Content -Path $FrontendPidFile -Value $fPid -Encoding UTF8
    Info "Ожидаю готовности frontend…"
    if (-not (Test-EndpointReady "http://${Loopback}:$FrontendPort/" 60)) {
        Fail "Frontend не ответил за 60 с. См. logs/frontend.log."
    }
    Info "Frontend готов."
}

if (-not $env:CONCERT_SCOUT_NO_BROWSER) {
    Start-Process "http://localhost:$FrontendPort"
}
Info "=== Concert Scout запущен: http://localhost:$FrontendPort ==="
Write-Log "Запуск завершён успешно"
exit 0
