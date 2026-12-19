SENTRY | Windows desktop preview
==========================================

SENTRY FLIGHT DECK
 Each account shows 5h, 7d and Monthly together. The first two always stay
 in percent. The Monthly gauge shows credits left when a usable amount is
 available. The sort icon is beside +. Drag or scroll the account area.
 Right-click an account or use its three-dot menu for account actions.

SORT
 The sort icon offers account, 5h/7d remaining and reset, and monthly usage
 amount and %. Each can sort either direction. Missing fields
 sort last. Click a gauge header or a visible reset timer to sort that metric.
 The initial order is shortest 5h reset first.

MONTHLY & CREDITS
 Use the top toolbar ... > Settings to change Max monthly credits or hide
 the Monthly column. The setting is local and does not change Codex quotas.
 When an available credit amount is known, the gauge displays it as a
 percentage of your 250-credit target, e.g. 100 / 250 = 40%. The target is
 not an official entitlement. If no monthly amount is available, an explicit
 credit balance can be shown instead and is labeled Balance. A real zero
 stays 0%, even if the balance has no credits; a missing credit amount is
 shown as a hyphen (-). Monthly has no reset display or sort; 5h and 7d
 keep their own reset timers. The default ChatGPT desktop login is ignored.

UPGRADE FROM AN EARLIER VERSION
 Close the old checker and launch this version. It reuses the same saved
 profiles without changing their sign-ins. Do not delete the profile folder.
 Fixed the redraw crash when a visible account runs out of 5h or 7d quota.
 Visual references (no copied code or new dependencies):
 https://github.com/GitSquared/edex-ui and https://github.com/arwes/arwes

VS CODE / BUILD A WINDOWS EXE
 Open this extracted folder in VS Code (File > Open Folder). Press
 Ctrl+Shift+B, or run .\Build-EXE.cmd in the terminal. The first build
 installs PyInstaller from PyPI into .build-venv. The script runs the tests
 before building dist\SENTRY.exe. The EXE is unsigned, bundles Python
 and the icons, and still needs the official Codex CLI installed separately.
 It reuses the same settings and profiles. To debug the source,
 install the Microsoft Python extension with Python Debugger and use F5.

REQUIREMENTS FOR RUNNING THE SOURCE
- Windows, Python 3.10+ with Tk, and the official native Codex CLI.
- It uses python, not the optional py launcher. No MSI or Python packages.

OPEN
Extract the separate application ZIP and double-click SENTRY.exe. For source
development, open in VS Code and use the SENTRY: Run task.
The checker ignores the ChatGPT desktop/default Codex account. Only profiles
you explicitly added here are listed and refreshed. Existing checker profiles
are preserved. The default desktop login is not removed or modified.
If the app cannot find Codex, use your trusted official native executable:
    python quota.py --codex "C:\full\path\to\official\codex.exe"
An npm .cmd or PowerShell wrapper is not accepted as the executable.

ADD EDU OR PERSONAL PROFILES
1. In the top toolbar, click Add account. No profile name is required.
2. In the Sign in popup, click Open in browser or Copy link. Paste the link
   into a browser on this same PC, and choose the intended account and workspace.
   Keep the popup open until sign-in finishes. Do not share the link.
3. The popup closes automatically once Codex confirms the saved account. The
   checker then refreshes the row. If sign-in fails, the popup stays open.
4. The app assigns a label like Account 1. Rename label is optional. Repeat for other accounts you are authorized to use.
If you opened an earlier version, close it first. The title should say SENTRY.
Existing named profile folders are reused; do not sign in again unless the row asks.
Right-click a signed-out row and choose Sign in to retry. Login is never
started silently; the browser and any MFA require your confirmation.
Right-click a row and choose Rename to change only its display name.

REMOVE / RESTORE
Right-click a row and choose Remove from checker. This only hides it and stops its
quota worker. No logout, credential deletion, or changes to Codex itself.
Use Restore account to bring back a specific row. The saved login is reused
if still valid. Visibility settings live in hidden.json, not in credentials.

Expired windows do not show a made-up refreshed percent.

Each additional account gets a separate CODEX_HOME and the official CLI's OS
keyring. No login is copied or rotated. The checker does not read auth.json,
API keys, session logs or chats. The official CLI handles account login and
its usual network traffic. The checker's usage RPCs are read-only, and it
does not redeem resets, change settings in KAIRO, or auto-install updates.
Local display names are stored in labels.json; emails are not stored there.

Refresh is about once a minute while visible; rate-limit notifications from
that connection can prompt an earlier read. The reset countdown is local.
No window is guaranteed for a given Edu workspace. Compare the email and
quota against /status in Codex with the same account and workspace. Sign-in
with the same account/workspace twice does not grant additional usage.

TESTS
    python -m unittest -v
Mocked subprocess/IPC and functional tests only. Actual Windows GUI,
browser login, OS credential store and live Edu quota still need verification.

Official protocol: https://learn.chatgpt.com/docs/app-server

Icon reference (independently drawn raster equivalents): https://lucide.dev/icons/

New profiles and changed preferences use %LOCALAPPDATA%\SENTRY.
Existing CodexQuota profile folders are discovered at their original paths so
their Codex sign-ins are not moved, copied or recreated. Do not rename or
delete that legacy folder while you are still using its profiles.
