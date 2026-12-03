# Changelog

## 0.4.0 — 2026-12-03

Release-Commit (für `hermes plugins install --ref`): `9558d8e7af28329cc183d96af31c0f0ea5d7cbd0`

Hardening release. Same architecture, four security/correctness bugs fixed,
zero private core imports, formal test suite.

### Fixed
- **`.env` writes are now fully canonical.** Replaced the custom writer with
  Hermes' `save_env_value` while bound to the *target* profile's scope
  (`set_secret_scope` + `build_profile_secret_scope`, public plugin API).
  Inherits proper quoting (values with quotes/backslashes/newlines used to
  corrupt the file), file locking, fsync, atomic replace, 0600 permission
  preservation (the old writer chmod'd `.env` to 0664 — world-readable), and
  credential normalization.
- **Cross-profile leak closed.** `env_setup_status` now filters every view
  (open requests, late resolutions) to the calling profile. Requests are
  stamped with the owning profile; a new prompt supersedes only the *same*
  profile's previous request.
- **Failed writes are no longer reported as success.** `resolve()` now
  returns `partial` (some fields failed) or `failed` (nothing written) with a
  per-variable `errors` array; the prompt/status tool results tell the agent
  explicitly what to do (and what NOT to do). Required fields are validated
  server-side; empty submissions leave the request open.
- **Race in the wait loop closed.** The prompt handler re-reads the registry
  *after* the poll loop exits, so a resolution landing in the last poll gap
  is reported as resolved instead of a false timeout.
- **Scope refresh after cross-process resolve.** A dashboard resolve happens
  in another process; the prompt handler and `env_setup_status` now pull the
  fresh `.env` into the current turn's scope via the public
  `refresh_installed_secret_scope` — the result reports a `live` /
  `scope_refreshed` flag so the agent knows whether to continue now or ask
  for one more message.

### Changed
- **Request registry moved to `plugin-data`.** Runtime state now lives in
  `<home>/plugin-data/env-setup/requests.json` (0600, flocked, atomic
  writes, cross-process by design) instead of the plugin install dir, which
  `hermes plugins update`/`remove` owns. A legacy registry file is migrated
  automatically on first access.
- **Skill registration without private imports.** The bundled
  `credential-setup-flow` skill now parses its own frontmatter with
  `hermes_yaml` instead of importing `_parse_skill_frontmatter` from core —
  `hermes plugins validate` reports zero private-import warnings.
- **Windows-safe file locking.** `fcntl` guarded with an `msvcrt.locking`
  fallback.
- **Desktop result panel** renders per-field outcomes, partial results and
  error text; `submit` no longer treats a failed resolve as success.

### Added
- **Hermetic test suite** (`tests/test_core.py`, 29 tests, plain
  `unittest`): canonical write properties, profile scoping/isolation,
  partial/failed statuses, required-field validation, registry storage and
  migration, end-to-end tool-handler scenarios with a real secret scope, and
  value-leak checks. No real `.env` or installed plugins are touched.
- **CI** (`.github/workflows/ci.yml`): syntax checks, full suite against a
  pinned Hermes release, `hermes plugins validate`.
- `requires_hermes: ">=0.23.6"` in the manifest.

## 0.3.9 — 2026-11-2x
File-backed request registry (flock + atomic replace) — fixed the badge
showing 0 requests when the dashboard and the agent ran in different
processes.

## 0.3.8
Desktop: `host.state` crash fixed (readonly atoms), chip persistence.

## 0.3.6
Secret-scope binding for writes; profile-bound requests.

## 0.3.4
Requests stamped with the owning profile.

## 0.3.3
`fields` accepted as a JSON-encoded string (weak tool-callers).

## 0.2.0
Minimal credential channel: prompt tool, masked form, direct-to-`.env`.

## 0.1.0
Initial prototype.
