# Work Another Day

**Stage: beta.** People use it, so every migration has to carry their data, and breaking changes need care.

**Version.** Releases are numbered by the git tags alone. The `0.1.0` in `pyproject.toml` and `wad.VERSION` is fixed and
says nothing about the release or the stage.

**Docs.** The code, its comments and the user guide say how the application works. `docs/` holds only what they can't:
how to run, configure and extend it, how screens look, and what it doesn't do. Put a reason or a legal source in a
comment beside the code it explains. The README stays short.

**Screens.** `docs/design.md` has the rules for building one. Every component is drawn at `/design/` in development.

**UI text.** Say it in as few words as possible: labels, hints, notices and emails carry only what the user needs to act,
not the reasoning behind it, and nothing about how the site works behind the scenes (mail servers, storage). Use the
plain, conventional wording ("Enable invoicing"), not phrasing of your own ("Invoiced here").

**Characters.** Plain ASCII in code, comments and docs: no em dashes, ellipsis characters or smart quotes. Polish words
keep their letters.

**Checks.** `make setup` once per machine, then before a pull request:

```bash
make format  # ruff check --fix-only, ruff format
make lint    # ruff, ty, actionlint and zizmor, changing nothing, as CI runs them
make test    # everything but the tests that reach the internet, as CI runs it
```

While working, run only the tests of what you change: `make static` once, then
`uv run pytest wad/tests/test_<area>.py`. After a change to the classes in a template, a script or
`assets/`, run `make css` and commit `static/css/output.css`.
