param([string]$Python = "python")

$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    & $Python -c "import os,sys; assert sys.platform == 'win32' and os.environ.get('PROCESSOR_ARCHITECTURE') == 'AMD64', 'Build with x64 Python on Windows'"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required' }
    & $Python -m PyInstaller --noconfirm --onefile --windowed --hidden-import pystray._win32 --hidden-import win32timezone --exclude-module icalendar --exclude-module recurring_ical_events --name Meetrec --add-data 'windows-config.json:.' windows_app.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }
} finally {
    Pop-Location
}
