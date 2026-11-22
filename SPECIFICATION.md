# WordCounter — Specification & Requirements

## Core Functionality

### Word Counting
- **Counts approximate word starts** (not final document word count): transitions from non-alphanumeric to alphanumeric characters
- **Tracks by date**: daily totals stored in `%LOCALAPPDATA%\WordCounter\daily.json`
- **Global keyboard hook**: runs system-wide, counts typing in any window (browser, editor, etc.)
- **No text logging**: only stores date → integer count, never captures keystroke content or sequences

### Key State Management
- **F9 hotkey**: pause/resume monitoring
- **Modifier suppression**: Ctrl/Alt/Win key states suppress counting (to avoid counting hotkeys)
- **Window/Process tracking**: resets word-boundary state when switching windows or processes

## UI & Windows

### Statistics Window (Detailed)
- **Layout**: 470×560, positioned in bottom-right corner of work area
- **Content**:
  - Typing statistics (11pt bold header)
  - Row pairs: label (left) + value (right) for:
    - Today, Yesterday
    - 7-day average (calendar days + active days)
    - 30-day average (calendar days + active days)
    - Best day, All-time total
    - First recorded day, Last recorded day
  - Last 7 days: bar chart with daily counts and dates (dd.mm format)
  - Status: PAUSED/TRACKING + privacy mode indicator
  - Local data path
- **Button**: "Today's count" → switches to overlay window
- **Updates**: every 1 second when open
- **Multi-monitor support**: respects taskbar, falls back to screen resolution

### Today's Count Overlay Window
- **Layout**: 160×60 (compact), positioned in top-right corner of work area
- **Content**: only today's word count in 10pt bold font
- **Button**: "More" → switches to detailed statistics window
- **Features**:
  - Always-on-top (stays above other windows)
  - **Draggable**: click-and-drag on background, counter label, or title bar to reposition
  - **Position memory (in-session only)**:
    - Remembers last position within a single app session
    - Restores position when reopened (within same session)
    - Falls back to default top-right corner if remembered position is off-screen (e.g., disconnected monitor)
    - Resets to default on app restart (position not persisted to disk)
    - Multi-monitor aware: validates position against virtual desktop bounds
- **Updates**: every 1 second when open

### Tray Menu
- **Statistics**: open detailed statistics window (double-click also works)
- **Today's count (always on top)**: open compact overlay window
- **Pause / Resume (F9)**: toggle monitoring
- **Privacy Mode: allowlist only**: toggle between exclusion-list and allowlist-only modes
- **Open settings JSON**: edit config file in default editor
- **Reload settings JSON**: reload config without restarting
- **Restart keyboard listener**: manually re-arm the global keyboard hook (useful if Windows silently drops it)
- **Start with Windows**: toggle autostart registration
- **Exit**: save data and quit

## Keyboard Listener Health & Recovery

### Problem: Silent Hook Dropout
- Windows can silently drop the low-level keyboard hook (especially around lock/unlock, sleep, secure desktop transitions)
- The listener thread remains alive with no detectable error
- Result: counting stops until app restart

### Solution: Auto-Healing
1. **Modifier Validation** (on every keystroke):
   - Calls `GetAsyncKeyState()` to verify Ctrl/Alt/Win modifiers are still physically held
   - Clears "stuck" modifiers that Windows lost release events for

2. **Watchdog Thread**:
   - Checks listener health every 60 seconds
   - Immediately restarts listener if thread has died (`is_alive()` = False)
   - Defensively re-arms listener every 15 minutes regardless (catches silent drops with no detectable error)
   - Keeps itself alive (doesn't crash on restart errors)

3. **Manual Restart Button**:
   - Tray menu: "Restart keyboard listener"
   - Also bound to watchdog logic for consistency

## Configuration

### Config File Format
- **Path**: `%LOCALAPPDATA%\WordCounter\config.json`
- **Defaults**:
  ```json
  {
    "privacy_mode": false,
    "allowed_processes": ["notepad.exe", "winword.exe", "code.exe"],
    "excluded_processes": [
      "keepass.exe", "keepassxc.exe", "bitwarden.exe", "1password.exe",
      "lastpass.exe", "credentialuibroker.exe"
    ]
  }
  ```
- **Reloadable**: changes apply immediately via "Reload settings JSON" menu item

### Process Filtering
- **Exclusion-list mode** (default, `privacy_mode: false`):
  - Counts all processes except those in `excluded_processes`
  - Use for general tracking; privacy-sensitive apps in exclude list
- **Allowlist mode** (`privacy_mode: true`):
  - Counts only processes in `allowed_processes`
  - Stronger privacy; must explicitly add each app to track it

### Performance Optimization
- **Config caching**: process name lists pre-normalized once per config change, not on every keystroke
- **Key lookups**: O(1) dict/frozenset for modifier and nav-key detection (instead of tuple membership testing)
- **Data snapshot**: single `_snapshot_counts()` call per redraw cycle, shared between summary and histogram

## Data Persistence

### JSON Format
- **File**: `daily.json` in `%LOCALAPPDATA%\WordCounter\`
- **Structure**: `{ "YYYY-MM-DD": count_int, ... }`
- **Atomic writes**: temp file + atomic replace, prevents partial writes on power loss

### Save Strategy
- **Interval**: at most once per 10 minutes
- **Trigger**: only when data changes (`dirty` flag)
- **On exit**: force save
- **Tolerance**: unexpected power loss may lose up to ~10 minutes of counts

## Windows Autostart
- **Registry path**: `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
- **Entry name**: `WordCounter`
- **Value**: path to `pythonw.exe` or current Python interpreter + script
- **Important**: if you move the script after enabling autostart, toggle autostart off/on to update the path

## Multi-Monitor Support
- **Work area**: respects taskbar via `SystemParametersInfoW(SPI_GETWORKAREA)`
- **Virtual desktop**: tracks `SM_XVIRTUALSCREEN`, `SM_YVIRTUALSCREEN`, etc. for position validation
- **Fallback**: uses screen resolution if taskbar query fails

## Limitations & Caveats

### Keyboard Hook Limitations
- **Console windows**: IME composition, dead keys, certain keyboard layouts, remote sessions may skew counts
- **Pasted text**: not counted (hook doesn't see paste operations)
- **Elevated processes**: if running as admin and an app runs elevated, that app's typing is not intercepted
- **F9 reserved**: global hotkey, not forwarded differently to apps

### Privacy Considerations
- **Global hook** in sensitive input fields: cannot reliably distinguish password fields inside permitted apps (esp. browsers)
- **Mitigation**: use allowlist mode (don't add browsers), manually pause before entering sensitive data, or exclude password managers

### Counting Semantics
- Approximate **word starts**, not final document word counts
- Repeated physical key events, Backspace/Delete/navigation, shortcuts can create small approximation errors
- Expected accuracy within ~1-5% for typical usage

## Development & Git Workflow

### Rules
- **No auto-commit/push**: always ask user for explicit permission before `git commit` or `git push`
- **Commit message length**: keep ≤200 characters (especially for small commits)
- **Attribution**: include `Co-Authored-By: Claude Haiku 4.5 <noreply@anthropic.com>` in commit messages

### Session State (In-Memory Only)
- Overlay window position stored in `self.today_overlay_pos`
- Resets to `None` on app restart (no persistent storage)
- Restored when overlay reopened within same session
- Validated against multi-monitor virtual desktop

## Testing & Verification Checklist

- [ ] Word counting works across multiple windows (browser, editor, etc.)
- [ ] F9 pause/resume functions
- [ ] Statistics window opens and updates every 1 second
- [ ] Overlay window opens, is draggable, and stays on top
- [ ] Switching between windows (via "Today's count" and "More" buttons) works
- [ ] Window positions restored in-session, reset on restart
- [ ] Reload settings takes effect immediately
- [ ] Autostart toggle works (check registry)
- [ ] Lock/unlock recovery: counting resumes after screen lock
- [ ] Sleep recovery: counting resumes after sleep
- [ ] Multi-monitor: position survives on secondary monitor, resets if disconnected
- [ ] Accuracy: manual vs. program word count differs by <5%

## Future Considerations
- Persistent session storage (save/restore overlay position across app restarts if desired)
- Per-app statistics (track which app received how many words)
- Weekly/monthly reports
- Export to CSV/JSON
- Custom exclusion rules (regex, window titles)