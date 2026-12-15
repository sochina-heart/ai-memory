@echo off
rem ai-memory CLI launcher for Windows. Resolves cli/ai-memory.py from this file's location.
rem -S skips site init (~180ms faster). ai-memory.py is stdlib-only: if a third-party
rem import is ever added, remove -S or add site-packages to sys.path explicitly.
setlocal
for %%I in ("%~dp0..") do set "CLI_DIR=%%~fI"
if defined AI_MEMORY_PY (set "PY=%AI_MEMORY_PY%") else (set "PY=C:\data\mise\installs\python\latest\python.exe")
if not exist "%PY%" set "PY=python"
"%PY%" -S -X utf8 "%CLI_DIR%\ai-memory.py" %*
