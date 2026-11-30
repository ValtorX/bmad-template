@echo off
setlocal EnableExtensions

rem ============================================================================
rem Shared BMad template single-file Windows bootstrapper (no admin rights needed)
rem
rem Usage:
rem   bmad-setup.cmd                          Install/update in current folder
rem   bmad-setup.cmd C:\Path\To\Project       Install/update in target folder
rem   bmad-setup.cmd C:\Path\To\Project --mode local
rem   bmad-setup.cmd C:\Path\To\Project --mode local --local-rules agents|copilot|none
rem   bmad-setup.cmd update-all               Update all registered projects
rem   bmad-setup.cmd doctor [target]          Check toolchain and project setup
rem   bmad-setup.cmd uninstall [target]       Remove template-managed files
rem
rem Environment overrides (optional, e.g. for mirrors or local testing):
rem   BMAD_REPO_URL         Git URL of the shared BMad template repository
rem   BMAD_REPO_BRANCH      Branch to track (default: main)
rem   BMAD_LOCAL_REPO       Use an existing local template folder (skip git clone/pull)
rem   BMAD_CACHE_ROOT       Local cache dir (default: %LOCALAPPDATA%\BmadTemplate)
rem   BMAD_UV_VERSION       Pinned uv version
rem   BMAD_UV_URL           Direct download URL for uv zip
rem   BMAD_UV_SHA256        Expected SHA-256 hex digest for uv zip
rem   BMAD_GIT_TAG          Pinned Git for Windows release tag
rem   BMAD_GIT_FILE_VER     Pinned PortableGit file version
rem   BMAD_GIT_URL          Direct download URL for PortableGit .7z.exe
rem   BMAD_GIT_SHA256       Expected SHA-256 hex digest for PortableGit .7z.exe
rem   BMAD_PYTHON_VERSION   Pinned Python version for uv (default: 3.12)
rem   BMAD_OFFLINE          Set to 1 to skip git pull when offline
rem ============================================================================

set "CALLER_CWD=%CD%"
if "%CALLER_CWD:~-1%"=="\" set "CALLER_CWD=%CALLER_CWD%."

if not defined BMAD_REPO_URL set "BMAD_REPO_URL=https://github.com/ValtorX/bmad-template.git"
if not defined BMAD_REPO_BRANCH set "BMAD_REPO_BRANCH=main"
if not defined BMAD_UV_VERSION set "BMAD_UV_VERSION=0.12.7"
if not defined BMAD_UV_URL if not defined BMAD_UV_SHA256 set "BMAD_UV_SHA256=bf1518af459a3915511a11fdc6e2f43ef9a2afa138b9d498eeb9642fe9d85218"
if not defined BMAD_PYTHON_VERSION set "BMAD_PYTHON_VERSION=3.12"
if not defined BMAD_GIT_TAG set "BMAD_GIT_TAG=v2.52.0.windows.1"
if not defined BMAD_GIT_FILE_VER set "BMAD_GIT_FILE_VER=2.52.0"
if not defined BMAD_GIT_URL if not defined BMAD_GIT_SHA256 set "BMAD_GIT_SHA256=1dc4046dcfb138f62aa04a46b5529adc8abed5033b2af29bb60b66872a836cf8"
if not defined BMAD_CACHE_ROOT set "BMAD_CACHE_ROOT=%LOCALAPPDATA%\BmadTemplate"
if not defined UV_SYSTEM_CERTS set "UV_SYSTEM_CERTS=true"

:trim_cache_slash
if "%BMAD_CACHE_ROOT:~-1%"=="\" if not "%BMAD_CACHE_ROOT:~-2%"==":\" (
    set "BMAD_CACHE_ROOT=%BMAD_CACHE_ROOT:~0,-1%"
    goto :trim_cache_slash
)

set "UV_BIN_DIR=%USERPROFILE%\.local\bin"
set "PORTABLE_GIT_DIR=%BMAD_CACHE_ROOT%\git"
set "REPO_DIR=%BMAD_CACHE_ROOT%\repo"

if not exist "%BMAD_CACHE_ROOT%" mkdir "%BMAD_CACHE_ROOT%" >nul 2>&1

rem Detect --offline and --no-shim flags in arguments
set "OFFLINE_MODE=0"
set "NO_SHIM=0"
if "%BMAD_OFFLINE%"=="1" set "OFFLINE_MODE=1"
for %%A in (%*) do (
    if /I "%%~A"=="--offline" set "OFFLINE_MODE=1"
    if /I "%%~A"=="--no-shim" set "NO_SHIM=1"
)

rem ----------------------------------------------------------------------------
rem 1. Ensure uv is installed (no admin rights required)
rem ----------------------------------------------------------------------------
set "UV_EXE="
for /f "delims=" %%I in ('where uv.exe 2^>nul') do (
    if not defined UV_EXE set "UV_EXE=%%I"
)
if not defined UV_EXE if exist "%UV_BIN_DIR%\uv.exe" set "UV_EXE=%UV_BIN_DIR%\uv.exe"
if defined UV_EXE goto :uv_ready

echo [bmad-template] Installing uv %BMAD_UV_VERSION% to "%UV_BIN_DIR%" (no admin required)...
if not exist "%UV_BIN_DIR%" mkdir "%UV_BIN_DIR%" >nul 2>&1

if not defined BMAD_UV_URL set "BMAD_UV_URL=https://github.com/astral-sh/uv/releases/download/%BMAD_UV_VERSION%/uv-x86_64-pc-windows-msvc.zip"
set "UV_ZIP=%BMAD_CACHE_ROOT%\uv-%BMAD_UV_VERSION%.zip"
set "UV_STAGE=%BMAD_CACHE_ROOT%\uv-stage"

curl.exe -fsSL --retry 3 --retry-delay 2 -o "%UV_ZIP%" "%BMAD_UV_URL%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to download uv from "%BMAD_UV_URL%".
    echo [bmad-template] Check your network/proxy settings or set BMAD_UV_URL to an internal mirror.
    exit /b 1
)

if defined BMAD_UV_SHA256 (
    call :verify_sha256 "%UV_ZIP%" "%BMAD_UV_SHA256%"
    if errorlevel 1 (
        del /q "%UV_ZIP%" >nul 2>&1
        exit /b 1
    )
) else (
    echo [bmad-template] Warning: BMAD_UV_URL overridden without BMAD_UV_SHA256; skipping SHA-256 check.
)

if exist "%UV_STAGE%" rmdir /s /q "%UV_STAGE%" >nul 2>&1
mkdir "%UV_STAGE%" >nul 2>&1
tar.exe -xf "%UV_ZIP%" -C "%UV_STAGE%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to extract uv archive "%UV_ZIP%".
    del /q "%UV_ZIP%" >nul 2>&1
    exit /b 1
)

for /r "%UV_STAGE%" %%F in (uv.exe uvx.exe uvw.exe) do (
    if exist "%%F" copy /y "%%F" "%UV_BIN_DIR%\" >nul
)
rmdir /s /q "%UV_STAGE%" >nul 2>&1
del /q "%UV_ZIP%" >nul 2>&1

if not exist "%UV_BIN_DIR%\uv.exe" (
    echo [bmad-template] ERROR: uv.exe was not found after extraction.
    exit /b 1
)

set "UV_EXE=%UV_BIN_DIR%\uv.exe"
call :add_user_path "%UV_BIN_DIR%"

:uv_ready
set "PATH=%UV_BIN_DIR%;%PATH%"
if "%NO_SHIM%"=="0" call :add_user_path "%UV_BIN_DIR%"

rem ----------------------------------------------------------------------------
rem 2. Ensure git is installed (no admin rights; PortableGit added to user PATH)
rem ----------------------------------------------------------------------------
set "BMAD_GIT_EXE="
for /f "delims=" %%I in ('where git.exe 2^>nul') do (
    if not defined BMAD_GIT_EXE set "BMAD_GIT_EXE=%%I"
)
if not defined BMAD_GIT_EXE if exist "%PORTABLE_GIT_DIR%\cmd\git.exe" (
    set "BMAD_GIT_EXE=%PORTABLE_GIT_DIR%\cmd\git.exe"
    set "PATH=%PORTABLE_GIT_DIR%\cmd;%PATH%"
    call :add_user_path "%PORTABLE_GIT_DIR%\cmd"
)
if defined BMAD_GIT_EXE goto :git_ready

echo [bmad-template] Git not found. Installing PortableGit %BMAD_GIT_FILE_VER% to "%PORTABLE_GIT_DIR%" (no admin required)...
if not defined BMAD_GIT_URL set "BMAD_GIT_URL=https://github.com/git-for-windows/git/releases/download/%BMAD_GIT_TAG%/PortableGit-%BMAD_GIT_FILE_VER%-64-bit.7z.exe"
set "PORTABLE_GIT_SFX=%BMAD_CACHE_ROOT%\PortableGit-%BMAD_GIT_FILE_VER%-64-bit.7z.exe"

curl.exe -fsSL --retry 3 --retry-delay 2 -o "%PORTABLE_GIT_SFX%" "%BMAD_GIT_URL%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to download PortableGit from "%BMAD_GIT_URL%".
    echo [bmad-template] Check your network/proxy settings or set BMAD_GIT_URL to an internal mirror.
    exit /b 1
)

if defined BMAD_GIT_SHA256 (
    call :verify_sha256 "%PORTABLE_GIT_SFX%" "%BMAD_GIT_SHA256%"
    if errorlevel 1 (
        del /q "%PORTABLE_GIT_SFX%" >nul 2>&1
        exit /b 1
    )
) else (
    echo [bmad-template] Warning: BMAD_GIT_URL overridden without BMAD_GIT_SHA256; skipping SHA-256 check.
)

if not exist "%PORTABLE_GIT_DIR%" mkdir "%PORTABLE_GIT_DIR%" >nul 2>&1
"%PORTABLE_GIT_SFX%" -y -gm2 -o"%PORTABLE_GIT_DIR%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to extract PortableGit to "%PORTABLE_GIT_DIR%".
    del /q "%PORTABLE_GIT_SFX%" >nul 2>&1
    exit /b 1
)
del /q "%PORTABLE_GIT_SFX%" >nul 2>&1

if not exist "%PORTABLE_GIT_DIR%\cmd\git.exe" (
    echo [bmad-template] ERROR: git.exe was not found in "%PORTABLE_GIT_DIR%\cmd" after extraction.
    exit /b 1
)

set "BMAD_GIT_EXE=%PORTABLE_GIT_DIR%\cmd\git.exe"
set "PATH=%PORTABLE_GIT_DIR%\cmd;%PATH%"
call :add_user_path "%PORTABLE_GIT_DIR%\cmd"
echo [bmad-template] PortableGit installed and added to your user PATH.

:git_ready

rem ----------------------------------------------------------------------------
rem 3. Fetch or update shared BMad template repository
rem ----------------------------------------------------------------------------
if defined BMAD_LOCAL_REPO (
    set "REPO_DIR=%BMAD_LOCAL_REPO%"
    goto :repo_ready
)

if exist "%REPO_DIR%\.git" goto :repo_update

echo [bmad-template] Cloning shared BMad template into "%REPO_DIR%"...
"%BMAD_GIT_EXE%" -c core.longpaths=true clone --branch "%BMAD_REPO_BRANCH%" "%BMAD_REPO_URL%" "%REPO_DIR%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to clone "%BMAD_REPO_URL%".
    echo [bmad-template] Confirm you have read access to the template repository and complete sign-in if prompted.
    exit /b 1
)
goto :repo_ready

:repo_update
if "%OFFLINE_MODE%"=="1" (
    echo [bmad-template] Offline mode: using cached template at "%REPO_DIR%".
    goto :repo_ready
)

echo [bmad-template] Updating shared BMad template cache...
set "CUR_ORIGIN="
for /f "delims=" %%U in ('"%BMAD_GIT_EXE%" -C "%REPO_DIR%" remote get-url origin 2^>nul') do (
    if not defined CUR_ORIGIN set "CUR_ORIGIN=%%U"
)
if /I not "%CUR_ORIGIN%"=="%BMAD_REPO_URL%" (
    echo [bmad-template] Updating cached template origin URL to "%BMAD_REPO_URL%"...
    "%BMAD_GIT_EXE%" -C "%REPO_DIR%" remote set-url origin "%BMAD_REPO_URL%"
    if errorlevel 1 (
        echo [bmad-template] ERROR: Failed to update origin URL in "%REPO_DIR%".
        exit /b 1
    )
)
"%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true fetch --prune origin
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to fetch updates from "%BMAD_REPO_URL%".
    echo [bmad-template] Re-run with --offline to use the cached copy.
    exit /b 1
)
set "CUR_BRANCH="
for /f "delims=" %%B in ('"%BMAD_GIT_EXE%" -C "%REPO_DIR%" rev-parse --abbrev-ref HEAD 2^>nul') do (
    if not defined CUR_BRANCH set "CUR_BRANCH=%%B"
)
if /I not "%CUR_BRANCH%"=="%BMAD_REPO_BRANCH%" (
    "%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true checkout -B "%BMAD_REPO_BRANCH%" "origin/%BMAD_REPO_BRANCH%"
    if errorlevel 1 (
        echo [bmad-template] ERROR: Failed to switch cached repo to branch "%BMAD_REPO_BRANCH%".
        exit /b 1
    )
) else (
    "%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true pull --ff-only origin "%BMAD_REPO_BRANCH%"
    if errorlevel 1 (
        echo [bmad-template] ERROR: Local cache "%REPO_DIR%" could not fast-forward.
        echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-setup.cmd for a clean refresh.
        exit /b 1
    )
)

:repo_ready
:trim_repo_slash
if "%REPO_DIR:~-1%"=="\" if not "%REPO_DIR:~-2%"==":\" (
    set "REPO_DIR=%REPO_DIR:~0,-1%"
    goto :trim_repo_slash
)
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR%."

set "INSTALL_SCRIPT=%REPO_DIR%\installer\install.py"
if not exist "%INSTALL_SCRIPT%" (
    echo [bmad-template] ERROR: Installer script not found at "%INSTALL_SCRIPT%".
    exit /b 1
)

rem ----------------------------------------------------------------------------
rem 4. Hand off to Python installer via uv (auto-provisions Python %BMAD_PYTHON_VERSION%)
rem ----------------------------------------------------------------------------
"%UV_EXE%" run --no-project --python %BMAD_PYTHON_VERSION% "%INSTALL_SCRIPT%" --template-root "%REPO_DIR%" --caller-cwd "%CALLER_CWD%" %*
set "EXIT_CODE=%ERRORLEVEL%"
exit /b %EXIT_CODE%

rem ----------------------------------------------------------------------------
rem Helper: Verify SHA-256 digest of a downloaded archive/executable
rem ----------------------------------------------------------------------------
:verify_sha256
set "VERIFY_FILE=%~1"
set "VERIFY_EXPECTED=%~2"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $env:VERIFY_FILE).Hash;" ^
  "if (-not $actual.Equals($env:VERIFY_EXPECTED, [System.StringComparison]::OrdinalIgnoreCase)) {" ^
  "  Write-Error \"SHA-256 mismatch for $($env:VERIFY_FILE): expected $($env:VERIFY_EXPECTED), got $actual\";" ^
  "  exit 1" ^
  "}"
exit /b %ERRORLEVEL%

rem ----------------------------------------------------------------------------
rem Helper: Safely append a directory to the current user's persistent PATH
rem (Uses PowerShell .NET API instead of setx to avoid the 1024-char truncation bug.)
rem ----------------------------------------------------------------------------
:add_user_path
set "NEW_PATH_ENTRY=%~1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$entry = $env:NEW_PATH_ENTRY.TrimEnd('\');" ^
  "$cur = [Environment]::GetEnvironmentVariable('Path', 'User');" ^
  "$parts = @(if ($cur) { $cur -split ';' | Where-Object { $_ -ne '' } });" ^
  "$exists = $parts | Where-Object { $_.TrimEnd('\').Equals($entry, [System.StringComparison]::OrdinalIgnoreCase) };" ^
  "if (-not $exists) { [Environment]::SetEnvironmentVariable('Path', (($parts + $entry) -join ';'), 'User') }"
exit /b 0
