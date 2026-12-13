# Builds dist\PyExam-Setup.exe - the one file to send. Double-click it on any Windows PC to install PyExam.
#   (no Python, no admin rights needed; installs for the current user)
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { uv venv .venv --python 3.12 }
uv pip install --python .venv\Scripts\python.exe -q -e ".[dev]"
$py = ".venv\Scripts\python.exe"

# 1. the app itself (PyExam.exe + PyExam Admin.exe) into build\app
Remove-Item -Recurse -Force build -ErrorAction SilentlyContinue
& $py -m PyInstaller --noconfirm --clean --distpath build\app --workpath build\work PyExam.spec
if ($LASTEXITCODE -ne 0) { throw "App build failed" }

# 2. pack it
& $py -c "import shutil; shutil.make_archive('build/payload', 'zip', 'build/app/PyExam')"
if ($LASTEXITCODE -ne 0) { throw "Packing failed" }

# 3. the setup file that carries it
New-Item -ItemType Directory -Force dist | Out-Null
& $py -m PyInstaller --noconfirm --distpath dist --workpath build\work-setup PyExamSetup.spec
if ($LASTEXITCODE -ne 0) { throw "Setup build failed" }

New-Item -ItemType Directory -Force downloads | Out-Null
Copy-Item -Force dist\PyExam-Setup.exe downloads\PyExam-Setup.exe
$size = [math]::Round((Get-Item dist\PyExam-Setup.exe).Length / 1MB, 1)
Write-Host "`nReady: dist\PyExam-Setup.exe ($size MB)"
Write-Host "Also published to downloads\PyExam-Setup.exe (used by the server's download link)."
Write-Host "Deploy the downloads folder to your Linux server, or scp downloads/PyExam-Setup.exe there."
