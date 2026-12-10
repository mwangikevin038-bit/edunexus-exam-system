"""
Celery application configuration for Mainametrics.

Discovers tasks from all installed apps and configures the broker
connection from Django settings.
"""

import os
import socket

from celery import Celery, signals

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "school.settings")

app = Celery("school")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@signals.worker_process_init.connect
def _init_fast_trace_cache(**kwargs):
    """Make fast-trace execution safe inside prefork child processes.

    celery's parent worker calls ``setup_worker_optimizations()`` (which
    fills ``celery.app.trace._localized`` and flips
    ``app.use_fast_trace_task`` on), so pool execution ships
    ``fast_trace_task`` to every child. Two things then break on Windows
    (the pool *spawns* fresh interpreters instead of forking):

    1. The child-side ``process_initializer`` only re-runs that setup on
       the fork path (``FORKED_BY_MULTIPROCESSING``); the non-fork branch
       sets the legacy ``trace._tasks`` attribute instead and
       ``_localized`` stays ``[]`` → ``fast_trace_task`` dies with
       ``ValueError: not enough values to unpack (expected 3, got 0)``
       before the task body runs.
    2. The child rebuilds ``task.__trace__`` for whatever is in the
       registry at that moment — but Django autodiscovery has not run yet
       in a spawned child, so project tasks (``students.tasks.*``) are
       registered later with the class default ``__trace__ = None`` and
       ``fast_trace_task`` (which calls ``__trace__`` directly, with no
       lazy build) dies with ``TypeError: 'NoneType' object is not
       callable``.

    ``worker_process_init`` fires at the end of the child initializer
    (and in the solo/thread pools, where everything is already set up —
    hence the guards), so we fill both gaps here: force task discovery,
    snapshot the fast-trace cache, and build any missing tracers.
    """
    from celery.app import trace as celery_trace
    from celery.app.trace import build_tracer

    # Make sure Django is initialised and every <app>.tasks module is
    # imported so the registry is complete before we snapshot it.
    try:
        import django

        if not django.apps.apps.ready:
            django.setup()
        app.autodiscover_tasks(force=True)
    except Exception:
        pass

    if not celery_trace._localized:
        celery_trace.setup_worker_optimizations(app)

    hostname = socket.gethostname()
    for name, task in app.tasks.items():
        if task.__trace__ is None:
            task.__trace__ = build_tracer(
                name, task, app.loader, hostname, app=app,
            )
