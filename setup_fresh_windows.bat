@echo off
REM ===========================================================================
REM  Voice Assistant - Fresh Windows PC setup
REM ---------------------------------------------------------------------------
REM  Installs prerequisites (Python 3.11, Git, Ollama) via winget when missing,
REM  creates the Python virtual environment, installs the runtime dependencies,
REM  and optionally pulls the default local model.
REM
REM  Run this from the repository root (the folder that contains main.py):
REM      setup_fresh_windows.bat                 (runtime only)
REM      setup_fresh_windows.bat dev             (also installs pytest / dev deps)
REM
REM  Safe to re-run: existing tools and the virtual environment are reused.
REM  No admin rights are required for per-user winget installs, but Windows may
REM  show a UAC prompt for some packages.
REM ===========================================================================

setlocal enabledelayedexpansion
cd /d "%~dp0"

set "DEVMODE="
if /I "%~1"=="dev" set "DEVMODE=1"

echo ===========================================================================
echo   Voice Assistant - Fresh Windows Setup
echo   Working directory: %CD%
echo ===========================================================================
echo.

if not exist "main.py" (
  echo [X] main.py not found in this folder.
  echo     Please run this script from the repository root and try again.
  goto :fail
)

REM --- 1. winget availability -------------------------------------------------
set "HAVE_WINGET=1"
where winget >nul 2>&1 || set "HAVE_WINGET="
if not defined HAVE_WINGET (
  echo [!] winget was not found. Automatic prerequisite install is unavailable.
  echo     Install "App Installer" from the Microsoft Store to get winget, or
  echo     install these manually and re-run this script:
  echo        - Python 3.11 (64-bit)  https://www.python.org/downloads/windows/
  echo        - Git                   https://git-scm.com/download/win
  echo        - Ollama                https://ollama.com/
  echo.
)

REM --- 2. Python 3.11 ---------------------------------------------------------
py -3.11 --version >nul 2>&1
if errorlevel 1 (
  if defined HAVE_WINGET (
    echo [*] Installing Python 3.11 ...
    winget install -e --id Python.Python.3.11 --accept-package-agreements --accept-source-agreements
  ) else (
    echo [X] Python 3.11 is required and winget is unavailable. Install it manually.
    goto :fail
  )
) else (
  echo [ok] Python 3.11 is present.
)

REM --- 3. Git (used for cloning / updates) ------------------------------------
where git >nul 2>&1
if errorlevel 1 (
  if defined HAVE_WINGET (
    echo [*] Installing Git ...
    winget install -e --id Git.Git --accept-package-agreements --accept-source-agreements
  ) else (
    echo [!] Git not found - optional, skipping.
  )
) else (
  echo [ok] Git is present.
)

REM --- 4. Ollama (local LLM runtime) ------------------------------------------
where ollama >nul 2>&1
if errorlevel 1 (
  if defined HAVE_WINGET (
    echo [*] Installing Ollama ...
    winget install -e --id Ollama.Ollama --accept-package-agreements --accept-source-agreements
    echo [i] If "ollama" is not recognized later in this window, close and reopen
    echo     the terminal so the new PATH is picked up, then re-run this script.
  ) else (
    echo [!] Ollama not found. Install it from https://ollama.com/ to use the local model.
  )
) else (
  echo [ok] Ollama is present.
)

REM --- 5. Virtual environment -------------------------------------------------
REM  Use explicit "does python.exe exist" checks instead of errorlevel: inside a
REM  parenthesized block batch expands %errorlevel% at parse time, so the nested
REM  errorlevel checks did not re-evaluate and the fallback/failure path misfired.
if exist ".venv\Scripts\python.exe" goto :venv_exists

echo [*] Creating virtual environment (.venv) ...
py -3.11 -m venv .venv

if not exist ".venv\Scripts\python.exe" (
    echo [!] py -3.11 launcher unavailable - trying 'python' on PATH ...
    python -m venv .venv
)

if not exist ".venv\Scripts\python.exe" (
    echo [X] Failed to create the virtual environment.
    goto :fail
)

echo [ok] Virtual environment created.
goto :venv_done

:venv_exists
echo [ok] Virtual environment already exists.

:venv_done
set "VENV_PY=.venv\Scripts\python.exe"

REM --- 6. Dependencies --------------------------------------------------------
echo [*] Upgrading pip ...
"%VENV_PY%" -m pip install --upgrade pip
if errorlevel 1 ( echo [X] Failed to upgrade pip. & goto :fail )

if defined DEVMODE (
  set "REQ=requirements-dev.txt"
) else (
  set "REQ=requirements.txt"
)
echo [*] Installing dependencies from !REQ! ...
"%VENV_PY%" -m pip install -r "!REQ!"
if errorlevel 1 ( echo [X] Dependency installation failed. & goto :fail )
echo [ok] Python dependencies installed.

REM --- 7. Optional: pull the default local model -----------------------------
echo.
where ollama >nul 2>&1
if not errorlevel 1 (
  set "PULL="
  set /p PULL="Pull the default model 'qwen2.5-coder:32b' now? Large download (y/N): "
  if /I "!PULL!"=="Y" (
    echo [*] Pulling qwen2.5-coder:32b ...
    ollama pull qwen2.5-coder:32b
  ) else (
    echo [i] Skipped. Pull it later with: ollama pull qwen2.5-coder:32b
    echo     For a smaller machine, set DEFAULT_MODEL in config.py and pull that model instead.
  )
) else (
  echo [i] Ollama not on PATH in this window - skip the model pull for now.
  echo     After reopening the terminal: ollama pull qwen2.5-coder:32b
)

echo.
echo ===========================================================================
echo   Setup complete.
echo   1. Make sure the Ollama service is running and the model is pulled.
echo   2. Start the desktop app:
echo        .venv\Scripts\python.exe main.py
echo ===========================================================================
echo.
pause
endlocal
exit /b 0

:fail
echo.
echo Setup did not complete. Fix the issue above and run the script again.
echo.
pause
endlocal
exit /b 1
