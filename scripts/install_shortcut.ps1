<#
  Put a "FlashLine" icon on the Desktop. Double-clicking it opens FlashLine as its own app
  window (login screen first). No console window, no browser tabs.

  Run once on each station laptop, from the FlashLine folder:
      powershell -ExecutionPolicy Bypass -File scripts\install_shortcut.ps1
  Options:
      -Config config\demo.yaml     which config the icon starts (default: config\hardware.yaml)
      -StartMenu                   also add it to the Start menu
      -OutDir <folder>             put the icon in this folder instead of the Desktop
#>
param(
  [string]$Config = "config\hardware.yaml",
  [switch]$StartMenu,
  [string]$OutDir = ""
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) {
  throw "Cannot find $python. Create the environment first:  python -m venv .venv ; .venv\Scripts\pip install -e ."
}
if (-not (Test-Path (Join-Path $repo $Config))) { throw "Config not found: $Config" }

$shell = New-Object -ComObject WScript.Shell
$targets = @($(if ($OutDir) { $OutDir } else { [Environment]::GetFolderPath("Desktop") }))
if ($StartMenu) { $targets += (Join-Path ([Environment]::GetFolderPath("Programs")) "") }
foreach ($dir in $targets) {
  $lnk = $shell.CreateShortcut((Join-Path $dir "FlashLine.lnk"))
  $lnk.TargetPath = $python
  $lnk.Arguments = "-m flashline app --config `"$Config`""
  $lnk.WorkingDirectory = $repo
  $lnk.IconLocation = (Join-Path $repo "flashline\ui\static\flashline.ico")
  $lnk.Description = "FlashLine ESP32 provisioning station"
  $lnk.Save()
  Write-Host "Created $dir\FlashLine.lnk"
}
