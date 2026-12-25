@echo off

rem ai-memory hook wrapper (Windows). Reads the payload on stdin and dispatches by hook_event_name.

rem Register it for sessionStart, stop and preCompact in ~/.cursor/hooks.json. Keep this file ASCII-only.

call ai-memory.cmd hook cursor

