
import os
import re
import io
import uuid
import shutil
import zipfile
import pty
import select
import fcntl
import termios
import struct
import subprocess
import threading

from pathlib import Path
from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, jsonify
)
from flask_socketio import SocketIO, emit, disconnect


# ==========================================
# AHAD VAI PYTHON HOSTING PANEL
# ==========================================

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "projects"
WORKSPACE.mkdir(exist_ok=True)

SECRET_KEY = os.environ.get(
    "SECRET_KEY", "change-this-secret-before-deploy"
)

PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "100"))

app = Flask(__name__)
app.secret_key = SECRET_KEY

app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

socketio = SocketIO(
    app,
    cors_allowed_origins=[],
    async_mode="threading",
    ping_timeout=60,
    ping_interval=25
)

running = {}
terminals = {}
lock = threading.RLock()


# ==========================================
# BASIC FUNCTIONS
# ==========================================

def logged_in():
    return bool(session.get("logged_in"))


def safe_name(name):
    name = re.sub(
        r"[^a-zA-Z0-9._-]+",
        "-",
        Path(name).stem
    ).strip(".-_")

    return (name or "project")[:50]


def project_path(name):
    name = safe_name(name)
    path = (WORKSPACE / name).resolve()

    if WORKSPACE.resolve() not in path.parents:
        raise ValueError("Invalid project path")

    return path


def list_projects():
    return sorted(
        p.name for p in WORKSPACE.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def send_log(name, message):
    socketio.emit(
        "log",
        {
            "project": name,
            "text": str(message)
        }
    )


def find_main_file(path):
    """
    Finds main.py in project root or one
    directory level inside the uploaded ZIP.
    """

    direct = path / "main.py"

    if direct.is_file():
        return path

    candidates = []

    for item in path.iterdir():
        if item.is_dir() and not item.name.startswith("."):
            candidate = item / "main.py"

            if candidate.is_file():
                candidates.append(item)

    if len(candidates) == 1:
        return candidates[0]

    return None


# ==========================================
# LIVE PROCESS OUTPUT
# ==========================================

def stream_process(command, cwd, name, env=None):
    """
    Runs a command and streams its output live.
    Used for virtualenv and pip installation.
    """

    proc = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env
    )

    with lock:
        running[name] = proc

    try:
        for line in iter(proc.stdout.readline, ""):
            if line:
                send_log(name, line)

        return proc.wait()

    finally:
        if proc.stdout:
            proc.stdout.close()

        with lock:
            if running.get(name) is proc:
                running.pop(name, None)


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/health")
def health():
    return {
        "status": "ok",
        "service": "AHAD VAI PYTHON HOST"
    }, 200


# ==========================================
# LOGIN
# ==========================================

@app.route("/", methods=["GET"])
def index():

    if not logged_in():
        return render_template("login.html")

    return render_template(
        "index.html",
        projects=list_projects()
    )


@app.route("/login", methods=["POST"])
def login():

    if not PANEL_PASSWORD:
        flash("Server admin has not configured PANEL_PASSWORD.")
        return redirect(url_for("index"))

    if request.form.get("password", "") == PANEL_PASSWORD:
        session["logged_in"] = True
        return redirect(url_for("index"))

    flash("Wrong password.")
    return redirect(url_for("index"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("index"))


# ==========================================
# ZIP UPLOAD
# ==========================================

@app.route("/upload", methods=["POST"])
def upload():

    if not logged_in():
        return jsonify(
            ok=False,
            error="Login required"
        ), 401

    f = request.files.get("file")

    if not f or not f.filename.lower().endswith(".zip"):
        return jsonify(
            ok=False,
            error="Choose a .zip file"
        ), 400

    name = safe_name(
        request.form.get("project") or f.filename
    )

    dest = project_path(name)

    temp = WORKSPACE / (".upload-" + uuid.uuid4().hex)
    temp.mkdir()

    try:
        data = f.read()

        with zipfile.ZipFile(io.BytesIO(data)) as z:

            if len(z.infolist()) > 5000:
                raise ValueError("ZIP contains too many files")

            total_size = sum(
                item.file_size for item in z.infolist()
            )

            if total_size > 500 * 1024 * 1024:
                raise ValueError("Uncompressed ZIP is too large")

            for item in z.infolist():

                target = (temp / item.filename).resolve()

                if (
                    temp.resolve() not in target.parents
                    and target != temp.resolve()
                ):
                    raise ValueError("Unsafe ZIP path detected")

                if item.is_dir():
                    target.mkdir(
                        parents=True,
                        exist_ok=True
                    )
                else:
                    target.parent.mkdir(
                        parents=True,
                        exist_ok=True
                    )

                    with z.open(item) as src:
                        with open(target, "wb") as out:
                            shutil.copyfileobj(src, out)

        with lock:
            old = running.get(name)

            if old and old.poll() is None:
                old.terminate()

            if dest.exists():
                shutil.rmtree(dest)

            temp.rename(dest)

        return jsonify(
            ok=True,
            project=name,
            message="ZIP extracted"
        )

    except Exception as e:

        shutil.rmtree(temp, ignore_errors=True)

        return jsonify(
            ok=False,
            error=str(e)
        ), 400


# ==========================================
# PROJECT LIST
# ==========================================

@app.route("/api/projects")
def api_projects():

    if not logged_in():
        return jsonify(error="Login required"), 401

    return jsonify(projects=list_projects())


# ==========================================
# RUN PROJECT
# ==========================================

@app.route("/api/run", methods=["POST"])
def run_project():

    if not logged_in():
        return jsonify(error="Login required"), 401

    data = request.get_json(silent=True) or {}

    name = safe_name(data.get("project", ""))
    path = project_path(name)

    if not path.is_dir():
        return jsonify(
            ok=False,
            error="Project not found"
        ), 404

    with lock:

        old = running.get(name)

        if old and old.poll() is None:
            return jsonify(
                ok=False,
                error="Already running"
            ), 409

    def worker():

        try:
            send_log(
                name,
                "\r\n"
                "====================================\r\n"
                "       AHAD VAI PYTHON HOSTING\r\n"
                "====================================\r\n"
            )

            send_log(name, "[1/5] Checking project files...\r\n")

            run_dir = find_main_file(path)

            if run_dir is None:
                send_log(
                    name,
                    "[ERROR] main.py not found. "
                    "Put main.py in root or one folder inside ZIP.\r\n"
                )
                return

            send_log(
                name,
                f"[AHAD VAI] Project directory: {run_dir.name}\r\n"
            )

            venv = path / ".venv"

            python = venv / "bin" / "python"

            # ----------------------------------
            # CREATE VIRTUAL ENVIRONMENT
            # ----------------------------------

            if not venv.exists():

                send_log(
                    name,
                    "\r\n[2/5] Creating virtual environment...\r\n"
                )

                code = stream_process(
                    [
                        "python3",
                        "-m",
                        "venv",
                        str(venv)
                    ],
                    path,
                    name
                )

                if code != 0:
                    send_log(
                        name,
                        "[ERROR] Virtual environment creation failed.\r\n"
                    )
                    return

            else:
                send_log(
                    name,
                    "\r\n[2/5] Existing virtual environment found.\r\n"
                )

            if not python.exists():
                send_log(
                    name,
                    "[ERROR] Python executable not found in .venv.\r\n"
                )
                return

            # ----------------------------------
            # UPGRADE PIP
            # ----------------------------------

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PIP_PROGRESS_BAR"] = "off"
            env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"

            send_log(
                name,
                "\r\n[3/5] Checking pip...\r\n"
            )

            code = stream_process(
                [
                    str(python),
                    "-u",
                    "-m",
                    "pip",
                    "--version"
                ],
                run_dir,
                name,
                env
            )

            if code != 0:
                send_log(name, "[ERROR] pip check failed.\r\n")
                return

            # ----------------------------------
            # INSTALL REQUIREMENTS
            # ----------------------------------

            req = run_dir / "requirements.txt"

            if req.exists():

                send_log(
                    name,
                    "\r\n"
                    "====================================\r\n"
                    "       INSTALLING REQUIREMENTS\r\n"
                    "====================================\r\n"
                )

                send_log(
                    name,
                    "[AHAD VAI] Reading requirements.txt...\r\n"
                )

                try:
                    with open(
                        req,
                        "r",
                        encoding="utf-8",
                        errors="replace"
                    ) as file:

                        for line in file:
                            line = line.strip()

                            if line and not line.startswith("#"):
                                send_log(
                                    name,
                                    "[PACKAGE] " + line + "\r\n"
                                )

                except Exception:
                    pass

                send_log(
                    name,
                    "\r\n[AHAD VAI] Starting pip installation...\r\n"
                )

                code = stream_process(
                    [
                        str(python),
                        "-u",
                        "-m",
                        "pip",
                        "install",
                        "--disable-pip-version-check",
                        "--no-input",
                        "--progress-bar",
                        "off",
                        "-r",
                        str(req)
                    ],
                    run_dir,
                    name,
                    env
                )

                if code != 0:
                    send_log(
                        name,
                        "\r\n[ERROR] Requirements installation failed.\r\n"
                    )
                    send_log(
                        name,
                        "[AHAD VAI] Check the package error above.\r\n"
                    )
                    return

                send_log(
                    name,
                    "\r\n[SUCCESS] All requirements installed!\r\n"
                )

            else:
                send_log(
                    name,
                    "\r\n[3/5] requirements.txt not found. Skipping.\r\n"
                )

            # ----------------------------------
            # START MAIN.PY
            # ----------------------------------

            main = run_dir / "main.py"

            if not main.is_file():
                send_log(
                    name,
                    "[ERROR] main.py not found.\r\n"
                )
                return

            send_log(
                name,
                "\r\n[4/5] Starting main.py...\r\n"
            )

            proc = subprocess.Popen(
                [
                    str(python),
                    "-u",
                    "main.py"
                ],
                cwd=str(run_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env
            )

            with lock:
                running[name] = proc

            send_log(
                name,
                "\r\n"
                "[SUCCESS] Python project started!\r\n"
                "[AHAD VAI] Live output enabled.\r\n"
                "------------------------------------\r\n"
            )

            # ----------------------------------
            # LIVE PYTHON OUTPUT
            # ----------------------------------

            for line in iter(proc.stdout.readline, ""):

                if line:
                    send_log(name, line)

            code = proc.wait()

            send_log(
                name,
                f"\r\n[AHAD VAI] Process exited ({code}).\r\n"
            )

            if code == 0:
                send_log(
                    name,
                    "[AHAD VAI] Process completed successfully.\r\n"
                )

        except Exception as e:

            send_log(
                name,
                "\r\n[ERROR] " + str(e) + "\r\n"
            )

        finally:

            with lock:
                current = running.get(name)

                if current and current.poll() is not None:
                    running.pop(name, None)

    threading.Thread(
        target=worker,
        daemon=True
    ).start()

    return jsonify(
        ok=True,
        message="Project installation started"
    )


# ==========================================
# STOP PROJECT
# ==========================================

@app.route("/api/stop", methods=["POST"])
def stop_project():

    if not logged_in():
        return jsonify(error="Login required"), 401

    data = request.get_json(silent=True) or {}

    name = safe_name(data.get("project", ""))

    with lock:
        proc = running.get(name)

    if proc and proc.poll() is None:

        proc.terminate()

        send_log(
            name,
            "\r\n[AHAD VAI] Stop requested.\r\n"
        )

        return jsonify(ok=True)

    return jsonify(
        ok=False,
        error="Project is not running"
    ), 400


# ==========================================
# PYTHON INPUT()
# ==========================================

@app.route("/api/input", methods=["POST"])
def send_input():

    if not logged_in():
        return jsonify(error="Login required"), 401

    data = request.get_json(silent=True) or {}

    name = safe_name(data.get("project", ""))

    value = str(data.get("text", ""))[:4000]

    with lock:
        proc = running.get(name)

    if not proc or proc.poll() is not None or not proc.stdin:
        return jsonify(
            ok=False,
            error="No running process"
        ), 400

    try:

        proc.stdin.write(value + "\n")
        proc.stdin.flush()

        return jsonify(ok=True)

    except Exception as e:

        return jsonify(
            ok=False,
            error=str(e)
        ), 400


# ==========================================
# SOCKET.IO AUTHENTICATION
# ==========================================

@socketio.on("connect")
def socket_connect():

    if not logged_in():
        disconnect()


# ==========================================
# INTERACTIVE BASH TERMINAL
# ==========================================

@socketio.on("terminal_start")
def terminal_start(data):

    if not logged_in():
        disconnect()
        return

    data = data or {}

    name = safe_name(data.get("project", ""))

    path = project_path(name)

    if not path.is_dir():
        emit(
            "terminal_output",
            {"data": "\r\n[ERROR] Project not found.\r\n"}
        )
        return

    sid = request.sid

    # Close previous terminal for this connection
    with lock:
        previous = terminals.pop(sid, None)

    if previous:
        try:
            previous[0].terminate()
        except Exception:
            pass

        try:
            os.close(previous[1])
        except Exception:
            pass

    master, slave = pty.openpty()

    proc = subprocess.Popen(
        [
            "bash",
            "--noprofile",
            "--norc"
        ],
        cwd=str(path),
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
        env={
            **os.environ,
            "TERM": "xterm-256color"
        }
    )

    os.close(slave)

    with lock:
        terminals[sid] = (proc, master)

    emit(
        "terminal_ready",
        {"project": name}
    )

    def reader():

        try:

            while proc.poll() is None:

                ready, _, _ = select.select(
                    [master],
                    [],
                    [],
                    0.2
                )

                if ready:

                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break

                    if not chunk:
                        break

                    socketio.emit(
                        "terminal_output",
                        {
                            "data": chunk.decode(
                                "utf-8",
                                "replace"
                            )
                        },
                        to=sid
                    )

        finally:

            with lock:
                current = terminals.get(sid)

                if current and current[0] is proc:
                    terminals.pop(sid, None)

            try:
                os.close(master)
            except OSError:
                pass

    socketio.start_background_task(reader)


@socketio.on("terminal_input")
def terminal_input(data):

    if not logged_in():
        return

    with lock:
        item = terminals.get(request.sid)

    if item:

        try:
            value = str(
                (data or {}).get("data", "")
            )

            os.write(
                item[1],
                value.encode()
            )

        except OSError:
            pass


@socketio.on("terminal_resize")
def terminal_resize(data):

    if not logged_in():
        return

    with lock:
        item = terminals.get(request.sid)

    if item:

        try:

            rows = max(
                2,
                min(int((data or {}).get("rows", 24)), 100)
            )

            cols = max(
                10,
                min(int((data or {}).get("cols", 80)), 300)
            )

            fcntl.ioctl(
                item[1],
                termios.TIOCSWINSZ,
                struct.pack(
                    "HHHH",
                    rows,
                    cols,
                    0,
                    0
                )
            )

        except Exception:
            pass


# ==========================================
# SOCKET DISCONNECT
# ==========================================

@socketio.on("disconnect")
def socket_disconnect():

    with lock:
        item = terminals.pop(request.sid, None)

    if item:

        try:
            item[0].terminate()
        except Exception:
            pass

        try:
            os.close(item[1])
        except OSError:
            pass


# ==========================================
# START SERVER
# ==========================================

if __name__ == "__main__":

    if not PANEL_PASSWORD:
        print(
            "WARNING: Configure PANEL_PASSWORD in Render."
        )

    if SECRET_KEY == "change-this-secret-before-deploy":
        print(
            "WARNING: Configure a strong SECRET_KEY in Render."
        )

    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        allow_unsafe_werkzeug=True
    )
