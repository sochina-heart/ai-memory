@echo off
rem ai-memory hook wrapper (Windows). Reads the payload on stdin and dispatches by hook_event_name.
rem WorkBuddy has SessionStart and SessionEnd (no Stop). Keep this file ASCII-only.
call ai-memory.cmd hook workbuddy
