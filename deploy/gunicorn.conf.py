"""Gunicorn config for Mainametrics (HTTP tier).

Run from the project root:

    gunicorn --config deploy/gunicorn.conf.py school.wsgi:application

Why sync workers: report-card/broadsheet PDF generation (WeasyPrint) and the
Playwright fallback are CPU-bound and BLOCKING. Sync workers isolate that work
so one class's bulk PDF render can never freeze the event loop for every other
school — which is exactly the "app freezes" failure mode to avoid.

WebSockets are NOT served here (they would block a worker); they go to
Daphne on port 8001 — see deploy/mainametrics-ws.service and the /ws/ block in
deploy/nginx-mainametrics.conf. The frontend also falls back to HTTP polling if
the socket is unavailable, so neither tier can take the site down.
"""
import multiprocessing
import os

# Bound to loopback only: Nginx is the only thing allowed to reach the app.
bind = f"127.0.0.1:{os.environ.get('GUNICORN_PORT', '8000')}"

# 100 schools rarely mean 100 simultaneous requests, but PDF renders are slow
# and must not queue behind each other. cpu*2+1, capped so a 4-core box does
# not spawn 9 processes each holding a Postgres connection.
workers = int(
    os.environ.get("GUNICORN_WORKERS", min(multiprocessing.cpu_count() * 2 + 1, 6))
)
worker_class = "sync"

# A full-class PDF batch can take minutes; killing it mid-render leaves a
# half-written job and a stuck progress overlay.
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "300"))
graceful_timeout = 30
keepalive = 5

# Recycle workers before memory creep becomes an outage (WeasyPrint charts
# allocate a lot; max_requests gives a clean periodic restart).
max_requests = 500
max_requests_jitter = 50

# journald captures these (systemd service) — see deploy/mainametrics.service.
accesslog = "-"
errorlog = "-"
capture_output = True
loglevel = "info"

# Share the preloaded Django app across workers (copy-on-write saves RAM).
preload_app = True

# Keep worker heartbeats off disk: a full / partition would otherwise stop
# gunicorn from noticing a hung worker.
worker_tmp_dir = "/dev/shm"
