"""Hermetic unit tests for the env-setup plugin.

No real ``.env`` is touched, no installed plugin is assumed: every test runs
against a temporary Hermes home (``core._hermes_home`` patched) with its own
profile directories. Requires the hermes-agent runtime on sys.path — that is
the same interpreter a gateway session uses.

Run:

    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
PKG = "env_setup_under_test"


def _load_package() -> types.ModuleType:
    if PKG in sys.modules:
        return sys.modules[PKG]  # type: ignore[return-value]
    spec = importlib.util.spec_from_file_location(
        PKG, REPO / "__init__.py", submodule_search_locations=[str(REPO)])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[PKG] = module
    spec.loader.exec_module(module)
    return module


_pkg = _load_package()
core = importlib.import_module(f"{PKG}.core")
tools = importlib.import_module(f"{PKG}.tools")


class TempHomeTestCase(unittest.TestCase):
    """Every test gets its own Hermes root with two existing profiles."""

    def setUp(self) -> None:
        # broadcast_plugin_event() logs a loud (expected) traceback when no
        # gateway runs in this process — silence ERROR-level noise for tests.
        logging.disable(logging.ERROR)
        self.addCleanup(logging.disable, logging.NOTSET)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for profile in ("athene", "daedalus"):
            (self.root / "profiles" / profile).mkdir(parents=True)
        # The registry singleton is process-global and stateless (file-backed),
        # but its file path is resolved per call — drop it so each test starts
        # against THIS temp home with a fresh migration state.
        sys.modules.pop(core._SINGLETON_KEY, None)
        self.addCleanup(sys.modules.pop, core._SINGLETON_KEY, None)
        patcher = mock.patch.object(core, "_hermes_home", lambda: self.root)
        patcher.start()
        self.addCleanup(patcher.stop)


class EnvValidationTests(TempHomeTestCase):
    def test_rejects_injection_and_duplicates(self):
        reg = core.get_registry()
        for bad in ("bad-name", "X=Y\nEVIL=1", "lower_case", "", "A" * 70, "A B"):
            self.assertIn("error", reg.create([{"name": bad}], "t", ""))
        self.assertIn("error", reg.create([], "t", ""))
        self.assertIn("error", reg.create(
            [{"name": "OK_NAME"}, {"name": "OK_NAME"}], "t", ""))

    def test_field_defaults_are_masked_and_unresolved(self):
        reg = core.get_registry()
        out = reg.create([{"name": "SOME_KEY"}], "t", "")
        field = out["request"]["fields"][0]
        self.assertTrue(field["secret"])   # masked by default
        self.assertFalse(field["required"])
        self.assertFalse(field["set"])
        self.assertNotIn("value", field)  # never a value


class CanonicalWriteTests(TempHomeTestCase):
    def test_profile_write_is_canonical_quoted_and_private(self):
        home = self.root / "profiles" / "athene"
        (home / ".env").write_text("EXISTING=old\n", encoding="utf-8")
        os.chmod(home / ".env", 0o600)
        os.environ.pop("ENV_SETUP_TEST_WRITE", None)
        self.addCleanup(os.environ.pop, "ENV_SETUP_TEST_WRITE", None)

        out = core.write_values(
            {"ENV_SETUP_TEST_WRITE": 'päss word "quoted" \\ x'}, profile="athene")
        self.assertEqual(out["configured"], ["ENV_SETUP_TEST_WRITE"])

        env_file = home / ".env"
        self.assertEqual(oct(env_file.stat().st_mode & 0o777), "0o600")
        self.assertIn("EXISTING=old", env_file.read_text(encoding="utf-8"))
        # canonical quoting round-trips exactly
        from agent.secret_scope import build_profile_secret_scope
        scope = build_profile_secret_scope(home)
        self.assertEqual(scope["ENV_SETUP_TEST_WRITE"], 'päss word "quoted" \\ x')
        self.assertEqual(scope["EXISTING"], "old")
        # a routed profile's value never reaches this process's environment
        self.assertIsNone(os.environ.get("ENV_SETUP_TEST_WRITE"))

    def test_blank_values_are_skipped_not_written(self):
        out = core.write_values(
            {"ENV_SETUP_TEST_SKIP": "   ", "ENV_SETUP_TEST_SET": "v"}, profile="athene")
        self.assertEqual(out["configured"], ["ENV_SETUP_TEST_SET"])
        self.assertEqual(out["skipped"], ["ENV_SETUP_TEST_SKIP"])

    def test_invalid_names_rejected_in_write_values(self):
        out = core.write_values({"bad-name": "x"}, profile="athene")
        self.assertEqual(out["configured"], [])
        self.assertIn("invalid ENV name", out["errors"][0])

    def test_missing_profile_home_is_an_error_not_a_silent_create(self):
        out = core.write_values({"ENV_SETUP_TEST_X": "v"}, profile="ghost")
        self.assertEqual(out["configured"], [])
        self.assertTrue(out["errors"])


class RequestFlowTests(TempHomeTestCase):
    def test_foreign_field_rejected(self):
        reg = core.get_registry()
        rid = reg.create([{"name": "A_KEY"}], "t", "")["request"]["id"]
        self.assertIn("error", reg.resolve(rid, {"OTHER_VAR": "x"}))

    def test_required_fields_enforced_server_side(self):
        reg = core.get_registry()
        rid = reg.create([{"name": "REQ_KEY", "required": True}], "t", "")["request"]["id"]
        result = reg.resolve(rid, {})
        self.assertIn("error", result)
        self.assertIn("REQ_KEY", result["error"])
        self.assertEqual(reg.get(rid)["status"], "open")  # still fillable

    def test_failed_write_reports_failed_status_and_errors(self):
        reg = core.get_registry()
        rid = reg.create([{"name": "FAIL_KEY"}], "t", "")["request"]["id"]
        with mock.patch("hermes_cli.config.save_env_value",
                        side_effect=OSError("disk full")):
            result = reg.resolve(rid, {"FAIL_KEY": "x"})
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["configured"], [])
        self.assertIn("disk full", result["errors"][0])
        self.assertEqual(reg.get(rid)["status"], "failed")
        self.assertEqual(reg.get(rid)["errors"], result["errors"])

    def test_partial_write_reports_partial_status(self):
        reg = core.get_registry()
        rid = reg.create(
            [{"name": "PART_A"}, {"name": "PART_B"}], "t", "")["request"]["id"]

        real_save = __import__("hermes_cli.config", fromlist=["save_env_value"]).save_env_value

        def flaky(key, value, *args, **kwargs):
            if key == "PART_B":
                raise OSError("nope")
            return real_save(key, value, *args, **kwargs)

        with mock.patch("hermes_cli.config.save_env_value", side_effect=flaky):
            result = reg.resolve(rid, {"PART_A": "a", "PART_B": "b"})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["configured"], ["PART_A"])
        self.assertEqual(len(result["errors"]), 1)

    def test_cancel_works_once(self):
        reg = core.get_registry()
        rid = reg.create([{"name": "C_KEY"}], "t", "")["request"]["id"]
        self.assertIn("cancelled", reg.cancel(rid))
        self.assertIn("error", reg.cancel(rid))


class ProfileScopingTests(TempHomeTestCase):
    def test_new_request_supersedes_only_same_profile(self):
        reg = core.get_registry()
        athene = reg.create([{"name": "A_KEY"}], "A", "", profile="athene")["request"]
        default = reg.create([{"name": "D_KEY"}], "D", "", profile="default")["request"]
        self.assertEqual(reg.get(athene["id"])["status"], "open")
        self.assertEqual(reg.get(default["id"])["status"], "open")
        athene2 = reg.create([{"name": "A2_KEY"}], "A2", "", profile="athene")["request"]
        self.assertEqual(reg.get(athene["id"])["status"], "superseded")
        self.assertEqual(reg.get(default["id"])["status"], "open")  # untouched
        self.assertEqual(reg.get(athene2["id"])["status"], "open")

    def test_status_snapshot_is_profile_scoped(self):
        reg = core.get_registry()
        a = reg.create([{"name": "A_KEY"}], "A", "", profile="athene")["request"]
        d = reg.create([{"name": "D_KEY"}], "D", "", profile="default")["request"]
        reg.resolve(a["id"], {"A_KEY": "a"})
        reg.resolve(d["id"], {"D_KEY": "d"})
        athene_view = core.status_snapshot(profile="athene")
        default_view = core.status_snapshot(profile="default")
        self.assertEqual([r["title"] for r in athene_view["recently_resolved"]], ["A"])
        self.assertEqual([r["title"] for r in default_view["recently_resolved"]], ["D"])
        self.assertEqual(athene_view["open_requests"], [])
        # the desktop's unfiltered view still sees both
        self.assertEqual(len(core.status_snapshot()["recently_resolved"]), 2)

    def test_turn_profile_follows_secret_scope_binding(self):
        fake = types.ModuleType("agent.secret_scope")
        setattr(fake, "current_secret_scope_home",
                lambda: str(self.root / "profiles" / "daedalus"))
        with mock.patch.dict(sys.modules, {"agent.secret_scope": fake}):
            self.assertEqual(core._turn_profile(), "daedalus")

    def test_turn_profile_falls_back_to_home_when_unbound(self):
        fake = types.ModuleType("agent.secret_scope")
        setattr(fake, "current_secret_scope_home", lambda: None)
        with mock.patch.dict(sys.modules, {"agent.secret_scope": fake}):
            with mock.patch.object(core, "_hermes_home",
                                   lambda: self.root / "profiles" / "daedalus"):
                self.assertEqual(core._turn_profile(), "daedalus")

    def test_scope_refresh_pulls_fresh_env_into_installed_scope(self):
        from agent.secret_scope import (build_profile_secret_scope, get_secret,
                                        reset_secret_scope, set_secret_scope)
        home = self.root / "profiles" / "athene"
        (home / ".env").write_text("REFRESH_KEY=first\n", encoding="utf-8")
        token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        try:
            (home / ".env").write_text("REFRESH_KEY=second\n", encoding="utf-8")
            self.assertEqual(get_secret("REFRESH_KEY"), "first")
            self.assertTrue(core.refresh_current_scope("athene"))
            self.assertEqual(get_secret("REFRESH_KEY"), "second")
        finally:
            reset_secret_scope(token)

    def test_scope_refresh_refuses_foreign_profile(self):
        from agent.secret_scope import (build_profile_secret_scope, reset_secret_scope,
                                        set_secret_scope)
        home = self.root / "profiles" / "athene"
        token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        try:
            self.assertFalse(core.refresh_current_scope("daedalus"))
        finally:
            reset_secret_scope(token)


class RegistryStorageTests(TempHomeTestCase):
    def test_registry_lives_outside_the_install_tree(self):
        path = core._registry_path()
        self.assertIn("plugin-data", path.parts)
        self.assertNotIn("plugins", path.parts)

    def test_registry_file_is_mode_600(self):
        reg = core.get_registry()
        reg.create([{"name": "M_KEY"}], "t", "")
        self.assertEqual(oct(core._registry_path().stat().st_mode & 0o777), "0o600")

    def test_legacy_registry_is_migrated_once(self):
        reg = core.get_registry()
        legacy = core._legacy_registry_path()
        legacy.parent.mkdir(parents=True, exist_ok=True)
        payload = {"abc": {"id": "abc", "title": "old", "status": "open",
                           "fields": [], "created": 1, "profile": "default"}}
        legacy.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(legacy, 0o664)  # pre-0.4 registries were world-readable
        self.assertIsNotNone(reg.get("abc"))  # triggers _load + migration
        self.assertFalse(legacy.exists())
        self.assertTrue(core._registry_path().exists())
        self.assertEqual(reg.get("abc")["title"], "old")
        self.assertEqual(oct(core._registry_path().stat().st_mode & 0o777), "0o600")


class ToolHandlerTests(TempHomeTestCase):
    """End-to-end tool behavior with a REAL scope and the canonical writer."""

    @staticmethod
    async def _find_open(reg, timeout):
        import time as _time
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            open_requests = [r for r in reg.snapshot() if r["status"] == "open"]
            if open_requests:
                return open_requests[0]
            await asyncio.sleep(0.05)
        raise AssertionError("no open request appeared")

    def _run_handler_scenario(self, coro_factory):
        from agent.secret_scope import (build_profile_secret_scope, reset_secret_scope,
                                        set_secret_scope)
        home = self.root / "profiles" / "athene"

        async def scenario():
            token = set_secret_scope(build_profile_secret_scope(home),
                                     profile_home=str(home))
            try:
                return await coro_factory()
            finally:
                reset_secret_scope(token)

        return asyncio.run(scenario())

    def test_prompt_handler_resolved_refreshes_scope(self):
        reg = core.get_registry()

        async def scenario_body():
            from agent.secret_scope import get_secret
            task = asyncio.create_task(tools._prompt_handler({
                "fields": json.dumps([{"name": "HANDLER_KEY", "secret": True}]),
                "title": "Test", "reason": "r", "timeout_seconds": 30,
            }))
            request = await self._find_open(reg, 5.0)
            reg.resolve(request["id"], {"HANDLER_KEY": "handler-secret"})
            result = json.loads(await task)
            return result, get_secret("HANDLER_KEY")

        result, secret = self._run_handler_scenario(scenario_body)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["configured"], ["HANDLER_KEY"])
        self.assertTrue(result["live"])              # scope refreshed in-process
        self.assertEqual(secret, "handler-secret")   # visible to the SAME turn
        self.assertNotIn("handler-secret", json.dumps(result))  # value never returned

    def test_prompt_handler_failed_write_reports_failure(self):
        reg = core.get_registry()

        async def scenario_body():
            task = asyncio.create_task(tools._prompt_handler({
                "fields": [{"name": "HANDLER_FAIL"}],
                "timeout_seconds": 30,
            }))
            request = await self._find_open(reg, 5.0)
            with mock.patch("hermes_cli.config.save_env_value",
                            side_effect=OSError("disk full")):
                reg.resolve(request["id"], {"HANDLER_FAIL": "x"})
            return json.loads(await task)

        result = self._run_handler_scenario(scenario_body)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["errors"])
        self.assertFalse(result["live"])
        self.assertIn("disk full", result["errors"][0])
        self.assertIn("Do NOT continue", result["note"])

    def test_status_handler_is_scoped_and_reports_late_completions(self):
        reg = core.get_registry()

        async def scenario_body():
            from agent.secret_scope import get_secret
            mine = reg.create([{"name": "LATE_KEY"}], "mine", "",
                              profile="athene")["request"]
            reg.create([{"name": "OTHER_KEY"}], "other", "", profile="default")
            reg.resolve(mine["id"], {"LATE_KEY": "late-secret"})
            first = json.loads(await tools._status_handler({}))
            second = json.loads(await tools._status_handler({}))
            return first, second, get_secret("LATE_KEY")

        first, second, secret = self._run_handler_scenario(scenario_body)
        self.assertEqual([r["title"] for r in first["recently_resolved"]], ["mine"])
        self.assertEqual(first["recently_resolved"][0]["status"], "resolved")
        self.assertEqual(first["scope_refreshed"], True)
        self.assertEqual(secret, "late-secret")
        # other profile's open request is invisible; consumed requests stop resurfacing
        self.assertEqual(first["open_requests"], [])
        self.assertEqual(second["recently_resolved"], [])

    def test_status_handler_accepts_variables_as_json_string(self):
        async def scenario_body():
            with mock.patch.object(core, "check_variables") as check:
                check.return_value = {"variables": [{"name": "X", "set": True}]}
                return json.loads(await tools._status_handler({"variables": '["X"]'}))
        result = self._run_handler_scenario(scenario_body)
        self.assertEqual(result["checked_variables"], [{"name": "X", "set": True}])

    def test_check_variables_returns_flags_only(self):
        with mock.patch.object(core, "_get_env_value",
                               side_effect=lambda n: "x" if n == "FLAG_KEY" else None):
            out = core.check_variables(["FLAG_KEY", "MISSING_KEY"])
        self.assertEqual(out["variables"], [{"name": "FLAG_KEY", "set": True},
                                             {"name": "MISSING_KEY", "set": False}])
        self.assertIsInstance(core.check_variables(["bad-name"]), str)
        self.assertIsInstance(core.check_variables([]), str)

    def test_no_value_leaks_into_status_results(self):
        with mock.patch.object(core, "_get_env_value", return_value="SUPERSECRET"):
            reg = core.get_registry()
            rid = reg.create([{"name": "LEAK_KEY"}], "t", "")["request"]["id"]
            reg.resolve(rid, {"LEAK_KEY": "SUPERSECRET"})
            blob = json.dumps(core.status_snapshot())
        self.assertNotIn("SUPERSECRET", blob)


class CatalogTests(TempHomeTestCase):
    def test_dynamic_catalog_discovers_declared_plugin_credentials(self):
        plugin_dir = self.root / "plugins" / "fake-integration"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "plugin.yaml").write_text(
            "name: fake-integration\nlabel: Fake\nrequires_env:\n"
            "  - name: FAKE_API_KEY\n    secret: true\noptional_env:\n  - FAKE_HOST\n",
            encoding="utf-8")
        catalog = core.catalog()
        ids = [i["id"] for i in catalog["integrations"]]
        self.assertIn("plugin:fake-integration", ids)
        entry = next(i for i in catalog["integrations"]
                     if i["id"] == "plugin:fake-integration")
        names = [f["name"] for f in entry["fields"]]
        self.assertIn("FAKE_API_KEY", names)
        self.assertIn("FAKE_HOST", names)
        secret = next(f for f in entry["fields"] if f["name"] == "FAKE_API_KEY")
        self.assertTrue(secret["secret"])


class RegistrationTests(TempHomeTestCase):
    def test_register_wires_tools_and_bundled_skill(self):
        recorded = {"tools": [], "skills": []}

        class FakeCtx:
            def register_tool(self, name, toolset, schema, handler, **kwargs):
                recorded["tools"].append((name, toolset))

            def register_skill(self, name, path, description="", frontmatter=None):
                recorded["skills"].append((name, description, frontmatter))

        _pkg.register(FakeCtx())
        self.assertEqual(
            [t[0] for t in recorded["tools"]], ["env_setup_prompt", "env_setup_status"])
        name, description, frontmatter = recorded["skills"][0]
        self.assertEqual(name, "credential-setup-flow")
        self.assertIn("credentials", description)
        self.assertEqual(frontmatter["name"], "credential-setup-flow")


class DashboardApiTests(TempHomeTestCase):
    def test_backend_exposes_only_the_requests_flow(self):
        spec = importlib.util.spec_from_file_location(
            "env_setup_test_api", REPO / "dashboard" / "plugin_api.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        routes = sorted(getattr(r, "path", "?") for r in module.router.routes)
        self.assertEqual(routes, ["/requests", "/requests/{rid}/cancel",
                                  "/requests/{rid}/resolve"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
