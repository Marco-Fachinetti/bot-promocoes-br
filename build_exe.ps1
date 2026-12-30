# Build standalone Windows executable (dist\BotPromocoesBR.exe)
$ErrorActionPreference = "Stop"

Write-Host "Building BotPromocoesBR.exe with PyInstaller..." -ForegroundColor Cyan

.\.venv\Scripts\pyinstaller.exe `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name "BotPromocoesBR" `
    --add-data "app\static;app\static" `
    --collect-all "playwright" `
    --hidden-import "uvicorn.logging" `
    --hidden-import "uvicorn.loops" `
    --hidden-import "uvicorn.loops.auto" `
    --hidden-import "uvicorn.protocols" `
    --hidden-import "uvicorn.protocols.http" `
    --hidden-import "uvicorn.protocols.http.auto" `
    --hidden-import "uvicorn.protocols.websockets" `
    --hidden-import "uvicorn.protocols.websockets.auto" `
    --hidden-import "uvicorn.lifespan" `
    --hidden-import "uvicorn.lifespan.on" `
    --hidden-import "lxml.etree" `
    --hidden-import "lxml._elementpath" `
    launcher.py

Write-Host "`nDone! Shareable EXE created at: dist\BotPromocoesBR.exe" -ForegroundColor Green
