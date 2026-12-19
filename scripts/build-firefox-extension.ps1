<#
.SYNOPSIS
    Validate and package the pure Firefox extension (`firefox_extension/`) into an AMO-ready ZIP.

.DESCRIPTION
    Validates `manifest.json` (Gecko ID, data_collection_permissions, background.scripts),
    syntax-checks JS files via `node --check` if available, and builds
    `dist/elvebredd-price-bridge-firefox.zip` with POSIX forward-slash paths and root-level
    `manifest.json` required for free Unlisted self-signing on addons.mozilla.org.

.EXAMPLE
    .\scripts\build-firefox-extension.ps1
#>
[CmdletBinding()]
param(
    [string]$OutFile = "dist\elvebredd-price-bridge-firefox.zip"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ExtDir = Join-Path $ProjectRoot "firefox_extension"
$TargetZip = if ([System.IO.Path]::IsPathRooted($OutFile)) { $OutFile } else { Join-Path $ProjectRoot $OutFile }
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "py" }

if (-not (Test-Path (Join-Path $ExtDir "manifest.json"))) {
    throw "Missing $ExtDir\manifest.json"
}

Write-Host "[1/3] Validating Firefox manifest.json..." -ForegroundColor Cyan
@'
import json, pathlib, sys
m = json.loads((pathlib.Path(sys.argv[1]) / "manifest.json").read_text(encoding="utf-8"))
gecko = (m.get("browser_specific_settings") or {}).get("gecko") or {}
assert m.get("manifest_version") == 3, "manifest_version must be 3"
assert gecko.get("id"), "missing browser_specific_settings.gecko.id"
assert (gecko.get("data_collection_permissions") or {}).get("required") == ["none"], "missing data_collection_permissions.required=[none]"
bg = m.get("background") or {}
assert "scripts" in bg and "service_worker" not in bg, "must use background.scripts for Firefox MV3"
print("OK:", m["name"], "v" + m["version"], "(" + gecko["id"] + ")")
'@ | & $PythonExe - $ExtDir
if ($LASTEXITCODE -ne 0) {
    throw "Manifest validation failed."
}

if (Get-Command node -ErrorAction SilentlyContinue) {
    Write-Host "[2/3] Checking JavaScript syntax..." -ForegroundColor Cyan
    foreach ($js in @("background.js", "content.js", "popup.js")) {
        $jsPath = Join-Path $ExtDir $js
        & node --check $jsPath
        if ($LASTEXITCODE -ne 0) {
            throw "JS syntax error in $js"
        }
    }
    Write-Host "      OK: background.js, content.js, popup.js" -ForegroundColor Green
} else {
    Write-Host "[2/3] Skipping node --check (node not in PATH)." -ForegroundColor Yellow
}

Write-Host "[3/3] Packaging $TargetZip (forward-slash AMO paths)..." -ForegroundColor Cyan
@'
import pathlib, sys, zipfile
src = pathlib.Path(sys.argv[1])
dst = pathlib.Path(sys.argv[2])
dst.parent.mkdir(parents=True, exist_ok=True)
if dst.exists():
    dst.unlink()
with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for p in sorted(src.rglob("*")):
        if p.is_file():
            rel = p.relative_to(src).as_posix()
            zf.write(p, arcname=rel)
with zipfile.ZipFile(dst, "r") as zf:
    names = zf.namelist()
    assert "manifest.json" in names, "manifest.json missing at archive root"
    assert all("\\" not in n for n in names), "backslash found in archive path"
    print(f"Packed {len(names)} files ({dst.stat().st_size} bytes) -> {dst}")
'@ | & $PythonExe - $ExtDir $TargetZip
if ($LASTEXITCODE -ne 0) {
    throw "Packaging failed."
}

Write-Host ""
Write-Host "Next (2-minute permanent Standard Firefox install):" -ForegroundColor Green
Write-Host "1. Open https://addons.mozilla.org/developers/ -> Submit a New Add-on -> choose 'On your own' (Unlisted)."
Write-Host "2. Upload $TargetZip -> download the auto-signed .xpi -> drag it into Firefox to install permanently."
