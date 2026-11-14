# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [1.0.0] - 2026-11-13

### Added

- Five skills: `migguard-lint`, `migguard-plan`, `migguard-schema`, `migguard-diff` and
  `migguard-rollback`.
- Two read-only agents: `lock-risk-reviewer` and `rollback-planner`.
- Helper scripts (standard library only): `sql_lint.py` (24 rules for PostgreSQL and MySQL, table-size
  hints, `migguard-ignore` comments), `ddl_schema.py` (DDL replay into a JSON snapshot, Mermaid
  `erDiagram` and markdown, with a "not understood" section) and `schema_diff.py` (change
  classification and `--grep-usage`).
- A fictional orders and customers migration set with generated outputs under `examples/output/`,
  checked byte-for-byte by the test suite, and README excerpts checked against those outputs.
- CI on Linux, Windows and macOS with Python 3.9, 3.12 and 3.13.
