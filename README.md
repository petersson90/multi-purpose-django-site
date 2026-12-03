# Multi-purpose Django site

A small Django base meant to grow one app at a time.

## Layout

```
site/
├── manage.py
├── docker-compose.yml       # optional PostgreSQL, for when you switch off SQLite locally
├── config/                  # project package (no business logic)
│   ├── settings/
│   │   ├── base.py          # shared settings; loads .env; SQLite/PostgreSQL switch; logging
│   │   ├── dev.py           # DEBUG, console email, default for manage.py
│   │   ├── test.py          # fast hasher, locmem email, quiet logging
│   │   └── prod.py          # security flags, WhiteNoise, required DB variables; default for wsgi/asgi
│   ├── urls.py
│   ├── wsgi.py
│   └── asgi.py
├── apps/                    # every feature lives here as "apps.<name>"
│   ├── core/                # shared pieces: TimeStampedModel, home page
│   ├── accounts/            # custom User (email login) and Profile
│   └── finance/             # accounts, transactions, bank/card file import (see below)
├── templates/               # project-wide templates (base.html, 403/404/500 error pages)
├── static/                  # project-wide static files
├── locale/                  # translations (en, sv ready)
├── pyproject.toml           # dependencies, managed with uv
├── uv.lock                  # exact locked versions (commit this)
└── .env.example
```

Each app keeps its own templates under `apps/<name>/templates/<name>/` and its
own tests in `apps/<name>/tests.py` (switch to a `tests/` package when it grows).

## Decisions

- **Single organisation.** No tenant/organisation model; permissions use Django groups.
- **Server-rendered Django templates for v1.** No API layer yet; keep business logic in
  models, forms and small service functions rather than in templates, so an API
  (e.g. Django REST Framework) can be added later without a rewrite.
- **Custom user model with email login** from day one. The user model is a project-wide
  foundation choice (it cannot be changed after the first migration); everything else in
  `accounts` (profile, avatar) is ordinary feature code.
- **SQLite for local development in version 1, PostgreSQL in production.** Locally and in
  tests Django uses a SQLite file (nothing to install or run). Setting `DB_ENGINE=postgres`
  switches any local run to PostgreSQL (see "Moving to PostgreSQL" below); production always
  uses PostgreSQL and refuses to start without its database variables. Keep the code
  database-neutral (no raw SQL, no PostgreSQL-only fields) until the switch is made.
- **No signup page.** Users are added by an administrator in the Django admin. An
  invitation or self-signup flow can be added later if it is ever needed.
- **Password reset deferred.** The reset URLs are routed but nothing links to them, and they
  render Django's admin-styled pages. Email setup is not done yet.
- **Manual app registration.** New apps are added to settings and URLs by hand; explicit is
  easier to debug than auto-discovery.

## Finance app

Tracks money across bank accounts and credit cards in one place. Each user sees only their own data.

- **Accounts** (bank account or card) hold **transactions**: date, description, amount (negative =
  money out). An account's current total is the sum of its transactions, so a starting point is just
  a manual "Opening balance" transaction (Finance → Add transaction manually).
- **Import** (Finance → Import file) takes a `.csv` or `.xlsx` export from any bank. You say which
  column is the date, description and amount (single amount column, or separate debit/credit
  columns); a preview shows what will happen before anything is saved. Name the setup ("Save this
  setup as") and pick it on the next upload to skip the mapping. Handles title lines above the
  header, decimal commas, non-breaking-space thousands, and UTF-8 or Windows-1252 text.
- **Re-importing is safe.** Every row gets a fingerprint (account, date, amount, text, balance and
  its occurrence number in the file), so importing the same or an overlapping file adds only the new
  rows. Genuinely identical postings on one day (two 30 kr Swish payments) are all kept.
- Each transaction keeps the bank's **complete original row** (`Transaction.raw`), e.g. the
  merchant category on card statements, ready for automatic categorisation later.
- **Undo an import:** delete its Import batch in the admin; that removes the transactions it created.
- Uploaded files wait in `private_uploads/` (not served, git-ignored) until the import is confirmed
  or cancelled; leftovers older than 24 hours are removed on the next upload.
- **Categories** (Finance → Categories) label what money was spent on or received for. A category
  can be marked as a *transfer between my own accounts* (e.g. paying the card from the bank
  account) so such moves can be kept out of spending and income figures later.
- **Splitting.** A transaction's amount can be divided between several categories (open it from
  the list). Amounts are typed as positive numbers, the transaction's sign is applied for you, and
  one row may be left empty to receive the remainder.
- **Not categorized** is never stored: it is the transaction amount minus its splits, so a
  partly split transaction keeps its remainder there and the category overview always adds up to the
  total. Filter the list on "Not categorized" to see what is left to sort.
- **Bulk sorting.** Tick transactions (or use "apply to all matching" on a filtered list, e.g. search
  `ICA`) and put them in one category. Bulk actions fill only the part of a transaction that is not
  categorized yet, so you can sort in rounds (50 to "Amortization", then 100 to "Interest") and
  categories already on a transaction stay. A transaction with nothing left is skipped, unless
  "also replace existing categories" is ticked, which starts over with the whole amount.
  Fill in **amount** to put only that amount in the category instead of the whole transaction, e.g.
  3000 as "Amortization" on every mortgage payment, and pick a **rest to** category (e.g. interest)
  for what is left, or leave it not categorized. The sign follows each transaction, and payments
  smaller than the amount are left alone and reported.
- **Hierarchy.** A category can sit under a parent ("Home insurance" under "Housing"), to any depth.
  A parent's total includes its subcategories (money put straight into the parent is shown as
  "directly in Housing"), and filtering the transaction list on a parent includes everything below
  it. Category names stay unique across the whole tree, so name them "Home insurance" and "Car
  insurance" rather than "Insurance" twice. Transfers must be top-level and cannot have
  subcategories, which keeps them cleanly out of spending totals.
- **Sort recurring** (Finance → Sort recurring) has a *match* choice: "same payee" (default; short
  numbers are ignored but phone and account numbers count, so each Swish contact is its own group),
  "loosely" (all numbers ignored, so all Swish payments are one group) and "same payee and same
  amount" (e.g. a fixed monthly payment). It groups the transactions that have no category by
  payee (digits and punctuation in the description are ignored, money in and out are kept apart),
  most frequent first. Choose a category on a row and the whole group is sorted at once; "only part
  of each" takes the fixed amount and a category for the rest, as in the bulk bar. Existing
  categories are left alone unless you tick "include transactions that already have a category",
  which lists every transaction, shows each group's current categories and replaces them (with a confirmation). On the sample files, 60 groups cover about 570 of 740 rows.
- A category that is in use, or that has subcategories, cannot be deleted until those are moved elsewhere.
- **Loans and assets.** An account can be a bank account, card, *loan or mortgage*, or an *asset*
  (e.g. an apartment). A loan holds the debt as a negative balance (enter the starting debt as an
  opening transaction). An asset has no transactions: its balance is its latest dated *valuation*
  (add them on the account's page), and older ones are kept as history.
- **Linked categories (double entry).** A category can be linked to an account: money put in it is
  also the other side of a movement there. Link "Mortgage amortization" to the Mortgage account,
  split each monthly payment into interest and amortization, and the debt goes down by the
  amortization. Nothing is stored twice: a balance is the account's own transactions minus the
  splits in categories linked to it, and the account page shows both kinds of rows with a running
  balance. A linked category is automatically a transfer, so interest is the only real cost. Link an
  account only if its own file does not list the same payments (a card's file does, so it needs no link).
- **Monthly overview** (Finance → Monthly) shows each category per month, with an *Average / month*
  column. The average is the total divided by **all** months in the period, empty ones included, so a
  yearly insurance payment counts as 1/12 per month instead of a spike. Parents include their
  subcategories. Transfers are listed separately and left out of "Net"; Net plus transfers equals
  "All transactions". The default period runs from the first to the last month with real spending or
  income (an opening balance dated the day before the first statement does not count). A warning
  shows when the first or last month is only partly covered; trim the period with the From/To months.
  The table is split in **Income**, **Expenses** and **Savings**: a category is income when its total
  over the period is positive, otherwise an expense; money not categorized yet is split by direction.
  Categories ticked as "savings" (a savings account, a mortgage amortization) are transfers shown as
  the amount put aside, with **Saved, % of income** per month and for the whole period (total saved
  divided by total income, not an average of the monthly percentages). Put only one side of such a
  move in a savings category, or the two sides cancel each other.
  Month columns are rounded to whole units, averages and totals are exact to the cent.
- **Opening balance.** When adding a transaction by hand, tick "opening balance": it is filed under a
  transfer category so it affects balances but not spending, income or averages.
- **Net worth** is shown under the account list, per currency: every balance added up, with debts
  counting negative.

Logic lives in `apps/finance/importing.py` (file import) and `categorizing.py` (splits and bulk
assignment), neither knows about requests; views are thin.

## Getting started

Needs [uv](https://docs.astral.sh/uv/). No `.env` file and no database server are needed.

```bash
uv sync                                   # creates .venv and installs from uv.lock
uv run python manage.py migrate           # creates db.sqlite3
uv run python manage.py createsuperuser   # asks for an email address and a password
uv run python manage.py runserver
```

The development database is the file `db.sqlite3` (ignored by git). Delete it and run
`migrate` again to start over. To change other settings, copy `.env.example` to `.env`.

### Moving to PostgreSQL

SQLite data does not move over by itself, so treat the SQLite database as disposable
development data. When you are ready to switch locally:

```bash
docker compose up -d --wait db            # start PostgreSQL in Docker
echo "DB_ENGINE=postgres" >> .env         # or export DB_ENGINE=postgres in the shell
uv run python manage.py migrate
uv run python manage.py createsuperuser
```

The defaults (database, user and password all `site`, on `localhost:5432`) match
`docker-compose.yml`; override them with `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST` and
`DB_PORT`. `docker compose stop db` stops it (data stays in the `pgdata` volume);
`docker compose down -v` stops it **and deletes the data**. To carry real data across, use
`uv run python manage.py dumpdata --natural-foreign --natural-primary -e contenttypes -e auth.permission -e admin.logentry -e sessions > data.json` while on SQLite, then `loaddata data.json` after
migrating on PostgreSQL, and check the result. Do the switch before you have data you care about.

Run the tests on PostgreSQL before each release, because it is stricter than SQLite
(e.g. about types, case-sensitive text matching and locking):
`DB_ENGINE=postgres uv run python manage.py test --settings=config.settings.test`.

Add a package with `uv add <package>` (or `uv add --dev <package>` for dev-only tools).
This updates both `pyproject.toml` and `uv.lock`. Production-only packages live in the
`prod` extra (`uv add --optional prod <package>`).

## Testing

By default the tests run on an in-memory SQLite database, so they need nothing running and
your `db.sqlite3` is never touched. With `DB_ENGINE=postgres` (and the container running)
Django creates and removes a separate `test_<name>` database instead.

```bash
uv run python manage.py test --settings=config.settings.test            # whole suite
uv run python manage.py test apps.accounts --settings=config.settings.test --keepdb   # faster reruns
uv run python manage.py check
uv run python manage.py makemigrations --check --dry-run                # no forgotten migrations
```

Test output is kept quiet through the logging config, not `logging.disable()`, so
`self.assertLogs(...)` works normally in any app's tests.

## Adding an app

1. Create it: `mkdir apps/events && uv run python manage.py startapp events apps/events`
2. Set `name = "apps.events"` in `apps/events/apps.py`.
3. Add `"apps.events"` to `LOCAL_APPS` in `config/settings/base.py`.
4. Include its URLs in `config/urls.py`, above the `core` catch-all.
5. Create and apply migrations: `makemigrations events`, then `migrate`.
6. Add tests for its main behaviour.
7. Run the tests, `check` and `makemigrations --check --dry-run` (see Testing).

Use `settings.AUTH_USER_MODEL` for foreign keys to users, and
`apps.core.models.TimeStampedModel` for timestamps where they are useful. Each app owns its
own domain logic: put code in `core` only when it is genuinely shared and stable.

## Accounts

- `accounts.User` extends `AbstractUser` and logs in with **email** (no username).
  Emails are stored lowercase, unique case-insensitively (enforced by a database
  constraint, not just in `save()`), and matched case-insensitively at login.
  It is thin on purpose; extra personal data goes on `Profile`.
- `accounts.Profile` is one-to-one with the user and is created automatically by a
  `post_save` signal, so every user has one however it was created (admin, shell,
  `createsuperuser`). It holds display name, bio, phone number and avatar.
- URLs: `/accounts/login/`, `/accounts/logout/` (POST), `/accounts/profile/`,
  `/accounts/profile/edit/`, `/accounts/password_change/`.

### Adding a user

In the admin (`/admin/`): **Users → Add user**, enter the email address and a password, and
give the person those credentials. They can change their password themselves at
`/accounts/password_change/` once logged in. Until password reset exists, a user who has
forgotten their password needs an administrator to set a new one in the admin.

## Configuration and logging

Settings are read from environment variables. A `.env` file next to `manage.py` is loaded
automatically (copy `.env.example`); variables already set in the real environment win.

Logging goes to the console (stderr) so systemd/journald or Docker collects it. Set the
level with `DJANGO_LOG_LEVEL` (default `INFO`). In app code use
`logging.getLogger(__name__)`; loggers under `apps.*` are configured automatically.

## Deployment checklist

`config.settings.prod` always uses PostgreSQL (it ignores `DB_ENGINE`) and refuses to start
without `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS` and all of `DB_NAME`, `DB_USER`,
`DB_PASSWORD` and `DB_HOST`, so a missing variable fails at startup rather than pointing
the site at the wrong, possibly empty, database. Run the test suite on PostgreSQL before
the first deploy.

1. **Install:** `uv sync --no-dev --extra prod` (adds gunicorn and WhiteNoise).
2. **Configure:** set the variables from `.env.example` in the real environment (or a `.env`
   with restricted permissions). Run PostgreSQL however you prefer (managed service, or
   `docker-compose.yml` with a strong password); it must be reachable from the app.
3. **Check:** `uv run python manage.py check --deploy --settings=config.settings.prod`
   and read every warning. Only the optional HSTS-preload warning is expected.
4. **Migrate:** `uv run python manage.py migrate --settings=config.settings.prod`
5. **Static files:** `uv run python manage.py collectstatic --noinput --settings=config.settings.prod`
   on every deploy; WhiteNoise serves `staticfiles/`.
6. **Media:** WhiteNoise does *not* serve uploads (avatars). Serve `media/` from your web
   server, or move to object storage later.
7. **HTTPS and proxy:** terminate HTTPS at a reverse proxy. `SECURE_PROXY_SSL_HEADER` makes
   Django trust the `X-Forwarded-Proto` header, so it is only safe when the proxy sets or
   overwrites that header and clients cannot reach gunicorn directly. If gunicorn is exposed
   directly, remove that setting. Keep `DJANGO_HSTS_SECONDS=0` until HTTPS works everywhere
   (including subdomains), then raise it in steps.
8. **Backups:** schedule `pg_dump` for the database and copy `media/`, and test a restore
   once. Nothing else in the deployment holds state.
9. **Run:** `uv run gunicorn config.wsgi` (wsgi/asgi default to the prod settings).

## Working with git

- `main` always works: the tests pass and `makemigrations --check` is clean. Do not commit
  half-finished work to it.
- One branch per app or larger change, named for what it does (`app/finance-tracker`,
  `fix/login-redirect`). Merge into `main` when it works.
- Before merging: run the tests, `uv run python manage.py check` and
  `uv run python manage.py makemigrations --check --dry-run` (see Testing).
- Commit migration files together with the model change that needs them. Never edit or
  delete a migration that has been merged; add a new one instead.
- Commit `pyproject.toml` and `uv.lock` together whenever a dependency changes.
- Never commit `.env`, `db.sqlite3` or `media/`; they are in `.gitignore`. Put new
  settings in `.env.example` (with a harmless placeholder), not in `.env`.
- Keep commit messages short and in the imperative: "Add match model and admin", with a few
  lines of explanation when the reason is not obvious.

## Later

- Ruff (linting and formatting) together with GitHub Actions running tests and checks on each
  pull request. This needs a git repository first.
- Password reset with email, and optionally an invitation or signup flow.
