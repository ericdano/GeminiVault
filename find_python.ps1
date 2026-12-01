# Finds python.exe for the scheduled-task scripts. Task Scheduler may not give
# the task your PATH, so this also looks in the usual per-user install folder.
# Order: $env:GEMINI_VAULT_PYTHON, python on PATH, newest
# %LOCALAPPDATA%\Programs\Python\Python3*\python.exe, the "py" launcher.
function Find-Python {
    if ($env:GEMINI_VAULT_PYTHON -and (Test-Path $env:GEMINI_VAULT_PYTHON)) { return $env:GEMINI_VAULT_PYTHON }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike "*\WindowsApps\*" } | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    $local = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
        Sort-Object { [version]($_.VersionInfo.ProductVersion -replace '[^\d.].*$', '') } -Descending |
        Select-Object -First 1
    if ($local) { return $local.FullName }
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) { return $py.Source }
    throw "Python not found. Set the GEMINI_VAULT_PYTHON environment variable to python.exe's full path."
}
