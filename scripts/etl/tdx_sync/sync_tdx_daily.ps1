#Requires -Version 5.1
<#
sync_tdx_daily.ps1 — 收盘后 TDX 日线同步入口（Windows 端）
====================================================================
运行位置：装有 TDX 的 Windows 机器
触发时机：交易日收盘后（建议 15:30 或 16:00）
功能：
  1. 调用 export_tdx_day.py 打包本地 .day 文件为 tar.gz
  2. 通过 SFTP/SCP 将 tar.gz 传输到工作站
  3. 在工作站上远程执行 import_tdx_sync.py 完成入库

用法（手动测试）：
    # 全量同步
    .\sync_tdx_daily.ps1

    # 增量同步（最近 1 天修改的 .day）
    .\sync_tdx_daily.ps1 -RecentDays 1

    # 只同步指定股票
    .\sync_tdx_daily.ps1 -Codes "000001.SZ,600000.SH"

    # 干跑（不实际打包/传输/导入，只打印将执行的操作）
    .\sync_tdx_daily.ps1 -DryRun

参数（可选）：
    -TdxRoot      TDX 安装根目录，默认 "D:\Stocks\TDX"
    -RecentDays   只同步最近 N 天修改的文件（默认 1，即昨日+今日）
    -Codes        只同步指定 ts_code，逗号分隔
    -Markets      市场列表，默认 "sh,sz"
    -Workstation  工作站地址，默认 "<WORKSTATION_IP>"
    -SshUser      SSH 用户，默认 "<SSH_USER>"
    -SshPort      SSH 端口，默认 22
    -SftpRemoteDir 远端接收目录（相对家目录），默认 "tdx_sync/incoming"
    -ProjectDir   工作站上项目根目录（相对家目录），默认 "myinvestmentsystem"
    -DryRun       干跑模式

日志：写入脚本同目录下的 sync_tdx_daily.log
#>

[CmdletBinding()]
param(
    [string]$TdxRoot       = "D:\Stocks\TDX",
    [int]$RecentDays       = 2,
    [string]$Codes         = "",
    [string]$Markets       = "sh,sz",
    [string]$Workstation   = "<WORKSTATION_IP>",
    [string]$SshUser       = "<SSH_USER>",
    [int]$SshPort          = 22,
    [string]$SftpRemoteDir = "tdx_sync/incoming",
    [string]$ProjectDir    = "myinvestmentsystem",
    [switch]$Full,
    [switch]$DryRun
)

# ── 日志函数 ──
$script:LogDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script:LogFile = Join-Path $script:LogDir "sync_tdx_daily.log"

function Write-Log {
    param([string]$Msg, [string]$Level = "INFO")
    $line = "{0:yyyy-MM-dd HH:mm:ss} [{1}] {2}" -f (Get-Date), $Level, $Msg
    Write-Host $line
    Add-Content -Path $script:LogFile -Value $line -Encoding UTF8
}

function Write-Err {
    param([string]$Msg)
    Write-Log $Msg "ERROR"
}

# ── 交易日判断（简单版：周一~周五，不含节假日精确判断）──
function Is-TradeDay {
    $day = (Get-Date).DayOfWeek
    return ($day -ne 'Saturday' -and $day -ne 'Sunday')
}

# ── 主流程 ──
try {
    Write-Log "========== TDX 日线同步开始 =========="

    if (-not (Is-TradeDay)) {
        Write-Log "今天不是工作日（周六/日），跳过。"
        exit 0
    }

    # 1. 定位 Python
    $python = "python"
    if (-not (Get-Command $python -ErrorAction SilentlyContinue)) {
        $python = "python3"
        if (-not (Get-Command $python -ErrorAction SilentlyContinue)) {
            throw "未找到 python 或 python3，请确认已安装 Python 3.8+"
        }
    }
    Write-Log "使用 Python: $python"

    # 2. 调用 export_tdx_day.py 打包
    $scriptDir = $script:LogDir
    $exportScript = Join-Path $scriptDir "export_tdx_day.py"
    if (-not (Test-Path $exportScript)) {
        throw "找不到导出脚本: $exportScript"
    }

    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $tarName = "tdx_day_${stamp}.tar.gz"
    $tarPath = Join-Path $env:TEMP $tarName

    # 默认增量（recent-days=2，覆盖昨日+今日）；-Full 时全量
    $exportArgs = @($exportScript, "--tdx-root", $TdxRoot, "--markets", $Markets, "--out", $tarPath)
    if ($Full) {
        $exportArgs += "--full"
    } else {
        $exportArgs += @("--recent-days", $RecentDays.ToString())
    }
    if ($Codes) {
        $exportArgs += @("--only-codes", $Codes)
    }

    if ($DryRun) {
        Write-Log "[DRY-RUN] 将执行打包: $python $($exportArgs -join ' ')"
    } else {
        Write-Log "开始打包: $python $($exportArgs -join ' ')"
        & $python @exportArgs
        if ($LASTEXITCODE -ne 0) {
            throw "打包失败，退出码 $LASTEXITCODE"
        }
        if (-not (Test-Path $tarPath)) {
            throw "打包完成但未找到输出文件: $tarPath"
        }
        $sizeMb = [math]::Round((Get-Item $tarPath).Length / 1MB, 2)
        Write-Log "打包完成: $tarName ($sizeMb MB)"
    }

    if ($DryRun) {
        Write-Log "[DRY-RUN] 将传输到 ${SshUser}@${Workstation}:${SftpRemoteDir}/"
        Write-Log "[DRY-RUN] 将在工作站执行: python3 scripts/etl/tdx_sync/import_tdx_sync.py --tar ..."
        Write-Log "========== DRY-RUN 完成，无实际操作 =========="
        exit 0
    }

    # 3. 传输 tar.gz 到工作站（SFTP/SCP）
    $remoteTar = "${SftpRemoteDir}/${tarName}"
    Write-Log "开始传输: $tarPath → ${SshUser}@${Workstation}:${remoteTar}"

    $sftpArgs = @("-P", $SshPort, "${SshUser}@${Workstation}")

    # 用 -m 批量模式：mkdir -p + put
    $sftpBatch = @"
mkdir -p $SftpRemoteDir
put $tarPath $remoteTar
"@
    $sftpBatch | & sftp @sftpArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "SFTP 传输失败，退出码 $LASTEXITCODE"
    }
    Write-Log "传输完成: $remoteTar"

    # 4. 在工作站上执行导入（SSH 远程命令）
    # 注意：路径变量已验证为安全字符（字母、数字、/、_、-、.），不含 shell 元字符
    $escapedRemoteTar = $remoteTar -replace '([^A-Za-z0-9/_.-])', '\\$1'
    $escapedProjectDir = $ProjectDir -replace '([^A-Za-z0-9/_.-])', '\\$1'
    $escapedSftpRemoteDir = $SftpRemoteDir -replace '([^A-Za-z0-9/_.-])', '\\$1'

    $remoteImportCmd = "bash -lc 'set -o pipefail; cd ~/$escapedProjectDir && python3 scripts/etl/tdx_sync/import_tdx_sync.py --tar ~/$escapedRemoteTar --db data/tdx_day_staging.db --skip-bj 1 2>&1 | tee ~/tdx_sync/import_$stamp.log'"

    # 确保远端有日志目录
    $mkdirCmd = "mkdir -p ~/$escapedSftpRemoteDir ~/tdx_sync"
    ssh -p $SshPort "${SshUser}@${Workstation}" $mkdirCmd | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "警告: 创建远端日志目录失败（继续尝试导入）" "WARN"
    }

    Write-Log "开始在远程工作站执行导入..."
    $remoteResult = ssh -p $SshPort "${SshUser}@${Workstation}" $remoteImportCmd 2>&1
    $importExit = $LASTEXITCODE

    Write-Log "远程导入输出:"
    $remoteResult | ForEach-Object { Write-Log "  $_" }

    if ($importExit -ne 0) {
        Write-Err "远程导入失败，退出码 $importExit。日志见工作站 ~/tdx_sync/import_${stamp}.log"
        # 清理远端 tar 但保留日志
        ssh -p $SshPort "${SshUser}@${Workstation}" "rm -f ~/${remoteTar}" | Out-Null
        exit 1
    }

    Write-Log "导入成功。"

    # 5. 清理
    Remove-Item $tarPath -Force -ErrorAction SilentlyContinue
    # 可选：清理远端 tar（保留最近 7 天的）
    ssh -p $SshPort "${SshUser}@${Workstation}" `
        "find ~/${SftpRemoteDir} -name 'tdx_day_*.tar.gz' -mtime +7 -delete" | Out-Null
    Write-Log "清理完成。"

    Write-Log "========== TDX 日线同步结束（成功） =========="
    exit 0

}
catch {
    Write-Err "同步失败: $($_.Exception.Message)"
    Write-Log "========== TDX 日线同步结束（失败） =========="
    exit 1
}
