#!/usr/bin/env python3
"""Pin a local Zallet native lifecycle replay to the released Zinder fixture."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ZINDER_REVISION = 'd95feddebfea5a4749d5100af778d86ba32abcec'
RUNNER_REVISION = 'd95feddebfea5a4749d5100af778d86ba32abcec'
STEPS = ('bootstrap', 'restore', 'transparent-discovery', 'shielded-discovery',
         'send', 'pending', 'mined', 'scanned', 'restart', 'resume')


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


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
    ready = json.loads(receipt.read_text())
    if ready.get('zinder_commit') != ZINDER_REVISION:
        parser.error('the fixture must identify Zinder commit ' + ZINDER_REVISION)
    health = ready.get('health')
    if not isinstance(health, dict) or any(
            not isinstance(health.get(role), dict)
            or health[role].get('git_commit') != ZINDER_REVISION
            for role in ('index', 'serve')):
        parser.error('the fixture health receipt must identify the pinned commit for index and serve')
    revision = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    if args.expected_zallet_revision and revision != args.expected_zallet_revision:
        parser.error('Zallet source revision differs from --expected-zallet-revision')
    runner = args.runner_root.resolve()
    runner_revision = subprocess.check_output(['git', '-C', str(runner), 'rev-parse', 'HEAD'], text=True).strip()
    if runner_revision != RUNNER_REVISION:
        parser.error('use the published lifecycle runner revision ' + RUNNER_REVISION)
    interpreter = Path(sys.executable).resolve()
    adapter = Path(__file__).with_name('native_wallet_lifecycle.py').resolve()
    templates = adapter.parents[1] / 'defaults/zallet'
    client = args.backend_binary.resolve() if args.backend_binary else root / 'backends/zinder/target/debug/zallet-zinder'
    launcher = root / 'target/debug/zallet'
    inputs = [interpreter, Path('/usr/bin/script').resolve(), adapter, Path(__file__).resolve(), client, launcher,
              runner / 'scripts/run-wallet-lifecycle.py', runner / 'scripts/run-benchmark-campaign.py',
              templates.parent.parent / 'rpc-tests/test_framework/util.py',
              receipt, templates / 'zallet.toml', templates / 'encryption-identity.txt']

    def command(step):
        return {'command': [str(interpreter), str(adapter), '--zallet-root', str(root),
                            '--template-dir', str(templates), '--backend-binary', str(client), step, '--scratch', '{scratch}',
                            '--report', '{report}', '--endpoint', '{endpoint}',
                            '--node', ready['node_rpc']],
                'expect': {'/assertions/' + step: True}}

    case = {'wallet': 'zallet', 'version': revision,
            'variant': 'ordinary' if args.backend_binary else 'certification', 'network': 'zcash-regtest', 'implementation': 'app',
            'interface': 'native-wallet-query', 'source_revision': revision, 'endpoint': ready['native_wallet_query'],
            'require_no_fallback': True, 'restart_scope': 'process-restart',
            'client': {'path': str(client), 'sha256': digest(client)},
            'inputs': {str(path): digest(path) for path in inputs},
            'steps': {step: command(step) for step in STEPS}, 'cleanup': command('cleanup')}
    args.output.write_text(json.dumps({'schema_version': 2, 'timeout_seconds': 360,
                                     'cases': {'zallet-native': case}}, indent=2) + '\n')


if __name__ == '__main__':
    main()
