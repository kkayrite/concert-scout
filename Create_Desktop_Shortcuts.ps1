#Requires -Version 5.1
<#
    Create_Desktop_Shortcuts.ps1 — создаёт на рабочем столе ярлыки запуска,
    остановки и перезапуска Concert Scout. Используется собственная иконка,
    если она присутствует в проекте; иначе — стандартная.
#>
$ErrorActionPreference = 'Stop'

$Root = $PSScriptRoot
$Desktop = [Environment]::GetFolderPath('Desktop')

# Ищем собственную иконку в типичных местах проекта.
$IconCandidates = @(
    (Join-Path $Root 'concert-scout.ico'),
    (Join-Path $Root 'frontend\public\icon.ico'),
    (Join-Path $Root 'frontend\public\favicon.ico')
)
$Icon = $IconCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1

$Shortcuts = @(
    @{ Name = 'Concert Scout — Запуск';    Target = 'Start_Concert_Scout.bat' },
    @{ Name = 'Concert Scout — Остановка'; Target = 'Stop_Concert_Scout.bat' },
    @{ Name = 'Concert Scout — Перезапуск';Target = 'Restart_Concert_Scout.bat' }
)

$shell = New-Object -ComObject WScript.Shell
$created = @()
foreach ($sc in $Shortcuts) {
    $bat = Join-Path $Root $sc.Target
    if (-not (Test-Path $bat)) {
        Write-Host "Пропущено (нет файла): $($sc.Target)" -ForegroundColor Yellow
        continue
    }
    $lnkPath = Join-Path $Desktop ($sc.Name + '.lnk')
    $lnk = $shell.CreateShortcut($lnkPath)
    $lnk.TargetPath = $bat
    $lnk.WorkingDirectory = $Root
    $lnk.Description = $sc.Name
    $lnk.WindowStyle = 1
    if ($Icon) { $lnk.IconLocation = "$Icon,0" }
    $lnk.Save()
    $created += $lnkPath
    Write-Host "Создан ярлык: $lnkPath"
}

if ($created.Count -eq 0) {
    Write-Host 'Не создано ни одного ярлыка.' -ForegroundColor Red
    exit 1
}
Write-Host "Готово: $($created.Count) ярлык(ов) на рабочем столе."
if ($Icon) { Write-Host "Иконка: $Icon" } else { Write-Host 'Собственная иконка не найдена — использована стандартная.' }
exit 0
