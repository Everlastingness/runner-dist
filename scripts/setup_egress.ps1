param(
    [string]$Core = "awg",        # first protocol: awg | wg | masque | masque-h2
    [int]$Port = 7890,            # mixed-port of the single WARP egress
    [int]$ReadyTimeoutSec = 60    # per-protocol wait
)

# One runner = ONE WARP egress (Cloudflare keeps a single active session per public IP).
# Downloads XEHN (https://github.com/hezhanleiok/xehn), registers/brings up WARP on
# 127.0.0.1:$Port, verifies Twitch is reachable through it, then exports PROXY_SERVER.
# Must run in the SAME workflow step as the registration (background tunnels die between steps).
# NOTE: keep this file ASCII-only.

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

function Test-Twitch([int]$p) {
    foreach ($u in @("https://www.twitch.tv/", "https://api.ipify.org")) {
        try {
            $r = Invoke-WebRequest -Uri $u -Proxy "http://127.0.0.1:$p" -TimeoutSec 12 -UseBasicParsing -MaximumRedirection 3
            if ($r.StatusCode -ge 200 -and $r.StatusCode -lt 400) { return $true }
        } catch {
            if ($_.Exception.Response) {
                $c = [int]$_.Exception.Response.StatusCode
                if ($c -ge 200 -and $c -lt 400) { return $true }
            }
        }
    }
    return $false
}

function Test-Egress([int]$p) {
    if (-not (Test-Twitch $p)) { return $false }
    Start-Sleep -Seconds 3
    return (Test-Twitch $p)
}

function Get-ExitIp([int]$p) {
    foreach ($u in @("https://api.ipify.org", "https://ifconfig.me/ip")) {
        try {
            $r = Invoke-WebRequest -Uri $u -Proxy "http://127.0.0.1:$p" -TimeoutSec 8 -UseBasicParsing
            if ($r.Content) { return ([string]$r.Content).Trim() }
        } catch { }
    }
    return $null
}

Write-Host "== egress: XEHN WARP on 127.0.0.1:$Port (proto chain starts at $Core) =="

$work = $env:RUNNER_TEMP
if (-not $work) { $work = (Get-Location).Path }

# 1) reuse the cached package first (actions/cache persists ./xehn-cache)
$exeDir = Join-Path (Get-Location).Path "xehn-cache"
$exe = $null
if (Test-Path $exeDir) {
    $exe = Get-ChildItem $exeDir -Recurse -Filter xehn.exe -ErrorAction SilentlyContinue | Select-Object -First 1
}
if ($exe) {
    Write-Host "reuse cached xehn: $($exe.FullName)"
} else {
    # 2) resolve the release asset: token API first, then scrape HTML (anonymous API is 60/h)
    function Resolve-XehnZip {
        if ($env:GITHUB_TOKEN) {
            try {
                $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/hezhanleiok/xehn/releases/latest" `
                    -Headers @{ "User-Agent" = "twreg-ruyijs-actions"; "Authorization" = "Bearer $($env:GITHUB_TOKEN)"; "Accept" = "application/vnd.github+json" }
                $a = $rel.assets | Where-Object { $_.name -like "*.zip" } | Select-Object -First 1
                if ($a) { return @{ url = $a.browser_download_url; name = $a.name } }
            } catch {
                Write-Host "GitHub API failed, falling back to HTML: $($_.Exception.Message.Split([char]10)[0])"
            }
        }
        try {
            $r = Invoke-WebRequest -Uri "https://github.com/hezhanleiok/xehn/releases/latest" `
                -MaximumRedirection 0 -SkipHttpErrorCheck -UseBasicParsing
            $loc = "$($r.Headers.Location)"
            if (-not $loc) { return $null }
            $tag = ($loc -split "/tag/")[-1]
            $assets = (Invoke-WebRequest -Uri "https://github.com/hezhanleiok/xehn/releases/expanded_assets/$tag" -UseBasicParsing).Content
            $m = [regex]::Match($assets, 'href="([^"]*\.zip)"')
            if ($m.Success) {
                return @{ url = "https://github.com" + $m.Groups[1].Value; name = (Split-Path $m.Groups[1].Value -Leaf) }
            }
        } catch {
            Write-Host "HTML scrape failed: $($_.Exception.Message.Split([char]10)[0])"
        }
        return $null
    }

    $asset = Resolve-XehnZip
    if (-not $asset) { Write-Host "::error::cannot resolve xehn release (API rate limited and HTML scrape failed)"; exit 1 }
    Write-Host "downloading XEHN $($asset.name)"
    $zip = Join-Path $work "xehn.zip"
    Invoke-WebRequest -Uri $asset.url -OutFile $zip -UseBasicParsing
    $exeDir = Join-Path (Get-Location).Path "xehn-cache"
    # Windows PowerShell 5.1 + .NET Framework cannot use Expand-Archive -Force
    # (it calls the 3-arg ExtractToDirectory overload). Remove the directory and
    # use the 2-arg ZipFile API instead.
    if (Test-Path $exeDir) { Remove-Item -Path $exeDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $exeDir | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::ExtractToDirectory($zip, $exeDir)
    $exe = Get-ChildItem $exeDir -Recurse -Filter xehn.exe | Select-Object -First 1
    if (-not $exe) { Write-Host "::error::xehn.exe not found after unzip"; exit 1 }
}
$corePath = Join-Path $exe.Directory.FullName "core\mihomo.exe"
$coreArg = @()
if (Test-Path $corePath) { $coreArg = @("-core", $corePath) }
Write-Host "xehn: $($exe.FullName)"

$chain = @($Core)
foreach ($x in @("masque-h2", "wg", "masque")) {
    if ($chain -notcontains $x) { $chain += $x }
}
Write-Host "protocol chain: $($chain -join ' -> ')"

$warpHome = Join-Path $work "xehn_home"
New-Item -ItemType Directory -Force -Path $warpHome | Out-Null
$env:WARP_CLIENT_HOME = $warpHome

$ok = $false
foreach ($proto in $chain) {
    Write-Host "== connect -p $proto =="
    $connectArgs = @("connect", "-p", $proto, "--mixed-port", "$Port", "--api-port", "9090", "--no-proxy") + $coreArg
    try {
        Start-Process -FilePath $exe.FullName -ArgumentList $connectArgs -NoNewWindow -PassThru `
            -RedirectStandardOutput (Join-Path $warpHome "connect_$proto.out") `
            -RedirectStandardError (Join-Path $warpHome "connect_$proto.err") | Out-Null
    } catch {
        Write-Host "   launch failed: $($_.Exception.Message)"
    }
    $w = 0
    while ($w -lt $ReadyTimeoutSec) {
        Start-Sleep -Seconds 3
        $w += 3
        if (Test-Egress $Port) { $ok = $true; break }
    }
    if ($ok) { break }
    Write-Host "   proto=$proto not ready in ${ReadyTimeoutSec}s"
    foreach ($f in @("connect_$proto.out", "connect_$proto.err")) {
        $p = Join-Path $warpHome $f
        if (Test-Path $p) { Get-Content $p -Tail 10 | ForEach-Object { Write-Host "     $_" } }
    }
    try { & $exe.FullName disconnect 2>&1 | Out-Null } catch { }
    Start-Sleep -Seconds 2
}

if (-not $ok) { Write-Host "::error::WARP egress could not be established on port $Port"; exit 1 }

$ip = Get-ExitIp $Port
Write-Host "== WARP egress ready: 127.0.0.1:$Port exit=$ip =="
"WARP_EGRESS_IP=$ip" | Out-File -FilePath (Join-Path $work "egress_ip.txt") -Encoding utf8

# export for the python process launched in the same step
$env:PROXY_SERVER = "http://127.0.0.1:$Port"
if ($env:GITHUB_ENV) { "PROXY_SERVER=http://127.0.0.1:$Port" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8 }
Write-Host "PROXY_SERVER=http://127.0.0.1:$Port"
exit 0
