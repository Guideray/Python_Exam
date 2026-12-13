# Builds dist\PyExam-Setup.exe - the one file to send. Double-click it on any Windows PC to install PyExam.
#   (no Python, no admin rights needed; installs for the current user)
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) { uv venv .venv --python 3.12 }
uv pip install --python .venv\Scripts\python.exe -q -e ".[dev]"
$py = ".venv\Scripts\python.exe"
& $py -m exam_app.client_defaults write-from-ini config.server.ini
if ($LASTEXITCODE -ne 0) { throw "client_defaults failed" }

# 1. candidate app only (PyExam.exe) into build\app — admin is the web portal on the server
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

New-Item -ItemType Directory -Force exam_app\bundled | Out-Null
Copy-Item -Force dist\PyExam-Setup.exe exam_app\bundled\PyExam-Setup.exe
$size = [math]::Round((Get-Item dist\PyExam-Setup.exe).Length / 1MB, 1)
Write-Host "`nReady: dist\PyExam-Setup.exe ($size MB)"
Write-Host "Bundled to exam_app\bundled (server copies to /var/lib/pyexam on start)."
