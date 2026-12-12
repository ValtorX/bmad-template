@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
set "BMAD_ORIG_PATH=%PATH%"

rem ============================================================================
rem Shared BMad template single-file Windows bootstrapper & CLI (no admin rights)
rem
rem Usage:
rem   Downloaded first run (outside %USERPROFILE%\.local\bin\bmad-sync.cmd):
rem     bmad-sync.cmd                               Bootstrap toolchain & install bmad-sync on PATH (CWD untouched)
rem     bmad-sync.cmd install                       Bootstrap & install/update in current folder
rem     bmad-sync.cmd C:\Path\To\Project            Bootstrap & install/update in target folder
rem
rem   Once installed on PATH (open a new terminal):
rem     bmad-sync                                   Install/update in current folder
rem     bmad-sync C:\Path\To\Project                Install/update in target folder
rem     bmad-sync C:\Path\To\Project --mode local
rem     bmad-sync C:\Path\To\Project --mode local --local-rules agents|copilot|none
rem     bmad-sync bootstrap                         Refresh toolchain, cache, and bmad-sync (CWD untouched)
rem     bmad-sync update-all                        Update all registered projects
rem     bmad-sync doctor [target]                   Check toolchain and project setup
rem     bmad-sync uninstall [target]                Remove template-managed files
rem
rem Environment overrides (optional, e.g. for mirrors or local testing):
rem   BMAD_REPO_URL         Git URL of the shared BMad template repository
rem   BMAD_REPO_BRANCH      Branch to track (default: main)
rem   BMAD_LOCAL_REPO       Use an existing local template folder (skip git clone/pull)
rem   BMAD_CACHE_ROOT       Local cache dir (default: %LOCALAPPDATA%\BmadTemplate)
rem   BMAD_BIN_DIR          Install dir for bmad-sync.cmd & uv (default: %USERPROFILE%\.local\bin)
rem   BMAD_PORTABLE_GIT_DIR Install dir for PortableGit (default: %USERPROFILE%\.local\PortableGit)
rem   BMAD_SKIP_USER_PATH   Set to 1 to skip modifying persistent User PATH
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
set "INVOKED_SCRIPT=%~f0"

set "BMAD_UV_VER_CUSTOM=0"
if defined BMAD_UV_VERSION set "BMAD_UV_VER_CUSTOM=1"
set "BMAD_GIT_VER_CUSTOM=0"
if defined BMAD_GIT_TAG set "BMAD_GIT_VER_CUSTOM=1"
if defined BMAD_GIT_FILE_VER set "BMAD_GIT_VER_CUSTOM=1"

if not defined BMAD_REPO_URL set "BMAD_REPO_URL=https://github.com/ValtorX/bmad-template.git"
if not defined BMAD_REPO_BRANCH set "BMAD_REPO_BRANCH=main"
if not defined BMAD_UV_VERSION set "BMAD_UV_VERSION=0.12.7"
if "%BMAD_UV_VER_CUSTOM%"=="0" if not defined BMAD_UV_URL if not defined BMAD_UV_SHA256 set "BMAD_UV_SHA256=bf1518af459a3915511a11fdc6e2f43ef9a2afa138b9d498eeb9642fe9d85218"
if not defined BMAD_PYTHON_VERSION set "BMAD_PYTHON_VERSION=3.12"
if not defined BMAD_GIT_TAG set "BMAD_GIT_TAG=v2.52.0.windows.1"
if not defined BMAD_GIT_FILE_VER set "BMAD_GIT_FILE_VER=2.52.0"
if "%BMAD_GIT_VER_CUSTOM%"=="0" if not defined BMAD_GIT_URL if not defined BMAD_GIT_SHA256 set "BMAD_GIT_SHA256=1dc4046dcfb138f62aa04a46b5529adc8abed5033b2af29bb60b66872a836cf8"
if not defined BMAD_CACHE_ROOT set "BMAD_CACHE_ROOT=%LOCALAPPDATA%\BmadTemplate"
if not defined BMAD_BIN_DIR set "BMAD_BIN_DIR=%USERPROFILE%\.local\bin"
if not defined BMAD_PORTABLE_GIT_DIR set "BMAD_PORTABLE_GIT_DIR=%USERPROFILE%\.local\PortableGit"
if not defined UV_SYSTEM_CERTS set "UV_SYSTEM_CERTS=true"

set "BMAD_BIN_CLEAN="
for /f "tokens=* delims= 	" %%D in ("%BMAD_BIN_DIR%") do set "BMAD_BIN_CLEAN=%%D"
set "BMAD_BIN_DIR=%BMAD_BIN_CLEAN%"
:trim_bin_trail
if not defined BMAD_BIN_DIR goto :bin_default
if "%BMAD_BIN_DIR:~-1%"==" " (
    set "BMAD_BIN_DIR=%BMAD_BIN_DIR:~0,-1%"
    goto :trim_bin_trail
)
if defined BMAD_BIN_DIR goto :trim_bin_slash
:bin_default
set "BMAD_BIN_DIR=%USERPROFILE%\.local\bin"

:trim_bin_slash
if "%BMAD_BIN_DIR:~-1%"=="\" if not "%BMAD_BIN_DIR%"=="\" if not "%BMAD_BIN_DIR:~-2%"==":\" (
    set "BMAD_BIN_DIR=%BMAD_BIN_DIR:~0,-1%"
    goto :trim_bin_slash
)

set "BMAD_BIN_ABS=0"
if "%BMAD_BIN_DIR:~0,2%"=="\\" set "BMAD_BIN_ABS=1"
if "%BMAD_BIN_DIR:~1,2%"==":\" call :check_drive_letter "%BMAD_BIN_DIR:~0,1%"
if "%BMAD_BIN_DIR:~1,2%"==":/" call :check_drive_letter "%BMAD_BIN_DIR:~0,1%"
if "%BMAD_BIN_ABS%"=="1" goto :bin_abs_ok
echo [bmad-template] ERROR: BMAD_BIN_DIR must be an absolute path (got "%BMAD_BIN_DIR%"). 1>&2
exit /b 2
:bin_abs_ok

:trim_cache_slash
if "%BMAD_CACHE_ROOT:~-1%"=="\" if not "%BMAD_CACHE_ROOT%"=="\" if not "%BMAD_CACHE_ROOT:~-2%"==":\" (
    set "BMAD_CACHE_ROOT=%BMAD_CACHE_ROOT:~0,-1%"
    goto :trim_cache_slash
)

set "BMAD_PGIT_CLEAN="
for /f "tokens=* delims= 	" %%D in ("%BMAD_PORTABLE_GIT_DIR%") do set "BMAD_PGIT_CLEAN=%%D"
set "BMAD_PORTABLE_GIT_DIR=%BMAD_PGIT_CLEAN%"
:trim_pgit_trail
if not defined BMAD_PORTABLE_GIT_DIR goto :pgit_default
if "%BMAD_PORTABLE_GIT_DIR:~-1%"==" " (
    set "BMAD_PORTABLE_GIT_DIR=%BMAD_PORTABLE_GIT_DIR:~0,-1%"
    goto :trim_pgit_trail
)
if defined BMAD_PORTABLE_GIT_DIR goto :trim_pgit_slash
:pgit_default
set "BMAD_PORTABLE_GIT_DIR=%USERPROFILE%\.local\PortableGit"

:trim_pgit_slash
if "%BMAD_PORTABLE_GIT_DIR:~-1%"=="\" if not "%BMAD_PORTABLE_GIT_DIR%"=="\" if not "%BMAD_PORTABLE_GIT_DIR:~-2%"==":\" (
    set "BMAD_PORTABLE_GIT_DIR=%BMAD_PORTABLE_GIT_DIR:~0,-1%"
    goto :trim_pgit_slash
)

set "BMAD_PATH_ABS=0"
if "%BMAD_PORTABLE_GIT_DIR:~0,2%"=="\\" set "BMAD_PATH_ABS=1"
if "%BMAD_PORTABLE_GIT_DIR:~1,2%"==":\" call :check_drive_letter_var "%BMAD_PORTABLE_GIT_DIR:~0,1%" BMAD_PATH_ABS
if "%BMAD_PORTABLE_GIT_DIR:~1,2%"==":/" call :check_drive_letter_var "%BMAD_PORTABLE_GIT_DIR:~0,1%" BMAD_PATH_ABS
if "%BMAD_PATH_ABS%"=="1" goto :pgit_abs_ok
echo [bmad-template] ERROR: BMAD_PORTABLE_GIT_DIR must be an absolute path (got "%BMAD_PORTABLE_GIT_DIR%"). 1>&2
exit /b 2
:pgit_abs_ok

set "BMAD_RUN_ID=%RANDOM%-%RANDOM%"
set "UV_BIN_DIR=%BMAD_BIN_DIR%"
set "UV_BIN_SLASH=%UV_BIN_DIR%\"
if "%UV_BIN_DIR:~-1%"=="\" set "UV_BIN_SLASH=%UV_BIN_DIR%"
call :canonicalize_dir "%BMAD_PORTABLE_GIT_DIR%" PORTABLE_GIT_DIR
call :canonicalize_dir "%BMAD_CACHE_ROOT%\git" LEGACY_PORTABLE_GIT_DIR
set "REPO_DIR=%BMAD_CACHE_ROOT%\repo"

rem Detect --offline, --no-shim, and --help/-h safely via shift loop (no glob expansion)
set "OFFLINE_MODE=0"
set "NO_SHIM=0"
set "HELP_MODE=0"
if "%BMAD_OFFLINE%"=="1" set "OFFLINE_MODE=1"
call :parse_flags %*

rem Fast-path for --help / -h without downloading, cloning, or mutating User PATH
if "%HELP_MODE%"=="1" if not defined BMAD_RUN_CMD goto :help_fast_path

if not exist "%BMAD_CACHE_ROOT%" mkdir "%BMAD_CACHE_ROOT%" >nul 2>&1

rem ----------------------------------------------------------------------------
rem 1. Ensure uv is installed (no admin rights required)
rem ----------------------------------------------------------------------------
call :find_on_path uv.exe "%UV_BIN_SLASH%" UV_EXE
if not defined UV_EXE if exist "%UV_BIN_DIR%\uv.exe" set "UV_EXE=%UV_BIN_DIR%\uv.exe"
if defined UV_EXE goto :uv_ready

if "%OFFLINE_MODE%"=="1" (
    echo [bmad-template] ERROR: uv is not installed and --offline was specified.
    echo [bmad-template] Connect to the network and re-run bmad-sync to download uv.
    exit /b 1
)

echo [bmad-template] Installing uv %BMAD_UV_VERSION% to "%UV_BIN_DIR%" (no admin required)...
if not exist "%UV_BIN_DIR%" mkdir "%UV_BIN_DIR%" >nul 2>&1

if not defined BMAD_UV_URL set "BMAD_UV_URL=https://github.com/astral-sh/uv/releases/download/%BMAD_UV_VERSION%/uv-x86_64-pc-windows-msvc.zip"
set "UV_ZIP=%BMAD_CACHE_ROOT%\uv-%BMAD_UV_VERSION%-%BMAD_RUN_ID%.zip"
set "UV_STAGE=%BMAD_CACHE_ROOT%\uv-stage-%BMAD_RUN_ID%"

curl.exe -fsSL --retry 3 --retry-delay 2 -o "%UV_ZIP%" "%BMAD_UV_URL%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to download uv from "%BMAD_UV_URL%".
    echo [bmad-template] Check your network/proxy settings or set BMAD_UV_URL to an internal mirror, then re-run bmad-sync.
    del /q "%UV_ZIP%" >nul 2>&1
    exit /b 1
)

if not defined BMAD_UV_SHA256 (
    echo [bmad-template] Warning: BMAD_UV_URL or BMAD_UV_VERSION overridden without BMAD_UV_SHA256; skipping SHA-256 check.
    goto :uv_sha_done
)
call :verify_sha256 "%UV_ZIP%" "%BMAD_UV_SHA256%"
if errorlevel 1 (
    del /q "%UV_ZIP%" >nul 2>&1
    exit /b 1
)
:uv_sha_done

if exist "%UV_STAGE%" rmdir /s /q "%UV_STAGE%" >nul 2>&1
mkdir "%UV_STAGE%" >nul 2>&1
tar.exe -xf "%UV_ZIP%" -C "%UV_STAGE%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to extract uv archive "%UV_ZIP%".
    echo [bmad-template] Re-run bmad-sync or check BMAD_UV_URL.
    rmdir /s /q "%UV_STAGE%" >nul 2>&1
    del /q "%UV_ZIP%" >nul 2>&1
    exit /b 1
)

set "UV_COPY_DST=%UV_BIN_DIR%\"
if "%UV_BIN_DIR:~-1%"=="\" set "UV_COPY_DST=%UV_BIN_DIR%"
for /r "%UV_STAGE%" %%F in (uv.exe uvx.exe uvw.exe) do (
    if exist "%%F" copy /y "%%F" "%UV_COPY_DST%" >nul
)
rmdir /s /q "%UV_STAGE%" >nul 2>&1
del /q "%UV_ZIP%" >nul 2>&1

if not exist "%UV_BIN_DIR%\uv.exe" (
    echo [bmad-template] ERROR: uv.exe was not found after extraction.
    echo [bmad-template] Re-run bmad-sync or check BMAD_UV_URL.
    exit /b 1
)

set "UV_EXE=%UV_BIN_DIR%\uv.exe"
if "%NO_SHIM%"=="0" if not "%BMAD_SKIP_USER_PATH%"=="1" call :add_user_path "%UV_BIN_DIR%"

:uv_ready
set "PATH=%UV_BIN_DIR%;%PATH%"

rem ----------------------------------------------------------------------------
rem 2. Ensure git is installed (no admin rights; PortableGit added to user PATH)
rem    Automatically migrates legacy %BMAD_CACHE_ROOT%\git to %PORTABLE_GIT_DIR%
rem ----------------------------------------------------------------------------
set "BMAD_IS_SAME_PGIT_DIR=0"
call :is_same_path "%LEGACY_PORTABLE_GIT_DIR%" "%PORTABLE_GIT_DIR%" BMAD_IS_SAME_PGIT_DIR
set "BMAD_HAS_LEGACY_DIFF=1"
if "%BMAD_IS_SAME_PGIT_DIR%"=="1" set "BMAD_HAS_LEGACY_DIFF=0"

call :find_on_path git.exe "%PORTABLE_GIT_DIR%\cmd\" BMAD_GIT_EXE
if not defined BMAD_GIT_EXE goto :git_check_managed

rem If git on PATH is NOT the legacy bmad-sync PortableGit, use it as-is
if "%BMAD_HAS_LEGACY_DIFF%"=="0" goto :git_ready
set "BMAD_IS_LEGACY_GIT=0"
call :is_same_path "%BMAD_GIT_EXE%" "%LEGACY_PORTABLE_GIT_DIR%\cmd\git.exe" BMAD_IS_LEGACY_GIT
if "%BMAD_IS_LEGACY_GIT%"=="1" goto :git_check_managed

rem If git on PATH is already the new PortableGit, silently clean up any leftover legacy dir/PATH
set "BMAD_IS_NEW_GIT=0"
call :is_same_path "%BMAD_GIT_EXE%" "%PORTABLE_GIT_DIR%\cmd\git.exe" BMAD_IS_NEW_GIT
if "%BMAD_IS_NEW_GIT%"=="0" goto :git_ready
if exist "%LEGACY_PORTABLE_GIT_DIR%\cmd\git.exe" call :cleanup_legacy_git_best_effort
goto :git_ready

:git_check_managed
if not exist "%PORTABLE_GIT_DIR%\cmd\git.exe" goto :git_check_legacy
set "BMAD_GIT_EXE=%PORTABLE_GIT_DIR%\cmd\git.exe"
set "PATH=%PORTABLE_GIT_DIR%\cmd;%PATH%"
if "%BMAD_HAS_LEGACY_DIFF%"=="0" goto :git_managed_add_path
call :replace_user_path "%LEGACY_PORTABLE_GIT_DIR%\cmd" "%PORTABLE_GIT_DIR%\cmd"
if exist "%LEGACY_PORTABLE_GIT_DIR%\cmd\git.exe" rmdir /s /q "%LEGACY_PORTABLE_GIT_DIR%" >nul 2>&1
goto :git_ready
:git_managed_add_path
call :add_user_path "%PORTABLE_GIT_DIR%\cmd"
goto :git_ready

:git_check_legacy
if "%BMAD_HAS_LEGACY_DIFF%"=="0" goto :install_git
if not exist "%LEGACY_PORTABLE_GIT_DIR%\cmd\git.exe" goto :install_git

call :check_pgit_dest_safe "%PORTABLE_GIT_DIR%"
if errorlevel 1 exit /b 1

echo [bmad-template] Moving PortableGit from "%LEGACY_PORTABLE_GIT_DIR%" to "%PORTABLE_GIT_DIR%"...
call :move_dir_safe "%LEGACY_PORTABLE_GIT_DIR%" "%PORTABLE_GIT_DIR%"
if errorlevel 1 goto :git_migrate_fallback
if not exist "%PORTABLE_GIT_DIR%\cmd\git.exe" goto :git_migrate_fallback

set "BMAD_GIT_EXE=%PORTABLE_GIT_DIR%\cmd\git.exe"
set "PATH=%PORTABLE_GIT_DIR%\cmd;%PATH%"
set "UPDATE_GIT_PATH=1"
if "%NO_SHIM%"=="1" set "UPDATE_GIT_PATH=0"
if "%BMAD_SKIP_USER_PATH%"=="1" set "UPDATE_GIT_PATH=0"
if "%UPDATE_GIT_PATH%"=="0" goto :git_moved_no_path
call :replace_user_path "%LEGACY_PORTABLE_GIT_DIR%\cmd" "%PORTABLE_GIT_DIR%\cmd"
echo [bmad-template] PortableGit moved to "%PORTABLE_GIT_DIR%" and user PATH updated.
goto :git_ready
:git_moved_no_path
echo [bmad-template] PortableGit moved to "%PORTABLE_GIT_DIR%".
goto :git_ready

:git_migrate_fallback
echo [bmad-template] Warning: could not move "%LEGACY_PORTABLE_GIT_DIR%" ^(files may be in use^); continuing with existing PortableGit.
echo [bmad-template] Close any running git processes and re-run bmad-sync to finish moving PortableGit.
set "BMAD_GIT_EXE=%LEGACY_PORTABLE_GIT_DIR%\cmd\git.exe"
set "PATH=%LEGACY_PORTABLE_GIT_DIR%\cmd;%PATH%"
goto :git_ready

:install_git
if "%OFFLINE_MODE%"=="1" (
    echo [bmad-template] ERROR: git is not installed and --offline was specified.
    echo [bmad-template] Connect to the network and re-run bmad-sync to download PortableGit.
    exit /b 1
)

call :check_pgit_dest_safe "%PORTABLE_GIT_DIR%"
if errorlevel 1 exit /b 1

echo [bmad-template] Git not found. Installing PortableGit %BMAD_GIT_FILE_VER% to "%PORTABLE_GIT_DIR%" (no admin required)...
if not defined BMAD_GIT_URL set "BMAD_GIT_URL=https://github.com/git-for-windows/git/releases/download/%BMAD_GIT_TAG%/PortableGit-%BMAD_GIT_FILE_VER%-64-bit.7z.exe"
set "PORTABLE_GIT_STAGE=%BMAD_CACHE_ROOT%\PortableGit-stage-%BMAD_RUN_ID%"
set "PORTABLE_GIT_SFX=%PORTABLE_GIT_STAGE%\PortableGit-%BMAD_GIT_FILE_VER%-64-bit.7z.exe"
if exist "%PORTABLE_GIT_STAGE%" rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
mkdir "%PORTABLE_GIT_STAGE%" >nul 2>&1
if not exist "%PORTABLE_GIT_STAGE%\." (
    echo [bmad-template] ERROR: Failed to create PortableGit staging directory "%PORTABLE_GIT_STAGE%".
    echo [bmad-template] Check permissions on "%BMAD_CACHE_ROOT%" and re-run bmad-sync.
    exit /b 1
)

curl.exe -fsSL --retry 3 --retry-delay 2 -o "%PORTABLE_GIT_SFX%" "%BMAD_GIT_URL%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to download PortableGit from "%BMAD_GIT_URL%".
    echo [bmad-template] Check your network/proxy settings or set BMAD_GIT_URL to an internal mirror, then re-run bmad-sync.
    rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
    exit /b 1
)

if not defined BMAD_GIT_SHA256 (
    echo [bmad-template] Warning: BMAD_GIT_URL or BMAD_GIT_TAG/BMAD_GIT_FILE_VER overridden without BMAD_GIT_SHA256; skipping SHA-256 check.
    goto :git_sha_done
)
call :verify_sha256 "%PORTABLE_GIT_SFX%" "%BMAD_GIT_SHA256%"
if errorlevel 1 (
    rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
    exit /b 1
)
:git_sha_done

if exist "%BMAD_CACHE_ROOT%\PortableGit" rmdir /s /q "%BMAD_CACHE_ROOT%\PortableGit" >nul 2>&1
if exist "%PORTABLE_GIT_DIR%" (
    rmdir /s /q "%PORTABLE_GIT_DIR%" >nul 2>&1
    if exist "%PORTABLE_GIT_DIR%" if not exist "%PORTABLE_GIT_DIR%\." del /f /q "%PORTABLE_GIT_DIR%" >nul 2>&1
)
if exist "%PORTABLE_GIT_DIR%" (
    echo [bmad-template] ERROR: Failed to clear existing "%PORTABLE_GIT_DIR%" before extraction.
    echo [bmad-template] Close any process using "%PORTABLE_GIT_DIR%" and re-run bmad-sync.
    rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
    exit /b 1
)
mkdir "%PORTABLE_GIT_DIR%" >nul 2>&1
if not exist "%PORTABLE_GIT_DIR%\." (
    echo [bmad-template] ERROR: Failed to create PortableGit directory "%PORTABLE_GIT_DIR%".
    echo [bmad-template] Check permissions on "%BMAD_CACHE_ROOT%" and re-run bmad-sync.
    rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
    exit /b 1
)
"%PORTABLE_GIT_SFX%" -y "-o%PORTABLE_GIT_DIR%"
if not "%ERRORLEVEL%"=="0" (
    echo [bmad-template] ERROR: Failed to extract PortableGit to "%PORTABLE_GIT_DIR%".
    echo [bmad-template] Re-run bmad-sync or check BMAD_GIT_URL.
    rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1
    rmdir /s /q "%PORTABLE_GIT_DIR%" >nul 2>&1
    exit /b 1
)
rmdir /s /q "%PORTABLE_GIT_STAGE%" >nul 2>&1

if not exist "%PORTABLE_GIT_DIR%\cmd\git.exe" (
    echo [bmad-template] ERROR: git.exe was not found in "%PORTABLE_GIT_DIR%\cmd" after extraction.
    echo [bmad-template] Re-run bmad-sync or check BMAD_GIT_URL.
    rmdir /s /q "%PORTABLE_GIT_DIR%" >nul 2>&1
    exit /b 1
)
>"%PORTABLE_GIT_DIR%\.bmad-portablegit" echo managed-by-bmad-sync

set "BMAD_GIT_EXE=%PORTABLE_GIT_DIR%\cmd\git.exe"
set "PATH=%PORTABLE_GIT_DIR%\cmd;%PATH%"
set "ADD_GIT_PATH=1"
if "%NO_SHIM%"=="1" set "ADD_GIT_PATH=0"
if "%BMAD_SKIP_USER_PATH%"=="1" set "ADD_GIT_PATH=0"
if "%ADD_GIT_PATH%"=="0" goto :git_installed_no_path
if "%BMAD_HAS_LEGACY_DIFF%"=="0" goto :git_installed_add_path
call :replace_user_path "%LEGACY_PORTABLE_GIT_DIR%\cmd" "%PORTABLE_GIT_DIR%\cmd"
goto :git_installed_path_done
:git_installed_add_path
call :add_user_path "%PORTABLE_GIT_DIR%\cmd"
:git_installed_path_done
echo [bmad-template] PortableGit installed and added to your user PATH.
goto :git_ready
:git_installed_no_path
echo [bmad-template] PortableGit installed to "%PORTABLE_GIT_DIR%".

:git_ready

rem ----------------------------------------------------------------------------
rem 3. Fetch or update shared BMad template repository
rem ----------------------------------------------------------------------------
if defined BMAD_LOCAL_REPO (
    set "REPO_DIR=%BMAD_LOCAL_REPO%"
    goto :repo_ready
)

if exist "%REPO_DIR%\.git" goto :repo_update

if "%OFFLINE_MODE%"=="1" (
    echo [bmad-template] ERROR: Template cache not found at "%REPO_DIR%" and --offline was specified.
    echo [bmad-template] Connect to the network and re-run bmad-sync to clone the template repository.
    exit /b 1
)
if exist "%REPO_DIR%" (
    echo [bmad-template] ERROR: "%REPO_DIR%" exists without a valid Git repository.
    echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-sync for a clean refresh.
    exit /b 1
)

echo [bmad-template] Cloning shared BMad template into "%REPO_DIR%"...
"%BMAD_GIT_EXE%" -c core.longpaths=true clone --branch "%BMAD_REPO_BRANCH%" "%BMAD_REPO_URL%" "%REPO_DIR%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to clone "%BMAD_REPO_URL%".
    echo [bmad-template] Confirm you have read access to the template repository, complete sign-in if prompted, and re-run bmad-sync.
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
for /f "delims=" %%U in ('""%%BMAD_GIT_EXE%%" -C "%%REPO_DIR%%" remote get-url origin" 2^>nul') do (
    if not defined CUR_ORIGIN set "CUR_ORIGIN=%%U"
)
if /I "%CUR_ORIGIN%"=="%BMAD_REPO_URL%" goto :origin_ready
echo [bmad-template] Updating cached template origin URL to "%BMAD_REPO_URL%"...
"%BMAD_GIT_EXE%" -C "%REPO_DIR%" remote set-url origin "%BMAD_REPO_URL%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to update origin URL in "%REPO_DIR%".
    echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-sync for a clean refresh.
    exit /b 1
)
:origin_ready
"%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true fetch --prune origin
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to fetch updates from "%BMAD_REPO_URL%".
    echo [bmad-template] Re-run bmad-sync with --offline to use the cached copy.
    exit /b 1
)
set "CUR_BRANCH="
for /f "delims=" %%B in ('""%%BMAD_GIT_EXE%%" -C "%%REPO_DIR%%" rev-parse --abbrev-ref HEAD" 2^>nul') do (
    if not defined CUR_BRANCH set "CUR_BRANCH=%%B"
)
if /I "%CUR_BRANCH%"=="%BMAD_REPO_BRANCH%" goto :repo_pull_ff
"%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true checkout -B "%BMAD_REPO_BRANCH%" "origin/%BMAD_REPO_BRANCH%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to switch cached repo to branch "%BMAD_REPO_BRANCH%".
    echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-sync for a clean refresh.
    exit /b 1
)
goto :repo_ready

:repo_pull_ff
"%BMAD_GIT_EXE%" -C "%REPO_DIR%" -c core.longpaths=true pull --ff-only origin "%BMAD_REPO_BRANCH%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Local cache "%REPO_DIR%" could not fast-forward.
    echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-sync for a clean refresh.
    exit /b 1
)

:repo_ready
:trim_repo_slash
if "%REPO_DIR:~-1%"=="\" if not "%REPO_DIR%"=="\" if not "%REPO_DIR:~-2%"==":\" (
    set "REPO_DIR=%REPO_DIR:~0,-1%"
    goto :trim_repo_slash
)
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR%."

set "INSTALL_SCRIPT=%REPO_DIR%\installer\install.py"
if not exist "%INSTALL_SCRIPT%" (
    echo [bmad-template] ERROR: Installer script not found at "%INSTALL_SCRIPT%".
    echo [bmad-template] Delete "%REPO_DIR%" and re-run bmad-sync for a clean refresh.
    exit /b 1
)

rem ----------------------------------------------------------------------------
rem 4. Ensure Python %BMAD_PYTHON_VERSION% is available via uv
rem ----------------------------------------------------------------------------
"%UV_EXE%" python find --no-project "%BMAD_PYTHON_VERSION%" >nul 2>&1
if not errorlevel 1 goto :python_ready
if "%OFFLINE_MODE%"=="1" (
    echo [bmad-template] ERROR: Python %BMAD_PYTHON_VERSION% is not available locally and --offline was specified.
    echo [bmad-template] Connect to the network and re-run bmad-sync to download Python %BMAD_PYTHON_VERSION%.
    exit /b 1
)
echo [bmad-template] Provisioning Python %BMAD_PYTHON_VERSION% via uv...
"%UV_EXE%" python install "%BMAD_PYTHON_VERSION%"
if errorlevel 1 (
    echo [bmad-template] ERROR: Failed to provision Python %BMAD_PYTHON_VERSION% via uv.
    echo [bmad-template] Check your network/proxy settings and re-run bmad-sync.
    exit /b 1
)

:python_ready

rem ----------------------------------------------------------------------------
rem 5. Hand off to Python installer via uv (self-update safe: parenthesized block
rem    is parsed into memory by cmd.exe before install.py can overwrite this file)
rem ----------------------------------------------------------------------------
:handoff
set "BMAD_ARGS=%*"
set "UV_OFFLINE_ARG="
if "%OFFLINE_MODE%"=="1" set "UV_OFFLINE_ARG=--offline"
setlocal EnableDelayedExpansion
(
    "!UV_EXE!" run --no-project !UV_OFFLINE_ARG! --python "!BMAD_PYTHON_VERSION!" "!INSTALL_SCRIPT!" --template-root "!REPO_DIR!" --caller-cwd "!CALLER_CWD!" --invoked-script "!INVOKED_SCRIPT!" !BMAD_ARGS!
    exit /b !ERRORLEVEL!
)

rem ----------------------------------------------------------------------------
rem Fast-path for --help / -h (avoids network/downloads/PATH mutations)
rem ----------------------------------------------------------------------------
:help_fast_path
set "OFFLINE_MODE=1"
if defined BMAD_LOCAL_REPO set "REPO_DIR=%BMAD_LOCAL_REPO%"
:trim_help_repo_slash
if "%REPO_DIR:~-1%"=="\" if not "%REPO_DIR%"=="\" if not "%REPO_DIR:~-2%"==":\" (
    set "REPO_DIR=%REPO_DIR:~0,-1%"
    goto :trim_help_repo_slash
)
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR%."
set "INSTALL_SCRIPT=%REPO_DIR%\installer\install.py"
call :find_on_path uv.exe "%UV_BIN_SLASH%" UV_EXE
if not defined UV_EXE if exist "%UV_BIN_DIR%\uv.exe" set "UV_EXE=%UV_BIN_DIR%\uv.exe"
if not defined UV_EXE goto :print_help_fallback
if not exist "%INSTALL_SCRIPT%" goto :print_help_fallback
"%UV_EXE%" python find --no-project "%BMAD_PYTHON_VERSION%" >nul 2>&1
if errorlevel 1 goto :print_help_fallback
goto :handoff

:print_help_fallback
echo usage: bmad-sync [-h] [--mode {committed,local}] [--local-rules {agents,copilot,none}]
echo                  [--project-name PROJECT_NAME] [--non-interactive] [--no-shim] [--offline]
echo                  [bootstrap^|install^|update-all^|doctor^|uninstall] [target-dir]
echo.
echo Install or update Shared BMad Template (BMad v7 + custom skills + shared policies).
echo.
echo First run (downloaded bmad-sync.cmd):
echo   bmad-sync.cmd                          Bootstrap toolchain and install bmad-sync on PATH
echo   bmad-sync.cmd C:\Path\To\Project       Bootstrap and install into target folder
echo.
echo Once installed on PATH:
echo   bmad-sync                              Install or update current folder
echo   bmad-sync bootstrap                    Refresh toolchain, cache, and bmad-sync
echo   bmad-sync update-all                   Update all registered projects
echo   bmad-sync doctor [target]              Check toolchain and project setup
echo   bmad-sync uninstall [target]           Remove template-managed files
exit /b 0

rem ----------------------------------------------------------------------------
rem Helper: Find an executable on PATH only (never CWD unless it is the managed dir)
rem ----------------------------------------------------------------------------
:find_on_path
set "FOP_EXE=%~1"
set "FOP_MANAGED=%~2"
set "FOP_OUT=%~3"
set "%FOP_OUT%="
set "FOP_CWD=%CD%"
if not "%FOP_CWD:~-1%"=="\" set "FOP_CWD=%FOP_CWD%\"
for %%D in ("%CD%") do set "FOP_CWD_S=%%~sfD"
if not "%FOP_CWD_S:~-1%"=="\" set "FOP_CWD_S=%FOP_CWD_S%\"
set "FOP_MANAGED_S=%FOP_MANAGED%"
if exist "%FOP_MANAGED%" for %%D in ("%FOP_MANAGED%") do set "FOP_MANAGED_S=%%~sfD"
if not "%FOP_MANAGED_S:~-1%"=="\" set "FOP_MANAGED_S=%FOP_MANAGED_S%\"
for /f "delims=" %%I in ('where "$PATH:%FOP_EXE%" 2^>nul') do call :find_on_path_check "%%I" "%%~dpI" "%%~sdpI"
goto :eof

:find_on_path_check
if defined %FOP_OUT% goto :eof
if /I "%~2"=="%FOP_MANAGED%" goto :find_on_path_accept
if /I "%~3"=="%FOP_MANAGED_S%" goto :find_on_path_accept
if /I "%~2"=="%FOP_CWD%" goto :eof
if /I "%~3"=="%FOP_CWD_S%" goto :eof
:find_on_path_accept
set "%FOP_OUT%=%~1"
goto :eof

rem ----------------------------------------------------------------------------
rem Helper: Validate drive letter for absolute Windows paths
rem ----------------------------------------------------------------------------
:check_drive_letter
call :check_drive_letter_var "%~1" BMAD_BIN_ABS
goto :eof

:check_drive_letter_var
for %%L in (A B C D E F G H I J K L M N O P Q R S T U V W X Y Z) do (
    if /I "%~1"=="%%L" set "%~2=1"
)
goto :eof

rem ----------------------------------------------------------------------------
rem Helper: Canonicalize a directory path (resolves ., .., /, trailing slashes)
rem ----------------------------------------------------------------------------
:canonicalize_dir
set "CD_VAL=%~1"
for %%P in ("%~1") do set "CD_VAL=%%~fP"
:canonicalize_dir_trim
if "%CD_VAL:~-1%"=="\" if not "%CD_VAL%"=="\" if not "%CD_VAL:~-2%"==":\" (
    set "CD_VAL=%CD_VAL:~0,-1%"
    goto :canonicalize_dir_trim
)
set "%~2=%CD_VAL%"
goto :eof

rem ----------------------------------------------------------------------------
rem Helper: Verify PortableGit destination is absent, empty, or bmad-sync owned
rem ----------------------------------------------------------------------------
:check_pgit_dest_safe
set "CPDS_DIR=%~1"
if not exist "%CPDS_DIR%" exit /b 0
if "%BMAD_HAS_LEGACY_DIFF%"=="0" exit /b 0
if not exist "%CPDS_DIR%\." goto :check_pgit_dest_unsafe
if exist "%CPDS_DIR%\.bmad-portablegit" exit /b 0
set "CPDS_HAS_ITEMS=0"
dir /a /b "%CPDS_DIR%" 2>nul | findstr /r "." >nul && set "CPDS_HAS_ITEMS=1"
if "%CPDS_HAS_ITEMS%"=="0" exit /b 0
:check_pgit_dest_unsafe
echo [bmad-template] ERROR: "%CPDS_DIR%" already exists and contains files not managed by bmad-sync. 1>&2
echo [bmad-template] Choose an absent or dedicated directory for BMAD_PORTABLE_GIT_DIR and re-run bmad-sync. 1>&2
exit /b 1

rem ----------------------------------------------------------------------------
rem Helper: Compare two file paths case-insensitively (handling 8.3 short paths)
rem ----------------------------------------------------------------------------
:is_same_path
set "%~3=0"
if /I "%~1"=="%~2" (
    set "%~3=1"
    goto :eof
)
set "ISP_A=%~1"
set "ISP_B=%~2"
if exist "%~1" for %%F in ("%~1") do set "ISP_A=%%~sfF"
if exist "%~2" for %%F in ("%~2") do set "ISP_B=%%~sfF"
if /I "%ISP_A%"=="%ISP_B%" set "%~3=1"
goto :eof

rem ----------------------------------------------------------------------------
rem Helper: Best-effort cleanup of leftover legacy PortableGit directory & PATH
rem ----------------------------------------------------------------------------
:cleanup_legacy_git_best_effort
call :replace_user_path "%LEGACY_PORTABLE_GIT_DIR%\cmd" "%PORTABLE_GIT_DIR%\cmd"
rmdir /s /q "%LEGACY_PORTABLE_GIT_DIR%" >nul 2>&1
goto :eof

rem ----------------------------------------------------------------------------
rem Helper: Safely move a directory (atomic on same volume; copy+verify across volumes)
rem ----------------------------------------------------------------------------
:move_dir_safe
set "BMAD_MOVE_SRC=%~1"
set "BMAD_MOVE_DST=%~2"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$src = $env:BMAD_MOVE_SRC; $dst = $env:BMAD_MOVE_DST;" ^
  "$parent = [System.IO.Path]::GetDirectoryName($dst);" ^
  "if ($parent -and -not (Test-Path -LiteralPath $parent)) { [void][System.IO.Directory]::CreateDirectory($parent) };" ^
  "if (Test-Path -LiteralPath $dst) {" ^
  "  if (-not (Test-Path -LiteralPath $dst -PathType Container)) { throw 'Destination exists and is not a directory' };" ^
  "  $marker = Join-Path $dst '.bmad-portablegit';" ^
  "  $entries = @(Get-ChildItem -LiteralPath $dst -Force -ErrorAction Stop);" ^
  "  if (($entries.Count -gt 0) -and -not (Test-Path -LiteralPath $marker)) { throw 'Destination is non-empty and not owned by bmad-sync' };" ^
  "  Remove-Item -LiteralPath $dst -Recurse -Force" ^
  "};" ^
  "$srcRoot = [System.IO.Path]::GetPathRoot($src); $dstRoot = [System.IO.Path]::GetPathRoot($dst);" ^
  "if ($srcRoot.Equals($dstRoot, [System.StringComparison]::OrdinalIgnoreCase)) {" ^
  "  [System.IO.Directory]::Move($src, $dst);" ^
  "  Set-Content -LiteralPath (Join-Path $dst '.bmad-portablegit') -Value 'managed-by-bmad-sync' -Encoding Ascii" ^
  "} else {" ^
  "  try {" ^
  "    Copy-Item -LiteralPath $src -Destination $dst -Recurse -Force;" ^
  "    if (-not (Test-Path -LiteralPath (Join-Path $dst 'cmd\git.exe'))) { throw 'Copied PortableGit missing cmd\git.exe' };" ^
  "    Set-Content -LiteralPath (Join-Path $dst '.bmad-portablegit') -Value 'managed-by-bmad-sync' -Encoding Ascii" ^
  "  } catch {" ^
  "    if (Test-Path -LiteralPath $dst) { Remove-Item -LiteralPath $dst -Recurse -Force -ErrorAction SilentlyContinue };" ^
  "    throw" ^
  "  };" ^
  "  try {" ^
  "    Remove-Item -LiteralPath $src -Recurse -Force" ^
  "  } catch {" ^
  "    Write-Host \"[bmad-template] Warning: PortableGit copied to '$dst', but could not remove all files in '$src' (files may be in use).\"" ^
  "  }" ^
  "}"
if errorlevel 1 exit /b 1
exit /b 0

rem ----------------------------------------------------------------------------
rem Helper: Parse bootstrapper flags safely via shift (no wildcard globbing)
rem ----------------------------------------------------------------------------
:parse_flags
if "%~1"=="" goto :eof
if "%~1"=="--" goto :eof
if /I "%~1"=="--offline" set "OFFLINE_MODE=1"
if /I "%~1"=="--no-shim" set "NO_SHIM=1"
if /I "%~1"=="--help" set "HELP_MODE=1"
if /I "%~1"=="-h" set "HELP_MODE=1"
shift
goto :parse_flags

rem ----------------------------------------------------------------------------
rem Helper: Verify SHA-256 digest of a downloaded archive/executable
rem ----------------------------------------------------------------------------
:verify_sha256
set "VERIFY_FILE=%~1"
set "VERIFY_EXPECTED=%~2"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$s = [System.IO.File]::OpenRead($env:VERIFY_FILE);" ^
  "try { $h = [System.Security.Cryptography.SHA256]::Create(); try { $actual = [System.BitConverter]::ToString($h.ComputeHash($s)).Replace('-','') } finally { $h.Dispose() } } finally { $s.Dispose() };" ^
  "if (-not $actual.Equals($env:VERIFY_EXPECTED, [System.StringComparison]::OrdinalIgnoreCase)) {" ^
  "  Write-Error \"SHA-256 mismatch for $($env:VERIFY_FILE): expected $($env:VERIFY_EXPECTED), got $actual\";" ^
  "  exit 1" ^
  "}"
if errorlevel 1 (
    echo [bmad-template] ERROR: SHA-256 verification failed for "%VERIFY_FILE%". Check your network/proxy or mirror settings and re-run bmad-sync.
    exit /b 1
)
exit /b 0

rem ----------------------------------------------------------------------------
rem Helper: Safely append a directory to the current user's persistent PATH
rem (Uses PowerShell .NET API instead of setx to avoid the 1024-char truncation bug.)
rem ----------------------------------------------------------------------------
:add_user_path
if "%NO_SHIM%"=="1" exit /b 0
if "%BMAD_SKIP_USER_PATH%"=="1" exit /b 0
set "NEW_PATH_ENTRY=%~1"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$norm = { param($p) $t = $p.TrimEnd('\'); if ($t -match '^[A-Za-z]:$') { $t + '\' } else { $t } };" ^
  "$entry = & $norm $env:NEW_PATH_ENTRY;" ^
  "$cur = [Environment]::GetEnvironmentVariable('Path', 'User');" ^
  "$parts = @(if ($cur) { $cur -split ';' | Where-Object { $_ -ne '' } });" ^
  "$exists = $parts | Where-Object { (& $norm $_).Equals($entry, [System.StringComparison]::OrdinalIgnoreCase) };" ^
  "if (-not $exists) { [Environment]::SetEnvironmentVariable('Path', (($parts + $entry) -join ';'), 'User') }"
if errorlevel 1 (
    echo [bmad-template] Warning: could not update persistent User PATH for "%NEW_PATH_ENTRY%". 1>&2
)
exit /b 0

rem ----------------------------------------------------------------------------
rem Helper: Replace a legacy directory entry in persistent User PATH (or append new)
rem ----------------------------------------------------------------------------
:replace_user_path
if "%NO_SHIM%"=="1" exit /b 0
if "%BMAD_SKIP_USER_PATH%"=="1" exit /b 0
set "OLD_PATH_ENTRY=%~1"
set "NEW_PATH_ENTRY=%~2"
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$norm = { param($p) $t = $p.TrimEnd('\'); if ($t -match '^[A-Za-z]:$') { $t + '\' } else { $t } };" ^
  "$oldN = & $norm $env:OLD_PATH_ENTRY; $newN = & $norm $env:NEW_PATH_ENTRY;" ^
  "$cur = [Environment]::GetEnvironmentVariable('Path', 'User');" ^
  "$parts = @(if ($cur) { $cur -split ';' | Where-Object { $_ -ne '' } });" ^
  "$out = New-Object System.Collections.Generic.List[string]; $seenNew = $false; $changed = $false;" ^
  "foreach ($p in $parts) {" ^
  "  $pn = & $norm $p;" ^
  "  if ($pn.Equals($oldN, [System.StringComparison]::OrdinalIgnoreCase)) {" ^
  "    $changed = $true;" ^
  "    if (-not $seenNew) { $out.Add($newN); $seenNew = $true }" ^
  "  } elseif ($pn.Equals($newN, [System.StringComparison]::OrdinalIgnoreCase)) {" ^
  "    if (-not $seenNew) { $out.Add($p); $seenNew = $true } else { $changed = $true }" ^
  "  } else {" ^
  "    $out.Add($p)" ^
  "  }" ^
  "};" ^
  "if (-not $seenNew) { $out.Add($newN); $changed = $true };" ^
  "if ($changed) { [Environment]::SetEnvironmentVariable('Path', ($out -join ';'), 'User') }"
if errorlevel 1 (
    echo [bmad-template] Warning: could not update persistent User PATH for "%NEW_PATH_ENTRY%". 1>&2
)
exit /b 0
