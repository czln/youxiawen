#Requires -Version 5.1
[CmdletBinding(DefaultParameterSetName='Install')]
param(
    [Parameter(ParameterSetName='Check')][switch]$VerifyOnly,
    [Parameter(ParameterSetName='Remove')][switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Assert-OrdinaryPath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "路径包含链接，已停止操作。 $Path"
    }
}

function Get-PackageFiles([string]$Folder) {
    Assert-OrdinaryPath $Folder
    $manifest = Join-Path $Folder 'SHA256SUMS'
    Assert-OrdinaryPath $manifest
    $files = @{}
    foreach ($row in Get-Content -LiteralPath $manifest -Encoding UTF8) {
        if ($row -notmatch '^([0-9a-fA-F]{64})  ([^\\:*?"<>|]+)$') { throw '校验清单无效。' }
        $expected = $Matches[1]
        $relative = $Matches[2]
        $path = $Folder
        foreach ($part in $relative.Split('/')) {
            if (!$part -or $part -match '[. ]$' -or $part -ne $part.Trim()) { throw "非法路径 $relative" }
            $path = Join-Path $path $part
            Assert-OrdinaryPath $path
        }
        if ($files.ContainsKey($relative) -or $relative -eq 'SHA256SUMS' -or
            !(Test-Path -LiteralPath $path -PathType Leaf) -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $expected) {
            throw "文件不完整或已更改。 $relative"
        }
        $files[$relative] = $expected
    }
    foreach ($name in @('Youxiawen.exe','YouxiawenEngine.exe','YouxiawenTIP.dll','YouxiawenTIP32.dll','rime.dll','Setup.ps1',
                        'Resources/Profile/build/rime_ice.table.bin','Resources/AI/tools/worker.py')) {
        if (!$files.ContainsKey($name)) { throw "文件清单缺少 $name" }
    }
    return $files
}

function Invoke-Registration([string]$Dll, [bool]$Remove) {
    $parameters = if ($Remove) { '/u /s' } else { '/s' }
    $regsvr = if ([IO.Path]::GetFileName($Dll) -eq 'YouxiawenTIP32.dll') {
        Join-Path ([Environment]::GetFolderPath('Windows')) 'SysWOW64\regsvr32.exe'
    } else { Join-Path ([Environment]::SystemDirectory) 'regsvr32.exe' }
    $result = Start-Process -FilePath $regsvr -ArgumentList @($parameters, ('"' + $Dll + '"')) -WindowStyle Hidden -Wait -PassThru
    if ($result.ExitCode -ne 0) { throw "TSF 注册操作失败，退出码 $($result.ExitCode)。" }
}

function Get-ManagedBuild([string]$Folder) {
    $resolved = [IO.Path]::GetFullPath($Folder)
    if ([IO.Path]::GetDirectoryName($resolved) -ne $script:InstallRoot -or
        [IO.Path]::GetFileName($resolved) -notmatch '^build-[0-9a-f]{64}$') {
        throw "不是有下文管理的安装目录。 $resolved"
    }
    $files = Get-PackageFiles $resolved
    $hash = (Get-FileHash -LiteralPath (Join-Path $resolved 'SHA256SUMS')).Hash
    if ([IO.Path]::GetFileName($resolved) -ne "build-$hash") { throw "安装清单已更改。 $resolved" }
    return $files
}

function Remove-ManagedBuild([string]$Folder) {
    # Only remove verified payload files. Leave modified or locked builds for manual recovery.
    $files = Get-ManagedBuild $Folder
    $dirs = @{}
    foreach ($relative in $files.Keys) {
        $path = [IO.Path]::GetFullPath((Join-Path $Folder $relative))
        $dir = [IO.Path]::GetDirectoryName($path)
        while ($dir -ne $Folder) {
            $dirs[$dir] = $true
            $dir = [IO.Path]::GetDirectoryName($dir)
        }
    }
    $handles = @()
    try {
        foreach ($relative in $files.Keys) {
            $handles += [IO.File]::Open((Join-Path $Folder $relative), 'Open', 'Read', 'None')
        }
    } finally {
        foreach ($handle in $handles) { $handle.Dispose() }
    }
    foreach ($relative in $files.Keys) {
        Remove-Item -LiteralPath (Join-Path $Folder $relative) -Force
    }
    Remove-Item -LiteralPath (Join-Path $Folder 'SHA256SUMS')
    foreach ($dir in ($dirs.Keys | Sort-Object Length -Descending)) {
        if (![IO.Directory]::EnumerateFileSystemEntries($dir).GetEnumerator().MoveNext()) {
            [IO.Directory]::Delete($dir, $false)
        }
    }
    [IO.Directory]::Delete($Folder, $false)
}

if (!$Uninstall) {
    $package = Get-PackageFiles $PSScriptRoot
    Write-Output "已通过 $($package.Count) 个文件的 SHA-256 校验。"
    if ($VerifyOnly) { return }
}
if (![Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw '请使用 x64 Windows 和 64 位 PowerShell。'
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (!$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw '注册系统输入法需要管理员权限。只想试打时请直接运行 Youxiawen.exe。'
}
$InstallRoot = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'Youxiawen'
if (Test-Path -LiteralPath $InstallRoot) { Assert-OrdinaryPath $InstallRoot }
function Get-RegisteredTip([string]$Classes, [string]$Name) {
    $registration = Join-Path $Classes 'CLSID\{922A395D-9953-4D37-9E0C-4F1328ABC60C}\InprocServer32'
    if (!(Test-Path -LiteralPath $registration)) { return $null }
    $path = (Get-Item -LiteralPath $registration).GetValue('')
    if (!$path -or [IO.Path]::GetFileName($path) -ne $Name) {
        throw '注册项已被其他程序占用，未作修改。'
    }
    $null = Get-ManagedBuild ([IO.Path]::GetDirectoryName($path))
    return $path
}
$previous = Get-RegisteredTip 'HKLM:\SOFTWARE\Classes' 'YouxiawenTIP.dll'
$previous32 = Get-RegisteredTip 'HKLM:\SOFTWARE\Classes\WOW6432Node' 'YouxiawenTIP32.dll'
if ($Uninstall) {
    if ($previous) { Invoke-Registration $previous $true }
    if ($previous32) { Invoke-Registration $previous32 $true }
    if (Test-Path -LiteralPath $InstallRoot) {
        foreach ($folder in Get-ChildItem -LiteralPath $InstallRoot -Directory -Filter 'build-*') {
            try { Remove-ManagedBuild $folder.FullName }
            catch { Write-Warning "保留仍在使用或已更改的目录 $($folder.FullName)。关闭相关应用后可重试。 $_" }
        }
        if (!(Get-ChildItem -LiteralPath $InstallRoot -Force)) { [IO.Directory]::Delete($InstallRoot, $false) }
    }
    Write-Output '已注销有下文。用户词库、模型和设置已保留。'
    return
}

$hash = (Get-FileHash -LiteralPath (Join-Path $PSScriptRoot 'SHA256SUMS')).Hash
$target = Join-Path $InstallRoot "build-$hash"
if (!(Test-Path -LiteralPath $target)) {
    $null = New-Item -ItemType Directory -Path $target -Force
    foreach ($name in @($package.Keys) + 'SHA256SUMS') {
        $dest = Join-Path $target $name
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $dest
    }
}
$null = Get-ManagedBuild $target
$dll = Join-Path $target 'YouxiawenTIP.dll'
$dll32 = Join-Path $target 'YouxiawenTIP32.dll'
try {
    Invoke-Registration $dll32 $false
    Invoke-Registration $dll $false
}
catch {
    if ($previous32) { Invoke-Registration $previous32 $false }
    else { Invoke-Registration $dll32 $true }
    if ($previous) { Invoke-Registration $previous $false }
    throw
}
Write-Output '有下文已注册。请使用 Win + 空格选择输入法，必要时在简体中文的键盘设置中添加。'
Write-Output "试打与设置程序位于 $(Join-Path $target 'Youxiawen.exe')"
