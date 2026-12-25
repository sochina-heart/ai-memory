@echo off

rem ai-memory hook wrapper (Windows). Reads the payload on stdin and dispatches by hook_event_name.

rem Register it for SessionStart, Stop and PreCompact in the client hooks config. Keep this file ASCII-only.

call ai-memory.cmd hook grok

