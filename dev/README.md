# Local development environment (isolated — never connects to Railway/production)

## 1. Database (PostgreSQL 16, local only)
**Docker (recommended on your machine):**
```
export DEV_DB_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')"
docker compose -f docker-compose.dev.yml up -d db      # creates databases clever_dev and clever_test on 127.0.0.1:5432
```
**Without Docker:** install PostgreSQL 16, then run `DEV_DB_PASSWORD=... dev/setup_local_db.sh` (creates role `clever_dev` + both DBs).
`dev/with_pg.sh <command>` starts/stops a local `pg_ctlcluster` around a command (used in the CI-style sandbox run).

## 2. Configuration
Copy `.env.example` to `.env.dev` (gitignored) and fill **local** values. Put the password hash in **single quotes** (it contains `$`):
```
APP_ENV=development
SECRET_KEY=<python -c "import secrets;print(secrets.token_hex(32))">
DATABASE_URL=postgresql://clever_dev:<DEV_DB_PASSWORD>@127.0.0.1:5432/clever_dev
TEST_DATABASE_URL=postgresql://clever_dev:<DEV_DB_PASSWORD>@127.0.0.1:5432/clever_test
```
`APP_ENV` defaults to `production`, where the app **refuses to start without `SECRET_KEY`**.

## 3. Install and run
```
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
set -a; . ./.env.dev; set +a
python app.py            # or: gunicorn app:app --bind 127.0.0.1:5000
```
## 4. Tests
```
set -a; . ./.env.dev; set +a
python -m pytest tests -q          # security tests (refuse to run unless the DB is local and named *_test)
python -m pytest test_app.py -q    # existing project tests
```
`dev/schema.local.sql` is the schema generated from the models (schema only, no data). `dev/inspect_schema.py` prints tables/columns/row counts of the DB in `DATABASE_URL`.

## Administrators (since Phase 2F)

There is no shared password and no default account; `ADMIN_PASSWORD_HASH` is ignored. Create the first owner (the password is asked
for interactively, 12+ characters), then sign in at `/admin/login` and add the others at `/admin/users/`:

    flask --app app admin create-owner <login>
    flask --app app admin reset-password <login>     # recovery: new password, unblock, sign out everywhere, clear login limits
    flask --app app admin list
