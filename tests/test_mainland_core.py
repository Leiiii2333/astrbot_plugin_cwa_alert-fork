"""Offline core tests for the mainland-China-primary CWA Alert fork."""

from __future__ import annotations

import importlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = ROOT.name
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))


def _load_submodule(name: str):
    return importlib.import_module(f"{PACKAGE_NAME}.{name}")


class MainlandRegionsAndServiceTests(unittest.TestCase):
    def test_region_chain_parses_mainland_province_city_district(self) -> None:
        regions = _load_submodule("china_regions")
        parsed = regions.parse_region_chain("广东省深圳市南山区")
        self.assertIsNotNone(parsed)
        province, city, district = parsed
        self.assertIn("广东", province)
        self.assertIsNotNone(city)
        self.assertIn("深圳", city)
        self.assertIsNotNone(district)
        self.assertIn("南山", district)

    def test_default_settings_prioritize_mainland_and_disable_taiwan_by_default(self) -> None:
        service = _load_submodule("china_service")
        settings = service.default_settings()
        self.assertIsInstance(settings, dict)
        self.assertFalse(bool(settings.get("taiwan_enabled", False)))

    def test_schema_and_metadata_hygiene(self) -> None:
        schema_path = ROOT / "_conf_schema.json"
        raw_schema = schema_path.read_bytes()
        self.assertFalse(raw_schema.startswith(b"\xef\xbb\xbf"))
        schema = json.loads(raw_schema.decode("utf-8"))
        self.assertIsInstance(schema, dict)

        meta_path = ROOT / "metadata.yaml"
        raw_meta = meta_path.read_bytes()
        self.assertFalse(raw_meta.startswith(b"\xef\xbb\xbf"))
        meta_text = raw_meta.decode("utf-8")
        self.assertIn("name: astrbot_plugin_cwa_alert", meta_text)


class TargetCircuitBreakerTests(unittest.TestCase):
    def test_opens_after_five_failures_and_allows_half_open_probe_after_cooldown(self) -> None:
        cb_mod = _load_submodule("circuit_breaker")
        now = [1000.0]
        breaker = cb_mod.TargetCircuitBreaker(
            failure_threshold=5,
            base_backoff_seconds=10.0,
            max_backoff_seconds=60.0,
            recovery_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )
        target = "lark:GroupMessage:oc_test_target"

        for i in range(4):
            opened = breaker.record_failure(target, f"err-{i}")
            self.assertFalse(opened)
            allowed, reason = breaker.allow_send(target)
            self.assertFalse(allowed)
            self.assertEqual(reason, "backoff")
            now[0] += 100.0

        # 5th consecutive failure transitions breaker to open and alerts once
        self.assertTrue(breaker.record_failure(target, "err-4"))
        allowed, reason = breaker.allow_send(target)
        self.assertFalse(allowed)
        self.assertEqual(reason, "circuit_open")

        # Subsequent failures while open do not re-trigger alert
        self.assertFalse(breaker.record_failure(target, "err-5"))

        # After cooldown elapses, one half-open probe is permitted
        now[0] += 301.0
        allowed, reason = breaker.allow_send(target)
        self.assertTrue(allowed)
        self.assertEqual(reason, "half_open_probe")

        # Recording success closes and clears the breaker
        breaker.record_success(target)
        self.assertIsNone(breaker.get_state(target))
        allowed, reason = breaker.allow_send(target)
        self.assertTrue(allowed)
        self.assertEqual(reason, "")


class AdminCommandGuardAndTestPushTests(unittest.TestCase):
    def test_all_privileged_commands_including_cwa_test_require_admin(self) -> None:
        import ast

        source = (ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        privileged = {
            "cwa_register",
            "cwa_unregister",
            "cwa_reset",
            "cwa_test",
            "cwa_test_weather",
            "cwa_test_alert",
        }
        found: dict[str, list[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in privileged:
                found[node.name] = [ast.unparse(dec) for dec in node.decorator_list]

        self.assertEqual(set(found.keys()), privileged)
        for cmd_name, decorators in found.items():
            self.assertTrue(
                any("permission_type" in dec and "ADMIN" in dec for dec in decorators),
                f"Expected ADMIN permission_type decorator on {cmd_name}, got: {decorators}",
            )

    def test_admin_probe_resets_open_circuit_breaker_on_success(self) -> None:
        cb_mod = _load_submodule("circuit_breaker")
        now = [2000.0]
        breaker = cb_mod.TargetCircuitBreaker(
            failure_threshold=2,
            base_backoff_seconds=10.0,
            max_backoff_seconds=60.0,
            recovery_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )
        target = "lark:GroupMessage:group_admin_probe_test"
        breaker.record_failure(target, "err-1")
        breaker.record_failure(target, "err-2")

        # Automated delivery is blocked while open
        allowed, reason = breaker.allow_send(target)
        self.assertFalse(allowed)
        self.assertEqual(reason, "circuit_open")

        # Admin manual test push bypasses allow_send and calls record_success when send succeeds
        breaker.record_success(target)
        self.assertIsNone(breaker.get_state(target))
        allowed_after, reason_after = breaker.allow_send(target)
        self.assertTrue(allowed_after)
        self.assertEqual(reason_after, "")


if __name__ == "__main__":
    unittest.main()
