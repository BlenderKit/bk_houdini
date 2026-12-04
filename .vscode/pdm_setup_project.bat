@echo off
setlocal
pushd "%~dp0.." || exit /b 1

where pdm >nul 2>nul
if errorlevel 1 (
    echo PDM not found. Install it from https://pdm-project.org/ and add it to PATH.
    popd
    exit /b 1
)

echo Initializing Git submodules...
git submodule update --init --recursive
if errorlevel 1 (
    echo Git submodule initialization failed.
    popd
    exit /b 1
)

echo Installing project and development dependencies...
call pdm install --group dev --frozen-lockfile
if errorlevel 1 (
    echo PDM dependency installation failed.
    popd
    exit /b 1
)

echo Vendoring QtPy dependencies into the plugin...
call pdm run python dev.py vendor
if errorlevel 1 (
    echo Vendoring dependencies failed.
    popd
    exit /b 1
)

echo Building the Blendkit Client...
call pdm run python dev.py client
if errorlevel 1 (
    echo Client build failed. Install the Go toolchain required by bk_client.
    popd
    exit /b 1
)

echo Setup complete. Select the .venv interpreter in VS Code.
popd
