# PyExam: secure Python tests with an admin portal

The platform has two parts:

| Part | What it is | Who uses it |
|---|---|---|
| **Server + admin portal** (FastAPI, SQLite) | Create tests, coding questions with test cases, and MCQs. Watch candidates live, see every answer and run, and export results. | Teacher / admin, in a browser |
| **Locked test app** (`PyExam.exe`) | A full-screen window that can't be closed or left until the test is finished. Has a Monaco editor with a dark theme. | Candidates (students, employees, anyone) |

All data lives in one SQLite file on the server: `data\pyexam.db`. Candidates' code runs **on the server**, so hidden tests and correct MCQ answers never reach a candidate's PC.

## Using it

Build once with `build.ps1`. The result is **one file: `dist\PyExam-Setup.exe`**. Send it to anyone; it runs on any Windows PC without Python and without admin rights.

**Installing:** double-click `PyExam-Setup.exe`. Setup asks for the person's **full name and email** once, installs PyExam for that Windows user, and adds **PyExam** to the desktop and Start menu. The name and email are saved with the app (`pyexam.json` in the install folder) and in the database as soon as PyExam connects, so PyExam opens straight to that person's tests without asking again. Running a newer setup later updates the app and keeps the person, tests and results. Remove it in **Windows Settings › Apps › PyExam › Uninstall**.

| Open | What happens |
|---|---|
| **PyExam** | Shows **your tests**: the tests assigned to you, with their dates and times. A test can be started only while it is open; the Start button turns on by itself at the opening time. The window locks only while a test is in progress. |

Only one copy of each app can be open. Clicking again just brings the open window to the front. On a shared computer, the invigilator can change the person with **Not you?** (needs the invigilator password).

The admin portal is a web page on the server: `http://<server>/admin/` (first sign-in **admin / admin123**; change it in Settings). Developers can still run it as a desktop window with `python run_admin.py`.

**Updating the app people download:** run `build.ps1`, commit `exam_app/bundled/PyExam-Setup.exe`, `git pull` on the server and restart it. On start the server replaces the published installer (`[installer] path`) with the bundled one whenever they differ, so nobody downloads an old build.

**Lab with many PCs:** in the admin portal, go to **Settings › Lab computers** and download the lab setup file (`pyexam.json`). Put it in the same folder as `PyExam-Setup.exe` on each lab PC, then run the setup. PyExam then uses the teacher's PC for its tests. If Windows asks about network access the first time, choose **Allow**.
For many PCs at once: `PyExam-Setup.exe --silent --name "Priya Sharma" --email priya@example.com --server http://192.168.1.10:8000`.

**Questions from Excel:** on **Tests & questions**, use **Excel template** to download a sheet with examples and instructions. Fill it in, then use **New test from Excel**, or **Import from Excel** inside a test. Every row is checked before importing: blank outputs are filled from your reference solution, typed outputs are checked against it, and rows with problems are listed. Tests and results can be downloaded as Excel too.

**From source (developers):** install with [uv](https://docs.astral.sh/uv/), set `.env`, then run the server (see below). On Windows: `.venv\Scripts\python -m exam_app.admin_app` or `-m exam_app.server`. On Linux lab server, use `uvicorn` with `nohup`.

### Install dependencies

**Linux server (API + admin in browser):**

```bash
cd python_testing_proj
uv venv
uv pip install -r requirements.txt
pip install -e .    # install the pyexam package itself
```

**Windows dev / full app + tests:**

```bash
uv venv
uv pip install -r requirements-dev.txt
pip install -e .
# or: uv pip install -e ".[dev]"
```

Dependency lists: `requirements.txt` (runtime), `requirements-dev.txt` (+ pytest, httpx, PyInstaller).

### Run on a Linux server (`nohup` + `uvicorn`)

```bash
cd /path/to/python_testing_proj
echo 'APP_ENV=server' > .env
mkdir -p logs
nohup .venv/bin/uvicorn exam_app.server:create_app --factory \
  --host 0.0.0.0 --port 8000 --log-level warning \
  >> logs/pyexam.log 2>&1 &
echo $! > logs/pyexam.pid
```

Stop: `kill $(cat logs/pyexam.pid)`. Admin: `http://<server-ip>:8000/admin/`.

### Configuration (`.env` + `config.*.ini`)

Copy `.env.example` to `.env` next to the app (project folder from source, install folder when packaged):

```env
APP_ENV=dev
```

| `APP_ENV` | Loads | Typical use |
|---|---|---|
| `dev` | `config.dev.ini` | Your PC only (`127.0.0.1`) |
| `server` | `config.server.ini` | Teacher PC (`0.0.0.0`, lab clients) |

Priority: **`.env` `APP_ENV`** → shell `PYEXAM_PROFILE` → `config.ini` `[pyexam] profile`.

| File | Purpose |
|---|---|
| `.env` | `APP_ENV`, optional `PYEXAM_DB_PATH` (not committed; see `.env.example`) |
| `config.dev.ini` / `config.server.ini` | Database path, listen host, port |

In the profile `.ini`, set where SQLite is created:

```ini
[database]
path = data/pyexam.db
```

Use a relative path from the app folder or a full path such as `D:/PyExam/data/pyexam.db`. The folder is created automatically when the server starts.

### Where data is stored

| Data | Storage |
|---|---|
| Tests, questions, test cases, MCQs, attempts, answers, results | **SQLite only** (`path` in config) |
| Excel / JSON import | Parsed in memory, then written to SQLite — no question files on the server |
| Excel / JSON export | Generated in memory for download only |
| Admin portal | No `localStorage` / `sessionStorage` for exam content |
| Candidate app (desktop) | During a test: `%LOCALAPPDATA%\PyExam\offline.db` (SQLite) on the PC, uploaded to the server once at the end; kept until the server has it, then pruned to the last 5 attempts |
| Candidate app (browser) | Answers saved to the server (SQLite); no question data in browser storage |
| `pyexam.json` | Desktop shell only (server URL, exit password, name/email) — not exam content |

### Offline test writing (desktop app)

To keep the load on the server low, the desktop app writes a test on the PC and talks to the server only at the start and the end:

- **Start:** the server opens the attempt and sends the questions with their visible examples. Hidden tests and correct MCQ answers never leave the server.
- **While writing:** autosave, typing history, *Run*, *Run samples*, *Submit answer* and warnings all go to the local SQLite file. Code runs on the PC. *Submit answer* checks the visible examples and keeps that version; the hidden tests are run when the test is uploaded.
- **Once a minute:** a small signal (new warnings only) keeps the admin's live view current and brings back added time, or an end or reset by the admin.
- **Finish:** everything is uploaded once and graded on the server against all tests; the best of the last 5 submitted versions counts. With no network the attempt stays on the PC and is sent automatically every 30 s and on the next start (or with **Send now** on the result screen). The server waits 30 minutes after the deadline for an offline attempt before closing it; a later upload is still accepted and the score is worked out again.
- **Restart:** the app reopens the attempt from the PC with the same deadline, even with no network.
- The exam screen and editor are bundled with the app and served on `127.0.0.1`, so a test can be finished without the server. The browser version (`/exam/`) still saves to the server as before.

**Refresh:** the ⟳ button next to *Your tests* checks at once for new tests, retakes and results (the list also refreshes by itself every 30 s).

## Admin portal

### Tests
- Title, description, duration, time limit per code run, and an optional access code.
- Instructions, shown before the test starts.
- Options: shuffle questions, show the score at the end, block outside paste, end the test automatically after N warnings.
- **Active / Draft:** only active tests appear for candidates.
- **Schedule:** optional opening and closing time. Candidates see the test in advance, can start it only inside that window, and a test still running at closing time is submitted then.
- **Who can take it:** everyone, or only chosen people (pick registered people, or type emails of people who have not installed PyExam yet).

### Candidates
- Everyone who installed PyExam appears here automatically with name, email and computer.
- **Add person** to assign tests to someone before they install (they must use the same email in setup).
- Duplicate a test, download it as Excel, or import questions from Excel.

### Coding questions
- **Question text:** Markdown with a live preview.
- **Starter code** and a private **reference solution**, both in Monaco editors.
- **Test cases:** input, expected output, and a hidden flag. Output is compared line by line, ignoring trailing spaces.
- **Fill expected from reference:** runs your solution on every input and fills in the expected outputs.
- **Check reference:** confirms your solution passes all the tests.

### Multiple-choice questions
- 2–8 options, with one or several correct answers.
- Optional points deducted for a wrong answer.

### Results & live
- A table of candidates, refreshed every 5 seconds: status, time left, score, warnings, runs and machine.
- Sort and search the table, or download it as Excel with one column per question.

### Attempt details
- The best graded code and the latest code for each question.
- **Typing history replay**, built from every autosave.
- MCQ choices next to the correct answers.
- Every run with its input, output and errors, plus the full activity log.
- Actions: **Add time**, **End now**, **Allow retake**. A retake keeps the old attempt in the records.

### Settings
- Your admin password.
- The invigilator exit password.
- Other admin users.

## Locking and recording

- **Window:** a normal window before a test starts. While a test is in progress it is fullscreen, frameless and always on top, and closing is blocked until the test is finished.
- **Blocked keys:** Win, Alt+Tab, Alt+F4, Alt+Esc, Ctrl+Esc, Ctrl+Shift+Esc and Print Screen are blocked during a test. Reload, DevTools, zoom and the right-click menu are disabled (recorded, not counted).
- **Warnings:** leaving the window, or trying to (Task View, a touchpad swipe, Start, the Win key, Alt+Tab), counts as a warning: at most one per 5 seconds, so one swipe never counts twice. The candidate sees it at once (bottom-right notice and the count in the top bar). The admin's attempt page lists every warning with its time and what happened; the extra tries inside 5 seconds stay in the activity log.
- **Touchpad and touch gestures:** while a test is in progress the three/four-finger swipes and taps and the touch edge swipes are set to *Nothing* for that Windows user (the same switches as Settings › Touchpad), so a swipe does nothing; they are put back when the test ends, on the next start after a crash, and on uninstall. If something still opens (another gesture, an older Windows), PyExam closes Task View, Start and panels at once and pulls the test back.
- **Clipboard:** emptied when the test starts and every time anything else comes in front, so nothing copied outside the test can be pasted in.
- **Task Manager:** turned off for that Windows user while a test is in progress (so PyExam can't be ended from Ctrl+Alt+Del), and turned back on when the test ends, when PyExam closes, on the next start after a crash, and on uninstall.
- **Only way out:** finishing the test. Closing the window is blocked; the invigilator can still close it with `Ctrl+Shift+F12` and the exit password.
- **Paste:** text from outside the test is blocked. Text copied inside the test can be pasted.
- **Timer:** the server's clock decides (the app re-syncs it every minute). When time runs out the test is submitted automatically, even if the PC is switched off.
- **Crash or restart:** the candidate opens PyExam again and continues with the same deadline. A second copy of the session gets signed out.
- **Invigilator exit:** `Ctrl+Shift+F12` and the exit password. If the server can't be reached, the local password in `pyexam.json` works (default `admin123`).
- **Code runner:** student code runs in a separate process with a time limit and an output limit. File access outside its own folder, starting processes, networking and ctypes are blocked. Errors come back instantly as a short traceback. Missing `input()` data gets a hint.

**Limits:** Windows does not let any app block `Ctrl+Alt+Del`, `Win+L` or signing out; signing out or switching off ends PyExam, and the test continues with the same deadline when it is opened again. Run candidates under accounts **without admin rights**. The code runner's guard is strong but it is not a jail: for untrusted users, also run the server under a low-privilege Windows account.

## Tests

```powershell
.venv\Scripts\python -m pytest tests -q
```
