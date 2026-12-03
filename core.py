"""env-setup core: shared request registry, catalog, and .env writer.

Used by BOTH halves of the plugin, which are imported through different
mechanisms (the agent plugin loader imports the package, the dashboard
backend mounts ``dashboard/plugin_api.py`` by file location). To guarantee a
single shared state no matter which import path ran first, the registry
singleton is stashed in ``sys.modules`` under a fixed key.

Security invariant (the whole point of this plugin): values NEVER leave this
module towards the model. Every function that returns request or catalog data
returns field NAMES and set/unset flags only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - native Windows
    fcntl = None
try:  # native Windows
    import msvcrt
except ImportError:
    msvcrt = None


@contextlib.contextmanager
def _file_lock(path: Path):
    """Cross-process exclusive lock guarding one registry write (POSIX + Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - native Windows
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_LOCK"), 1)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - native Windows
                os.lseek(fd, 0, os.SEEK_SET)
                getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_UNLCK"), 1)
        finally:
            os.close(fd)

logger = logging.getLogger("hermes.plugins.env-setup")

PLUGIN_ID = "env-setup"

# ENV var names must look like identifiers: no injection into .env format
# (no "=", no newline, no lowercase, bounded length).
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

MAX_FIELDS = 12
MAX_REQUESTS = 50
MAX_AGE_SECONDS = 24 * 3600
_SINGLETON_KEY = "hermes_env_setup_shared_registry"
LATE_RESOLUTION_WINDOW_S = 15 * 60  # a resolve the agent never saw stays queryable 15 min


# ---------------------------------------------------------------------------
# Environment helpers (reuse Hermes' canonical .env path handling)
# ---------------------------------------------------------------------------

def _save_env_value(name: str, value: str) -> None:
    """Write KEY=VALUE into the active profile's .env (atomic, canonical path)."""
    from hermes_cli.config import save_env_value
    save_env_value(name, value)


def _get_env_value(name: str) -> str | None:
    from hermes_cli.config import get_env_value
    return get_env_value(name)


# YAML for the optional plugin-credential discovery. This must FAIL SOFT:
# tool contexts exist that ship neither hermes_yaml's ruamel nor PyYAML
# (fresh-session one-shots after a PM env switch crashed here with
# ModuleNotFoundError). The core flow (prompt/status/variables) needs no YAML
# at all — only _dynamic_catalog() does, and it degrades to an empty list.
def _yaml_loader():
    for module in ("hermes_yaml", "yaml"):
        try:
            imported = __import__(module)
            return imported.safe_load
        except Exception:
            continue
    return None


_YAML_SAFE_LOAD = _yaml_loader()


def _plugins_root() -> Path:
    return _hermes_home() / "plugins"


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:  # pragma: no cover - defensive
        home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
        return Path(home)


def _profile_name(home: Path) -> str:
    """'athene' for a profile home, 'default' for the launcher/gateway home."""
    home = Path(home)
    parts = home.parts
    if len(parts) >= 2 and parts[-2] == "profiles":
        return parts[-1]
    return "default"


def _turn_profile() -> str:
    """Profile owning the current turn.

    Authoritative first: the secret-scope binding — the multiplexed gateway
    stamps each routed turn with its profile home, and the scope is a
    contextvar, so it reaches the tool handler even when the call went through
    the tool_call wrapper dispatch. Falls back to the hermes home for
    single-profile hosts, CLI one-shots and kernels.
    """
    try:
        from agent.secret_scope import current_secret_scope_home
        scoped = current_secret_scope_home()
        if scoped:
            return _profile_name(Path(scoped))
    except Exception:
        pass
    return _profile_name(_hermes_home())


def _profiles_base(home: Path) -> Path:
    """The root .hermes dir that contains profiles/ (identity-stable across contexts)."""
    home = Path(home)
    parts = home.parts
    if len(parts) >= 2 and parts[-2] == "profiles":
        return home.parent.parent
    return home


_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _valid_profile_name(profile) -> bool:
    return isinstance(profile, str) and bool(_PROFILE_NAME_RE.match(profile))


def _profile_home(profile: str) -> Path:
    """Home directory of *profile* ('default' is the root Hermes home)."""
    base = _profiles_base(_hermes_home())
    if profile == "default":
        return base
    if not _valid_profile_name(profile):
        raise ValueError(f"invalid profile name {profile!r}")
    return base / "profiles" / profile


def refresh_current_scope(profile: str | None = None) -> bool:
    """Pull the freshly written .env into the CURRENT agent scope.

    The dashboard resolves a request in another process, so its write cannot
    update this process's scope mapping. ``refresh_installed_secret_scope``
    rebuilds the installed scope in place (public API) without exposing any
    value to the model. Returns True when the current scope was refreshed.
    """
    profile = profile or _turn_profile()
    try:
        from agent.secret_scope import (
            current_secret_scope, current_secret_scope_home, refresh_installed_secret_scope,
        )
        home = _profile_home(profile)
        stamped = current_secret_scope_home()
        if stamped is not None:
            from hermes_constants import hermes_home_key
            if hermes_home_key(stamped) != hermes_home_key(home):
                return False  # the installed scope belongs to another profile
        if current_secret_scope() is None:
            # Unscoped process (classic CLI, single-profile host): only our own
            # process home can be refreshed without a scope.
            from hermes_constants import get_routing_process_hermes_home, hermes_home_key
            if hermes_home_key(get_routing_process_hermes_home()) != hermes_home_key(home):
                return False
            from hermes_cli.config import reload_env
            reload_env()
            return True
        return refresh_installed_secret_scope(home)
    except Exception:
        logger.exception("env-setup: could not refresh the active profile scope")
        return False


def _broadcast(event: str, payload: dict | None) -> None:
    """Push ``plugin.env-setup.<event>`` to every connected desktop client."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event
        broadcast_plugin_event(PLUGIN_ID, event, payload or {})
    except Exception:
        # Fire-and-forget; headless sessions (CLI, cron) have no transports.
        logger.debug("env-setup: event broadcast '%s' skipped", event, exc_info=True)


# ---------------------------------------------------------------------------
# Field normalization / validation
# ---------------------------------------------------------------------------

def _norm_text(value, cap: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:cap]


def _valid_env_name(name) -> bool:
    return isinstance(name, str) and bool(_ENV_NAME_RE.match(name))


def _normalize_field(raw: dict, existing_names: set) -> tuple[dict | None, str | None]:
    """Normalize one incoming field spec. Returns (field, error)."""
    if not isinstance(raw, dict):
        return None, "each field must be an object"
    name = raw.get("name")
    if not _valid_env_name(name):
        return None, (
            f"invalid field name {name!r}: must match ^[A-Z][A-Z0-9_]{{1,63}}$ "
            "(uppercase ENV_VAR style)")
    if name in existing_names:
        return None, f"duplicate field name {name!r}"
    existing_names.add(name)
    field = {
        "name": name,
        "label": _norm_text(raw.get("label") or name, 60) or name,
        "description": _norm_text(raw.get("description"), 240),
        "example": _norm_text(raw.get("example"), 80),
        "url": _norm_text(raw.get("url"), 200),
        "secret": bool(raw.get("secret", True)),  # default masked: safer
        "required": bool(raw.get("required", False)),
        "set": bool(_get_env_value(name)),
    }
    return field, None


def _catalog_field(spec: dict) -> dict:
    """Field dict from plugin.yaml requires_env declarations, plus live set flag."""
    name = spec.get("name")
    return {
        "name": name,
        "label": _norm_text(spec.get("label") or spec.get("prompt") or name, 60) or name,
        "description": _norm_text(spec.get("description"), 240),
        "example": _norm_text(spec.get("example"), 80),
        "url": _norm_text(spec.get("url"), 200),
        "secret": bool(spec.get("secret", spec.get("password", True))),
        "required": bool(spec.get("required", True)),
        "set": bool(_get_env_value(name)),
    }


# ---------------------------------------------------------------------------
# Value writing (shared by request-resolve and the direct /configure flow)
# ---------------------------------------------------------------------------

def write_values(values: dict, profile: str | None = None) -> dict:
    """Write KEY=VALUE pairs to the .env of the owning profile.

    All writes go through Hermes' canonical ``save_env_value`` while bound to
    the target profile's scope. That gives us the same validation, quoting,
    locking, 0600 permissions and cache handling as core — and, for a routed
    profile, publishes the new value only into that profile's scope, never into
    the gateway's shared ``os.environ``.
    Returns {configured, skipped, errors}.
    """
    configured: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    profile = profile or "default"

    items: list[tuple[str, str]] = []
    for name, value in values.items():
        if not _valid_env_name(name):
            errors.append(f"{name}: invalid ENV name")
            continue
        if value is None:
            value = ""
        elif not isinstance(value, str):
            value = str(value)
        if not value.strip():
            skipped.append(name)
            continue
        items.append((name, value))

    if not items:
        return {"configured": configured, "skipped": skipped, "errors": errors}

    try:
        from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
        from hermes_cli.config import require_env_writable, save_env_value
        home = _profile_home(profile)
        # Never silently CREATE a named profile home: binding a scope would
        # materialize the directory, defeating Hermes' typo guard. A profile
        # must exist before credentials can be written into it.
        if profile != "default" and not home.is_dir():
            raise FileNotFoundError(
                f"named profile home does not exist: {home} — create the profile first")
        # Write under a scope bound to the TARGET profile (public API): the
        # canonical writer then publishes into that profile's scope only — a
        # routed profile's credentials never reach this process's os.environ.
        token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        try:
            for name, value in items:
                try:
                    # save_env_value refuses managed-scope writes by returning;
                    # require_env_writable turns that refusal into an error we
                    # can report instead of a false "configured".
                    require_env_writable(name, "set")
                    save_env_value(name, value, env_path=home / ".env")
                    configured.append(name)
                except Exception as exc:
                    logger.exception("env-setup: failed writing %s", name)
                    errors.append(f"{name}: {exc}")
        finally:
            reset_secret_scope(token)
    except Exception as exc:
        logger.exception("env-setup: could not bind profile %s for .env write", profile)
        for name, _value in items:
            if name not in configured and not any(e.startswith(f"{name}:") for e in errors):
                errors.append(f"{name}: {exc}")
    return {"configured": configured, "skipped": skipped, "errors": errors}


# ---------------------------------------------------------------------------
# Request registry (process-global singleton)
# ---------------------------------------------------------------------------

class _Request:
    __slots__ = ("id", "title", "reason", "fields", "status", "created",
                 "resolved_at", "configured", "skipped", "consumed", "waiter",
                 "profile")

    def __init__(self, title: str, reason: str, fields: list[dict],
                 profile: str = "default"):
        self.id = uuid.uuid4().hex[:12]
        self.title = title
        self.reason = reason
        self.fields = fields  # list of normalized field dicts (no values!)
        self.status = "open"  # open | resolved | partial | failed | cancelled | superseded
        self.created = time.time()
        self.resolved_at: float | None = None
        self.configured: list[str] = []
        self.skipped: list[str] = []
        self.consumed = False
        self.waiter = threading.Event()
        self.profile = profile or "default"

    def public(self) -> dict:
        """Serializable projection — field metadata only, never values."""
        return {
            "id": self.id,
            "title": self.title,
            "reason": self.reason,
            "fields": self.fields,
            "status": self.status,
            "created": self.created,
            "resolved_at": self.resolved_at,
            "configured": list(self.configured),
            "skipped": list(self.skipped),
            "consumed": self.consumed,
            "profile": self.profile,
            "errors": [],
        }


def _registry_path() -> Path:
    """Shared request store outside the plugin install tree.

    ``hermes plugins update``/``remove`` owns ``plugins/<id>/`` — runtime state
    must not live there. The store stays in the ROOT home's ``plugin-data`` so
    the dashboard process, agent gateway and kernels all see the same file;
    per-request profile stamps keep the logical views separated.
    """
    return _profiles_base(_hermes_home()) / "plugin-data" / PLUGIN_ID / "requests.json"


def _legacy_registry_path() -> Path:
    return _profiles_base(_hermes_home()) / "plugins" / PLUGIN_ID / ".requests.json"


class _Registry:
    """File-backed request store — one JSON document, flocked for writers.

    Cross-process by design: dashboard REST handlers and gateway agent tools
    hit the same file, so a request created by an agent turn is immediately
    visible to the desktop form (and vice versa). Waiters poll (the prompt
    handler already polls at 1.5s), so no cross-process events are needed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()   # intra-process write serialization

    # -- file layer -----------------------------------------------------------

    def _load(self) -> dict[str, dict]:
        path = _registry_path()
        self._migrate_legacy(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("env-setup: registry file unreadable — resetting")
        return {}

    def _migrate_legacy(self, path: Path) -> None:
        """One-shot move out of the pre-0.4 plugin install directory."""
        legacy = _legacy_registry_path()
        if path.exists() or not legacy.exists():
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(legacy, path)
            os.chmod(path, 0o600)  # the legacy file predates the 0600 rule
            logger.info("env-setup: migrated request registry to %s", path)
        except OSError:
            logger.exception("env-setup: could not migrate legacy request registry")

    def _save(self, requests: dict[str, dict]) -> None:
        path = _registry_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".requests-", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(requests, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # -- internal maintenance ------------------------------------------------

    def _prune(self, requests: dict[str, dict]) -> None:
        now = time.time()
        for rid, r in list(requests.items()):
            if now - (r.get("resolved_at") or r.get("created", now)) > MAX_AGE_SECONDS:
                del requests[rid]
        if len(requests) > MAX_REQUESTS:
            ordered = sorted(requests.values(), key=lambda r: r.get("created", 0))
            for r in ordered[: len(requests) - MAX_REQUESTS]:
                del requests[r["id"]]

    # -- create ---------------------------------------------------------------

    def create(self, fields: list[dict], title: str, reason: str,
               profile: str | None = None) -> dict:
        """Validate and register a new request. Returns the public dict or {'error': ...}."""
        if not isinstance(fields, list) or not fields:
            return {"error": "fields must be a non-empty list"}
        if len(fields) > MAX_FIELDS:
            return {"error": f"too many fields: {len(fields)} (max {MAX_FIELDS})"}
        seen: set = set()
        normalized: list[dict] = []
        for raw in fields:
            field, err = _normalize_field(raw, seen)
            if err:
                return {"error": err}
            normalized.append(field)
        req = _Request(
            _norm_text(title, 80) or "Zugänge einrichten",
            _norm_text(reason, 300),
            normalized,
            profile=profile or _turn_profile())
        with self._lock, _file_lock(_registry_path()):
            requests = self._load()
            self._prune(requests)
            # One open dialog per profile. Another profile's request must never
            # be superseded — the desktop can show both, and each resolves into
            # its own profile's .env.
            for other in requests.values():
                if (other.get("status") == "open"
                        and (other.get("profile") or "default") == req.profile):
                    other["status"] = "superseded"
            requests[req.id] = req.public()
            self._save(requests)
        _broadcast("request.created", {"request": req.public()})
        return {"request": req.public()}

    # -- resolve / cancel -----------------------------------------------------

    def resolve(self, rid: str, values: dict, skipped: list | None = None) -> dict:
        with self._lock, _file_lock(_registry_path()):
            requests = self._load()
            req = requests.get(rid)
            if req is None or req.get("status") != "open":
                return {"error": f"no open request {rid!r}"}
            if not isinstance(values, dict):
                return {"error": "values must be an object"}
            fields = {f["name"]: f for f in req.get("fields", [])}
            for key in values:
                if key not in fields:
                    return {"error": f"field {key!r} was not part of request {rid!r}"}
            missing = [
                name for name, field in fields.items()
                if field.get("required") and not field.get("set")
                and not str(values.get(name, "")).strip()
            ]
            if missing:
                return {"error": f"missing required field(s): {', '.join(missing)}"}
            written = write_values(values, profile=req.get("profile"))
            req["configured"] = written["configured"]
            req["skipped"] = written["skipped"]
            for name in (skipped or []):
                if name in fields and name not in req["configured"] and name not in req["skipped"]:
                    req["skipped"].append(name)
            req["errors"] = written["errors"]
            if written["errors"]:
                req["status"] = "partial" if written["configured"] else "failed"
            else:
                req["status"] = "resolved"
            req["resolved_at"] = time.time()
            self._save(requests)
        _broadcast("request.resolved", {
            "id": rid, "status": req["status"],
            "configured": req["configured"], "skipped": req["skipped"],
            "errors": req["errors"],
        })
        out = {
            "status": req["status"],
            "configured": req["configured"],
            "skipped": req["skipped"],
        }
        if written["errors"]:
            out["errors"] = written["errors"]
        return out

    def cancel(self, rid: str) -> dict:
        with self._lock, _file_lock(_registry_path()):
            requests = self._load()
            req = requests.get(rid)
            if req is None or req.get("status") != "open":
                return {"error": f"no open request {rid!r}"}
            req["status"] = "cancelled"
            req["resolved_at"] = time.time()
            self._save(requests)
        _broadcast("request.cancelled", {"id": rid})
        return {"cancelled": rid}

    # -- queries ----------------------------------------------------------------

    def get(self, rid: str) -> dict | None:
        with self._lock:
            return self._load().get(rid)

    def snapshot(self, include_resolved: bool = True,
                 profile: str | None = None) -> list[dict]:
        with self._lock, _file_lock(_registry_path()):
            requests = self._load()
            self._prune(requests)
            self._save(requests)
            out = []
            for req in sorted(requests.values(), key=lambda r: r.get("created", 0)):
                if profile and (req.get("profile") or "default") != profile:
                    continue  # profile-scoped view: other profiles stay invisible
                if req.get("status") == "open" or (include_resolved and not req.get("consumed")):
                    out.append(req)
            return out

    def mark_consumed(self, rid: str) -> None:
        with self._lock, _file_lock(_registry_path()):
            requests = self._load()
            req = requests.get(rid)
            if req is not None:
                req["consumed"] = True
                self._save(requests)


def get_registry() -> _Registry:
    """Process-global singleton shared across both import paths."""
    reg = sys.modules.get(_SINGLETON_KEY)
    if reg is None:
        reg = _Registry()
        sys.modules[_SINGLETON_KEY] = reg
    return reg


# ---------------------------------------------------------------------------
# Catalog: credentials declared by installed plugins (dynamic only)
# ---------------------------------------------------------------------------
# No hardcoded provider list by design — the plugin is a minimal on-demand
# channel, not a catalog. Anything that needs credentials declares them in its
# plugin.yaml (requires_env / optional_env) and shows up here automatically.

def catalog() -> dict:
    """Plugin-declared credentials with live set/unset flags. NEVER values."""
    return {"integrations": _dynamic_catalog()}


def check_variables(names) -> dict | str:
    """Check specific ENV variable names for set/unset — values never returned."""
    if not isinstance(names, list) or not names:
        return "variables must be a non-empty list of ENV names"
    if len(names) > 24:
        return "too many variables (max 24)"
    out = []
    for name in names:
        if not _valid_env_name(name):
            return f"invalid variable name {name!r}"
        out.append({"name": name, "set": bool(_get_env_value(name))})
    return {"variables": out}


def _dynamic_catalog() -> list[dict]:
    """requires_env / optional_env declared by installed plugins -> integrations."""
    out: list[dict] = []
    if _YAML_SAFE_LOAD is None:
        logger.warning("env-setup: no YAML parser available (neither hermes_yaml "
                       "nor PyYAML) — plugin-credential discovery disabled, "
                       "core flow unaffected")
        return out
    root = _plugins_root()
    if not root.is_dir():
        return out

    def _specs(raw: list) -> list[dict]:
        specs = []
        for entry in raw or []:
            if isinstance(entry, str):
                specs.append({"name": entry})
            elif isinstance(entry, dict) and entry.get("name"):
                specs.append(entry)
        return specs

    for plugin_dir in sorted(root.iterdir()):
        manifest = plugin_dir / "plugin.yaml"
        if not manifest.is_file() or plugin_dir.name == PLUGIN_ID:
            continue
        try:
            data = _YAML_SAFE_LOAD(manifest.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        required = _specs(data.get("requires_env"))
        optional = _specs(data.get("optional_env"))
        if not required and not optional:
            continue
        fields = [_catalog_field(s) for s in required + optional]
        if not fields:
            continue
        out.append({
            "id": f"plugin:{plugin_dir.name}",
            "label": data.get("label") or plugin_dir.name,
            "description": f"Zugänge für das installierte Plugin „{plugin_dir.name}“.",
            "source": "plugin",
            "plugin": plugin_dir.name,
            "fields": fields,
        })
    return out


def status_snapshot(profile: str | None = None) -> dict:
    """Status for one profile's agent view (None = the desktop's all-profile view)."""
    reg = get_registry()
    now = time.time()
    requests = reg.snapshot(profile=profile)
    late = [r for r in requests
            if r.get("status") in ("resolved", "partial", "failed")
            and not r.get("consumed") and r.get("resolved_at")
            and now - r["resolved_at"] <= LATE_RESOLUTION_WINDOW_S]
    return {
        "integrations": catalog()["integrations"],
        "open_requests": [r for r in requests if r.get("status") == "open"],
        "recently_resolved": late,
    }