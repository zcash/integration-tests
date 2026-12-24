#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .
"""Run the external driver's admission and bounded-scan tests on Regtest.

Requires that Zallet refuses a server without full blocks before it creates a
wallet, and that a scan of the newest blocks stores exactly Zebra's chain and
survives a fresh process.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess

from test_framework.native_zinder import (
    Fixture,
    digest,
    require,
    write_json,
    write_wallet_conf,
)
from test_framework.util import Pool

# The most blocks that Zallet's certification entry point scans at once.
SCANNED_BLOCKS = 20
SCANNED_POOLS = (Pool.SAPLING, Pool.ORCHARD, Pool.IRONWOOD)
BLOCK_SUMMARY = 1


class Driver:
    """The compiled driver, bound to one fixture and one wallet directory."""

    def __init__(self, arguments, fixture, root):
        root.mkdir()
        conf = root / 'conf'
        conf.mkdir()
        write_wallet_conf(conf, fixture.endpoint)
        self.conf = conf
        self.executable = arguments.driver.resolve()
        self.root = root
        self.wallet = root / 'wallet'
        self.tip = fixture.node.getblockcount()
        self.start = self.tip - SCANNED_BLOCKS + 1
        self.environment = dict(
            os.environ,
            ZIT_ZALLET=str(arguments.backend_binary.resolve()),
            ZIT_ZALLET_CONFIG=str(conf / 'zallet.toml'),
            ZIT_ZINDER_ENDPOINT=fixture.endpoint,
            ZIT_CERTIFICATION_DATADIR=str(self.wallet),
            ZIT_REQUESTED_START_HEIGHT=str(self.start),
            ZIT_REQUESTED_END_HEIGHT_EXCLUSIVE=str(self.tip + 1))

    def run(self, test, label):
        """Run one driver test in its own process, and return its evidence."""
        result = self.root / (label + '.json')
        with (self.root / (label + '.log')).open('wb') as log:
            completed = subprocess.run(
                [str(self.executable), '--exact', 'chain::tests::' + test, '--ignored', '--nocapture'],
                env=dict(self.environment, ZIT_CERTIFICATION_RESULT=str(result)),
                stdout=log, stderr=subprocess.STDOUT, timeout=120)
        require(completed.returncode == 0, 'driver test {} failed, see {}'.format(test, log.name))
        # The harness exits with success when a filter matches nothing.
        require(b'1 passed' in Path(log.name).read_bytes(), 'driver test {} did not run'.format(test))
        return json.loads(result.read_text(encoding='utf8')) if result.exists() else None


def refuse_lean_server(arguments, fixture, root):
    require(not fixture.stores_full_blocks, 'the lean fixture must not store full blocks')
    driver = Driver(arguments, fixture, root)
    evidence = driver.run('endpoint_without_full_blocks_fails_before_wallet_open', 'refusal')
    require(evidence['connection_rejected'], 'Zallet accepted a server without full blocks')

    started = subprocess.run(
        [str(arguments.backend_binary.resolve()), '--datadir=' + str(driver.conf),
         '--config=' + str(driver.conf / 'zallet.toml'), 'start'],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    output = started.stdout + started.stderr
    (root / 'start.log').write_text(output, encoding='utf8')
    require(started.returncode != 0 and all(name in output for name in evidence['missing_capabilities']),
            'zallet start did not refuse a server without full blocks')
    require(not (driver.conf / 'wallet.db').exists(), 'Zallet created a wallet before it refused the server')
    return evidence['missing_capabilities']


def node_block(fixture, height):
    """What the node reports for `height`, in the shape of the driver's evidence."""
    block = fixture.node.getblock(str(height), BLOCK_SUMMARY)
    return {'block_height': height, 'block_hash': block['hash'],
            **{pool.value + '_tree_size': block['trees'][pool.value]['size'] for pool in SCANNED_POOLS}}


def scan_newest_blocks(arguments, fixture, root):
    require(fixture.stores_full_blocks, 'the scan fixture must store full blocks')
    driver = Driver(arguments, fixture, root)
    driver.run('initialize_bounded_scan_wallet', 'initialize')
    first = driver.run('endpoint_certifies_birthday_through_tip', 'first-scan')
    heights = range(driver.start, driver.tip + 1)
    require(first['block_metadata_before'] == [], 'the new wallet already held blocks')
    require(first['block_metadata_after'] == [node_block(fixture, height) for height in heights],
            'the scanned blocks differ from the node chain')

    second = driver.run('endpoint_certifies_birthday_through_tip', 'second-scan')
    require(second['block_metadata_before'] == second['block_metadata_after']
            == first['block_metadata_after'], 'a fresh process changed the scanned blocks')
    return {'first_height': driver.start, 'last_height': driver.tip}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--driver', type=Path, required=True, help='path that build_zinder_driver.py prints')
    parser.add_argument('--backend-binary', type=Path, required=True)
    parser.add_argument('--ready-receipt', type=Path, required=True)
    parser.add_argument('--lean-ready-receipt', type=Path, required=True,
                        help='receipt of a fixture started with --raw-blob-policy none')
    parser.add_argument('--output', type=Path, required=True, help='new evidence directory')
    arguments = parser.parse_args()

    full, lean = Fixture(arguments.ready_receipt), Fixture(arguments.lean_ready_receipt)
    output = arguments.output.resolve()
    output.mkdir(mode=0o700)
    evidence = {'driver_sha256': digest(arguments.driver),
                'backend_sha256': digest(arguments.backend_binary), 'status': 'failed'}
    try:
        evidence['refused_without'] = refuse_lean_server(arguments, lean, output / 'lean')
        evidence['scanned'] = scan_newest_blocks(arguments, full, output / 'full')
        evidence['status'] = 'passed'
    except Exception as error:
        evidence['error'] = repr(error)
        full.save_logs(output)
        lean.save_logs(output)
        raise
    finally:
        write_json(output / 'result.json', evidence)
    print(output / 'result.json')


if __name__ == '__main__':
    main()
