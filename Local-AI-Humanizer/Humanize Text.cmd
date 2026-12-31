@echo off
setlocal
echo ========================================================
echo  Local AI Humanizer (Humanizer-12B Q6_K + Mesmer 4B)
echo ========================================================
echo.
if not "%~1"=="" (
    echo Rewriting file: "%~1"
    "%~dp0..\Local-AI-Detector\.venv\Scripts\python.exe" "%~dp0humanize_text.py" --file "%~1" -o "%~dpn1_humanized%~x1" --best-of 3
    echo.
    echo Saved to: "%~dpn1_humanized%~x1"
    pause
    exit /b 0
)
echo Paste text below and press Ctrl+Z then Enter when done (or drop a .txt/.md/.docx file onto this script):
echo.
"%~dp0..\Local-AI-Detector\.venv\Scripts\python.exe" "%~dp0humanize_text.py"
echo.
pause
