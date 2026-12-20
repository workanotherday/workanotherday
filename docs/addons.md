# Add-ons

An add-on is a Django app beside `wad` that an instance switches on with `WAD_ADDONS`. It imports `wad`. `wad` never
imports or names an add-on, and one add-on never names another. Where an add-on adds something, `wad` calls a hook: the
methods and attributes of `addons.Addon` in `wad/addons.py`, each documented there. They are not a stable interface.

To write one:

- `apps.py` has a subclass of `Addon` with `default = True`. Import modules inside the hooks: the config loads before the
  models.
- Read its settings from the environment where they are used, not in `config/settings.py`. Their names start with `WAD_`.
- Its `README.md` lists its settings, how to run its tests and how to switch it off.
- If its templates use Tailwind classes the application's don't, give it an `assets/tailwind.css` naming its templates.
  Build one stylesheet from `assets/tailwind.css` and those of the add-ons into `static/css/output.css` of one add-on,
  which is served in place of the application's. Its other static files go in `static/<add-on>/`.
- Where a press redraws part of its page and can take a line off the bell, mark an element that stays on the page and
  holds that part `data-changes-notifications`.
- Its page of components is under `/design/`, served only in development.

The image holds the application alone. Build one with add-ons on top of it: copy each folder to `/app` and install what
they need.

Each suite runs in a pytest of its own, as the add-ons are fixed once Django has started:

```bash
WAD_ADDONS=<add-on> make static
WAD_ADDONS=<add-on> uv run pytest -m "not browser" <add-on>/tests
WAD_ADDONS=<add-on> uv run pytest -m browser <add-on>/tests
```

An add-on's suite also runs the application's tests that walk every page and record, such as `test_isolation.py` and
`test_export.py`, with its own pages and records added to their lists. With several add-ons, run those once more with all
of them on.

Switching an add-on off leaves its tables. Empty them first: a row there that names a seller or an account makes deleting
that record fail without the add-on.
