$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

$python = 'python'
foreach ($relativePath in '.venv/Scripts/python.exe', '.venv/bin/python') {
    $candidate = Join-Path $PSScriptRoot $relativePath
    if (Test-Path -LiteralPath $candidate -PathType Leaf) {
        $python = $candidate
        break
    }
}

$checks = @(
    @('-m', 'ruff', 'check', '.'),
    @('-m', 'ruff', 'format', '--check', '.'),
    @('-m', 'mypy', '--strict', 'relay', 'tests'),
    @('-m', 'pytest')
)

Push-Location -LiteralPath $PSScriptRoot
try {
    foreach ($check in $checks) {
        & $python @check
        if ($LASTEXITCODE -ne 0) {
            exit $LASTEXITCODE
        }
    }
} finally {
    Pop-Location
}
