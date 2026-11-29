import os, re, io, json, uuid, shutil, zipfile, pty, select, fcntl, termios, struct, subprocess, threading
from pathlib import Path
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO, emit, disconnect

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT / "projects"
WORKSPACE.mkdir(exist_ok=True)
SECRET_KEY = os.environ.get("SECRET_KEY", "change-this-secret-before-deploy")
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "100"))

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
socketio = SocketIO(app, cors_allowed_origins=[], async_mode="threading")

running = {}
terminals = {}
lock = threading.RLock()

def logged_in():
    return bool(session.get("logged_in"))

def safe_name(name):
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", Path(name).stem).strip(".-_")
    return (name or "project")[:50]

def project_path(name):
    name = safe_name(name)
    path = (WORKSPACE / name).resolve()
    if WORKSPACE.resolve() not in path.parents:
        raise ValueError("Invalid project path")
    return path

def list_projects():
    return sorted(p.name for p in WORKSPACE.iterdir() if p.is_dir())

@app.route("/health")
def health():
    return {"status": "ok", "service": "AHAD VAI PYTHON HOST"}, 200


@app.route("/", methods=["GET"])
def index():
    if not logged_in():
        return render_template("login.html")
    return render_template("index.html", projects=list_projects())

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

@app.route("/upload", methods=["POST"])
def upload():
    if not logged_in():
        return jsonify(ok=False, error="Login required"), 401
    f = request.files.get("file")
    if not f or not f.filename.lower().endswith(".zip"):
        return jsonify(ok=False, error="Choose a .zip file"), 400
    name = safe_name(request.form.get("project") or f.filename)
    dest = project_path(name)
    temp = WORKSPACE / (".upload-" + uuid.uuid4().hex)
    temp.mkdir()
    try:
        data = f.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for item in z.infolist():
                target = (temp / item.filename).resolve()
                if temp.resolve() not in target.parents and target != temp.resolve():
                    raise ValueError("Unsafe ZIP path detected")
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(item) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
        if dest.exists():
            shutil.rmtree(dest)
        temp.rename(dest)
        return jsonify(ok=True, project=name, message="ZIP extracted")
    except Exception as e:
        shutil.rmtree(temp, ignore_errors=True)
        return jsonify(ok=False, error=str(e)), 400

@app.route("/api/projects")
def api_projects():
    if not logged_in(): return jsonify(error="Login required"), 401
    return jsonify(projects=list_projects())

@app.route("/api/run", methods=["POST"])
def run_project():
    if not logged_in(): return jsonify(error="Login required"), 401
    name = safe_name(request.json.get("project", ""))
    path = project_path(name)
    if not path.is_dir(): return jsonify(ok=False, error="Project not found"), 404
    with lock:
        old = running.get(name)
        if old and old.poll() is None:
            return jsonify(ok=False, error="Already running"), 409
        def worker():
            socketio.emit("log", {"project": name, "text": "\r\n[AHAD VAI] Preparing Python environment...\r\n"})
            venv = path / ".venv"
            if not venv.exists():
                p = subprocess.run(["python3", "-m", "venv", str(venv)], cwd=path, capture_output=True, text=True)
                if p.returncode:
                    socketio.emit("log", {"project": name, "text": p.stderr + "\r\n"})
                    return
            pip = str(venv / "bin" / "pip")
            req = path / "requirements.txt"
            if req.exists():
                socketio.emit("log", {"project": name, "text": "[AHAD VAI] Installing requirements.txt...\r\n"})
                p = subprocess.run([pip, "install", "-r", str(req)], cwd=path, capture_output=True, text=True)
                socketio.emit("log", {"project": name, "text": p.stdout + p.stderr + "\r\n"})
                if p.returncode:
                    socketio.emit("log", {"project": name, "text": "[AHAD VAI] Dependency installation failed.\r\n"})
                    return
            main = path / "main.py"
            if not main.exists():
                socketio.emit("log", {"project": name, "text": "[ERROR] main.py not found in project root.\r\n"})
                return
            proc = subprocess.Popen([str(venv / "bin" / "python"), "-u", "main.py"],
                                    cwd=path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
            with lock: running[name] = proc
            socketio.emit("log", {"project": name, "text": "[AHAD VAI] main.py started.\r\n"})
            for line in proc.stdout:
                socketio.emit("log", {"project": name, "text": line})
            proc.wait()
            socketio.emit("log", {"project": name, "text": f"\r\n[AHAD VAI] Process exited ({proc.returncode}).\r\n"})
        threading.Thread(target=worker, daemon=True).start()
    return jsonify(ok=True)

@app.route("/api/stop", methods=["POST"])
def stop_project():
    if not logged_in(): return jsonify(error="Login required"), 401
    name = safe_name(request.json.get("project", ""))
    with lock: proc = running.get(name)
    if proc and proc.poll() is None:
        proc.terminate()
        return jsonify(ok=True)
    return jsonify(ok=False, error="Project is not running"), 400

@app.route("/api/input", methods=["POST"])
def send_input():
    if not logged_in(): return jsonify(error="Login required"), 401
    name = safe_name(request.json.get("project", ""))
    value = str(request.json.get("text", ""))[:4000]
    with lock: proc = running.get(name)
    if not proc or proc.poll() is not None or not proc.stdin:
        return jsonify(ok=False, error="No running process"), 400
    try:
        proc.stdin.write(value + "\n"); proc.stdin.flush()
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 400

@socketio.on("connect")
def socket_connect():
    if not logged_in():
        disconnect()

@socketio.on("terminal_start")
def terminal_start(data):
    if not logged_in(): disconnect(); return
    name = safe_name((data or {}).get("project", ""))
    path = project_path(name)
    path.mkdir(parents=True, exist_ok=True)
    master, slave = pty.openpty()
    proc = subprocess.Popen(["bash", "--noprofile", "--norc"], cwd=path,
                            stdin=slave, stdout=slave, stderr=slave,
                            start_new_session=True, close_fds=True,
                            env={**os.environ, "TERM": "xterm-256color"})
    os.close(slave)
    sid = request.sid
    with lock: terminals[sid] = (proc, master)
    emit("terminal_ready", {"project": name})
    def reader():
        try:
            while proc.poll() is None:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    try: chunk = os.read(master, 4096)
                    except OSError: break
                    if not chunk: break
                    socketio.emit("terminal_output", {"data": chunk.decode("utf-8", "replace")}, to=sid)
        finally:
            with lock: terminals.pop(sid, None)
            try: os.close(master)
            except OSError: pass
    socketio.start_background_task(reader)

@socketio.on("terminal_input")
def terminal_input(data):
    if not logged_in(): return
    with lock: item = terminals.get(request.sid)
    if item:
        try: os.write(item[1], str((data or {}).get("data", "")).encode())
        except OSError: pass

@socketio.on("terminal_resize")
def terminal_resize(data):
    if not logged_in(): return
    with lock: item = terminals.get(request.sid)
    if item:
        rows = max(2, min(int((data or {}).get("rows", 24)), 100))
        cols = max(10, min(int((data or {}).get("cols", 80)), 300))
        fcntl.ioctl(item[1], termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

@socketio.on("disconnect")
def socket_disconnect():
    with lock: item = terminals.pop(request.sid, None)
    if item:
        try: item[0].terminate()
        except Exception: pass
        try: os.close(item[1])
        except OSError: pass

if __name__ == "__main__":
    if not PANEL_PASSWORD:
        print("Set PANEL_PASSWORD before starting. Example: export PANEL_PASSWORD='your-strong-password'")
    socketio.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), allow_unsafe_werkzeug=True)
