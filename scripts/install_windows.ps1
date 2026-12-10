<#
.SYNOPSIS
  MyInvestmentSystem Windows 一键部署脚本。
  自动检查/安装 Git 与 Docker Desktop，拉取仓库并启动 Docker 服务。
.EXAMPLE
  irm https://raw.githubusercontent.com/lierwang19/MyInvestmentSystem/main/scripts/install_windows.ps1 | iex
#>
& {
    $ErrorActionPreference = "Stop"
    $originalPath = $env:Path
    try {

    $RepoUrl = if ($env:MIS_REPO_URL -and $env:MIS_REPO_URL.Trim()) {
        $env:MIS_REPO_URL.Trim()
    } else {
        "https://github.com/lierwang19/MyInvestmentSystem.git"
    }

    function Normalize-RepoUrl {
        param([string]$Url)
        $u = ($Url -replace "\s+", "").TrimEnd("/")
        if ($u.EndsWith(".git", [System.StringComparison]::OrdinalIgnoreCase)) {
            $u = $u.Substring(0, $u.Length - 4)
        }
        return $u.ToLowerInvariant()
    }

    function Add-MissingPathEntries {
        $current = @($env:Path -split ";" | Where-Object { $_ -and $_.Trim() })
        $existing = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
        foreach ($p in $current) { [void]$existing.Add($p.TrimEnd("\")) }

        $candidates = @(
            ([Environment]::GetEnvironmentVariable("Path", "Machine") -split ";"),
            ([Environment]::GetEnvironmentVariable("Path", "User") -split ";"),
            "$env:ProgramFiles\Git\cmd",
            "$env:ProgramFiles\Docker\Docker\resources\bin",
            "$env:LOCALAPPDATA\Programs\Git\cmd"
        ) | ForEach-Object { $_ } | Where-Object { $_ -and $_.Trim() }

        $added = @()
        foreach ($c in $candidates) {
            $norm = $c.Trim().TrimEnd("\")
            if ($norm -and -not $existing.Contains($norm) -and (Test-Path -LiteralPath $norm)) {
                [void]$existing.Add($norm)
                $added += $norm
            }
        }
        if ($added.Count -gt 0) {
            $env:Path = (@($current) + $added) -join ";"
        }
    }

    function Test-DirectoryWritable {
        param([string]$DirPath)
        try {
            $probeParent = if (Test-Path -LiteralPath $DirPath) { $DirPath } else { Split-Path -Parent $DirPath }
            if (-not $probeParent -or -not (Test-Path -LiteralPath $probeParent)) { return $false }
            $probe = Join-Path $probeParent (".mis_write_probe_" + [Guid]::NewGuid().ToString("N"))
            [System.IO.File]::WriteAllText($probe, "ok")
            Remove-Item -LiteralPath $probe -ErrorAction SilentlyContinue
            return $true
        } catch {
            return $false
        }
    }

    function Resolve-InstallDir {
        if ($env:MIS_INSTALL_DIR -and $env:MIS_INSTALL_DIR.Trim()) {
            return $env:MIS_INSTALL_DIR.Trim()
        }
        try {
            $dInfo = [System.IO.DriveInfo]::new("D")
            if ($dInfo.IsReady -and $dInfo.DriveType -eq [System.IO.DriveType]::Fixed) {
                $candidate = "D:\MyInvestmentSystem"
                if (Test-DirectoryWritable $candidate) {
                    return $candidate
                }
            }
        } catch {}
        return (Join-Path $HOME "MyInvestmentSystem")
    }

    function Test-WingetAvailable {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Write-Host ""
            Write-Host "[错误] 未检测到 winget，无法自动安装缺失软件。" -ForegroundColor Red
            Write-Host "请先在 Microsoft Store 更新「应用安装程序 (App Installer)」，或手动安装 Git 与 Docker Desktop 后重试。" -ForegroundColor Yellow
            return $false
        }
        return $true
    }

    function Invoke-WingetInstall {
        param([string]$PackageId, [string]$DisplayName)
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & winget install --id $PackageId -e --source winget --accept-package-agreements --accept-source-agreements
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        # 0: 成功; -1978335189 (0x8A15002B): 已安装最新版
        if ($code -eq 0 -or $code -eq -1978335189) {
            return "ok"
        }
        # 3010 / 1641 / -1978335135 (0x8A150061) / -1978335134 (0x8A150062): 安装成功但需要重启
        if ($code -in @(3010, 1641, -1978335135, -1978335134)) {
            return "reboot"
        }
        Write-Host "[错误] 安装 $DisplayName 失败（winget 退出码: $code）。请检查网络或管理员授权后重试。" -ForegroundColor Red
        return "failed"
    }

    function Ensure-Git {
        Add-MissingPathEntries
        if (Get-Command git -ErrorAction SilentlyContinue) {
            Write-Host "[OK] 已检测到 Git: $((Get-Command git).Source)" -ForegroundColor Green
            return $true
        }
        Write-Host "[1/4] 未检测到 Git，正在通过 winget 自动安装..." -ForegroundColor Cyan
        if (-not (Test-WingetAvailable)) { return $false }
        $status = Invoke-WingetInstall -PackageId "Git.Git" -DisplayName "Git"
        if ($status -eq "failed") { return $false }
        Add-MissingPathEntries
        if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
            Write-Host "[提示] Git 已安装，请关闭并重新打开 PowerShell 后再次运行同一条命令。" -ForegroundColor Yellow
            return $false
        }
        return $true
    }

    function Test-DockerReady {
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $null = & docker info 2>&1
            return ($LASTEXITCODE -eq 0)
        } catch {
            return $false
        } finally {
            $ErrorActionPreference = $prevEap
        }
    }

    function Ensure-Docker {
        Add-MissingPathEntries
        $installState = "existing"
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
            Write-Host "[2/4] 未检测到 Docker Desktop，正在通过 winget 自动安装（可能需要几分钟并弹出管理员授权）..." -ForegroundColor Cyan
            if (-not (Test-WingetAvailable)) { return $false }
            $installState = Invoke-WingetInstall -PackageId "Docker.DockerDesktop" -DisplayName "Docker Desktop"
            if ($installState -eq "failed") { return $false }
            Add-MissingPathEntries
        } else {
            Write-Host "[OK] 已检测到 Docker CLI: $((Get-Command docker).Source)" -ForegroundColor Green
        }

        if ($installState -eq "reboot" -or -not (Get-Command docker -ErrorAction SilentlyContinue)) {
            Write-Host ""
            Write-Host "[需要重启] Docker Desktop 安装完成，需要重启 Windows 以启用 WSL2 虚拟化。" -ForegroundColor Yellow
            Write-Host "请重启电脑，打开一次 Docker Desktop 完成初始化后，再重新执行同一条命令即可。" -ForegroundColor Yellow
            return $false
        }

        if (-not (Test-DockerReady)) {
            $desktopExe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
            if (Test-Path -LiteralPath $desktopExe) {
                Write-Host "[2/4] Docker 引擎未启动，正在自动启动 Docker Desktop..." -ForegroundColor Cyan
                Start-Process -FilePath $desktopExe | Out-Null
            }
            $maxWaitSec = 180
            $elapsed = 0
            while ($elapsed -lt $maxWaitSec) {
                Start-Sleep -Seconds 5
                $elapsed += 5
                if (Test-DockerReady) { break }
                Write-Host "      等待 Docker 引擎就绪... (${elapsed}s/${maxWaitSec}s)" -ForegroundColor DarkGray
            }
        }

        if (-not (Test-DockerReady)) {
            Write-Host ""
            if ($installState -eq "ok") {
                Write-Host "[需要重启] Docker Desktop 首次安装通常需要重启 Windows（以启用 WSL2 虚拟化）并同意许可协议。" -ForegroundColor Yellow
            } else {
                Write-Host "[提示] Docker 引擎尚未就绪，请检查 Docker Desktop 窗口是否提示同意协议、更新 WSL2 或重启电脑。" -ForegroundColor Yellow
            }
            Write-Host "处理完成后，再次运行同一条一键命令即可自动完成剩余部署。" -ForegroundColor Yellow
            return $false
        }
        Write-Host "[OK] Docker 引擎已就绪。" -ForegroundColor Green
        return $true
    }

    Write-Host "=== MyInvestmentSystem Windows 一键部署 ===" -ForegroundColor Cyan
    if (-not (Ensure-Git)) { return }
    if (-not (Ensure-Docker)) { return }

    $InstallDir = Resolve-InstallDir
    Write-Host "[3/4] 部署目录: $InstallDir" -ForegroundColor Cyan

    $prevEap = $ErrorActionPreference
    if (Test-Path -LiteralPath (Join-Path $InstallDir ".git")) {
        $ErrorActionPreference = "Continue"
        try {
            $existingRemote = (& git -C $InstallDir remote get-url origin 2>&1 | Out-String).Trim()
            $remoteExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($remoteExit -ne 0 -or (Normalize-RepoUrl $existingRemote) -ne (Normalize-RepoUrl $RepoUrl)) {
            Write-Host "[错误] 目标目录 $InstallDir 已存在其他 Git 仓库（origin=$existingRemote），已中止以防覆盖。" -ForegroundColor Red
            Write-Host "如需安装到其他目录，请先设置 `$env:MIS_INSTALL_DIR='D:\OtherDir' 后重试。" -ForegroundColor Yellow
            return
        }
        Write-Host "      检测到已有仓库，正在拉取最新代码..." -ForegroundColor Cyan
        $ErrorActionPreference = "Continue"
        try {
            & git -C $InstallDir pull --ff-only
            $pullExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($pullExit -ne 0) {
            Write-Host "[警告] git pull --ff-only 失败（exit=$pullExit），将继续使用当前本地代码部署。" -ForegroundColor Yellow
        }
    } else {
        if ((Test-Path -LiteralPath $InstallDir) -and (@(Get-ChildItem -LiteralPath $InstallDir -Force).Count -gt 0)) {
            Write-Host "[错误] 目标目录 $InstallDir 已存在且非空（且不是 Git 仓库），已中止以防误删数据。" -ForegroundColor Red
            Write-Host "请清空该目录或设置 `$env:MIS_INSTALL_DIR 后重试。" -ForegroundColor Yellow
            return
        }
        $parentDir = Split-Path -Parent $InstallDir
        if ($parentDir -and -not (Test-Path -LiteralPath $parentDir)) {
            New-Item -ItemType Directory -Force -Path $parentDir | Out-Null
        }
        $ErrorActionPreference = "Continue"
        try {
            & git clone $RepoUrl $InstallDir
            $cloneExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($cloneExit -ne 0 -or -not (Test-Path -LiteralPath (Join-Path $InstallDir ".git"))) {
            Write-Host "[错误] git clone 失败（exit=$cloneExit），请检查网络连接后重试。" -ForegroundColor Red
            return
        }
    }

    # 初始化并同步 pytdx3 等 Git 子模块（Dockerfile 构建必需）
    $ErrorActionPreference = "Continue"
    try {
        & git -C $InstallDir submodule update --init --recursive
        $subExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($subExit -ne 0) {
        Write-Host "[错误] Git 子模块初始化失败（exit=$subExit），请检查网络连接后重试。" -ForegroundColor Red
        return
    }

    # 仅清理旧版部署误建的空目录（绝不删除非空目录）
    $legacyEnrichedDir = Join-Path $InstallDir "market_enriched.csv"
    if ((Test-Path -LiteralPath $legacyEnrichedDir) -and (Get-Item -LiteralPath $legacyEnrichedDir).PSIsContainer) {
        if (@(Get-ChildItem -LiteralPath $legacyEnrichedDir -Force).Count -eq 0) {
            Remove-Item -LiteralPath $legacyEnrichedDir
        }
    }

    $DataDir = Join-Path $InstallDir "data"
    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $DataDir ".tdx_client_empty") | Out-Null

    Write-Host "[4/4] 正在构建并启动 Docker 服务（首次构建约需 2~5 分钟）..." -ForegroundColor Cyan
    Push-Location -LiteralPath $InstallDir
    try {
        $ErrorActionPreference = "Continue"
        try {
            & docker compose up -d --build --wait
            $upExit = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
        }
        if ($upExit -ne 0) {
            Write-Host "[错误] docker compose up 失败（exit=$upExit），请运行 'docker compose logs' 查看详情。" -ForegroundColor Red
            return
        }
    } finally {
        Pop-Location
    }

    $ready = $false
    for ($i = 0; $i -lt 12; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8080/" -UseBasicParsing -TimeoutSec 5
            if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400) {
                $ready = $true
                break
            }
        } catch {}
        Start-Sleep -Seconds 2
    }

    $MarketDb = Join-Path $DataDir "market.db"
    Write-Host ""
    if ($ready) {
        Write-Host "=== 部署完成，服务已就绪 ===" -ForegroundColor Green
    } else {
        Write-Host "=== 容器已启动（页面仍在初始化，请稍候刷新）===" -ForegroundColor Yellow
    }
    if (-not (Test-Path -LiteralPath $MarketDb)) {
        Write-Host "下一步：请将 market.db 复制到以下路径（无需重启容器，系统将在约 10 秒内自动识别）：" -ForegroundColor Yellow
        Write-Host "  $MarketDb" -ForegroundColor White
    } else {
        Write-Host "[OK] 已检测到行情库: $MarketDb" -ForegroundColor Green
    }
    Write-Host "访问地址: http://127.0.0.1:8080" -ForegroundColor Cyan
    } finally {
        $env:Path = $originalPath
    }
}
