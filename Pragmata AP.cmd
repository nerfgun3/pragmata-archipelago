@echo off
if exist "%~dp0python\pythonw.exe" (
  start "" "%~dp0python\pythonw.exe" -I "%~dp0tools\pragmata_launcher.py" %*
) else (
  start "" "%~dp0.venv\Scripts\pythonw.exe" -I "%~dp0tools\pragmata_launcher.py" %*
)
