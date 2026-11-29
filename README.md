# AHAD VAI PYTHON HOST — Render-ready

This repository contains a Flask + Socket.IO panel with:
- ZIP project upload and extraction
- `main.py` run/stop
- automatic `requirements.txt` installation in a per-project virtual environment
- Python `input()` forwarding
- browser terminal using xterm.js + a PTY-backed Bash shell

## Deploy on Render (phone-friendly)

1. Upload all files in this folder to a GitHub repository.
2. Open https://render.com and sign in with GitHub.
3. Choose **New → Blueprint** (or **New → Web Service**).
4. Select your repository. If using Blueprint, Render reads `render.yaml`.
5. Set the environment variable `PANEL_PASSWORD` to a strong private password.
6. Deploy. Open the generated `onrender.com` URL and log in.

If creating a Web Service manually:
- Runtime: Python
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn --worker-class gthread --threads 100 --bind 0.0.0.0:$PORT app:app`
- Add `PANEL_PASSWORD` with a strong value.
- Add `SECRET_KEY` with a long random value.

## Important limitations of Render Free

- Free web services sleep after 15 minutes without inbound HTTP/WebSocket traffic; the next visit can take about a minute to wake.
- The filesystem is ephemeral. Uploaded ZIPs, extracted projects, virtual environments, and other local changes can disappear after sleep/restart/redeploy.
- Free services may restart and are not suitable for reliable 24/7 bot hosting.
- Free web services do not provide Render dashboard/SSH shell access. The browser terminal here is a Bash PTY started by the app, not Render's own dashboard shell.
- Large dependencies or memory-heavy scripts may fail on the free instance.

## Security warning — read before public use

The browser terminal is a real Bash shell running with the permissions of the web service. Anyone who obtains the panel password can run commands as that service account. Do not publish this panel for public users or run untrusted ZIP files. Use a private repository, a strong unique password, and never run it as root. This starter is a single-admin prototype, not a secure multi-tenant sandbox.

## ZIP project format

```text
project.zip
├── main.py
└── requirements.txt   # optional
```

The ZIP should have `main.py` at its root (not buried inside an extra folder).
