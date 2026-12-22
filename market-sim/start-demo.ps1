# 一键启动「彩排」公网演示：生产伺服 + Cloudflare 隧道
# 用法：右键用 PowerShell 运行，或在终端里执行 .\start-demo.ps1
# 停止：关掉弹出的两个窗口即可（或结束 python / cloudflared 进程）

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

# 1) 启动应用（API + 网页同端口，日志写到临时目录，避免管道掐死进程）
Start-Process -FilePath ".\.venv\Scripts\python.exe" `
    -ArgumentList "scripts\serve_prod.py --host 127.0.0.1 --port 8000" `
    -RedirectStandardOutput "$env:TEMP\rehearsal-serve.log" `
    -RedirectStandardError "$env:TEMP\rehearsal-serve-err.log" `
    -WindowStyle Minimized

# 2) 等服务就绪再开隧道（否则访客可能先看到 502）
$ready = $false
for ($i = 0; $i -lt 20; $i++) {
    try {
        $null = Invoke-WebRequest -Uri "http://127.0.0.1:8000/healthz" -UseBasicParsing -TimeoutSec 2
        $ready = $true; break
    } catch { Start-Sleep 1 }
}
if (-not $ready) { Write-Host "服务没起来，看 $env:TEMP\rehearsal-serve-err.log"; exit 1 }

# 3) 开隧道；公网地址会打印在这个窗口里（每次启动都会变）
Write-Host "服务已就绪，正在开隧道……公网地址见下方窗口（https://xxxx.trycloudflare.com）"
Start-Process -FilePath "C:\Program Files (x86)\cloudflared\cloudflared.exe" `
    -ArgumentList "tunnel --url http://127.0.0.1:8000"
