#!/usr/bin/env python3
"""Pin a local Zallet native lifecycle replay to the released Zinder fixture."""
import argparse
from pathlib import Path
import sys

import toml

from test_framework import native_zinder
from test_framework.native_zinder import ZINDER_REVISION, digest, git_revision, read_receipt, write_json

# Only the certification build reads this variable.
CERTIFICATION_MARKER = b'ZIT_RANGE_BARRIER_DIR'
STEPS = ('bootstrap', 'restore', 'transparent-discovery', 'shielded-discovery',
         'send', 'pending', 'mined', 'scanned', 'restart', 'resume')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--zallet-root', type=Path, required=True)
    parser.add_argument('--backend-binary', type=Path)
    parser.add_argument('--expected-zallet-revision')
    parser.add_argument('--runner-root', type=Path, required=True)
    parser.add_argument('--ready-receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    root = args.zallet_root.resolve()
    receipt = args.ready_receipt.resolve()
    ready = read_receipt(receipt)
    revision = git_revision(root)
    if args.expected_zallet_revision and revision != args.expected_zallet_revision:
        parser.error('Zallet source revision differs from --expected-zallet-revision')
    runner = args.runner_root.resolve()
    runner_revision = git_revision(runner)
    if runner_revision != ZINDER_REVISION:
        parser.error('use the published lifecycle runner revision ' + ZINDER_REVISION)
    interpreter = Path(sys.executable).resolve()
    adapter = Path(__file__).with_name('native_wallet_lifecycle.py').resolve()
    site_packages = str(Path(toml.__file__).resolve().parents[1])
    templates = adapter.parents[1] / 'defaults/zallet'
    client = args.backend_binary.resolve() if args.backend_binary else root / 'backends/zinder/target/debug/zallet-zinder'
    launcher = root / 'target/debug/zallet'
    inputs = [interpreter, Path('/usr/bin/script').resolve(), adapter, Path(__file__).resolve(), client, launcher,
              runner / 'scripts/run-wallet-lifecycle.py', runner / 'scripts/run-benchmark-campaign.py',
              Path(native_zinder.__file__).resolve(), adapter.parent / 'test_framework/util.py',
              receipt, templates / 'zallet.toml', templates / 'encryption-identity.txt']

    def command(step):
        return {'command': [str(interpreter), str(adapter), '--site-packages', site_packages, '--zallet-root', str(root),
                            '--template-dir', str(templates), '--backend-binary', str(client), step, '--scratch', '{scratch}',
                            '--report', '{report}', '--endpoint', '{endpoint}',
                            '--node', ready['node_rpc']],
                'expect': {'/assertions/' + step: True}}

    case = {'wallet': 'zallet', 'version': revision,
            'variant': 'certification' if CERTIFICATION_MARKER in client.read_bytes() else 'ordinary', 'network': 'zcash-regtest', 'implementation': 'app',
            'interface': 'native-wallet-query', 'source_revision': revision, 'endpoint': ready['native_wallet_query'],
            'require_no_fallback': True, 'restart_scope': 'process-restart',
            'client': {'path': str(client), 'sha256': digest(client)},
            'inputs': {str(path): digest(path) for path in inputs},
            'steps': {step: command(step) for step in STEPS}, 'cleanup': command('cleanup')}
    write_json(args.output, {'schema_version': 2, 'timeout_seconds': 360, 'cases': {'zallet-native': case}})


if __name__ == '__main__':
    main()
