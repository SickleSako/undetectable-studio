@echo off
setlocal
set "PATH=%~dp0bin;%PATH%"
echo Starting Humanizer-12B Q6_K server on http://127.0.0.1:8080 ...
echo Keep this window open while using hz.cmd or API calls. Press Ctrl+C to stop.
"%~dp0bin\llama-server.exe" -m "%~dp0model\humanizer-12b-Q6_K.gguf" -c 8192 -np 1 -ngl 99 -fa on -ctk q8_0 -ctv q8_0 --host 127.0.0.1 --port 8080
