# Contributing

Thanks for helping. This pack is small on purpose, so a few rules keep it that way.

## Ground rules

- Helper scripts use the Python standard library only, run on Python 3.9+, make no network calls and
  never connect to a database. They produce the same bytes for the same input.
- Every script change comes with a test in `tests/`. Run the suite from the repo root:

  ```
  python -m unittest discover -s tests -v
  ```

- If your change alters what the demo produces, regenerate the committed outputs and include them in
  the same pull request:

  ```
  python examples/regenerate.py
  python examples/regenerate.py --check
  ```

- Write files with LF line endings (`.gitattributes` enforces this in git).
- Skills keep the frontmatter format checked by `tests/test_repo.py`: `name` equals the folder name,
  the description says what it does and lists trigger phrases, and the body has a "What NOT to do"
  section.

## Fixtures

Test data and examples must be fictional: made-up table names, no real schemas, no real row data, no
connection strings. Never commit a dump or migration from a system you do not own.

## Adding or changing a lint rule

- Give the rule the next free id (`MG025`, ...). Never renumber or reuse an id; people suppress rules
  by id.
- A rule needs a severity, a plain-language `why`, a `safe` alternative, and the dialects it applies to.
  Rules whose cost grows with table size set `scales=True`.
- Add a test that triggers it, a test for the nearby safe form that must stay quiet, and an entry in
  `CatalogTests.TRIGGERS`.
- Prefer a false negative to a noisy false positive. If a pattern needs data the linter does not have
  (column contents, table size), say so in the rule's `why` instead of guessing.
- The tokenizer in `sql_lint.py` and `ddl_schema.py` is duplicated on purpose so each skill folder is
  self-contained. Change both and keep `ParityWithLintTests` green.

## Schema replay

`ddl_schema.py` must list what it does not understand rather than guess. A new statement form goes
either into the model (with tests) or into the "not understood" report, never silently skipped.

## Conduct

Be kind and specific. This project follows the spirit of the
[Contributor Covenant](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).

## Releasing

Bump `version` in `.claude-plugin/plugin.json` and add a matching `## [x.y.z] - YYYY-MM-DD` section to
`CHANGELOG.md`; the test suite checks that they agree.
