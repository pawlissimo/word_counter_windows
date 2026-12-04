# WordCounter for Windows

Local, approximate **Words typed** counter. Works across desktop applications and browsers. No text, keystroke sequences, window titles, or per-app activity logs are stored. Only date → integer count is persisted.

## Requirements / Installation

- Windows 10/11; Python 3.10+.
- From this directory in PowerShell:

```powershell
py -m pip install -r requirements.txt
py word_counter.py
```

Note. The easies way to run the script (after creating a virtual environment):
```shell
<full path to>/word_counter_windows/.venv/Scripts/python.exe word_counter.py
```

For a terminal-free launch, use `pythonw.exe word_counter.py` (or toggle **Start with Windows** in the tray). When enabled, autostart is saved for the current Windows user under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, referencing the current script path. Do not move the script afterward without toggling autostart off/on.

## System tray

- Double-click the icon (or choose **Statistics**) to view Today, Yesterday, 7/30-day means (calendar-day and active-day), record day, all-time total, first/last recorded day, and a last-7-days bar chart. The window has a **Today's count** button to switch to the overlay below.
- **Today's count (always on top)**: a small always-on-top window showing just today's word count, with a **Detailed statistics** button to switch back to the full Statistics window. Opening it again while it's already open is a no-op.
- **Pause / Resume**: toggles monitoring (also F9 global hotkey).
- **Privacy Mode**: *allowlist* only — process names in `allowed_processes` are counted; all others ignored.
- **Restart keyboard listener**: re-creates the global keyboard hook and resets key state, in case counting stops (e.g. after sleep). A background watchdog also does this automatically — every 15 minutes defensively, or immediately if the listener thread is found to have died — since Windows can silently drop a low-level keyboard hook (notably around lock/unlock or sleep) without any error.
- **Start with Windows**: toggles per-user autostart.
- **Open settings JSON** / **Reload settings JSON**: edit and reload process allowlist/exclusions.
- **Exit**: saves data and quits.

## Local files

`%LOCALAPPDATA%\WordCounter\daily.json` — daily integer totals.  
`%LOCALAPPDATA%\WordCounter\config.json` — optional settings (created when first opened from tray).

Example configuration:

```json
{
  "privacy_mode": false,
  "allowed_processes": ["notepad.exe", "winword.exe", "code.exe"],
  "excluded_processes": ["keepass.exe", "keepassxc.exe", "bitwarden.exe", "1password.exe", "lastpass.exe", "credentialuibroker.exe"]
}
```

**Privacy caveat:** A global keyboard hook receives key events even in sensitive input fields. The app does not store their content, but it cannot reliably detect password fields *inside* permitted apps (especially browsers). Exclusion by process name also applies to every window in that process. For stronger protection use the allowlist mode, keep browsers off the allowlist, or manually pause while entering sensitive data. This code does not use network APIs; dependencies should be obtained from trusted package sources and audited if necessary.

## Persistence and counting semantics

- Saves **at most once per 10 minutes**, and only if the count changed; additionally saves on a normal Exit. An unexpected power loss may lose up to roughly 10 minutes of counts. Atomic JSON replacement prevents a partial saved file under normal filesystem conditions.
- Detects **word starts** based on alphanumeric characters separated by space, punctuation, navigation or editing events. This is **not** a transcript or final-document word count; `Backspace`, shortcuts, IME composition, dead keys, certain keyboard layouts, console/remote sessions, elevated apps, and window-focus changes may skew totals. Pasted text is not counted. Repeated physical key events can create approximation errors. F9 is reserved for pause/resume and is not forwarded differently (it is still delivered to the app).
- A new calendar day is detected on the next keyboard event; totals are associated with the event's local date.
- No guarantee against double-running the script: launch only one instance.
- Processes where the foreground executable cannot be identified are ignored (fail closed).

## Licensing

This example implementation is released under the MIT License. See `LICENSE`.
