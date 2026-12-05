# Technology Choices

What CampusDesk is built with and why each piece was chosen. Alternatives we considered are noted where they mattered.

## Application framework: Django

Django ships with the parts this project needed most in Sprint 1: a user model, password hashing, session login, form validation, an ORM, and schema migrations. The registration and login requirements were met by writing validation rules rather than authentication plumbing. The ORM lets the same code run against SQLite on laptops and PostgreSQL on the server. Migrations keep every schema change in version control, which matters for a three-person team changing the database at the same time. Python is the language the whole team already knows.

We considered Flask, which would have required adding authentication, sessions, and migrations as separate libraries. We also considered a React front end with a Django API behind it, which would have doubled the codebase and added an API layer for no benefit at this scale.

## Database: PostgreSQL

The server runs PostgreSQL. It enforces foreign keys and unique constraints strictly, handles concurrent users, and supports the row locks the escalation timer takes so a ticket cannot be escalated at the same moment a solver starts work on it. SQLite is used for local development because it needs no installation and the ORM hides the difference; settings switch to PostgreSQL automatically when the database variables are present in the environment.

## Application server: gunicorn

Django's built-in `runserver` is documented as development-only. gunicorn is the standard WSGI server for Django. It runs three worker processes, restarts any that crash, and is managed by systemd so it starts on boot. Three workers follows gunicorn's guidance of two per CPU core plus one on a single-core server.

## Web server and reverse proxy: nginx

nginx listens on ports 80 and 443. It serves the static CSS, JavaScript and image files and the uploaded profile pictures and ticket photos directly, which is faster than routing them through Python, and forwards every other request to gunicorn over a local socket. It also terminates TLS so gunicorn never handles certificates. nginx in front of gunicorn is the conventional pairing for Django and the one DigitalOcean's own documentation uses.

## Hosting: DigitalOcean droplet

A plain Ubuntu virtual machine, as required by the course. It gives full control over the stack and mirrors how a small production deployment is normally set up.

## HTTPS: DuckDNS and Let's Encrypt

The TLS certificate is issued for a domain name, not for the server's bare IP address, so a domain name was required. DuckDNS provides a free subdomain that points at the droplet. certbot obtained a free certificate from Let's Encrypt, rewrote the nginx configuration to use it, and set up automatic renewal. HTTP requests redirect to HTTPS, so credentials are never sent in plain text.

## Scheduled task: systemd timer

Escalation has to happen whether or not anyone has the site open, so it runs as a scheduled task. A systemd timer starts a one-shot service every minute, and the service runs the `escalate` management command, which escalates overdue tickets, hands out tickets that were waiting, and takes down or puts up outage banners. We chose a timer over a check on page load because a page-load check only runs when somebody visits, and over a task queue such as Celery because one command a minute does not justify a broker and a worker process.

## Email: Gmail SMTP

Notifications are sent through Gmail's SMTP server with an app password, using Django's own mail backend. The account name and password are read from the environment. When they are absent the same messages are printed in the terminal, so development needs no mail account. A send that fails is logged and never stops the request that caused it.

## Profile pictures: Pillow

Django's `ImageField` requires Pillow and uses it to open every uploaded profile picture, so a file that is not really an image is refused. Only JPEG, PNG and WebP pictures of at most 2 MB are kept. Each picture is saved as a file under `media/avatars/` with a generated name, and the database stores only its path. On the server nginx serves that folder directly; in development Django serves it. Snap and Report uses Pillow as well, to make a ticket photo smaller and save it again as a JPEG under `media/tickets/`.

## Reading photos: Claude API

Snap and Report sends a reporter's photo to the Claude API through the `anthropic` package and gets back an answer that fits a form written as a JSON schema, so the code always reads the same fields. The model is named in `config/settings.json` and the key is read from the environment. Without a key the ticket form works as it did before. We call the API from one function only, so the rest of the code does not depend on it.

## Configuration: environment variables

The secret key, debug flag, allowed hosts, mail account, database credentials and Claude API key are read from a `.env` file that is excluded from version control; the server has one and local development runs without it. The same codebase behaves differently per machine without any code changes. An `.env.example` in the repository documents the variable names. Limits and numbers that are not secret are in `config/settings.json`, which is read and checked when the server starts.

## Front end: Django templates

Pages are rendered server-side with Django templates and styled with a small set of stylesheets split by concern. A base template holds the navigation bar and shared layout; each page extends it. A few small JavaScript files handle the show/hide password toggle, the live password rule checklist, service and severity filtering on the incident list, the confirmation dialogs for deleting a ticket, changing its status and saving a shift, the shift form popup on the schedule page, the notification dropdown under the bell, the tabs and the dialog of the administrator console, and Snap and Report on the ticket form. No front-end framework was needed for the pages in scope.
