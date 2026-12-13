# Lab candidate install: PyExam.exe only (admin uses the web portal on the server).
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [
    ("exam_app/web", "exam_app/web"),
    ("exam_app/sample_exam.json", "exam_app"),
    ("exam_app/sandbox.py", "exam_app"),
    ("exam_app/bundled/client_defaults.json", "exam_app/bundled"),
]
binaries, hidden = [], []
for pkg in ("webview",):
    d, b, h = collect_all(pkg); datas += d; binaries += b; hidden += h
for pkg in ("uvicorn", "fastapi", "openpyxl", "exam_app"):
    hidden += collect_submodules(pkg)


def analysis(script):
    return Analysis([script], pathex=["."], datas=datas, binaries=binaries, hiddenimports=hidden,
                    excludes=["tkinter", "matplotlib", "numpy", "pandas", "PIL"], noarchive=False)

a1 = analysis("run_pyexam.py")
pyz1 = PYZ(a1.pure)
exe1 = EXE(pyz1, a1.scripts, [], exclude_binaries=True, name="PyExam", console=False, icon="installer/pyexam.ico", upx=False)
COLLECT(exe1, a1.binaries, a1.datas, name="PyExam", upx=False)