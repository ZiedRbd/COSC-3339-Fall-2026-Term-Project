# Deploying to Production

The server runs the `main` branch. Deploy after a pull request from `dev` into `main` is merged.

## Steps

SSH into the server, then:

```bash
cd /srv/campusdesk
sudo git pull
sudo venv/bin/pip install -r requirements.txt
sudo venv/bin/python manage.py check
sudo venv/bin/python manage.py migrate
sudo venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart campusdesk
```

`check` reads `config/settings.json` and stops with the name of any setting that is wrong. Fix it before going on: the running site is not affected until the restart. Run the same `check` after editing the settings file on the server, and restart only when it passes.

To refresh the demo data, run these before the restart. Both are safe to run again. Tickets they hand to a solver on call notify that solver, by email too when a mail account is configured.

```bash
sudo venv/bin/python manage.py seed
sudo venv/bin/python manage.py seed_shifts
```

`seed_shifts` covers one week. To cover every team to the end of a chosen day, name the day:

```bash
sudo venv/bin/python manage.py seed_shifts --until 2026-11-30
```

## Profile pictures

Uploaded pictures are files in `/srv/campusdesk/media/avatars/`. The application writes them, so the folder belongs to the user gunicorn runs as. Create it once:

```bash
sudo mkdir -p /srv/campusdesk/media
sudo chown -R www-data:www-data /srv/campusdesk/media
```

nginx serves the folder and must accept uploads larger than its 1 MB default. Add these lines to the site's `server` block for port 443, then reload. `deploy/nginx.conf` has the same lines in its port 80 block:

```
client_max_body_size 5m;

location /media/ {
    alias /srv/campusdesk/media/;
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
```

The `media/` folder is not in the repository, so a deploy never touches the pictures. Back it up with the database.

## Snap and Report

Photos sent with a ticket are files in `/srv/campusdesk/media/tickets/`, written and served the same way as the profile pictures above. The browser makes a photo smaller before it sends it, and the largest upload the application accepts is `photo_max_megabytes` in `config/settings.json`, which has to stay under nginx's `client_max_body_size`.

Reading a photo needs a key for the Claude API. Add one line to `/srv/campusdesk/.env`, then restart:

```
ANTHROPIC_API_KEY=the key
```

```bash
sudo systemctl restart campusdesk
```

Without the key the site works as before and the ticket form simply does not offer Snap and Report. The key is a secret: it goes in `.env` only, never in the repository and never in `config/settings.json`.

## Email

Notification emails need two lines in `/srv/campusdesk/.env`, then a restart. Without them emails are written to the service log instead of being sent.

```
EMAIL_HOST_USER=the mail account
EMAIL_HOST_PASSWORD=its app password
```

## Escalation timer

Tickets escalate on their own because a systemd timer runs `manage.py escalate` once a minute. Install it once, after the first deploy that contains `deploy/escalate.timer`:

```bash
sudo cp /srv/campusdesk/deploy/escalate.service /srv/campusdesk/deploy/escalate.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now escalate.timer
```

Check it is ticking with `systemctl list-timers escalate.timer` and read its output with `journalctl -u escalate.service -n 20`.

## Troubleshooting

```bash
sudo systemctl status campusdesk --no-pager -l
sudo journalctl -u campusdesk -n 50 --no-pager
sudo nginx -t
```
