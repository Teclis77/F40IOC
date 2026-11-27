@echo off
REM ============================================================
REM setup_f40.bat
REM Setup Python environment for F40 HTTP bridge server
REM Run from: C:\Software\TokupicRemote\Python\
REM ============================================================

echo [F40] Creating Python virtual environment...
python -m venv venv
if errorlevel 1 (
    echo ERROR: Failed to create venv. Is Python installed?
    exit /b 1
)

echo [F40] Installing packages...
venv\Scripts\pip install --upgrade pip
venv\Scripts\pip install grpcio grpcio-tools paramiko
venv\Scripts\pip install "betterproto[compiler]==2.0.0b7"
venv\Scripts\pip install grpclib

echo [F40] Generating classic grpcio stubs...
venv\Scripts\python -m grpc_tools.protoc -I..\Protos\ --python_out=. --grpc_python_out=. ..\Protos\Acquisition.proto ..\Protos\Application.proto ..\Protos\Common.proto ..\Protos\Devices.proto

echo [F40] Generating betterproto stubs...
set PATH=%PATH%;%~dp0venv\Scripts
venv\Scripts\python -m grpc_tools.protoc -I..\Protos\ --python_betterproto_out=tokupic2 ..\Protos\Acquisition.proto ..\Protos\Application.proto ..\Protos\Common.proto ..\Protos\Devices.proto
if exist tokupic2\tokupic (
    xcopy /E /I /Y tokupic2\tokupic tokupic
    rmdir /S /Q tokupic2
    echo [F40] Betterproto stubs generated in tokupic\
) else (
    echo WARNING: Betterproto stubs generation failed. Check grpclib installation.
)

echo.
echo [F40] Setup complete!
echo [F40] Start the server with:
echo        venv\Scripts\python.exe f40_http_server.py
echo.
pause
