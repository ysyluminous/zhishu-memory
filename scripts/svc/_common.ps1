# 智枢本地常驻服务的公共函数（被 scripts/svc/*.ps1 点引用）
# 设计要点：
#   1) 端口被占 → 退出码 2，**不在包装脚本里重试**（避免每分钟刷日志）
#   2) 构建产物与当前 HEAD 不一致 → 退出码 3，拒绝启动（可用 -Force 跳过并留日志）
#   3) 其它失败 → 最多重试 5 次，间隔 60 秒
#   4) 日志：每天一个文件，单文件 > 50MB 先截断，保留 14 天，只删自己命名的文件

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$script:RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path

function Get-SvcLogDir {
    if ($env:ZHISHU_SVC_LOG_DIR) { return $env:ZHISHU_SVC_LOG_DIR }
    return (Join-Path $env:USERPROFILE '.dsh\bot\workspace\logs\svc')
}

function Get-SvcLogPath {
    param([Parameter(Mandatory)][string]$Name)
    $dir = Get-SvcLogDir
    if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    # 只清理「自己命名」的旧文件：<Name>-YYYYMMDD.log
    $pattern = Join-Path $dir "$Name-*.log"
    Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
        Remove-Item -Force -ErrorAction SilentlyContinue
    $path = Join-Path $dir ("{0}-{1}.log" -f $Name, (Get-Date).ToString('yyyyMMdd'))
    if ((Test-Path $path) -and ((Get-Item $path).Length -gt 50MB)) {
        Add-Content -Path $path -Value ("[{0}] [truncated] 单文件超过 50MB，已截断" -f (Get-Date -Format 's'))
        Clear-Content -Path $path -Force
    }
    return $path
}

function Write-SvcLog {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Message
    )
    $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $Path -Value $line
    Write-Host $line
}

function Find-PortOwner {
    param([Parameter(Mandatory)][int]$Port)
    $conn = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { return [int]$conn.OwningProcess }
    return $null
}

function Get-RepoHead {
    param([string]$RepoRoot)
    Push-Location $RepoRoot
    try {
        $sha = (& git rev-parse HEAD 2>$null)
        if ($LASTEXITCODE -ne 0) { return $null }
        return ($sha | Select-Object -First 1).Trim()
    } finally { Pop-Location }
}

# 校验构建产物对应的 sha 与当前 HEAD 一致
function Assert-BuildSha {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][string]$ShaFile,
        [Parameter(Mandatory)][string]$LogPath,
        [switch]$Force
    )
    $head = Get-RepoHead -RepoRoot $script:RepoRoot
    if (-not $head) {
        Write-SvcLog -Path $LogPath -Message "[$Name] [FAIL] 取不到 git HEAD，无法校验构建 sha"
        return $false
    }
    if (-not (Test-Path $ShaFile)) {
        if ($Force) {
            Write-SvcLog -Path $LogPath -Message "[$Name] [WARN] 缺构建标记 $ShaFile，-Force 放行（日志留痕）"
            return $true
        }
        Write-SvcLog -Path $LogPath -Message "[$Name] [FAIL] 缺构建标记 $ShaFile：这个目录没有按本脚本构建过，拒绝启动"
        return $false
    }
    $built = (Get-Content $ShaFile -Raw).Trim()
    if ($built -eq $head) {
        Write-SvcLog -Path $LogPath -Message "[$Name] 构建 sha 与 HEAD 一致：$($head.Substring(0,8))"
        return $true
    }
    if ($Force) {
        Write-SvcLog -Path $LogPath -Message "[$Name] [WARN] 构建 sha=$($built.Substring(0,8)) ≠ HEAD=$($head.Substring(0,8))，-Force 放行（跑的可能是旧产物）"
        return $true
    }
    Write-SvcLog -Path $LogPath -Message "[$Name] [FAIL] 构建 sha=$($built.Substring(0,8)) ≠ HEAD=$($head.Substring(0,8))，拒绝启动（先 build，或确认后用 -Force）"
    return $false
}

# 主循环：检查端口 → 校验 sha → 起子进程 → 等退出 → 按退出码决定是否重试
function Start-SvcLoop {
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][int]$Port,
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [Parameter(Mandatory)][string]$WorkDir,
        [string]$ShaFile,
        [hashtable]$EnvVars = @{},
        [switch]$Force,
        [int]$MaxRetries = 5
    )
    $log = Get-SvcLogPath -Name $Name
    Write-SvcLog -Path $log -Message "== $Name 启动请求：port=$Port dir=$WorkDir exe=$FilePath"

    if ($ShaFile) {
        if (-not (Assert-BuildSha -Name $Name -ShaFile $ShaFile -LogPath $log -Force:$Force)) { exit 3 }
    } else {
        Write-SvcLog -Path $log -Message "[$Name] [WARN] 本服务没有构建标记（解释型/直跑二进制），跳过 sha 守卫"
    }

    foreach ($k in $EnvVars.Keys) { Set-Item -Path "Env:$k" -Value $EnvVars[$k] }

    $attempt = 0
    while ($true) {
        $owner = Find-PortOwner -Port $Port
        if ($owner) {
            Write-SvcLog -Path $log -Message "[$Name] [FAIL] 端口 $Port 已被 PID $owner 占用，退出且不重试（不静默换端口）"
            exit 2
        }

        $attempt++
        Write-SvcLog -Path $log -Message "[$Name] 启动第 $attempt 次：$FilePath $($ArgumentList -join ' ')"
        $errLog = $log -replace '\.log$', '.err.log'
        $p = Start-Process -FilePath $FilePath -ArgumentList $ArgumentList -WorkingDirectory $WorkDir `
            -RedirectStandardOutput $log -RedirectStandardError $errLog -NoNewWindow -PassThru
        $p.WaitForExit()
        $code = $p.ExitCode
        Write-SvcLog -Path $log -Message "[$Name] 子进程退出，exit=$code"

        if ($code -eq 0) { Write-SvcLog -Path $log -Message "[$Name] 正常退出，不重启"; exit 0 }
        if ($attempt -ge $MaxRetries) {
            Write-SvcLog -Path $log -Message "[$Name] [FAIL] 已重试 $attempt 次仍失败，放弃（看 $errLog）"
            exit 1
        }
        Write-SvcLog -Path $log -Message "[$Name] 60 秒后重试（$attempt/$MaxRetries）"
        Start-Sleep -Seconds 60
    }
}
