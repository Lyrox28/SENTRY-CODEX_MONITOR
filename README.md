# SENTRY

A desktop dashboard for viewing Codex limits across your own signed-in profiles.
It shows the 5-hour and 7-day limits and reset timers, plus available credits
when Codex reports a usable amount.

## Windows (x64)

1. Install the [official Codex CLI](https://github.com/openai/codex#installing-and-running-codex-cli).
   SENTRY needs the native `codex.exe`, not an npm `.cmd` shim.
2. Download the **standalone** `SENTRY.exe` from a release that explicitly
   lists it and double-click it. This Windows x64 build bundles Python
   and Tcl/Tk; no separate Python installation, setup installer or
   terminal is needed to open it. The EXE is unsigned.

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

## Build the standalone Windows EXE

**GitHub:** Commit this source, including `.github/workflows/windows-build.yml`,
to the default branch. Open **Actions → Build SENTRY for Windows → Run workflow**.
After the run passes, open **Artifacts → SENTRY-Windows-x64** and extract the ZIP.
The workflow is manual, needs no Codex login, and never publishes a release.

**Local Windows:** Use x64 Python 3.13 with Tcl/Tk for building only. Open the
source folder in VS Code and press **Ctrl+Shift+B** (or run `Build-EXE.cmd`).
The build produces `dist/SENTRY.exe`, `dist/LICENSES.txt`, and `dist/SHA256.txt`.

Both routes run the unit tests, then launch the frozen GUI with Python removed
from PATH and an empty temporary profile store. The check verifies Tk, the
embedded assets and a native SENTRY window icon, not the taskbar's pinned
shortcut. To verify pinning, open the EXE on Windows, confirm the cyan S appears
in the taskbar, pin it, close the app, then reopen it from that pin. If an
old pin points to Python or an earlier launcher, remove that pin first.
