#!/usr/bin/env sh
# ai-memory hook wrapper (Linux / Git Bash). Reads the payload on stdin and dispatches by hook_event_name.
# WorkBuddy has SessionStart and SessionEnd (no Stop).
exec ai-memory hook workbuddy
