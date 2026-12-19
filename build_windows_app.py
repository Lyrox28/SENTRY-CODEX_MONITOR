from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
import hashlib
import struct
from embed_icon import embed_icon
from pip._vendor import distlib

root=Path(__file__).resolve().parent
target=root/"dist"
import shutil
target.mkdir(exist_ok=True)
launcher=Path(distlib.__file__).parent/"w64.exe"
stub=embed_icon(launcher.read_bytes(),(root/"icons/SENTRY.ico").read_bytes())
offset=struct.unpack_from("<I",stub,0x3c)[0]
assert stub[offset:offset+4]==b"PE\0\0"
assert struct.unpack_from("<H",stub,offset+4)[0]==0x8664  # x64
assert struct.unpack_from("<H",stub,offset+24+68)[0]==2  # GUI
entry=b"""import quota
quota.main()
"""
payload={"__main__.py":entry,"quota.py":(root/"quota.py").read_bytes()}
payload.update({str(p.relative_to(root)):p.read_bytes() for p in sorted((root/"icons").glob("*.png"))})
buf=BytesIO()
with ZipFile(buf,"w") as z:
    for name,data in sorted(payload.items()):
        info=ZipInfo(name,(2026,12,19,0,0,0))
        z.writestr(info,data,compress_type=ZIP_DEFLATED)
exe=target/"SENTRY.exe"
exe.write_bytes(stub+b"#!pythonw.exe\r\n"+buf.getvalue())
with ZipFile(exe) as z:
    assert z.testzip() is None
    assert all(z.read(name)==value for name,value in payload.items())
shutil.copyfile(root/"LICENSES.txt",target/"LICENSES.txt")
(target/"SHA256.txt").write_text(hashlib.sha256(exe.read_bytes()).hexdigest()+"  SENTRY.exe\n")
