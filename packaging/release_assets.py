"""Write release checksum and runtime notices; downloads only public license text."""
import hashlib
from importlib.metadata import distribution
from pathlib import Path
import sys
from urllib.request import urlopen

exe = Path(sys.argv[1]).resolve(strict=True)
python_root = Path(sys.base_prefix)
dist = distribution("pyinstaller")
py_license = python_root / "LICENSE.txt"
if not py_license.is_file():
    raise SystemExit("CPython LICENSE.txt was not found in the build interpreter.")
notices = [
    ("CPython", py_license.read_text(encoding="utf-8")),
]
boot_license = next(
    (dist.locate_file(f) for f in dist.files or ()
     if f.name.lower() in {"copying.txt", "copying", "license.txt", "license"}
     and (f.parts[0] == "PyInstaller" or ".dist-info" in f.parts[0])), None)
if boot_license is None:
    raise SystemExit("PyInstaller bootloader license was not found in the build environment.")
notices.append(("PyInstaller and bootloader exception", boot_license.read_text(encoding="utf-8")))
for name, repo in (("Tcl", "tcl"), ("Tk", "tk")):
    url = f"https://raw.githubusercontent.com/tcltk/{repo}/core-8-6-branch/license.terms"
    with urlopen(url, timeout=20) as response:
        notice = response.read(65537).decode("utf-8")
    if len(notice) > 65536 or "Regents" not in notice or "DISCLAIM" not in notice:
        raise SystemExit(f"Unexpected {name} license response")
    notices.append((name, notice))

(exe.parent / "LICENSES.txt").write_text(
    "\n\n".join(f"{name}\n{'=' * len(name)}\n\n{body.strip()}" for name, body in notices) + "\n",
    encoding="utf-8",
)
with exe.open("rb") as handle:
    digest = hashlib.file_digest(handle, "sha256").hexdigest()
(exe.parent / "SHA256.txt").write_text(f"{digest}  {exe.name}\n", encoding="ascii")
