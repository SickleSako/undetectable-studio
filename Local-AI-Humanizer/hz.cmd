@echo off
setlocal
set "PYTHONPATH=%~dp0vendor;%PYTHONPATH%"
"%~dp0..\Local-AI-Detector\.venv\Scripts\python.exe" -m humanizer.hz %*
