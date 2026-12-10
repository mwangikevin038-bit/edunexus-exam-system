# Deploying Mainametrics on Angani

A step-by-step runbook for taking the exam system from this repository to a
public HTTPS URL, hardened for data that matters (every learner's marks,
guardian phone numbers, teacher records).

**Target:** one Angani VPS (Ubuntu 22.04/24.04), ~100 schools.

```
                    Internet
                       │  HTTPS (TLS terminated here)
                       ▼
                 ┌───────────┐
                 │   Nginx   │  static/, media/, rate limits, HSTS
                 └─────┬─────┘
            ┌──────────┴───────────┐
            │ /ws/                 │ everything else
            ▼                      ▼
      ┌───────────┐          ┌────────────┐
      │  Daphne   │          │  Gunicorn  │  N sync workers (CPU-bound
      │  :8001    │          │   :8000    │  PDF rendering isolated)
      └─────┬─────┘          └──────┬─────┘
            └──────────┬────────────┘
                       ▼
        PostgreSQL 127.0.0.1   Redis 127.0.0.1   (never exposed)
```

WebSockets are optional: if Daphne is down, `bulk_pdf_poll.js` falls back to
HTTP polling automatically. The site stays up either way.

---

## 1. Server preparation

```bash
sudo apt update && sudo apt -y upgrade
sudo apt -y install python3.13-venv python3-pip postgresql redis-server \
    nginx certbot python3-certbot-nginx ufw fail2ban git \
    libpango-1.0-0 libpangocairo-1.0-0 libgdk-pixbuf-2.0-0 \
    libffi-dev libcairo2 fonts-dejavu-core fonts-noto-core
```

> `libpango*`/`libcairo2` are **required by WeasyPrint** — without them every
> PDF export fails at runtime. The fonts decide how the report card renders;
> install `fonts-noto-core` before the first render so PDFs are consistent.

Create an unprivileged user and app directory:

```bash
sudo useradd -m -s /bin/bash deployer
sudo mkdir -p /var/www/mainametrics
sudo chown -R deployer:deployer /var/www/mainametrics
```

### Firewall — only 22/80/443

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```

PostgreSQL (5432) and Redis (6379) must **never** be in this list. Bind both
to `127.0.0.1` (step 3 and 4) — an internet-reachable database is the single
fastest way to lose every school's data.

---

## 2. Get the code

```bash
sudo -u deployer bash
cd /var/www/mainametrics
git clone <your-repo-url> .
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# WeasyPrint needs system libs (installed above); Playwright needs a browser:
playwright install --with-deps chromium
```

`requirements.txt` is **pinned** to the exact versions the test suite passed
against. Do not un-pin it: an untested dependency bump on a live school
system is how a Friday deploy becomes a Monday outage.

---

## 3. PostgreSQL (localhost only)

```bash
sudo -u postgres psql <<'SQL'
CREATE USER mainametrics WITH PASSWORD 'CHOOSE_A_STRONG_PASSWORD_HERE';
CREATE DATABASE school_exam_db OWNER mainametrics;
GRANT ALL PRIVILEGES ON DATABASE school_exam_db TO mainametrics;
SQL
```

Confirm `postgresql.conf` has `listen_addresses = 'localhost'` and
`pg_hba.conf` uses `scram-sha-256` for host connections — never `trust`.

---

## 4. Redis (localhost only)

```bash
sudo sed -i 's/^# *bind .*/bind 127.0.0.1 ::1/' /etc/redis/redis.conf
sudo sed -i 's/^protected-mode no/protected-mode yes/' /etc/redis/redis.conf
sudo systemctl restart redis-server
```

Redis holds sessions, rate-limit counters and the Celery broker. If it is
reachable from the internet with no password, an attacker can read session
tokens directly — this two-line change closes that.

---

## 5. Environment (`.env`)

```bash
cd /var/www/mainametrics
cp .env.example .env
chmod 600 .env
nano .env
```

Generate real secrets (never reuse one value for everything):

```bash
python -c "import secrets;print(secrets.token_urlsafe(64))"
```

Minimum required before the app will boot with `DJANGO_DEBUG=False`:

| Variable | Notes |
|---|---|
| `DJANGO_SECRET_KEY` | 50+ random chars. Settings **refuses to start** otherwise. |
| `DJANGO_DEBUG` | `False` in production — always. |
| `ALLOWED_HOSTS` | your domain, e.g. `exam.example.co.ke` |
| `CSRF_TRUSTED_ORIGINS` | `https://exam.example.co.ke` |
| `SITE_URL` | same origin — used in password-reset e-mails |
| `DB_PASSWORD` | the Postgres password from step 3 |
| `FIELD_ENCRYPTION_KEY` | **separate** random value; protects data at rest |
| `DATA_INTEGRITY_KEY` | **separate** random value |
| `MAINAMETRICS_REDIS_URL` | `redis://127.0.0.1:6379/0` |

> **Do not rotate `FIELD_ENCRYPTION_KEY` casually.** Encrypted learner fields
> become unreadable if the key is lost. Store both keys in a password manager
> *and* in your off-site backup notes.

Everything else (SMS, M-Pesa, e-mail) has safe defaults — the app boots and
logs instead of sending. Fill them in when you enable those features.

---

## 6. First run

```bash
cd /var/www/mainametrics && source venv/bin/activate
python manage.py migrate
python manage.py createsuperuser
python manage.py collectstatic --noinput
python manage.py check --deploy     # should report no issues
```

`check --deploy` is Django's own deployment audit. It must come back clean
before you open the firewall to the world.

---

## 7. Services

```bash
sudo cp deploy/mainametrics.service deploy/mainametrics-ws.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mainametrics mainametrics-ws
sudo systemctl status mainametrics mainametrics-ws
journalctl -u mainametrics -u mainametrics-ws -f
```

Both units run as `www-data` with `ProtectSystem=strict`, `NoNewPrivileges`,
a system-call filter and write access limited to `media/`, `staticfiles/` and
`logs/`. If the app is ever compromised, the sandbox decides what it can
touch — not the attacker.

---

## 8. Nginx + TLS

```bash
sudo cp deploy/nginx-mainametrics.conf /etc/nginx/sites-available/mainametrics
sudo nano /etc/nginx/sites-available/mainametrics   # server_name + cert paths
sudo ln -s /etc/nginx/sites-available/mainametrics /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

# First certificate (after DNS points at the server):
sudo certbot --nginx -d exam.example.co.ke -d www.exam.example.co.ke
sudo systemctl status certbot.timer    # auto-renews
```

Confirm the redirect loop is gone: `curl -I https://exam.example.co.ke/`
should return `200`, not a chain of `301`s. A loop here means
`MAINAMETRICS_SECURE_PROXY=1` is missing or Nginx is not sending
`X-Forwarded-Proto`.

---

## 9. Backups

```bash
sudo mkdir -p /var/backups/mainametrics
sudo chown -R deployer:deployer /var/backups/mainametrics
chmod +x /var/www/mainametrics/deploy/backup.sh

# nightly at 02:15, as deployer
crontab -e
15 2 * * * APP_DIR=/var/www/mainametrics /var/www/mainametrics/deploy/backup.sh >> /var/log/mainametrics-backup.log 2>&1
```

Then make the backup leave the machine (rclone to a bucket, rsync to a second
VPS, anything): a backup on the same disk survives mistakes, not disasters.

**Restore drill (do this once, then quarterly):**

```bash
createdb restore_test
pg_restore --dbname=restore_test --no-owner /var/backups/mainametrics/daily/mainametrics-db-<stamp>.dump
# log in, open a report card, confirm marks + signatures render
dropdb restore_test
```

---

## 10. Security checklist (before you announce the URL)

- [ ] `DJANGO_DEBUG=False` and `manage.py check --deploy` reports **no issues**
- [ ] `SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, `DATA_INTEGRITY_KEY` are three
      different random values, stored in a password manager
- [ ] `.env` is `chmod 600` and **not** in git (`git status` stays clean)
- [ ] Postgres and Redis listen on `127.0.0.1` only — verified with
      `ss -lntp | grep -E '5432|6379'`
- [ ] `ufw` allows only 22/80/443
- [ ] SSH: `PasswordAuthentication no` (keys only) in `/etc/ssh/sshd_config`,
      then `sudo systemctl restart ssh`
- [ ] fail2ban active: `sudo systemctl enable --now fail2ban`
- [ ] Automated security updates: `sudo dpkg-reconfigure unattended-upgrades`
- [ ] TLS works, HTTP→HTTPS redirect works, HSTS present after first visit
- [ ] Login lockout verified: 10 wrong passwords → 15-minute lockout
      (django-axes, `AXES_FAILURE_LIMIT`)
- [ ] Admin reachable only over HTTPS; consider restricting `/admin/` to your
      IP range in Nginx (`allow <your-ip>; deny all;`)
- [ ] Nightly backup runs **and has been restored from once**
- [ ] Off-site copy of `.env` secrets exists (otherwise a lost box = lost data)

---

## 11. Day-to-day operations

```bash
# logs
journalctl -u mainametrics -u mainametrics-ws --since today | grep -i error
tail -f /var/log/nginx/mainametrics.error.log
tail -f /var/www/mainametrics/logs/security.log      # auth/tenant audit trail

# deploy an update
cd /var/www/mainametrics && sudo -u deployer bash -c '
  source venv/bin/activate
  git pull
  pip install -r requirements.txt
  python manage.py migrate
  python manage.py collectstatic --noinput
  python manage.py check --deploy'
sudo systemctl restart mainametrics mainametrics-ws

# health
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/login/
```

Run the full test suite before every deploy:

```bash
python manage.py test --verbosity 1      # expect: OK
```

---

## 12. Kenyan Data Protection Act — operational notes

This is not legal advice, but these are the engineering hooks the Act's
requirements map onto:

| DPA 2019 requirement | Where it lives in this deployment |
|---|---|
| Security safeguards (s.41) | TLS, encrypted fields (`FIELD_ENCRYPTION_KEY`), locked-down systemd sandbox, ufw, axes lockout, audit log in `logs/security.log` |
| Breach notification (s.43) — ODPC within 72 hours | `logs/security.log` + `journalctl` give you the timeline; keep `SECURITY_CONTACT` documented so you can notify fast |
| Data subject access / correction (s.26) | Django admin + per-school exports; record who accessed what via the audit middleware |
| Storage limitation / deletion | Decide a retention rule for old terms, then delete via admin (`normalize_signatures --prune` already cleans orphaned files) |
| Processor obligations | You process on each school's behalf: a short written data-processing agreement per school is the usual instrument |
| Cross-border transfer (s.48) | Hosting outside Kenya (Angani is Kenyan — good) still means backups/CDN/e-mail/SMS providers count; list them and their locations |

Register with the **Office of the Data Protection Commissioner (ODPC)** if
your turnover/employee thresholds are met, publish a privacy notice on the
site, and keep this runbook + `.env` secrets in your password manager.

---

## 13. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Infinite `301` on every page | `MAINAMETRICS_SECURE_PROXY=1` missing, or Nginx not sending `X-Forwarded-Proto` |
| `400 Bad Request` on POST/login | `ALLOWED_HOSTS` or `CSRF_TRUSTED_ORIGINS` missing the hostname you are using |
| Blank/broken signature images | Nginx `location /media/` missing or alias path wrong |
| PDFs fail, pages render | WeasyPrint system libs or fonts missing (`libpango*`, `fonts-noto-core`) |
| CSV/PDF progress bar never moves | Daphne not running (`systemctl status mainametrics-ws`) — site still works via polling |
| `too many clients already` | Postgres `max_connections` vs Gunicorn workers — lower `GUNICORN_WORKERS` |
| `ModuleNotFoundError: scipy` / HEIC rejected | `pip install -r requirements.txt` not re-run after pull |
| App starts but everything 500s | `journalctl -u mainametrics -n 100` — usually a missing `.env` value |
