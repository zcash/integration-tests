#!/usr/bin/env python3
#
# Unit tests for the CI helper scripts in this directory. Standard library
# only, so they run without installing anything:
#
#   python3 -m unittest discover -s .github/scripts -p 'test_*.py'

import importlib.util
import io
import os
import re
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import check_no_ci_required
import run_rpc_tests
import set_rpc_test_shards
from set_rpc_test_shards import SHARDS, rpc_tests

REPO_ROOT = Path(__file__).resolve().parents[2]
RPC_TESTS_DIR = REPO_ROOT / "qa" / "rpc-tests"

_spec = importlib.util.spec_from_file_location(
    "full_test_suite", REPO_ROOT / "qa" / "zcash" / "full_test_suite.py"
)
assert _spec is not None and _spec.loader is not None
full_test_suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(full_test_suite)

ALL = rpc_tests.ALL_BINARIES


def all_assigned(shards: list[set_rpc_test_shards.Shard]) -> Counter[str]:
    return Counter(t for s in shards for t in s["rpc_tests"])


class AssignShardsTest(unittest.TestCase):
    def test_partitions_every_test_exactly_once(self) -> None:
        expected = Counter(
            rpc_tests.BASE_SCRIPTS
            + rpc_tests.ZMQ_SCRIPTS
            + rpc_tests.NEW_SCRIPTS
            + rpc_tests.SERIAL_SCRIPTS
            + rpc_tests.FLAKY_SCRIPTS
        )
        shards = set_rpc_test_shards.assign_shards(is_interop_request=False)
        self.assertEqual(all_assigned(shards), expected)

    def test_partitions_for_any_group_sizes(self) -> None:
        # The proportional split once rounded a small group down to zero
        # shards, dropping its tests; check every size combination near the
        # edges, not just the current lists.
        sizes = [0, 1, 2, SHARDS - 1, SHARDS, 30, 100]
        for n_old in sizes:
            for n_new in sizes:
                old = [f"old_{i}.py" for i in range(n_old)]
                new = [f"new_{i}.py" for i in range(n_new)]
                with (
                    self.subTest(n_old=n_old, n_new=n_new),
                    mock.patch.multiple(
                        rpc_tests,
                        BASE_SCRIPTS=old,
                        ZMQ_SCRIPTS=[],
                        NEW_SCRIPTS=new,
                        SERIAL_SCRIPTS=[],
                        FLAKY_SCRIPTS=[],
                    ),
                ):
                    shards = set_rpc_test_shards.assign_shards(False)
                    self.assertEqual(all_assigned(shards), Counter(old + new))
                    self.assertLessEqual(len(shards), SHARDS)
                    self.assertTrue(all(s["rpc_tests"] for s in shards))

    def test_interop_request_runs_only_new_tests(self) -> None:
        shards = set_rpc_test_shards.assign_shards(is_interop_request=True)
        self.assertEqual(all_assigned(shards), Counter(rpc_tests.NEW_SCRIPTS))

    def test_shards_are_named_uniquely_and_non_empty(self) -> None:
        for interop in (False, True):
            with self.subTest(interop=interop):
                shards = set_rpc_test_shards.assign_shards(interop)
                names = [s["shard"] for s in shards]
                self.assertEqual(len(names), len(set(names)))
                self.assertTrue(all(s["rpc_tests"] for s in shards))
                parallel = [n for n in names if n.startswith("shard-")]
                self.assertLessEqual(len(parallel), SHARDS)


class NoCiRequiredTest(unittest.TestCase):
    def check(self, diff: str) -> bool:
        files = check_no_ci_required.read_changed_files(io.StringIO(diff))
        return check_no_ci_required.no_ci_required(files)

    def test_docs_only_change_skips_ci(self) -> None:
        self.assertTrue(self.check("README.md\ndoc/book/src/ci.md\nCOPYING\n"))

    def test_any_other_file_requires_ci(self) -> None:
        self.assertFalse(self.check("README.md\nqa/rpc-tests/wallet.py\n"))
        self.assertFalse(self.check(".github/workflows/ci.yml\n"))
        self.assertFalse(self.check(".github/scripts/run_rpc_tests.py\n"))

    def test_patterns_are_anchored(self) -> None:
        self.assertFalse(self.check("qa/COPYING\n"))
        self.assertFalse(self.check("src/doc/x\n"))

    def test_quoted_paths_are_unquoted(self) -> None:
        # git quotes names with unusual characters; the quotes are stripped.
        files = check_no_ci_required.read_changed_files(
            io.StringIO('"doc/a b.md"\nqa/x.py\n')
        )
        self.assertEqual(files, ["doc/a b.md", "qa/x.py"])


class ParseTestListTest(unittest.TestCase):
    def test_accepts_list_of_strings(self) -> None:
        self.assertEqual(
            run_rpc_tests.parse_test_list('["a.py", "b.py --x"]'),
            ["a.py", "b.py --x"],
        )

    def test_rejects_other_shapes(self) -> None:
        for raw in ("[]", '"a.py"', "[1]", "{}", "null"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                run_rpc_tests.parse_test_list(raw)


class RequestBinariesTest(unittest.TestCase):
    def test_interop_requests_skip_unrelated_binaries(self) -> None:
        zebrad = rpc_tests.ZEBRAD
        zainod = rpc_tests.ZAINOD
        zallet = rpc_tests.ZALLET
        self.assertEqual(
            {
                a: set_rpc_test_shards.binaries_for(a)
                for a in (
                    "zebra-interop-request",
                    "zallet-interop-request",
                    "zaino-interop-request",
                )
            },
            {
                "zebra-interop-request": {zebrad, zallet},
                "zallet-interop-request": {zebrad, zallet},
                "zaino-interop-request": {zebrad, zainod},
            },
        )

    def test_other_events_build_everything(self) -> None:
        for action in ("", "opened", "synchronize", "other-interop-request"):
            with self.subTest(action=action):
                self.assertEqual(set_rpc_test_shards.binaries_for(action), ALL)

    def test_runs_only_tests_whose_binaries_are_built(self) -> None:
        for action, binaries in set_rpc_test_shards.REQUEST_BINARIES.items():
            with self.subTest(action=action):
                shards = set_rpc_test_shards.assign_shards(True, binaries)
                self.assertEqual(
                    all_assigned(shards),
                    Counter(
                        t
                        for t in rpc_tests.NEW_SCRIPTS
                        if rpc_tests.required_binaries(t) <= binaries
                    ),
                )

    def test_zaino_runs_indexer_and_no_zallet_test(self) -> None:
        zaino = set_rpc_test_shards.binaries_for("zaino-interop-request")
        assigned = all_assigned(set_rpc_test_shards.assign_shards(True, zaino))
        self.assertIn("indexer.py", assigned)
        self.assertEqual(
            {
                t
                for t in assigned
                if rpc_tests.ZALLET in rpc_tests.required_binaries(t)
            },
            set(),
        )

    def test_zebra_and_zallet_run_no_zainod_test(self) -> None:
        for action in ("zebra-interop-request", "zallet-interop-request"):
            with self.subTest(action=action):
                binaries = set_rpc_test_shards.binaries_for(action)
                assigned = all_assigned(
                    set_rpc_test_shards.assign_shards(True, binaries)
                )
                self.assertEqual(
                    {
                        t
                        for t in assigned
                        if rpc_tests.ZAINOD in rpc_tests.required_binaries(t)
                    },
                    set(),
                )

    def test_no_binary_filtering_without_a_request(self) -> None:
        self.assertEqual(
            set_rpc_test_shards.assign_shards(False, ALL),
            set_rpc_test_shards.assign_shards(False),
        )


def rpc_test_source(script: str) -> str:
    return (RPC_TESTS_DIR / script.split(maxsplit=1)[0]).read_text(
        encoding="utf8"
    )


# Matches a test starting zainod, or running zallet without `num_wallets`.
STARTS_ZAINOD = re.compile(r"self\.num_indexers\s*=\s*[1-9]|start_zaino")
RUNS_ZALLET = re.compile(r"zallet|start_wallet|prepare_wallets")
NO_WALLETS = re.compile(r"self\.num_wallets\s*=\s*0\b")
CLEAN_CACHE = re.compile(r"self\.cache_behavior\s*=\s*['\"]clean['\"]")


class RequiredBinariesDeclarationsTest(unittest.TestCase):
    """Keep `ZAINOD_SCRIPTS` and `ZALLET_FREE_SCRIPTS` true to the tests."""

    def test_declared_scripts_exist(self) -> None:
        for script in rpc_tests.ZAINOD_SCRIPTS + rpc_tests.ZALLET_FREE_SCRIPTS:
            with self.subTest(script=script):
                self.assertTrue((RPC_TESTS_DIR / script).is_file())

    def test_every_zainod_test_is_declared(self) -> None:
        starts_zainod = {
            p.name
            for p in RPC_TESTS_DIR.glob("*.py")
            if STARTS_ZAINOD.search(p.read_text(encoding="utf8"))
        }
        self.assertEqual(starts_zainod, set(rpc_tests.ZAINOD_SCRIPTS))

    def test_zallet_free_tests_never_run_zallet(self) -> None:
        for script in rpc_tests.ZALLET_FREE_SCRIPTS:
            with self.subTest(script=script):
                source = rpc_test_source(script)
                self.assertRegex(source, NO_WALLETS)
                self.assertRegex(source, CLEAN_CACHE)
                self.assertNotRegex(source, RUNS_ZALLET)


class SecHardBinariesTest(unittest.TestCase):
    def check(self, env: str | None) -> list[str]:
        environ = {} if env is None else {"BINARIES": env}
        with mock.patch.dict(os.environ, environ, clear=True):
            binaries: list[str] = full_test_suite.binaries_under_test()
            return binaries

    def test_defaults_to_every_binary(self) -> None:
        self.assertEqual(set(self.check(None)), ALL)
        self.assertEqual(set(self.check("")), ALL)

    def test_reads_the_requested_subset(self) -> None:
        self.assertEqual(self.check("zebrad zainod"), ["zebrad", "zainod"])

    def test_rejects_unknown_binaries(self) -> None:
        with self.assertRaises(ValueError):
            self.check("zebrad zcashd")

    def test_covers_every_binary_under_test(self) -> None:
        self.assertEqual(set(full_test_suite.BINARY_FILES), ALL)


if __name__ == "__main__":
    unittest.main()
