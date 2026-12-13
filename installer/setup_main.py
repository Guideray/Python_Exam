"""PyExam-Setup.exe: one file to send. Double-click it to install (or update) PyExam for this Windows user.

Setup asks once for the person's full name and email. They are saved with the app (and in the database as soon
as PyExam connects), so the test list shows only the tests scheduled for that person.

Options (for installing on many lab PCs at once):
    PyExam-Setup.exe --silent --name "Priya Sharma" --email priya@example.com
    PyExam-Setup.exe --server http://192.168.1.10:8000   make the test app use that admin PC's tests
A pyexam.json placed next to PyExam-Setup.exe (download it from Admin > Settings) works like --server.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

from exam_app import __version__
from exam_app.client_defaults import canonical_client_server_url, installer_default_server_url
from exam_app.install import Layout, install, installed_profile, installed_version, running_apps

EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def payload() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / "payload.zip"


def resource(name: str) -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


def server_from_side_file() -> str:
    """server_url from a pyexam.json sitting next to the setup file, if any."""
    here = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
    try:
        raw = (json.loads((here / "pyexam.json").read_text(encoding="utf-8")).get("server_url") or "").strip()
        return canonical_client_server_url(raw) if raw else ""
    except (OSError, ValueError, AttributeError):
        return ""


def check_profile(name: str, email: str) -> tuple[dict | None, str]:
    name, email = " ".join(name.split()), email.strip().lower()
    if not 2 <= len(name) <= 80:
        return None, "Please enter your full name."
    if not EMAIL_RE.match(email):
        return None, "Please enter a valid email address."
    return {"name": name, "email": email}, ""


def launch(layout: Layout) -> None:
    from exam_app.config import APP_TITLE
    from exam_app.single import acquire_or_focus

    if not acquire_or_focus("PyExamSecureTest", APP_TITLE, wait=1.0):
        return  # already open — focused instead of starting a second copy
    exe = layout.install_dir / "PyExam.exe"
    subprocess.Popen([str(exe)], cwd=str(layout.install_dir), close_fds=True,
                     creationflags=0x00000008 | 0x00000200)  # detached, own process group


# ------------------------------------------------------------------ window
def run_window(layout: Layout, server_url: str) -> None:
    import tkinter as tk
    from tkinter import ttk

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on high-DPI screens
    except Exception:
        pass

    NAVY, CARD, INK, MUTED, ACCENT, RED = "#0c1434", "#ffffff", "#0f172a", "#64748b", "#2563eb", "#b91c1c"
    root = tk.Tk()
    root.title("PyExam Setup")
    root.configure(bg=CARD)
    root.resizable(False, False)
    try:
        root.iconbitmap(str(resource("pyexam.ico")))
    except Exception:
        pass
    scale = root.winfo_fpixels("1i") / 96
    px = lambda v: int(v * scale)  # noqa: E731
    old = installed_version(layout)
    known = installed_profile(layout)
    w, h = px(540), px(470 if not known else 380)
    root.geometry(f"{w}x{h}+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 3}")

    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass
    style.configure("Accent.Horizontal.TProgressbar", troughcolor="#e2e8f0", background=ACCENT, thickness=8)
    style.configure("TCheckbutton", background=CARD, font=("Segoe UI", 10))

    # header with the app icon
    head = tk.Frame(root, bg=NAVY, height=px(96))
    head.pack(fill="x")
    head.pack_propagate(False)
    try:
        logo = tk.PhotoImage(file=str(resource("pyexam-64.png")))
        tk.Label(head, image=logo, bg=NAVY).place(x=px(26), y=px(16))
        root._logo = logo
        tx = px(26) + logo.width() + px(14)
    except Exception:
        tx = px(28)
    tk.Label(head, text="PyExam", bg=NAVY, fg="white", font=("Segoe UI Semibold", 20)).place(x=tx, y=px(14))
    tk.Label(head, text=f"Python tests  ·  version {__version__}", bg=NAVY, fg="#94a3b8",
             font=("Segoe UI", 10)).place(x=tx + 2, y=px(54))

    body = tk.Frame(root, bg=CARD, padx=px(28), pady=px(16))
    body.pack(fill="both", expand=True)
    title = tk.Label(body, bg=CARD, fg=INK, font=("Segoe UI Semibold", 13), anchor="w",
                     text="Update PyExam" if old else "Install PyExam")
    title.pack(fill="x")
    lines = []
    if known:
        lines.append(f"Installed for {known['name']} ({known['email']}). Tests and results are kept.")
    elif old:
        lines.append("Your saved tests and results are kept.")
    else:
        lines.append("PyExam will be added to your desktop and Start menu.")
        lines.append("When you open it, your scheduled tests will appear automatically.")
    info = tk.Label(body, bg=CARD, fg=MUTED, font=("Segoe UI", 10), anchor="w", justify="left",
                    wraplength=px(480), text="\n".join(lines))
    info.pack(fill="x", pady=(px(4), 0))

    # who will use this computer (asked once)
    fields = tk.Frame(body, bg=CARD)
    name_var, email_var = tk.StringVar(), tk.StringVar()
    if not known:
        fields.pack(fill="x", pady=(px(12), 0))
        for label, var, ph in (("Your full name", name_var, ""), ("Your email", email_var, "")):
            tk.Label(fields, text=label, bg=CARD, fg=INK, font=("Segoe UI Semibold", 10), anchor="w").pack(fill="x")
            e = tk.Entry(fields, textvariable=var, font=("Segoe UI", 11), relief="solid", bd=1,
                         highlightthickness=1, highlightcolor=ACCENT, highlightbackground="#cbd5e1")
            e.pack(fill="x", ipady=px(4), pady=(px(3), px(9)))
            if label == "Your full name":
                first_entry = e
        tk.Label(fields, text="Your tests are matched to this email. Use the one your admin knows.",
                 bg=CARD, fg=MUTED, font=("Segoe UI", 9), anchor="w").pack(fill="x")
    error = tk.Label(body, bg=CARD, fg=RED, font=("Segoe UI", 9), anchor="w", justify="left", wraplength=px(480))
    error.pack(fill="x", pady=(px(4), 0))

    bar = ttk.Progressbar(body, style="Accent.Horizontal.TProgressbar", mode="determinate", maximum=100)
    open_after = tk.BooleanVar(value=True)
    check = ttk.Checkbutton(body, text="Open PyExam when setup finishes", variable=open_after)
    check.pack(anchor="w", pady=(px(4), 0))

    buttons = tk.Frame(root, bg="#f1f5f9", pady=px(12), padx=px(20))
    buttons.pack(fill="x", side="bottom")

    def make_button(text, cmd, primary=False):
        b = tk.Button(buttons, text=text, command=cmd, relief="flat", cursor="hand2", font=("Segoe UI Semibold", 10),
                      padx=px(18), pady=px(5), bd=0,
                      bg=ACCENT if primary else "#e2e8f0", fg="white" if primary else INK,
                      activebackground="#1d4ed8" if primary else "#cbd5e1",
                      activeforeground="white" if primary else INK)
        b.pack(side="right", padx=(px(8), 0))
        return b

    state = {"busy": False, "done": False}

    def close():
        if not state["busy"]:
            root.destroy()

    def finish(err: str | None, profile: dict | None = None):
        state["busy"] = False
        bar.pack_forget()
        for b in buttons.winfo_children():
            b.destroy()
        if err:
            title.config(text="Setup could not finish")
            error.config(text=err)
            make_button("Close", close)
            make_button("Try again", start, primary=True)
            return
        if state.get("finished"):
            return
        state["finished"] = True
        state["done"] = True
        who = profile or known
        title.config(text="PyExam is ready")
        info.config(text=(f"Installed for {who['name']} ({who['email']}).\n" if who else "")
                    + "Open it any time from the PyExam icon on your desktop or in the Start menu.\n"
                    "To remove it later: Windows Settings > Apps > PyExam > Uninstall.")
        if open_after.get() and not state.get("launched"):
            state["launched"] = True
            launch(layout)
            root.after(1200, root.destroy)
        else:
            make_button("Close", close, primary=True)

    def start():
        if state["busy"] or state["done"] or state.get("finished"):
            return
        error.config(text="")
        profile = None
        if not known:
            profile, msg = check_profile(name_var.get(), email_var.get())
            if not profile:
                error.config(text=msg)
                return
        busy = running_apps()
        if busy:
            error.config(text="Please close " + " and ".join(busy) + " first, then press Install again.")
            return
        state["busy"] = True
        title.config(text="Updating PyExam…" if old else "Installing PyExam…")
        info.config(text="Copying files…")
        fields.pack_forget()
        check.pack_forget()
        bar.pack(fill="x", pady=(px(16), 0))
        for b in buttons.winfo_children():
            b.config(state="disabled")

        def work():
            try:
                install(payload(), __version__, layout, server_url, profile=profile,
                        progress=lambda f: root.after(0, bar.config, {"value": f * 100}))
                root.after(0, finish, None, profile)
            except PermissionError:
                root.after(0, finish, "PyExam is still open. Close it, then try again.")
            except Exception as e:  # noqa: BLE001
                root.after(0, finish, f"Something went wrong: {e}")

        threading.Thread(target=work, daemon=True).start()

    make_button("Cancel", close)
    main_btn = make_button("Update" if old else "Install", start, primary=True)
    root.bind("<Return>", lambda e: start() if not (state["busy"] or state["done"] or state.get("finished")) else None)
    root.bind("<Escape>", lambda e: close())
    root.protocol("WM_DELETE_WINDOW", close)

    def to_front():  # open in front of other windows, then behave normally
        root.attributes("-topmost", True)
        root.lift()
        root.focus_force()
        (first_entry if not known else main_btn).focus_set()
        root.after(400, lambda: root.attributes("-topmost", False))
    root.after(50, to_front)
    root.mainloop()


def main() -> None:
    from exam_app.single import acquire_or_focus

    if not acquire_or_focus("PyExamSetup", "PyExam Setup"):
        return
    p = argparse.ArgumentParser(prog="PyExam-Setup")
    p.add_argument("--silent", action="store_true", help="install without showing a window")
    p.add_argument("--server", default="", help="admin PC address the test app should use")
    p.add_argument("--name", default="", help="(with --silent) full name of the person using this PC")
    p.add_argument("--email", default="", help="(with --silent) email of the person using this PC")
    p.add_argument("--no-launch", action="store_true", help="(with --silent) do not open PyExam afterwards")
    a, _ = p.parse_known_args()
    layout = Layout()
    baked = installer_default_server_url(Path(getattr(sys, "_MEIPASS", "")) if getattr(sys, "frozen", False) else None)
    server = canonical_client_server_url(a.server or server_from_side_file() or baked)
    if a.silent:
        if running_apps():
            sys.exit(2)
        profile = None
        if a.name or a.email:
            profile, msg = check_profile(a.name, a.email)
            if not profile:
                sys.exit(3)
        install(payload(), __version__, layout, server, profile=profile)
        if not a.no_launch:
            launch(layout)
        return
    run_window(layout, server)


if __name__ == "__main__":
    main()
