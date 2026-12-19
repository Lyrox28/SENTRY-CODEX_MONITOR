# SENTRY

A desktop dashboard for viewing Codex limits across your own signed-in profiles.
It shows the 5-hour and 7-day limits and reset timers, plus available credits
when Codex reports a usable amount.

## Windows (x64)

1. Install [Python 3.10 or later](https://www.python.org/downloads/windows/).
   Include **Tcl/Tk** and add Python to **PATH** if the installer offers those
   options. If you already have working Python with Tk, skip this step.
2. Install the [official Codex CLI](https://github.com/openai/codex#installing-and-running-codex-cli).
   On Windows with WinGet, you can use:
   ```powershell
   winget install --id OpenAI.Codex --exact
   ```
3. Open a fresh PowerShell window for the one-time checks:
   ```powershell
   python -m tkinter
   codex --version
   ```
   The first command opens a small Tk test window. Close it after it opens.
4. Download `SENTRY.exe` from Releases and double-click it. No terminal or
   installer is required to open SENTRY itself. If Windows cannot find
   `pythonw.exe`, repair the Python installation or check the Python windowed
   entry in Windows **Manage app execution aliases**. This build is unsigned.

## macOS preview (Apple Silicon and Intel)

1. Install [Python with Tk](https://www.python.org/downloads/macos/) and the
   [official Codex CLI](https://github.com/openai/codex#installing-and-running-codex-cli).
   If you use Homebrew, the official Codex cask can be installed with
   `brew install --cask codex`.
2. Run `python3 -m tkinter` once to check that Tk opens. In Finder, extract
   `SENTRY-macOS.zip` and open `SENTRY.app`.
3. The bundle is unsigned and has not been tested on a Mac. Gatekeeper may
   block it. Keep Gatekeeper enabled.

## Linux preview (x86-64 desktop)

1. Install Python 3.10+, Tk, and the
   [official Codex CLI](https://github.com/openai/codex#installing-and-running-codex-cli).
   For example, on Debian or Ubuntu:
   ```sh
   sudo apt install python3 python3-tk
   ```
   On Fedora, the Tk package is `python3-tkinter`.
2. Run `python3 -m tkinter` to check Tk. Use an unlocked desktop keyring
   (Secret Service) to save your separate Codex sign-ins.
3. Extract `SENTRY-Linux-x64.tar.gz` and open `SENTRY` inside the extracted
   folder. Keep the other files next to it. The release was checked against
   the official CLI on Linux using an empty profile; live signed-in UI testing
   has not been done.

## Display and account controls

Open the top **⋯ → Settings** to set a Monthly credit target, leave it at
**None** to display only the reported credit balance, or hide Monthly.
The target does not affect your Codex limits. Use the toolbar sort icon
rather than clicking the table.

**Hide** keeps a profile and can be reversed through Restore. **Delete
from SENTRY** removes the selected local sign-in and profile after one
confirmation, not the ChatGPT account. SENTRY retries cleanup if Windows
locks its files. Hidden accounts still count toward default account
numbering; deleted ones do not. Custom titles stay in place, and a
signed-in account without a custom title uses the part of its email
before `@`.

The latest Windows EXE includes these updates. The macOS and Linux previews
are separate builds.

## Add an account

In SENTRY, click **+ → Open in browser**. Sign in to the intended account in
your browser and wait for the popup to close. Repeat only for accounts you
control. These profiles are separate from the default Codex login on the PC.

Saved logins stay with Codex and your operating system's credential store.
They are not included in the repository or download. Existing Windows
`CodexQuota` profiles stay where they are; new profiles use
`%LOCALAPPDATA%\SENTRY`.

There is no standalone Android APK yet. The
[official Codex usage page](https://chatgpt.com/codex/settings/usage) works for
the account currently signed in.

## Build from source

On Windows, open the source folder in VS Code and press **Ctrl+Shift+B** to
build `dist\SENTRY.exe` with PyInstaller. This is only for rebuilding the
source, not for running the downloaded EXE. The platform source bundle also
includes the macOS and Linux packaging scripts. See [LICENSES.txt](LICENSES.txt)
for third-party notices.
