#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .
"""Shared support for scenarios that run on Zinder's disposable Regtest fixture."""

import hashlib
import json
from pathlib import Path
import shutil
import socket
import subprocess
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request

import toml

from .authproxy import JSONRPCException as WalletRpcError
from .config import render_regtest_nuparams
from .proxy import JSONRPCException as NodeRpcError
from .util import get_rpc_proxy

# The commit of Zinder v1.0.0-beta.1.
ZINDER_REVISION = '77f9ddd2a8600244486706f6c5aa93b01419e661'
# The fixture's schedule. Canopy and earlier activate at height 1.
ACTIVATION_HEIGHTS = {
    'NU5': 2, 'NU6': 3, 'NU6.1': 4, 'NU6.2': 5, 'NU6.3': 6, 'NU7': 140,
}
TEMPLATE_DIR = Path(__file__).resolve().parents[2] / 'defaults/zallet'

TIMEOUT_SECONDS = 180
RPC_TIMEOUT_SECONDS = 60
POLL_SECONDS = 0.2
# Zebra mines a request's blocks before it answers, so keep requests short.
MINING_BATCH_SIZE = 100


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait(observe, description):
    """Poll `observe` until it returns a truthy value, and return that value."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    last_error = None
    while time.monotonic() < deadline:
        try:
            observed = observe()
            if observed:
                return observed
        except (OSError, NodeRpcError, WalletRpcError) as error:
            last_error = error
        time.sleep(POLL_SECONDS)
    raise RuntimeError('timed out waiting for {}: {}'.format(description, last_error))


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def git_revision(root):
    return subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()


def write_json(path, document):
    Path(path).write_text(json.dumps(document, indent=2) + '\n', encoding='utf8')


def loopback_http(url):
    """Return `url` if it is a plain loopback HTTP endpoint. Scenarios mine and
    spend, so they must never reach a public one."""
    endpoint = urlsplit(url)
    if (endpoint.scheme != 'http' or endpoint.hostname != '127.0.0.1'
            or endpoint.port is None or endpoint.username is not None
            or endpoint.password is not None or endpoint.path not in ('', '/')
            or endpoint.query or endpoint.fragment):
        raise ValueError('only dedicated loopback HTTP endpoints are supported')
    return url


def read_receipt(path):
    """Read a fixture readiness receipt, and require the pinned Zinder release."""
    ready = json.loads(Path(path).read_text(encoding='utf8'))
    require(ready.get('zinder_commit') == ZINDER_REVISION,
            'the fixture must run Zinder commit ' + ZINDER_REVISION)
    health = ready.get('health') or {}
    require(all((health.get(role) or {}).get('git_commit') == ZINDER_REVISION
                for role in ('index', 'serve')),
            'the running index and serve processes must report the pinned commit')
    return ready


def write_wallet_conf(datadir, endpoint, template_dir=TEMPLATE_DIR, recover_batch_size=None):
    """Configure the wallet in `datadir` for the native Zinder backend, and
    return the free loopback port that its RPC server binds."""
    datadir = Path(datadir)
    conf = toml.load(Path(template_dir) / 'zallet.toml')
    conf['backend'] = 'zinder'
    conf['zinder'] = {'wallet_query_endpoint': endpoint}
    conf['consensus']['regtest_nuparams'] = render_regtest_nuparams(ACTIVATION_HEIGHTS)
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        port = reservation.getsockname()[1]
    conf['rpc']['bind'] = ['127.0.0.1:{}'.format(port)]
    identity = datadir / 'encryption-identity.txt'
    shutil.copyfile(Path(template_dir) / 'encryption-identity.txt', identity)
    conf['keystore']['encryption_identity'] = str(identity)
    if recover_batch_size is not None:
        conf['sync'] = {'recover_batch_size': recover_batch_size}
    (datadir / 'zallet.toml').write_text(toml.dumps(conf), encoding='utf8')
    return port


class Fixture:
    """The node and Zinder services described by a readiness receipt."""

    def __init__(self, receipt):
        ready = read_receipt(receipt)
        self.endpoint = loopback_http(ready['native_wallet_query'])
        self.serve_ops = loopback_http(ready['serve_ops'])
        self.project = ready['project']
        self.stores_full_blocks = ready['raw_blob_policy'] == 'all'
        self.node = get_rpc_proxy(loopback_http(ready['node_rpc']), 0, timeout=RPC_TIMEOUT_SECONDS)

    def wait_followed(self):
        """Wait until Zinder serves the node's tip."""
        def followed():
            try:
                with urllib.request.urlopen(self.serve_ops + '/readyz', timeout=5) as response:
                    readiness = json.load(response)
            except urllib.error.HTTPError:
                return False
            return (readiness.get('status') == 'ready'
                    and readiness.get('current_height') == self.node.getblockcount())
        wait(followed, 'Zinder to follow the node')

    def mine(self, count, address=None):
        while count > 0:
            batch = min(count, MINING_BATCH_SIZE)
            if address is None:
                self.node.generate(batch)
            else:
                self.node.generatetoaddress(batch, address)
            count -= batch
        self.wait_followed()
        return self.node.getblockcount()

    def containers(self, service=None):
        filters = ['label=com.docker.compose.project=' + self.project]
        if service is not None:
            filters.append('label=com.docker.compose.service=' + service)
        return subprocess.check_output(
            ['docker', 'ps', '--all', '--format', '{{.Names}}',
             *(argument for entry in filters for argument in ('--filter', entry))],
            text=True).split()

    def restart_serve(self):
        """Drop the server's in-memory chain views, so a pinned view expires."""
        container, = self.containers('zinder-serve')
        subprocess.run(['docker', 'restart', '--time', '5', container],
                       check=True, stdout=subprocess.DEVNULL)
        self.wait_followed()

    def save_logs(self, directory):
        """Save the node and Zinder logs, to tell their failures from the wallet's."""
        for container in self.containers():
            with (Path(directory) / (container + '.log')).open('wb') as log:
                subprocess.run(['docker', 'logs', container], check=False,
                               stdout=log, stderr=subprocess.STDOUT)
