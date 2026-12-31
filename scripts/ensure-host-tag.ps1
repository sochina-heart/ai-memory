# 确保本机有稳定的 AI_MEMORY_HOST_TAG。
# 已有合法值就复用；没有则按已确认机器映射取值，未知机器再生成新 UUID。
# 写入 %USERPROFILE%\.ai-memory-hook\host-id，并同步到用户环境变量。
$ErrorActionPreference = "Stop"

$HostIdRe = '^(win|linux|wsl|vm-win|vm-linux)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
$HookDir = Join-Path $env:USERPROFILE ".ai-memory-hook"
$HostFile = Join-Path $HookDir "host-id"

function Normalize-HostId([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return "" }
    return $Value.Trim().ToLowerInvariant()
}

function Test-HostId([string]$Value) {
    return (Normalize-HostId $Value) -match $HostIdRe
}

function Get-LegacyTag {
    $name = $env:COMPUTERNAME
    if ([string]::IsNullOrWhiteSpace($name)) { $name = "host" }
    if ($name.Length -gt 12) { $name = $name.Substring(0, 12) }
    return ("ws-win32-" + $name).ToLowerInvariant()
}

function Get-MappedId([string]$Legacy) {
    switch ($Legacy) {
        "ws-win32-wrathfist" { return "win-48c05f86-7475-4d82-bbca-838a6c44728b" }
        "ws-win11-company" { return "win-c276b89c-6ce0-4ea8-8f53-2e4029e36c68" }
        default { return $null }
    }
}

function Get-Prefix {
    $model = ""
    try {
        $model = [string](Get-CimInstance -ClassName Win32_ComputerSystem).Model
    } catch {
        $model = ""
    }
    if ($model -match "Virtual|VMware|KVM|VirtualBox|Hyper-V|QEMU") {
        return "vm-win"
    }
    return "win"
}

function Read-Existing {
    $candidates = @(
        $env:AI_MEMORY_HOST_TAG,
        [Environment]::GetEnvironmentVariable("AI_MEMORY_HOST_TAG", "User")
    )
    if (Test-Path $HostFile) {
        $candidates += Get-Content -Path $HostFile -Raw
    }
    foreach ($item in $candidates) {
        $id = Normalize-HostId $item
        if (Test-HostId $id) { return $id }
    }
    return $null
}

$legacy = Get-LegacyTag
$action = "reuse"
$id = Read-Existing
if (-not $id) {
    $id = Get-MappedId $legacy
    if ($id) {
        $action = "mapped"
    } else {
        $id = (Get-Prefix) + "-" + [guid]::NewGuid().ToString()
        $action = "generated"
    }
}
$id = Normalize-HostId $id
if (-not (Test-HostId $id)) {
    throw "机器 ID 非法：$id"
}

New-Item -ItemType Directory -Force -Path $HookDir | Out-Null
Set-Content -Path $HostFile -Value $id -Encoding ascii
[Environment]::SetEnvironmentVariable("AI_MEMORY_HOST_TAG", $id, "User")
$env:AI_MEMORY_HOST_TAG = $id

Write-Output "AI_MEMORY_HOST_TAG=$id"
Write-Output "action=$action"
Write-Output "legacy=$legacy"
Write-Output "file=$HostFile"
