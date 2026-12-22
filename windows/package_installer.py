#!/usr/bin/env python3
"""Combine the two independently verified Windows builds into one installer."""
from pathlib import Path
import hashlib
import re
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "build/windows"
LAUNCHER = r"""#Requires -Version 5.1
[CmdletBinding()]
param([ValidateSet('CPU','CUDA')][string]$Backend = '', [switch]$VerifyOnly)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Get-Variant([string]$Name) {
    if ($Name -notin @('CPU','CUDA')) { throw '请选择 CPU 或 GPU。' }
    $path = Join-Path $PSScriptRoot "variants\$Name\Youxiawen"
    if (!(Test-Path -LiteralPath (Join-Path $path 'Setup.ps1') -PathType Leaf)) {
        throw '安装文件不完整，请完整解压 ZIP。'
    }
    $gpu = Join-Path $path 'Resources\AI\bin\cuda\ggml-cuda.dll'
    if ((Test-Path -LiteralPath $gpu -PathType Leaf) -ne ($Name -eq 'CUDA')) {
        throw '所选版本内容与推理设备不一致。'
    }
    & (Join-Path $path 'Setup.ps1') -VerifyOnly | Out-Host
    return $path
}

if ($VerifyOnly) {
    if (!$Backend) { throw '-VerifyOnly requires -Backend CPU or CUDA' }
    $null = Get-Variant $Backend
    Write-Output "Verified installer selection: $Backend"
    return
}
if (![Environment]::Is64BitProcess -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64') {
    throw '需要 x64 Windows 和 64 位 PowerShell。'
}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$form = New-Object Windows.Forms.Form
$form.Text = '有下文安装器'
$form.StartPosition = 'CenterScreen'
$form.ClientSize = New-Object Drawing.Size(500, 240)
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.AutoScaleMode = 'Font'
$label = New-Object Windows.Forms.Label
$label.Text = "选择本地 AI 推理设备。两种版本均支持离线拼音。"
$label.Location = New-Object Drawing.Point(20, 20)
$label.Size = New-Object Drawing.Size(460, 35)
$form.Controls.Add($label)
$cpu = New-Object Windows.Forms.RadioButton
$cpu.Text = 'CPU（所有 x64 电脑，推荐普通用户）'
$cpu.Location = New-Object Drawing.Point(20, 65)
$cpu.Size = New-Object Drawing.Size(460, 28)
$cpu.Checked = ($Backend -ne 'CUDA')
$form.Controls.Add($cpu)
$cuda = New-Object Windows.Forms.RadioButton
$cuda.Text = 'GPU（NVIDIA CUDA，若不可用则回退 CPU）'
$cuda.Location = New-Object Drawing.Point(20, 100)
$cuda.Size = New-Object Drawing.Size(460, 28)
$cuda.Checked = ($Backend -eq 'CUDA')
$form.Controls.Add($cuda)
$note = New-Object Windows.Forms.Label
$note.Text = '模型可在试打与设置中按需下载；不会更改系统的 llama-server 或显卡驱动。'
$note.Location = New-Object Drawing.Point(20, 137)
$note.Size = New-Object Drawing.Size(460, 35)
$form.Controls.Add($note)
function Add-ActionButton($text, $x, $result) {
    $button = New-Object Windows.Forms.Button
    $button.Text = $text
    $button.Location = New-Object Drawing.Point($x, 185)
    $button.Size = New-Object Drawing.Size(105, 35)
    $button.DialogResult = $result
    $form.Controls.Add($button)
    return $button
}
$install = Add-ActionButton '安装或更新' 20 'OK'
$trial = Add-ActionButton '免安装试打' 135 'Retry'
$remove = Add-ActionButton '卸载' 250 'Abort'
$cancel = Add-ActionButton '取消' 365 'Cancel'
$form.AcceptButton = $install
$form.CancelButton = $cancel
$answer = $form.ShowDialog().ToString()
$selected = if ($cuda.Checked) { 'CUDA' } else { 'CPU' }
$form.Dispose()
if ($answer -notin @('OK','Retry','Abort')) { return }
try {
    $folder = Get-Variant $selected
    if ($answer -eq 'Retry') {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = [Security.Principal.WindowsPrincipal]::new($identity)
        if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw '请关闭管理员窗口，以普通用户重新打开安装器试打。'
        }
        Start-Process -FilePath (Join-Path $folder 'Youxiawen.exe') -WorkingDirectory $folder
        return
    }
    if ($answer -eq 'Abort' -and [Windows.Forms.MessageBox]::Show(
        '注销有下文？个人词库、模型和设置将保留。', '确认卸载', 'YesNo', 'Question') -ne 'Yes') { return }
    $launchArgs = @('-NoProfile', '-File', ('"' + (Join-Path $folder 'Setup.ps1') + '"'))
    if ($answer -eq 'Abort') { $launchArgs += '-Uninstall' }
    $exe = Join-Path ([Environment]::SystemDirectory) 'WindowsPowerShell\v1.0\powershell.exe'
    $result = Start-Process -FilePath $exe -ArgumentList $launchArgs -Verb RunAs -Wait -PassThru
    if ($result.ExitCode -ne 0) { throw "安装程序未完成（退出码 $($result.ExitCode)）。" }
    $null = [Windows.Forms.MessageBox]::Show(
        $(if ($answer -eq 'Abort') {'已注销有下文。'} else {'已注册有下文。按 Win + 空格选择输入法。'}),
        '有下文', 'OK', 'Information')
} catch {
    $null = [Windows.Forms.MessageBox]::Show($_.Exception.Message, '有下文未能完成', 'OK', 'Error')
    exit 1
}
"""
CMD = '@echo off\r\n"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -STA -File "%~dp0Setup.ps1"\r\nif errorlevel 1 pause\r\n'
README = """有下文 Windows 安装器

完整解压 ZIP，双击 Setup.cmd。
安装器让你选择 CPU 或 NVIDIA GPU，再安装或免安装试打。不会安装其他版本。
两个版本均可离线拼音；本地 AI 模型按需下载并校验，两个后端使用同一份本机模型。
当前组件尚未签名。如果系统阻止脚本或注册，请勿修改安全策略，请使用受信任的已签名构建。
详细介绍见 variants/CPU/Youxiawen/README.md。
"""


def files_from_manifest(app):
    """Reject unlisted files and mismatched hashes before publishing."""
    manifest = app / "SHA256SUMS"
    names = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match:
            raise ValueError(f"Invalid manifest line: {line}")
        digest, name = match.groups()
        parts = name.split("/")
        if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts):
            raise ValueError(f"Invalid path: {name}")
        path = app.joinpath(*parts)
        if any(p.is_symlink() for p in [path, *path.parents] if p == app or app in p.parents):
            raise ValueError(f"Linked variant member: {name}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Invalid file hash: {name}")
        names.append(name)
    if len(names) != len(set(n.casefold() for n in names)):
        raise ValueError("Duplicate paths")
    if set(names) != {str(p.relative_to(app).as_posix()) for p in app.rglob("*")
                      if p.is_file() and p != manifest}:
        raise ValueError("Unexpected files outside manifest")
    return [*names, "SHA256SUMS"]


def package(destination, cpu, cuda):
    prefix = "Youxiawen-Installer/"
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_suffix(".zip.part")
    with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr(prefix + "Setup.ps1", LAUNCHER.encode("utf-8-sig"))
        z.writestr(prefix + "Setup.cmd", CMD.encode("ascii"))
        z.writestr(prefix + "README.txt", README.encode("utf-8-sig"))
        for backend, app in (("CPU", cpu), ("CUDA", cuda)):
            names = files_from_manifest(app)
            if ("Resources/AI/bin/cuda/ggml-cuda.dll" in names) != (backend == "CUDA"):
                raise ValueError(f"Wrong backend payload: {backend}")
            for name in names:
                z.write(app / name, prefix + f"variants/{backend}/Youxiawen/" + name)
    with zipfile.ZipFile(pending) as z:
        bad = z.testzip()
        if bad:
            raise RuntimeError(f"ZIP verification failed: {bad}")
    pending.replace(destination)
    print(f"Combined installer: {destination}", flush=True)


if __name__ == "__main__":
    package(OUT / "Youxiawen-Windows-Installer-x64.zip", OUT / "Youxiawen", OUT / "cuda/Youxiawen")
