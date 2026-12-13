"""Runs one student script with guard rails. Executed in a separate process:

    python -I -X utf8 sandbox.py main.py        (or: PyExam.exe --exec-student main.py)

A Python audit hook blocks the obvious ways to cheat or damage the server:
reading/writing files outside the run folder, starting processes, networking,
ctypes and the registry. It is a strong guard rail, not a perfect jail: for
hostile users also run the server under a low-privilege Windows account.
Uncaught errors are printed as a short traceback (only the student's lines)
and the process exits with code 1. It never shows an error dialog.
"""

import os
import sys


def _norm(p):
    return os.path.normcase(os.path.abspath(p))


def install_guard(work_dir):
    work = _norm(work_dir)
    read_roots = tuple({
        _norm(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix,
                           getattr(sys, "_MEIPASS", sys.prefix), os.path.dirname(sys.executable)) if p
    })

    def inside(path, root):
        return path == root or path.startswith(root + os.sep)

    blocked_prefixes = (
        "subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile", "os.kill",
        "os.fork", "socket.", "ctypes.", "winreg.", "webbrowser.", "_winapi.", "msvcrt.",
        "shutil.rmtree", "os.putenv", "os.unsetenv", "urllib.Request", "ftplib.", "smtplib.", "http.client.",
    )
    write_events = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.link", "os.symlink",
                    "os.truncate", "os.utime", "shutil.copyfile", "shutil.move", "os.chdir"}

    def hook(event, args):
        if event == "open":
            path, mode = args[0], (args[1] or "r")
            if isinstance(path, int) or path is None:
                return
            if isinstance(path, bytes):
                path = path.decode(errors="replace")
            p = _norm(str(path))
            if inside(p, work):
                return
            writing = isinstance(mode, str) and any(c in mode for c in "wax+")
            if not writing and any(inside(p, r) for r in read_roots):
                return
            raise PermissionError(f"Access to files outside your program folder is not allowed: {path}")
        if event in write_events:
            for a in args:
                if isinstance(a, (str, bytes)) and not inside(_norm(a if isinstance(a, str) else a.decode()), work):
                    raise PermissionError(f"'{event}' is not allowed in the exam")
            return
        if event.startswith(blocked_prefixes):
            raise PermissionError(f"'{event}' is not allowed in the exam")

    sys.addaudithook(hook)


def _print_error(exc, script):
    import traceback
    script_n = _norm(script)
    te = traceback.TracebackException.from_exception(exc)
    te.stack = traceback.StackSummary.from_list([f for f in te.stack if _norm(f.filename) == script_n])
    text = "".join(te.format()).replace(script, "main.py")
    if isinstance(exc, EOFError):
        text += ("\nHint: your program called input() but there was no more input. "
                 "Type the input in the 'Input' tab, one value per line.\n")
    sys.stderr.write(text)


def run(script):
    import runpy
    script = os.path.abspath(script)
    work = os.path.dirname(script)
    os.chdir(work)
    sys.argv = [script]
    sys.path[:0] = [work]
    install_guard(work)
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as e:
        code = e.code
        if code is None or isinstance(code, int):
            _flush()
            os._exit(code or 0)
        sys.stderr.write(str(code) + "\n")
        _flush()
        os._exit(1)
    except BaseException as e:  # noqa: BLE001 - we report everything to stderr
        _flush()
        _print_error(e, script)
        _flush()
        os._exit(1)
    _flush()
    os._exit(0)


def _flush():
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:
            pass


if __name__ == "__main__":
    run(sys.argv[1])
