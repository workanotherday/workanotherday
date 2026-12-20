.DEFAULT_GOAL := help
.PHONY: help setup run run-app run-demo demo-serve watch-css seed clean makemigrations migrate format lint css static \
	test test-live test-browser build screenshots check-schemas

# A database whose seed fails is deleted, so that the next run seeds it again rather than serving half of it.
.DELETE_ON_ERROR:

MAKEFLAGS += --no-print-directory

# In development, unless the shell says otherwise: without it the settings are a deployment's, which needs secrets.
export WAD_DEBUG ?= 1
# The development server's warning that it is not for production, which every start prints.
export DJANGO_RUNSERVER_HIDE_WARNING := true

APP_PORT := 7271
DEMO_PORT := 7272
# At 127.0.0.1, as the application is at localhost: a browser keeps cookies by host name, not port, so at the same one
# each would log the other out.
DEMO_URL := http://127.0.0.1:$(DEMO_PORT)

MANAGE := uv run manage.py
APP := WAD_LOCAL_PORT=$(APP_PORT) $(MANAGE)
# Sign-up open to anyone and a daily email limit, as a site for other people has them.
SITE_ENV := WAD_DEMO_URL=$(DEMO_URL) WAD_OPEN_SIGNUP=1 WAD_EMAILS_PER_DAY=10
# The demo as it is deployed, without WAD_DEBUG, whatever the shell exports. Its static files have a folder of their
# own, as the tests read staticfiles/ while the demo may be collecting.
DEMO := WAD_DEBUG=0 WAD_LOCAL=1 WAD_DEMO=1 WAD_SECRET_KEY=local-demo-not-secret \
	WAD_TWO_FACTOR_KEY=bG9jYWwtZGVtby1ub3Qtc2VjcmV0LTJmYS1rZXktMzI= \
	WAD_ALLOWED_HOSTS=127.0.0.1 WAD_DB_PATH=demo-data/db.sqlite3 WAD_STATIC_ROOT=demo-data/static \
	WAD_ADDONS= WAD_CANONICAL_HOST= WAD_FAKE_TODAY= WAD_LOCAL_PORT=$(DEMO_PORT) WAD_KSEF_ENVIRONMENT=TEST \
	WAD_JPK_GATEWAY_ENVIRONMENT=TEST WAD_EDEKLARACJE_ENVIRONMENT=TEST $(SITE_ENV) $(MANAGE)

TAILWIND := tailwindcss -i assets/tailwind.css -o static/css/output.css --minify

# The targets with a comment after ##, under the headings after ##@.
help:
	@awk 'BEGIN {FS = ":.*## "; print "Usage: make <target>"} /^##@ / {printf "\n%s\n", substr($$0, 5)} \
		/^[a-z-]+:.*## / {printf "  %-16s%s\n", $$1, $$2}' $(MAKEFILE_LIST)

##@ Run

setup: ## Install the dependencies, Chromium for the browser tests and the commit hooks
	uv sync --locked
	uv run playwright install chromium
	uv run prek install

# With no limit on the jobs (-j), as none of them ends. Silent (-s), so that only what they print shows.
run: ## Serve the application and the demo, reloading on changes
	@$(MAKE) -s -j run-app run-demo watch-css

run-app: db.sqlite3 ## Serve the application alone
	$(APP) migrate --verbosity 0
	$(SITE_ENV) $(APP) runserver 127.0.0.1:$(APP_PORT)

# Without WAD_DEBUG the static files are collected, so watchexec collects them again and restarts the server.
run-demo: demo-data/db.sqlite3 ## Serve the demo alone
	$(DEMO) migrate --verbosity 0
	$(DEMO) fetch_demo_rates
	watchexec --quiet --restart --watch wad --watch static --watch config --watch manage.py --watch uv.lock \
		--ignore 'wad/tests/**' -- $(MAKE) demo-serve

# --noreload, as Django's reloader can hang on the two SIGTERMs of a restart, watchexec's and the one uv passes on.
demo-serve:
	$(DEMO) collectstatic --noinput --verbosity 0
	$(DEMO) runserver --noreload 127.0.0.1:$(DEMO_PORT)

# --watch=always, as `make run` gives its jobs no input and the watcher otherwise ends with it. It rebuilds on every
# write to the project's root, the database's included, so the lines each rebuild prints are left out.
watch-css:
	$(TAILWIND) --watch=always 2>&1 | grep --line-buffered -v -E '^(Done in |.*tailwindcss v[0-9]|$$)'

# SQLite's log and shared memory, left by a run cut short, would be read into the new database.
db.sqlite3:
	rm -f db.sqlite3-wal db.sqlite3-shm
	$(APP) migrate --verbosity 0
	$(APP) seed_dev

demo-data/db.sqlite3:
	rm -rf demo-data
	mkdir demo-data
	$(DEMO) migrate --verbosity 0
	$(DEMO) fetch_demo_rates
	$(DEMO) seed_demo

seed: ## Seed the application's database again
	$(APP) seed_dev

clean: ## Delete both databases and everything else a run makes
	rm -rf db.sqlite3 db.sqlite3-wal db.sqlite3-shm fake-submissions demo-data staticfiles

##@ Develop

makemigrations: ## Write the migrations for changed models
	$(MANAGE) makemigrations

migrate: ## Migrate the application's database, as run does
	$(MANAGE) migrate

css: ## Build the stylesheet, after a change to the classes in use
	$(TAILWIND)

# The fixes first, as they can leave code to format.
format: ## Fix and format the code
	uv run ruff check --fix-only .
	uv run ruff format .

# A lock file behind pyproject.toml is reported rather than written. zizmor offline, so that it needs no token and
# GitHub's API can't fail it.
lint: export UV_LOCKED := 1
lint: ## Check the formatting, the code, the types and the workflows, changing nothing
	uv run ruff format --check .
	uv run ruff check .
	uv run ty check
	uv run --group workflows actionlint
	uv run --group workflows zizmor --offline .

##@ Test

# The application's tests run without an add-on, and so on static files collected without one.
test test-live test-browser: export WAD_ADDONS :=

# The browser tests in a pytest of their own, as Playwright leaves its event loop marked as running, which fails the
# async tests after them.
test: test-browser ## Run the tests, except those that need the internet
	uv run pytest -n auto -m "not live and not browser"

# Short tracebacks: a long one prints the arguments of the function that failed, which for KSeF include the token the
# test made.
test-live: static ## Run the tests that reach real servers
	uv run pytest -m live --tb=short

# In one process, as they are few and every worker would start a browser.
test-browser: static ## Run the tests of the scripts, in Chromium
	uv run pytest -m browser

# The templates find the static files through the manifest of their hashed names, as in production. Collected afresh, as
# a file collected for other add-ons would be kept in place of an older one. With the tests' settings, whatever the
# shell exports but WAD_ADDONS.
static:
	rm -rf staticfiles
	$(MANAGE) collectstatic --noinput --settings wad.tests.settings

##@ Other

build: ## Build the Docker image
	docker build --tag ghcr.io/workanotherday/workanotherday .

screenshots: ## Retake the guide's pictures (needs agent-browser)
	uv run scripts/screenshots.py

# The Ministry of Finance's hosts drop every connection from outside Poland, so CI does not run it.
check-schemas: ## Compare the stored schemas with the published ones (from Poland only)
	$(MANAGE) check_schemas
