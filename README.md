# env-setup — Setup Assistant for Hermes

Guided credential setup: the agent asks for environment variables **by name
only**; the user fills a **masked desktop form**; values are written
**directly to the profile's `.env`** via Hermes' canonical writer — they never
enter the chat, the tool results, or the model context.

```
User:  "Richte mir die Mailanbindung ein"
Agent: calls env_setup_prompt(fields=[{name: EMAIL_IMAP_HOST, ...}, ...])
  → masked form opens in the desktop app
  → user types the values into the form
  → values go straight to the owning profile's .env (0600, flock, atomic)
Agent: sees ONLY {"status": "resolved", "configured": [...names...], "live": true}
```

## Why

"Normies" cannot edit `.env` files — but they also should never paste
secrets into a chat with an LLM. This plugin removes both problems, and it is
**profile-safe**: requests, resolution and status are scoped to the profile
that owns them, so one tenant's agent never sees another's setup state.

## Components

| File | Runs in | Role |
|---|---|---|
| `plugin.yaml` | — | manifest, declares `provides_tools`, `requires_hermes` |
| `__init__.py` | gateway | plugin entry point `register(ctx)`, bundles the skill |
| `tools.py` | gateway/agent | `env_setup_prompt`, `env_setup_status` tools |
| `core.py` | gateway | file-backed request registry (cross-process), plugin-credential discovery, canonical `.env` writer |
| `skills/credential-setup-flow/` | agent | bundled skill (registered via `ctx.register_skill`) — the ask-flow behaviour ships with the plugin |
| `dashboard/manifest.json` | — | backend mount declaration |
| `dashboard/plugin_api.py` | gateway | REST routes under `/api/plugins/env-setup/` (requests flow only) |
| `desktop/plugin.js` | desktop app | Setups page (`/setup`), statusbar chip, masked forms |
| `tests/test_core.py` | CI / dev | hermetic unittest suite (29 tests, no real `.env` touched) |

**No provider catalog by design.** The plugin is a minimal on-demand
credential channel. Credentials for specific services are declared where
they belong — in each plugin's `plugin.yaml` (`requires_env` /
`optional_env`) — and show up in `env_setup_status` automatically.
Product-specific integration presets (QoL for your customers) belong in
YOUR plugin, which just declares its variables and optionally its own forms.

## Security invariants

1. **Values never travel towards the model.** `env_setup_prompt` returns only
   `configured`/`skipped` variable *names*. `catalog()`, `status()` and all
   REST routes return names + set/unset flags only.
2. **ENV names are strictly validated**: `^[A-Z][A-Z0-9_]{1,63}$` — no `.env`
   format injection (no `=`, no newlines). Profile names are validated too.
3. **Secret fields default to masked** (`secret: true` unless explicitly
   opted out).
4. **One open request per profile** — a new prompt supersedes the profile's
   previous one, but never another profile's request.
5. Empty form fields never overwrite existing `.env` values (empty → skip).
6. **Writes go through Hermes' canonical `save_env_value`** while bound to
   the *target* profile's scope: proper quoting, file locking, fsync, atomic
   replace, 0600 permissions — and routed-profile values are published into
   that profile's scope only, never into the gateway's `os.environ`.
7. **Profile isolation end to end.** Requests are stamped with the owning
   profile; `env_setup_status` filters to the calling profile; a resolver in
   the dashboard writes into the request's profile, whichever process it runs
   in. The desktop keeps an all-profile view; agents never do.
8. **Failures are statuses, not surprises.** A resolve that could not write
   reports `partial` (some fields failed) or `failed` (none written) with a
   per-variable `errors` array — the agent is told explicitly NOT to continue
   as if it succeeded.
9. **Runtime state lives outside the install tree.** The request registry is
   a 0600 JSON file under `<home>/plugin-data/env-setup/` — `hermes plugins
   update`/`remove` cannot delete it, and a legacy registry is migrated
   automatically on first access.

## Agent tool contract

- `env_setup_prompt(fields, title, reason, timeout_seconds)` — opens the
  form, waits (default 150 s). `fields` may be a JSON array or the same array
  as a JSON-encoded string (weak tool-callers). On `resolved`/`partial` the
  result carries a `live` flag: the dashboard resolved the request in
  *another process*, and on `live: true` the tool already pulled the fresh
  `.env` into this turn's scope — the setup continues immediately. On
  `live: false` the values are on disk but not in this turn's scope; the
  agent tells the user to send one more message. On timeout the request
  stays open in the desktop app; the agent picks up a late completion via
  `env_setup_status` (which also refreshes the scope).
- `env_setup_status(variables?)` — set/unset flags, never values, scoped to
  THIS profile. Pass `variables: ["OPENAI_API_KEY", ...]` to check specific
  names; omit it to list missing credentials declared by installed plugins
  plus any late resolutions (with `status`, `errors`, and a `scope_refreshed`
  flag). Late completions are shown once, then marked consumed.

## Install (one click)

```
hermes://plugin/install?repo=delta-one-net/hermes-env-setup&enable=1
```

The desktop app shows a confirmation dialog and picks the components:
- **Desktop half** — clone on the machine where the Hermes desktop app runs
- **Agent half** — for the gateway host (`hermes plugins enable env-setup` there; backend mounts on gateway restart)

> Fleet note: the desktop half is a **per-device** install — `plugin.js` only
> loads from the machine running the desktop app. Server-side bootstrap
> (initContainer, Helm) provisions the agent half only; every client device
> needs the one-click link once. See
> `docs/fleet-plugin-bootstrap-anforderung.md`.

Manual install on the gateway host:

```bash
git clone https://github.com/delta-one-net/hermes-env-setup ~/.hermes/plugins/env-setup
hermes plugins enable env-setup
```

For just the desktop UI on a remote-desktop setup, copy `desktop/plugin.js`
to `~/.hermes/desktop-plugins/env-setup/plugin.js` on the desktop machine.

## Install (dev)

```bash
ln -s ~/src/hermes-env-setup ~/.hermes/plugins/env-setup
hermes plugins enable env-setup
# Desktop app: Capabilities → Plugins → enable "Setup Assistant"
# (unified desktop halves ship opt-in; Rescan syncs the copy)
```

Restart the gateway (or start a new session) so the tools register — plugin
code is imported once per gateway start.

## Dynamic catalog

`catalog()` is purely dynamic: it reads the `requires_env` / `optional_env`
declarations of every installed plugin's `plugin.yaml`. Plugins that declare
credentials appear on the Setups page automatically — there is no static
preset list to maintain.

## Tests & validation

```bash
# Hermetic unit tests (needs the hermes-agent runtime on sys.path;
# the PM venv interpreter of a running gateway has it)
python3 -m unittest discover -s tests -v

# Manifest + security scan + capability probe
hermes plugins validate .
hermes plugins doctor .
```

CI (GitHub Actions) runs syntax checks, the full test suite against a pinned
Hermes release, and `hermes plugins validate` on every push/PR — see
`.github/workflows/ci.yml`.

## License

MIT
