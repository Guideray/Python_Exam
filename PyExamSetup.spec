# Builds dist\PyExam-Setup.exe: the ONE file to send. Double-click = install PyExam (candidates only).
# build.ps1 first builds the app and packs it into build\payload.zip, which goes inside this file.
import re
from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                 VarFileInfo, VarStruct, VSVersionInfo)

ver = re.search(r'__version__\s*=\s*"([^"]+)"', open("exam_app/__init__.py", encoding="utf-8").read()).group(1)
nums = tuple(int(x) for x in (ver.split(".") + ["0", "0", "0"])[:4])
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=nums, prodvers=nums),
    kids=[StringFileInfo([StringTable("040904B0", [
        StringStruct("CompanyName", "PyExam"), StringStruct("FileDescription", "PyExam Setup"),
        StringStruct("FileVersion", ver), StringStruct("ProductName", "PyExam"),
        StringStruct("ProductVersion", ver), StringStruct("OriginalFilename", "PyExam-Setup.exe")])]),
          VarFileInfo([VarStruct("Translation", [1033, 1200])])])

a = Analysis(["installer/setup_main.py"], pathex=["."],
             datas=[("build/payload.zip", "."), ("installer/pyexam.ico", "."), ("installer/pyexam-64.png", "."),
                    ("exam_app/bundled/client_defaults.json", ".")],
             hiddenimports=["exam_app.install"],
             excludes=["webview", "fastapi", "uvicorn", "starlette", "pydantic", "openpyxl", "numpy", "pandas", "PIL"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="PyExam-Setup", console=False, upx=False,
          icon="installer/pyexam.ico", version=version_info)
