"""CRIT-2: SECRET_KEY fallback committed to the repository."""
import os, re, subprocess, sys
from tests.conftest import ROOT

SNIPPET = "import app,hashlib;print(hashlib.sha256(app.app.config['SECRET_KEY'].encode()).hexdigest()[:16], len(app.app.config['SECRET_KEY']))"


def _run(env_overrides, drop=()):
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(env_overrides)
    return subprocess.run([sys.executable, "-c", SNIPPET], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)


def test_production_refuses_to_start_without_secret_key():
    r = _run({"APP_ENV": "production"}, drop=("SECRET_KEY",))
    assert r.returncode != 0, "app must not start in production without SECRET_KEY"
    assert "SECRET_KEY" in (r.stderr + r.stdout)


def test_default_environment_is_production_and_fails_closed():
    r = _run({}, drop=("SECRET_KEY", "APP_ENV"))
    assert r.returncode != 0, "when APP_ENV is unset the app must behave as production"


def test_development_uses_random_ephemeral_key_not_a_committed_one():
    a = _run({"APP_ENV": "development"}, drop=("SECRET_KEY",))
    b = _run({"APP_ENV": "development"}, drop=("SECRET_KEY",))
    assert a.returncode == 0 and b.returncode == 0, a.stderr[-400:]
    ha, la = a.stdout.split()[-2:]
    hb, lb = b.stdout.split()[-2:]
    assert ha != hb, "dev fallback must be random per process, never a fixed value"
    assert int(la) >= 32


def test_explicit_secret_key_is_used():
    r = _run({"APP_ENV": "production", "SECRET_KEY": "k" * 40})
    assert r.returncode == 0, r.stderr[-400:]
    assert r.stdout.split()[-1] == "40"


def test_no_hex_literal_default_in_source():
    src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
    assert not re.search(r"SECRET_KEY['\"]\s*,\s*['\"][0-9a-fA-F]{24,}['\"]", src)
