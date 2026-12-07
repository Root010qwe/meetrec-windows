param([string]$Python = "python")

$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    & $Python -c "import os,sys; assert sys.platform == 'win32' and os.environ.get('PROCESSOR_ARCHITECTURE') == 'AMD64', 'Build with x64 Python on Windows'"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required' }

    $pyRoot = Split-Path -Parent (Resolve-Path $Python).Path
    $distRoot = Join-Path $PSScriptRoot 'dist'
    $bundle = Join-Path $distRoot 'Meetrec'
    $rt = Join-Path $bundle 'runtime'
    if (Test-Path $bundle) { Remove-Item -Recurse -Force $bundle }
    New-Item -ItemType Directory -Force -Path $rt | Out-Null

    # Copy officially signed Python Software Foundation / Microsoft binaries verbatim
    foreach ($f in 'pythonw.exe','python.exe','python3.dll','python313.dll','vcruntime140.dll','vcruntime140_1.dll','LICENSE.txt') {
        $src = Join-Path $pyRoot $f
        if (Test-Path $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $rt $f) }
    }
    Copy-Item -Recurse -LiteralPath (Join-Path $pyRoot 'DLLs') -Destination (Join-Path $rt 'DLLs')
    Copy-Item -Recurse -LiteralPath (Join-Path $pyRoot 'tcl') -Destination (Join-Path $rt 'tcl')

    # Copy standard library excluding heavy test/pip/idle packages
    $libSrc = Join-Path $pyRoot 'Lib'
    $libDst = Join-Path $rt 'Lib'
    New-Item -ItemType Directory -Force -Path $libDst | Out-Null
    $skipLib = @('site-packages','test','idlelib','ensurepip','turtledemo','pydoc_data','lib2to3','__pycache__')
    Get-ChildItem -LiteralPath $libSrc | Where-Object { $skipLib -notcontains $_.Name } | ForEach-Object {
        Copy-Item -Recurse -LiteralPath $_.FullName -Destination (Join-Path $libDst $_.Name)
    }

    # Copy only runtime site-packages needed by Meetrec
    $spSrc = Join-Path $libSrc 'site-packages'
    $spDst = Join-Path $libDst 'site-packages'
    New-Item -ItemType Directory -Force -Path $spDst | Out-Null
    $keepPkgs = @(
        'PIL','win32','win32com','win32comext','pythonwin','pywin32_system32',
        'openpyxl','et_xmlfile','certifi','pystray','obsws_python','websocket'
    )
    foreach ($pkg in $keepPkgs) {
        $p = Join-Path $spSrc $pkg
        if (Test-Path $p) { Copy-Item -Recurse -LiteralPath $p -Destination (Join-Path $spDst $pkg) }
    }
    foreach ($file in 'pywin32.pth','pythoncom.py','six.py') {
        $p = Join-Path $spSrc $file
        if (Test-Path $p) { Copy-Item -LiteralPath $p -Destination (Join-Path $spDst $file) }
    }

    # Copy Meetrec application source
    $appDst = Join-Path $rt 'app'
    New-Item -ItemType Directory -Force -Path $appDst | Out-Null
    foreach ($appFile in 'meetrec.py','windows_app.py','windows_backend.py','windows-config.json') {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $appFile) -Destination (Join-Path $appDst $appFile)
    }

    # Create Meetrec.cmd launcher pointing directly to Microsoft/PSF-signed pythonw.exe (zero unsigned EXE!)
    $cmdText = "@echo off`r`nstart `"`" `"%~dp0runtime\pythonw.exe`" `"%~dp0runtime\app\windows_app.py`" %*`r`n"
    [System.IO.File]::WriteAllText((Join-Path $bundle 'Meetrec.cmd'), $cmdText, [System.Text.Encoding]::ASCII)

    # Create ZIP archive
    $zipPath = Join-Path $distRoot 'Meetrec-Windows.zip'
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    Compress-Archive -Path $bundle -DestinationPath $zipPath -Force
} finally {
    Pop-Location
}
