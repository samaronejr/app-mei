"""AXRM-018/045: federal sweeps have a schedule and a worker that knows them.

Plan todo 18: the SITFIS sweep runs daily at 06:10 and the PAGTOWEB sweep at 06:20,
after the 06:00 deterministic-exceptions job; the docs state those times. The beat
schedule is machine-consumed configuration, so its entries are asserted.
"""

import shlex
import sys
from pathlib import Path

import execnet
from celery.schedules import crontab
from django.conf import settings

ENTRIES = {
    "federal-sitfis-monthly": (
        "apps.integrations.serpro.tasks.schedule_situation_reports",
        crontab(hour=6, minute=10),
    ),
    "federal-payments-monthly": (
        "apps.integrations.serpro.tasks.schedule_payment_consultations",
        crontab(hour=6, minute=20),
    ),
    "federal-resume-work": (
        "apps.integrations.serpro.tasks.resume_federal_work",
        300.0,
    ),
}


def test_each_federal_sweep_has_its_task_and_planned_daily_time() -> None:
    schedule = settings.CELERY_BEAT_SCHEDULE
    for name, (task, when) in ENTRIES.items():
        assert name in schedule, f"missing beat entry: {name}"
        entry = schedule[name]
        assert entry["task"] == task, name
        assert entry["schedule"] == when, (name, entry["schedule"])


def test_a_clean_worker_knows_every_task() -> None:
    """Imports by a test or producer must not supply a missing worker registration."""
    probe = """
import importlib, os, socket, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test"
def offline(*args, **kwargs):
    raise RuntimeError("worker discovery attempted network access")
socket.socket.connect = socket.socket.connect_ex = offline
import django
from celery.app.utils import find_app
from django.core.checks import run_checks
app = find_app("config")
django.setup()
app.loader.import_default_modules()
app.finalize()
run_checks()
known = sorted(app.tasks)
print(known, file=sys.stderr)
scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}
for path in sorted(Path("apps").rglob("*.py")):
    if "migrations" not in path.parts and "shared_task" in path.read_text():
        importlib.import_module(".".join(path.with_suffix("").parts))
channel.send(sorted((scheduled | set(app.tasks)) - set(known)))
"""
    # xdist's popen transport starts a new interpreter, not a fork of pytest.
    group = execnet.Group()
    root = Path(__file__).resolve().parents[2]
    try:
        process = group.makegateway(
            f"popen//python={shlex.quote(sys.executable)} -I -B//chdir={root}"
        )
        missing = process.remote_exec(probe).receive(timeout=30)
    finally:
        group.terminate(timeout=5)
    assert not missing, f"unregistered tasks: {', '.join(missing)}"
