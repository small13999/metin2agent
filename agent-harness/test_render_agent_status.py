import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import render_agent_status as ras
import validate_capabilities


class RenderAgentStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ledger_path = Path(__file__).with_name("capabilities.json")
        cls.readme_path = ras.ROOT / "README.md"
        cls.ledger = ras.load_ledger(cls.ledger_path)

    def marked(self, body="stale body"):
        return (
            "HAND HEAD\n"
            + ras.START_MARKER
            + "\n"
            + body
            + "\n"
            + ras.END_MARKER
            + "\nHAND TAIL\n"
        )

    def test_committed_readme_block_is_fresh(self):
        _, body, _ = ras.split_marked(ras.read_text(self.readme_path))
        self.assertEqual(body, ras.marked_body(self.ledger))

    def test_generation_is_deterministic(self):
        self.assertEqual(ras.render_block(self.ledger), ras.render_block(self.ledger))

    def test_counts_copy_raw_statuses_without_deriving(self):
        counts = ras.status_counts(self.ledger)
        expected: dict[str, dict[str, int]] = {
            dimension: {} for dimension in validate_capabilities.DIMENSIONS
        }
        for domain in self.ledger["domains"].values():
            for dimension in validate_capabilities.DIMENSIONS:
                status = domain[dimension]["status"]
                expected[dimension][status] = expected[dimension].get(status, 0) + 1
        for dimension in validate_capabilities.DIMENSIONS:
            for status in ras.STATUS_ORDER:
                self.assertEqual(counts[dimension][status], expected[dimension].get(status, 0))

    def test_every_raw_status_is_reported_including_zeroes(self):
        block = ras.render_block(self.ledger)
        counts = ras.status_counts(self.ledger)
        dimensions = validate_capabilities.DIMENSIONS
        for status in ras.STATUS_ORDER:
            row = "| " + " | ".join([status] + [str(counts[d][status]) for d in dimensions]) + " |"
            self.assertIn(row, block)

    def test_scenario_rows_keep_historical_and_not_exercised_statuses(self):
        block = ras.render_block(self.ledger)
        dimensions = validate_capabilities.DIMENSIONS
        for name in ("pickup", "authentication_world_entry", "revival"):
            row = next(line for line in block.splitlines() if line.startswith(f"| {name} |"))
            codes = [cell.strip() for cell in row.strip("|").split("|")]
            domain = self.ledger["domains"][name]
            self.assertEqual(codes[0], name)
            self.assertEqual(
                codes[1:1 + len(dimensions)],
                [ras.STATUS_CODES[domain[d]["status"]] for d in dimensions],
            )

    def test_strict_count_is_stored_not_derived(self):
        block = ras.render_block(self.ledger)
        stored = sum(
            1 for domain in self.ledger["domains"].values()
            if domain["strict_benchmark"]["eligible"]
        )
        self.assertIn(
            f"Stored verdicts: {len(self.ledger['domains'])} scenarios, "
            f"{stored} strict-benchmark eligible.",
            block,
        )
        for name in self.ledger["domains"]:
            row = next(line for line in block.splitlines() if line.startswith(f"| {name} |"))
            self.assertNotIn("*", row)

    def test_write_preserves_hand_text_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            path.write_text(self.marked(), encoding="utf-8")
            once = ras.render_readme(ras.read_text(path), self.ledger)
            twice = ras.render_readme(once, self.ledger)
            self.assertEqual(once, twice)
            self.assertTrue(once.startswith("HAND HEAD\n"))
            self.assertTrue(once.endswith("HAND TAIL\n"))

    def test_missing_markers_fail_closed_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            path.write_text("no markers here\n", encoding="utf-8")
            with self.assertRaises(ras.RenderError):
                ras.render_readme(ras.read_text(path), self.ledger)
            self.assertEqual(ras.read_text(path), "no markers here\n")

    def test_duplicate_and_out_of_order_markers_fail_closed(self):
        with self.assertRaises(ras.RenderError):
            ras.split_marked(self.marked() + self.marked())
        swapped = "H\n" + ras.END_MARKER + "\nx\n" + ras.START_MARKER + "\nT\n"
        with self.assertRaises(ras.RenderError):
            ras.split_marked(swapped)

    def test_invalid_ledger_fails_closed(self):
        ledger = copy.deepcopy(self.ledger)
        ledger["domains"]["revival"]["live_server_dispatch"]["status"] = "failed"
        with self.assertRaises(ras.RenderError) as ctx:
            ras.render_block(ledger)
        self.assertIn("invalid", str(ctx.exception))

    def test_unmapped_status_vocabulary_fails_closed(self):
        patched = set(validate_capabilities.STATUSES) | {"future_status"}
        with mock.patch.object(validate_capabilities, "STATUSES", patched):
            with self.assertRaises(ras.RenderError):
                ras.render_block(self.ledger)

    def test_freshness_check_detects_stale_bytes(self):
        stale = self.marked()
        self.assertFalse(ras.is_fresh(stale, self.ledger))
        self.assertTrue(ras.is_fresh(ras.render_readme(stale, self.ledger), self.ledger))

    def test_main_check_and_write_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            path.write_text(self.marked(), encoding="utf-8")
            self.assertEqual(ras.main(["--check", "--readme", str(path)]), 1)
            self.assertEqual(ras.read_text(path), self.marked())
            self.assertEqual(ras.main(["--readme", str(path)]), 0)
            self.assertEqual(ras.main(["--check", "--readme", str(path)]), 0)

    def test_main_check_fails_closed_on_broken_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            path.write_text("no markers\n", encoding="utf-8")
            self.assertEqual(ras.main(["--check", "--readme", str(path)]), 1)


if __name__ == "__main__":
    unittest.main()
