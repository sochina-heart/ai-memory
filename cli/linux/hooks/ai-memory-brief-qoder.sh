#!/usr/bin/env sh
# ai-memory hook wrapper (Linux / Git Bash). Reads the payload on stdin and dispatches by hook_event_name.
# Register it for SessionStart, UserPromptSubmit, Stop and PreCompact in ~/.qoder/settings.json.
exec ai-memory hook qoder
