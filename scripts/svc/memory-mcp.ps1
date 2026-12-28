# 41012 memory-mcp —— python run.py（uvicorn），端口来自 PORT 环境变量
# 无构建产物，跳过 sha 守卫（解释型服务）
#
# 2026-11-20：现役服务在 D:\code\zhishu-memory；本仓库的 memory-mcp/ 是旧副本，不再从这里起。
# 需要换目录时用 DSH_MEMORY_REPO 覆盖，不要改回 RepoRoot\memory-mcp。
param([switch]$Force)
. "$PSScriptRoot\_common.ps1"

$dir = if ($env:DSH_MEMORY_REPO) { $env:DSH_MEMORY_REPO } else { 'D:\code\zhishu-memory' }
$python = (Get-Command python).Source
$log = Get-SvcLogPath -Name 'memory-mcp'

if (-not (Test-Path (Join-Path $dir 'run.py'))) {
    Write-SvcLog -Path $log -Message "[memory-mcp] [FAIL] 找不到 run.py：$dir（旧副本 memory-mcp/ 已停用，检查 DSH_MEMORY_REPO）"
    exit 3
}

Start-SvcLoop -Name 'memory-mcp' -Port 41012 `
    -FilePath $python -ArgumentList @('run.py') `
    -WorkDir $dir `
    -EnvVars @{ PORT = '41012' } `
    -Force:$Force
