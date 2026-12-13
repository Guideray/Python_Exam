"""Render the icon SVG to exact-size transparent PNGs with the Edge engine (crisp vector rendering),
then pack them into pyexam.ico.   Run:  python installer/icon/render.py
Needs Microsoft Edge (built into Windows) and the websocket-client package (dev only)."""
import base64
import json
import struct
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import websocket

HERE = Path(__file__).resolve().parent
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
SIZES = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]


def svg_for(size: int) -> Path:
    """Small sizes use a simplified drawing so they stay sharp."""
    small = HERE / "pyexam-small.svg"
    return small if size <= 32 and small.exists() else HERE / "pyexam.svg"


def main():
    port = 9440
    prof = Path(tempfile.mkdtemp(prefix="pyexam-icon-edge-"))
    edge = subprocess.Popen([EDGE, "--headless=new", "--disable-gpu", f"--remote-debugging-port={port}",
                             f"--user-data-dir={prof}", "--force-device-scale-factor=1", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws_url = None
        for _ in range(100):
            try:
                pages = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1).read())
                ws_url = next(p["webSocketDebuggerUrl"] for p in pages if p.get("type") == "page")
                break
            except Exception:
                time.sleep(0.2)
        ws = websocket.create_connection(ws_url, timeout=30)
        n = [0]

        def cdp(method, **params):
            n[0] += 1
            ws.send(json.dumps({"id": n[0], "method": method, "params": params}))
            while True:
                m = json.loads(ws.recv())
                if m.get("id") == n[0]:
                    return m.get("result", {})

        cdp("Page.enable")
        cdp("Page.bringToFront")
        cdp("Emulation.setDefaultBackgroundColorOverride", color={"r": 0, "g": 0, "b": 0, "a": 0})
        pngs = {}
        for s in SIZES:
            cdp("Emulation.setDeviceMetricsOverride", width=max(s, 64), height=max(s, 64), deviceScaleFactor=1, mobile=False)
            page = prof / f"icon_{s}.html"  # the svg drawn at exactly s x s pixels in the top-left corner
            page.write_text(f'<!doctype html><html><body style="margin:0;background:transparent">'
                            f'<img src="{svg_for(s).as_uri()}" width="{s}" height="{s}" style="display:block"></body></html>',
                            encoding="utf-8")
            cdp("Page.navigate", url=page.as_uri())
            time.sleep(0.8)
            data = cdp("Page.captureScreenshot", format="png",
                       clip={"x": 0, "y": 0, "width": s, "height": s, "scale": 1})["data"]
            pngs[s] = base64.b64decode(data)
        ws.close()
    finally:
        edge.kill()

    out = struct.pack("<HHH", 0, 1, len(SIZES))
    offset = 6 + 16 * len(SIZES)
    for s in SIZES:
        out += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(pngs[s]), offset)
        offset += len(pngs[s])
    inst = HERE.parent
    (inst / "pyexam.ico").write_bytes(out + b"".join(pngs[s] for s in SIZES))
    for s in (32, 64, 256):
        (inst / f"pyexam-{s}.png").write_bytes(pngs[s])
    (inst.parent / "exam_app" / "web" / "shared" / "pyexam-icon.png").write_bytes(pngs[256])
    print("wrote", inst / "pyexam.ico", "and PNGs")


if __name__ == "__main__":
    main()
