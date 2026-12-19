# SENTRY

A Windows dashboard for monitoring quota on your own Codex profiles. It uses
the official Codex CLI, with a separate local profile for each explicit sign-in.

- **5h / 7d:** remaining percentage and reset timer.
- **Monthly:** known credit amounts against a 250-credit target. A dash means
  the amount was not available.
- SENTRY does not switch accounts, redeem credits, or bypass quotas. Saved
  profiles and credentials are local and are not part of this repository.

## Run the application

Extract the separate Windows application ZIP and double-click `SENTRY.exe`.
The launcher uses the installed Python 3.10+ (including Tk and `pythonw.exe`)
and the official Codex CLI. It does not require a terminal or administrator
access. See [the full guide](README.txt) for profile behavior.

## Build

Open this folder in VS Code and press **Ctrl+Shift+B** on Windows. The bundled
task runs the tests and builds a PyInstaller Windows app at
`dist\SENTRY.exe`. The first build installs PyInstaller into a local build
environment. The released lightweight GUI-launcher variant can instead be
reproduced with `build_windows_app.py` and pip's vendored distlib 0.4.4.
The same S icon is embedded in both the application window and the EXE.

Third-party notices: [LICENSES.txt](LICENSES.txt).

New profiles and changed preferences use %LOCALAPPDATA%\SENTRY.
Existing CodexQuota profile folders are discovered at their original paths so
their Codex sign-ins are not moved, copied or recreated. Do not rename or
delete that legacy folder while you are still using its profiles.
