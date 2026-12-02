"""Unit tests for version comparison, validation, and deterministic rollout logic."""

import string
import unittest

from server.logic import (
    is_in_rollout,
    parse_version,
    rollout_bucket,
    select_next_release,
    validate_identifier,
    validate_rollout_percentage,
)


class VersionAndValidationTests(unittest.TestCase):
    def test_numeric_version_ordering_1_10_vs_1_9(self) -> None:
        # 1.10.0 must be newer than 1.9.0 numerically (unlike string ordering).
        self.assertGreater(parse_version("1.10.0"), parse_version("1.9.0"))
        self.assertEqual(parse_version("1.9.0"), (1, 9, 0))
        self.assertEqual(parse_version("0.0.1"), (0, 0, 1))

    def test_invalid_versions_rejected(self) -> None:
        bad_versions = [
            "1.9",
            "1.9.0.1",
            "1.9.0-beta",
            "v1.9.0",
            "-1.0.0",
            "01.0.0",
            "1..0",
            "",
            123,
            None,
        ]
        for bad in bad_versions:
            with self.subTest(version=bad):
                with self.assertRaises(ValueError):
                    parse_version(bad)

    def test_rollout_percentage_validation(self) -> None:
        self.assertEqual(validate_rollout_percentage(0), 0)
        self.assertEqual(validate_rollout_percentage(25), 25)
        self.assertEqual(validate_rollout_percentage(100), 100)
        for bad in (-1, 101, True, False, "25", 25.5, None):
            with self.subTest(rollout=bad):
                with self.assertRaises(ValueError):
                    validate_rollout_percentage(bad)

    def test_identifier_validation_blocks_path_traversal(self) -> None:
        self.assertEqual(validate_identifier("tenant-a", "tenant"), "tenant-a")
        for bad in ("", " ", "..", ".", "../etc", "a/b", "a\\b", None):
            with self.subTest(identifier=bad):
                with self.assertRaises(ValueError):
                    validate_identifier(bad, "tenant")


class UpdateSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.device = {
            "device_id": "dev-unit-1",
            "tenant": "tenant-a",
            "model": "sensor-v1",
            "current_version": "1.9.0",
        }

    def test_selects_highest_newer_version_matching_tenant_and_model(self) -> None:
        releases = [
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.8.0", "rollout_percentage": 100},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.9.0", "rollout_percentage": 100},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.10.0", "rollout_percentage": 100},
            {"tenant": "tenant-a", "model": "sensor-v1", "version": "1.9.5", "rollout_percentage": 100},
            {"tenant": "tenant-a", "model": "sensor-v2", "version": "2.0.0", "rollout_percentage": 100},
            {"tenant": "tenant-b", "model": "sensor-v1", "version": "3.0.0", "rollout_percentage": 100},
        ]
        chosen = select_next_release(self.device, releases)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["version"], "1.10.0")

    def test_equal_older_wrong_model_and_wrong_tenant_return_none(self) -> None:
        cases = [
            ("equal", [{"tenant": "tenant-a", "model": "sensor-v1", "version": "1.9.0", "rollout_percentage": 100}]),
            ("older", [{"tenant": "tenant-a", "model": "sensor-v1", "version": "1.8.9", "rollout_percentage": 100}]),
            ("wrong_model", [{"tenant": "tenant-a", "model": "sensor-v2", "version": "1.10.0", "rollout_percentage": 100}]),
            ("wrong_tenant", [{"tenant": "tenant-b", "model": "sensor-v1", "version": "1.10.0", "rollout_percentage": 100}]),
        ]
        for label, releases in cases:
            with self.subTest(case=label):
                self.assertIsNone(select_next_release(self.device, releases))


class RolloutPopulationTests(unittest.TestCase):
    def _generate_population(self) -> list[str]:
        # Include purely alphabetic IDs alongside alphanumeric IDs (>= 1000 total).
        ids: list[str] = []
        letters = string.ascii_lowercase
        for i in range(26):
            for j in range(26):
                ids.append(f"alpha{letters[i]}{letters[j]}")  # 676 alphabetic IDs
        for idx in range(500):
            ids.append(f"dev-{idx:04d}")
        return ids  # 1176 unique IDs

    def test_rollout_0_25_and_100_percent_distribution_and_determinism(self) -> None:
        population = self._generate_population()
        self.assertGreaterEqual(len(population), 1000)

        zero_hits = [did for did in population if is_in_rollout(did, 0)]
        self.assertEqual(len(zero_hits), 0)

        full_hits = [did for did in population if is_in_rollout(did, 100)]
        self.assertEqual(len(full_hits), len(population))

        quarter_run_1 = [did for did in population if is_in_rollout(did, 25)]
        quarter_run_2 = [did for did in population if is_in_rollout(did, 25)]
        self.assertEqual(quarter_run_1, quarter_run_2)

        ratio = len(quarter_run_1) / len(population)
        self.assertGreater(ratio, 0.20, f"25% rollout ratio too low: {ratio:.3f}")
        self.assertLess(ratio, 0.30, f"25% rollout ratio too high: {ratio:.3f}")

        # Verify buckets stay strictly within 0..99.
        for did in population[:100]:
            b = rollout_bucket(did)
            self.assertTrue(0 <= b < 100)


if __name__ == "__main__":
    unittest.main()
