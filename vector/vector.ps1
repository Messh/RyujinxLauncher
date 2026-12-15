<#
Vector as a background task of this PC: sends the launcher and emulator logs to
VictoriaLogs. Settings in .env (template: .env.example). See docs/logs.md.

  .\vector.ps1 vl-password-save    ask for the password of VL_USER and keep it encrypted in .env
  .\vector.ps1 vl-password-check   check that it can be decrypted (does not show it)
  .\vector.ps1 vl-test             send one test line, without Vector
  .\vector.ps1 vector-validate     write the real configuration and validate it
  .\vector.ps1 vector-install      validate, then install and start the task (as administrator)
  .\vector.ps1 vector-uninstall    stop and remove the task, the buffer is kept (as administrator)
  .\vector.ps1 vector-status       task state and last log lines
  .\vector.ps1 vector-log          follow Vector's log (Ctrl+C to leave)

Keep this folder where it is after installing: the task points to it.
(secret and run are for Vector and for the task.)
#>
param(
    [Parameter(Mandatory)]
    [ValidateSet('vl-password-save', 'vl-password-check', 'vl-test', 'vector-validate', 'vector-install',
        'vector-uninstall', 'vector-status', 'vector-log', 'secret', 'run')]
    [string]$Command
)
$ErrorActionPreference = 'Stop'

$Task = 'RetroLauncher Vector'
$EnvFile = Join-Path $PSScriptRoot '.env'
$Data = Join-Path $env:ProgramData 'RetroLauncher\vector'   # buffer and read positions; not AppData
$Conf = Join-Path $Data 'vector.yaml'
$Log = Join-Path $Data 'vector.log'
$Me = "$env:USERDOMAIN\$env:USERNAME"

$Settings = @{}
if (Test-Path -LiteralPath $EnvFile) {
    foreach ($line in [IO.File]::ReadAllLines($EnvFile)) {
        if ($line -match '^\s*(\w+)\s*=\s*(.*?)\s*$') { $Settings[$Matches[1]] = $Matches[2] }
    }
}

function Find-Vector {
    $found = Get-Command vector.exe -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $default = Join-Path $env:ProgramFiles 'Vector\bin\vector.exe'
    if (Test-Path -LiteralPath $default) { return $default }
    throw 'Vector is not installed. Get the Windows installer from https://vector.dev/download/'
}

# Encrypted by Windows (DPAPI): only this user on this PC can decrypt it
function Save-Password {
    $secure = Read-Host "Password of $($Settings.VL_USER)" -AsSecureString
    $lines = @()
    if (Test-Path -LiteralPath $EnvFile) {
        $lines = @([IO.File]::ReadAllLines($EnvFile) | Where-Object { $_ -notmatch '^\s*VL_PASSWORD_ENC\s*=' })
    }
    $lines += 'VL_PASSWORD_ENC=' + (ConvertFrom-SecureString $secure)
    [IO.File]::WriteAllLines($EnvFile, [string[]]$lines)   # UTF-8 without BOM
}

function Read-Password {
    if (-not $Settings.VL_PASSWORD_ENC) { throw 'No password saved: .\vector.ps1 vl-password-save' }
    (New-Object Net.NetworkCredential('', (ConvertTo-SecureString $Settings.VL_PASSWORD_ENC))).Password
}

function Assert-Settings {
    if ($Settings.VL_URL -notmatch '^https?://[^\s''"]+$') { throw 'VL_URL is missing or not valid in .env' }
    if ($Settings.VL_USER -notmatch '^[A-Za-z0-9._-]+$') { throw 'VL_USER is missing or not valid in .env' }
    $Settings.VL_URL = $Settings.VL_URL.TrimEnd('/')
    if (-not (Read-Password)) { throw 'The saved password is empty: .\vector.ps1 vl-password-save' }
}

function ConvertTo-YamlText([string]$Text) { "'" + $Text.Replace("'", "''") + "'" }

# A folder name as a literal glob: forward slashes, [ and ] escaped
function ConvertTo-Glob([string]$Dir, [string]$Pattern) {
    ConvertTo-YamlText ((($Dir -replace '[\[\]]', '[$0]') -replace '\\', '/') + '/' + $Pattern)
}

# src/<Name>Launcher.py. Other programs are also called *Launcher.exe
$Launchers = 'Azahar', 'BizHawk', 'Cemu', 'Citron', 'Dolphin', 'DuckStation', 'Eden', 'Gopher64', 'MGBA',
    'MelonDS', 'Mesen', 'PCSX2', 'PPSSPP', 'RetroArch', 'Ryujinx', 'Xemu', 'Yuzu'

# Where the launchers write their logs, seen from the emulator folder (log_dir() in src/)
$LogDirs = 'logs', 'user\log', 'User\Logs', 'portable\Logs', 'portable_data\logs'

# The log folders of every launcher, even one never started (Vector waits for the file), plus
# any folder that already holds one of our logs: a <Name>Path.config puts it somewhere else.
# An emulator without launcher is ignored
function Find-LogDirs {
    $roots = @("$($Settings.LOG_ROOTS)".Split(';') | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if (-not $roots) { throw 'LOG_ROOTS is missing in .env' }
    $found = foreach ($folder in $roots) {
        if (-not (Test-Path -LiteralPath $folder -PathType Container)) { throw "Folder not found: $folder" }
        $files = @(Get-ChildItem -LiteralPath $folder -Recurse -File -Filter '*Launcher.*' -ErrorAction SilentlyContinue)
        $exes = @($files | Where-Object { $_.Extension -eq '.exe' -and
            $Launchers -contains ($_.BaseName -replace 'Launcher$', '') })
        Write-Host "$folder : $($exes.Count) launchers"
        foreach ($exe in $exes) {
            Write-Host "  $($exe.FullName)"
            foreach ($dir in $LogDirs) { Join-Path $exe.DirectoryName $dir }
        }
        $files | Where-Object { $_.Extension -eq '.log' -and
            (Get-Content -LiteralPath $_.FullName -TotalCount 1) -match '=== \w+Launcher: ' } |
            ForEach-Object { $_.DirectoryName }
    }
    $found | Sort-Object -Unique
}

function Write-Config {
    Assert-Settings
    $dirs = @(Find-LogDirs)
    if (-not $dirs) { throw "No <Name>Launcher.exe in $($Settings.LOG_ROOTS)." }
    $secretCommand = 'powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
        '-File', $PSCommandPath, 'secret'
    $values = @{
        '@DATA_DIR@'       = $Data.Replace("'", "''")
        '@SECRET_COMMAND@' = ($secretCommand | ForEach-Object { ConvertTo-YamlText $_ }) -join ', '
        '@LAUNCHER_LOGS@'  = ($dirs | ForEach-Object { ConvertTo-Glob $_ '*Launcher.jsonl' }) -join ', '
        '@EMULATOR_LOGS@'  = ($dirs | ForEach-Object {
            ConvertTo-Glob $_ '*_log.txt'
            ConvertTo-Glob $_ 'Ryujinx_*.log' }) -join ', '
        '@VL_URL@'         = $Settings.VL_URL
        '@VL_USER@'        = $Settings.VL_USER
    }
    $text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'vector.yaml.tmpl'))
    foreach ($key in $values.Keys) { $text = $text.Replace($key, $values[$key]) }

    if (-not (Test-Path -LiteralPath $Data)) {
        New-Item -ItemType Directory -Force $Data | Out-Null
        # vector-install runs as administrator, Vector as the user: both write here
        & icacls.exe $Data /grant "${Me}:(OI)(CI)M" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Could not set the permissions of $Data" }
    }
    [IO.File]::WriteAllText($Conf, $text)   # UTF-8 without BOM
    Write-Host "Configuration written: $Conf"

    & (Find-Vector) validate --no-environment $Conf
    if ($LASTEXITCODE -ne 0) { throw 'Vector rejected the configuration (see above).' }
}

function Send-TestLine {
    Assert-Settings
    $line = @{
        timestamp = (Get-Date).ToUniversalTime().ToString('o'); message = 'Test line (vl-test)'
        job = 'retro-launcher'; kind = 'test'; level = 'info'; host = $env:COMPUTERNAME
    } | ConvertTo-Json -Compress
    $login = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("$($Settings.VL_USER):$(Read-Password)"))
    $query = '_stream_fields=job,host,kind&_msg_field=message&_time_field=timestamp'
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Method Post -Body $line `
        -Uri "$($Settings.VL_URL)/insert/jsonline?$query" `
        -ContentType 'application/stream+json' -Headers @{ Authorization = "Basic $login" } | Out-Null
    Write-Host "OK: test line sent to $($Settings.VL_URL). Find it with: job:retro-launcher kind:test"
}

# Only ours: the PC may run Vector for something else too
function Get-OwnProcess([string]$Name, [string]$Text) {
    Get-CimInstance Win32_Process -Filter "Name='$Name'" |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Text) }
}

function Stop-Vector {
    Stop-ScheduledTask -TaskName $Task -ErrorAction SilentlyContinue
    # First the loop of "run", which would start Vector again
    @(Get-OwnProcess 'powershell.exe' "`"$PSCommandPath`" run") + @(Get-OwnProcess 'vector.exe' $Conf) |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Assert-Admin {
    $who = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $who.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Open PowerShell as administrator and try again.'
    }
}

switch ($Command) {
    'vl-password-save' { Save-Password; Write-Host "Password saved, encrypted, in $EnvFile" }
    'vl-password-check' { Read-Password | Out-Null; Write-Host 'The password can be decrypted.' }
    'vl-test' { Send-TestLine }
    'vector-validate' { Write-Config }
    'vector-install' {
        Assert-Admin
        Write-Config
        Stop-Vector
        Register-ScheduledTask -Force -TaskName $Task `
            -Action (New-ScheduledTaskAction -Execute 'conhost.exe' -Argument `
                "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" run") `
            -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $Me) `
            -Principal (New-ScheduledTaskPrincipal -UserId $Me -LogonType Interactive) `
            -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                -ExecutionTimeLimit ([TimeSpan]::Zero)) | Out-Null
        Start-ScheduledTask -TaskName $Task
        Start-Sleep -Seconds 10
        if (-not (Get-OwnProcess 'vector.exe' $Conf)) {
            Get-Content -LiteralPath $Log -Tail 15 -ErrorAction SilentlyContinue
            throw 'Vector did not stay running (its last lines are above).'
        }
        Write-Host 'Vector is running, now and at every logon.'
    }
    'vector-uninstall' {
        Assert-Admin
        Stop-Vector
        Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "Vector uninstalled. $Data (buffer and read positions) is kept."
    }
    'vector-status' {
        if (Get-OwnProcess 'vector.exe' $Conf) { Write-Host 'Vector is RUNNING' }
        else { Write-Host 'Vector is STOPPED: run vector-install again' }
        Get-ScheduledTask -TaskName $Task | Format-List TaskName, State
        Get-ScheduledTaskInfo -TaskName $Task | Format-List LastRunTime, LastTaskResult
        Get-Content -LiteralPath $Log -Tail 15 -ErrorAction SilentlyContinue
    }
    'vector-log' { Get-Content -LiteralPath $Log -Tail 50 -Wait }
    'secret' {
        # Vector's exec protocol; the request on stdin is ignored, only this secret is ever given
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false
        @{ VL_PASSWORD = @{ value = (Read-Password); error = $null } } | ConvertTo-Json -Compress
    }
    'run' {
        $vector = Find-Vector
        while ($true) {   # started again if it ever stops
            Start-Process $vector -ArgumentList "--config `"$Conf`"" -NoNewWindow -Wait `
                -RedirectStandardError $Log -RedirectStandardOutput "$Log.out"
            Start-Sleep -Seconds 30
        }
    }
}
