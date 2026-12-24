#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .
"""Exercise Zallet recovery through a native Zinder endpoint on Regtest.

Covers live account creation, a transparent receive and spend, a reorg that
moves the spend to another block, a viewing-key import whose chain view expires
between two pages, and a rescan. Payments are checked in wallets that did not
create them, and every scanned block is checked against Zebra.
"""

import argparse
import json
import os
from decimal import Decimal
from pathlib import Path
import shutil
import sqlite3
import subprocess

from test_framework.native_zinder import (
    RPC_TIMEOUT_SECONDS,
    ZINDER_REVISION,
    Fixture,
    digest,
    git_revision,
    require,
    wait,
    write_json,
    write_wallet_conf,
)
from test_framework.util import (
    COIN,
    COINBASE_MATURITY,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    Pool,
    PrivacyPolicy,
    Receiver,
    ZALLET_RPC_DEFAULT_PASSWORD,
    ZALLET_RPC_DEFAULT_USERNAME,
    account_balance_zat,
    first_transparent_receiver,
    get_rpc_auth_proxy,
    unified_address_for,
    wait_and_assert_operationid_status,
    wait_for_account_spendable,
)

# The backend reads historical blocks in pages of this many.
FULL_BLOCK_PAGE_SIZE = 1_000
# Zallet scans this many blocks at the tip before it recovers older history.
STEADY_STATE_REGION_BLOCKS = 100
# One recovery batch must span both pages, so a page-2 expiry discards page 1.
RECOVER_BATCH_SIZE = 10_000
HISTORY_START_HEIGHT = 1
# One coinbase per shielding operation keeps proving work bounded.
SHIELDING_INPUT_LIMIT = 1
DEFAULT_MEMO = None
LIVE_ACCOUNT_ZEC = Decimal('0.005')
FUNDING_ZEC = Decimal('0.02')
SPEND_ZEC = Decimal('0.01')
SAPLING_ZEC = Decimal('0.03')
LIVE_ACCOUNT_NAME = 'Created while running'
HISTORY_RETRY_LOG = 'History recovery chain view became unavailable'
EXPIRED_VIEW_LOG = 'ViewExpired(ChainEpochPinUnavailable)'
RAW_TRANSACTION = 0
VERBOSE_TRANSACTION = 1
INCLUDE_ADDRESSES = False
RESCAN = 'yes'
INCOMING_VIEWING_KEY = False
# Distinct indices, because an index is bound to one receiver set.
SHIELDED_DIVERSIFIER = 20
SOURCE_DIVERSIFIER = 21
DESTINATION_DIVERSIFIER = 22


def zatoshis(amount):
    return int(amount * COIN)


class Wallet:
    """One Zallet data directory, and the process that currently serves it."""

    def __init__(self, fixture, launcher, root, recover_batch_size=None, copy_of=None):
        self.fixture = fixture
        self.launcher = launcher
        self.datadir = root
        self.log = root.with_suffix('.log')
        self.process = None
        self.rpc = None
        if copy_of is None:
            root.mkdir()
        else:
            shutil.copytree(copy_of.datadir, root)
        self.url = 'http://{}:{}@127.0.0.1:{}'.format(
            ZALLET_RPC_DEFAULT_USERNAME, ZALLET_RPC_DEFAULT_PASSWORD,
            write_wallet_conf(root, fixture.endpoint, recover_batch_size=recover_batch_size))
        if copy_of is None:
            self.command('init-wallet-encryption')

    def arguments(self, *command):
        return [str(self.launcher), '--datadir={}'.format(self.datadir),
                '--config={}'.format(self.datadir / 'zallet.toml'), *command]

    def command(self, *command):
        completed = subprocess.run(self.arguments(*command), stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=60)
        require(completed.returncode == 0,
                'zallet {} failed: {}'.format(command[0], completed.stderr))
        return completed.stdout.strip()

    def start(self, environment=None):
        with self.log.open('ab') as log:
            self.process = subprocess.Popen(
                self.arguments('start'), stdout=log, stderr=log,
                env=dict(os.environ, **(environment or {})))

        def ready():
            self.rpc = get_rpc_auth_proxy(self.url, 1, timeout=RPC_TIMEOUT_SECONDS)
            return self.rpc.getwalletinfo()
        self.wait(ready, 'wallet RPC')

    def stop(self):
        self.rpc.stop()
        require(self.process.wait(timeout=30) == 0, 'zallet did not stop cleanly')

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=30)

    def scanned_blocks(self):
        connection = sqlite3.connect('file:{}?mode=ro'.format(self.datadir / 'wallet.db'), uri=True)
        try:
            return {height: bytes(block_hash)[::-1].hex() for height, block_hash
                    in connection.execute('SELECT height, hash FROM blocks')}
        finally:
            connection.close()

    def wait(self, observe, description):
        """Like `wait`, but fail at once if the wallet process exits."""
        def running():
            require(self.process.poll() is None,
                    'zallet exited while waiting for ' + description)
            return observe()
        return wait(running, description)

    def wait_tip(self):
        """Wait until the wallet scanned the node's tip, but maybe not all history."""
        def reached():
            return (self.rpc.getwalletstatus().get('wallet_tip', {}).get('height')
                    == self.fixture.node.getblockcount())
        self.wait(reached, 'the wallet to reach the tip')

    def wait_synced(self):
        def synced():
            tip = self.fixture.node.getblockcount()
            status = self.rpc.getwalletstatus()
            return (status.get('wallet_tip', {}).get('height') == tip
                    and status.get('fully_synced_height') == tip)
        self.wait(synced, 'wallet sync')

    def require_canonical(self):
        """Require one scanned block per height, each with the node's hash."""
        tip = self.fixture.node.getblockcount()
        scanned = self.scanned_blocks()
        require(sorted(scanned) == list(range(HISTORY_START_HEIGHT, tip + 1)),
                'the wallet skipped blocks between {} and {}'.format(HISTORY_START_HEIGHT, tip))
        stale = [height for height, block_hash in scanned.items()
                 if self.fixture.node.getblockhash(height) != block_hash]
        require(not stale, 'the wallet kept blocks that are not on the node chain: {}'.format(stale))
        return {'first_height': HISTORY_START_HEIGHT, 'last_height': tip}

    def wait_transaction(self, account, txid, mined_height):
        """Wait until `account` lists `txid` at `mined_height`, and return the entry."""
        def matching():
            return [entry for entry in self.rpc.z_listtransactions(account)
                    if entry['txid'] == txid and entry.get('mined_height') == mined_height]
        entry, = self.wait(matching, 'transaction {} at height {}'.format(txid, mined_height))
        return entry

    def unspent_at(self, address):
        """The confirmed outputs at `address`, as (txid, zatoshis) pairs."""
        return [(output['txid'], output['valueZat'])
                for output in self.rpc.z_listunspent(MIN_CONFIRMATIONS)
                if output.get('address') == address]


class RangeRequests:
    """Block-range requests that the certification build writes to disk."""

    def __init__(self, directory, pause_start):
        directory.mkdir()
        self.directory = directory
        self.paused = directory / 'range-request-paused.json'
        self.environment = {
            'ZIT_RANGE_BARRIER_DIR': str(directory),
            'ZIT_RANGE_REQUEST_PAUSE_START_HEIGHT': str(pause_start),
        }

    def after(self, attempt=0):
        paths = self.directory.glob('range-request-attempt-*.json')
        requests = [json.loads(path.read_text(encoding='utf8')) for path in paths]
        return sorted((request for request in requests if request['attempt_number'] > attempt),
                      key=lambda request: request['attempt_number'])

    def resume(self):
        (self.directory / 'continue-range-request').touch()

    def from_start(self, attempt):
        """Requests after `attempt` that read history from its start."""
        return [request for request in self.after(attempt)
                if request['requested_start_height_inclusive'] == HISTORY_START_HEIGHT]


def create_live_account(fixture, wallet, seedfp, payer, source):
    """Create an account on a running wallet. Require the wallet to scan for it
    without a restart, and to keep it across one."""
    created = wallet.rpc.z_getnewaccount(LIVE_ACCOUNT_NAME, seedfp)['account_uuid']
    address = unified_address_for(
        wallet.rpc, created, SHIELDED_DIVERSIFIER, receivers=(Receiver.ORCHARD,))
    send(wallet, source, address, LIVE_ACCOUNT_ZEC, PrivacyPolicy.FULL_PRIVACY)
    fixture.mine(1)
    wallet.wait_synced()
    # A note is spendable only once the wallet found it while scanning its block.
    received = wait_for_account_spendable(wallet.rpc, created, Pool.IRONWOOD)
    require(received == zatoshis(LIVE_ACCOUNT_ZEC), 'the created account received another amount')
    wait_for_account_spendable(wallet.rpc, payer, Pool.IRONWOOD, min_zat=zatoshis(FUNDING_ZEC) + 1)
    before = wallet.rpc.z_listaccounts(INCLUDE_ADDRESSES)
    require(created in [account['account_uuid'] for account in before],
            'the created account is not listed')
    wallet.stop()
    wallet.start()
    wallet.wait_synced()
    require(wallet.rpc.z_listaccounts(INCLUDE_ADDRESSES) == before,
            'accounts changed across a restart')
    return created


class TransparentPayment:
    """A payment to one of the wallet's transparent addresses, and its spend."""

    def __init__(self, wallet, account, other_account, shielded):
        rpc = wallet.rpc
        self.account = account
        self.other_account = other_account
        self.shielded = shielded
        self.source = first_transparent_receiver(
            rpc, unified_address_for(rpc, account, SOURCE_DIVERSIFIER))
        self.destination = first_transparent_receiver(
            rpc, unified_address_for(rpc, other_account, DESTINATION_DIVERSIFIER))
        self.funding = None
        self.funding_height = None
        self.spend = None
        self.spend_height = None

    def verify(self, wallet):
        """Wait until `wallet` reports both transactions and the outputs they
        leave, and return the balance change of each account."""
        entries = [
            wallet.wait_transaction(self.account, self.funding, self.funding_height),
            wallet.wait_transaction(self.account, self.spend, self.spend_height),
            wallet.wait_transaction(self.other_account, self.spend, self.spend_height),
        ]
        wallet.wait(lambda: wallet.unspent_at(self.destination) == [(self.spend, zatoshis(SPEND_ZEC))],
                    'the output of the transparent spend')
        require(not wallet.unspent_at(self.source), 'the spent transparent output is still listed')
        require(entries[-1]['account_balance_delta'] == zatoshis(SPEND_ZEC),
                'the receiving account was credited another amount')
        return [entry['account_balance_delta'] for entry in entries]


def fund_account(fixture, wallet, miner_address, account, address):
    """Shield one coinbase output to `address`."""
    fixture.mine(1, miner_address)
    fixture.mine(COINBASE_MATURITY)
    wallet.wait_synced()
    shielding = wallet.rpc.z_shieldcoinbase(
        miner_address, address, INTERNAL_FEE, SHIELDING_INPUT_LIMIT, DEFAULT_MEMO,
        PrivacyPolicy.ALLOW_REVEALED_SENDERS)
    wait_and_assert_operationid_status(wallet.rpc, shielding['opid'])
    fixture.mine(1)
    wallet.wait_synced()
    wait_for_account_spendable(wallet.rpc, account, Pool.IRONWOOD, min_zat=zatoshis(FUNDING_ZEC) + 1)


def send(wallet, source, destination, amount, policy):
    return wait_and_assert_operationid_status(wallet.rpc, wallet.rpc.z_sendmany(
        source, [{'address': destination, 'amount': amount}],
        MIN_CONFIRMATIONS, INTERNAL_FEE, policy))


def spend_transparent(fixture, wallet, payment):
    """Receive on a transparent address, spend it, and restart while pending."""
    require(not wallet.unspent_at(payment.source), 'the transparent address was already funded')
    payment.funding = send(wallet, payment.shielded, payment.source, FUNDING_ZEC,
                           PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
    payment.funding_height = fixture.mine(1)
    wallet.wait_synced()
    received = wallet.wait(lambda: wallet.unspent_at(payment.source), 'the transparent output')
    require(received == [(payment.funding, zatoshis(FUNDING_ZEC))],
            'the received transparent output is wrong')

    payment.spend = send(wallet, payment.source, payment.destination, SPEND_ZEC,
                         PrivacyPolicy.ALLOW_FULLY_TRANSPARENT)
    require(payment.spend in fixture.node.getrawmempool(), 'the spend did not reach the node')
    wallet.stop()
    wallet.start()
    wallet.wait_transaction(payment.account, payment.spend, None)
    payment.spend_height = fixture.mine(1)
    wallet.wait_synced()
    payment.verify(wallet)


def move_spend(fixture, wallet, payment):
    """Replace the block that mined the spend with a branch that mines it one
    block later, and require the wallet to follow."""
    node = fixture.node
    height = payment.spend_height
    original = node.getblockhash(height)
    require(wallet.scanned_blocks().get(height) == original, 'the wallet did not scan the original block')
    raw = node.getrawtransaction(payment.spend, RAW_TRANSACTION, original)
    node.invalidateblock(original)
    wait(lambda: payment.spend not in node.getrawmempool(), 'the node to drop the disconnected spend')
    node.generate(1)
    replacement = node.getblockhash(height)
    require(payment.spend not in node.getblock(replacement)['tx'],
            'the first replacement block already mined the spend')
    fixture.wait_followed()
    wallet.wait(lambda: wallet.scanned_blocks().get(height) == replacement, 'the wallet to follow the reorg')
    wallet.wait_transaction(payment.account, payment.spend, None)
    require(not wallet.unspent_at(payment.destination), 'the output of the disconnected spend is still confirmed')
    # The wallet may have broadcast its own transaction again by now.
    if payment.spend not in node.getrawmempool():
        node.sendrawtransaction(raw)
    wait(lambda: payment.spend in node.getrawmempool(), 'the rebroadcast spend')
    payment.spend_height = fixture.mine(1)
    require(payment.spend_height == height + 1, 'the replacement branch has another length')
    mined_in = node.getblockhash(payment.spend_height)
    require(payment.spend in node.getblock(mined_in)['tx'], 'the replacement branch lacks the spend')

    wallet.wait_synced()
    payment.verify(wallet)
    require(wallet.rpc.getrawtransaction(payment.spend, VERBOSE_TRANSACTION)['blockhash'] == mined_in,
            'the wallet reports the invalidated block')
    return {'original_height': height, 'original_block': original,
            'new_height': payment.spend_height, 'new_block': mined_in}


def discover_payment(wallet, payment, expected_deltas):
    """Require a wallet that did not create the transactions to find them."""
    try:
        wallet.start()
        wallet.wait_synced()
        require(payment.verify(wallet) == expected_deltas,
                'the two wallets disagree about the balance changes')
        scanned = wallet.require_canonical()
        wallet.stop()
    finally:
        wallet.kill()
    return scanned


class SaplingPayment:
    """A payment to the Sapling address whose viewing key is imported."""

    def __init__(self, fixture, wallet, payer, recipient, source):
        address = wallet.rpc.z_getaddressforaccount(recipient, [Receiver.SAPLING])['address']
        receiver = wallet.rpc.z_listunifiedreceivers(address)[Receiver.SAPLING]
        wait_for_account_spendable(
            wallet.rpc, payer, Pool.IRONWOOD, min_zat=zatoshis(SAPLING_ZEC) + 1)
        self.txid = send(wallet, source, receiver, SAPLING_ZEC, PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        self.height = fixture.mine(1)
        require(self.height < HISTORY_START_HEIGHT + FULL_BLOCK_PAGE_SIZE,
                'the Sapling payment is not on the first history page')
        wallet.wait_synced()
        self.viewing_key = wallet.rpc.z_exportviewingkey(receiver, INCOMING_VIEWING_KEY)

    def verify(self, wallet):
        """Require the imported account to hold this payment and nothing else."""
        account, = wallet.rpc.z_listaccounts(INCLUDE_ADDRESSES)
        uuid = account['account_uuid']
        entry = wallet.wait_transaction(uuid, self.txid, self.height)
        require(entry['account_balance_delta'] == zatoshis(SAPLING_ZEC),
                'the imported account was credited another amount')
        require(len(wallet.rpc.z_listtransactions(uuid)) == 1,
                'the imported account lists other transactions')
        require(account_balance_zat(wallet.rpc, uuid, Pool.SAPLING) == zatoshis(SAPLING_ZEC),
                'the imported account has another Sapling balance')


def import_history(fixture, launcher, root, payment):
    """Import a key over a history of two pages, and expire the view between them."""
    end = HISTORY_START_HEIGHT + FULL_BLOCK_PAGE_SIZE + STEADY_STATE_REGION_BLOCKS + 1
    fixture.mine(max(0, end - fixture.node.getblockcount()))
    second_page = HISTORY_START_HEIGHT + FULL_BLOCK_PAGE_SIZE
    requests = RangeRequests(root / 'range-requests', second_page)
    wallet = Wallet(fixture, launcher, root / 'watcher', RECOVER_BATCH_SIZE)
    try:
        wallet.start(requests.environment)
        wallet.wait(lambda: wallet.rpc.getwalletstatus().get('wallet_tip'), 'the empty wallet to see the tip')
        imported = wallet.rpc.z_importviewingkey(payment.viewing_key, RESCAN, HISTORY_START_HEIGHT)
        require(imported['address_type'] == Receiver.SAPLING, 'the import returned another key type')

        wallet.wait(requests.paused.exists, 'the second history page')
        paused = json.loads(requests.paused.read_text(encoding='utf8'))
        first_page = [request for request in requests.after()
                      if request['requested_start_height_inclusive'] == HISTORY_START_HEIGHT
                      and request['requested_end_height_inclusive'] == second_page - 1
                      and request['chain_epoch_id'] == paused['chain_epoch_id']]
        require(first_page, 'the first page was not read from the view that is about to expire')
        require(HISTORY_START_HEIGHT not in wallet.scanned_blocks(),
                'the wallet stored the first page before it had the whole range')

        fixture.mine(1)
        fixture.restart_serve()
        # The first request after the restart may find a closed connection. Let the
        # tip scan take that error, so that the paused request meets the expired view.
        wallet.wait_tip()
        requests.resume()
        retried = wallet.wait(lambda: requests.from_start(paused['attempt_number']),
                              'history to be read again from its start')[0]
        require(retried['chain_epoch_id'] != paused['chain_epoch_id'], 'the retry reused the expired view')
        wallet.wait_synced()
        recovered = wallet.require_canonical()
        payment.verify(wallet)
        require(any(HISTORY_RETRY_LOG in line and EXPIRED_VIEW_LOG in line
                    for line in wallet.log.read_text(encoding='utf8').splitlines()),
                'history recovery did not report the expired view')

        wallet.stop()
    finally:
        wallet.kill()
    return {'expired_request': paused, 'retried_request': retried, 'recovered': recovered}


def rescan_history(fixture, launcher, root, payment):
    """Import a key from a height after its only payment, then rescan from the
    start. Only the rescan can find the payment."""
    wallet = Wallet(fixture, launcher, root / 'rescanner', RECOVER_BATCH_SIZE)
    try:
        wallet.start()
        wallet.wait_tip()
        wallet.rpc.z_importviewingkey(payment.viewing_key, RESCAN, payment.height + 1)
        wallet.wait_synced()
        account, = wallet.rpc.z_listaccounts(INCLUDE_ADDRESSES)
        require(not wallet.rpc.z_listtransactions(account['account_uuid']),
                'the wallet found the payment before the rescan')

        wallet.rpc.z_importviewingkey(payment.viewing_key, RESCAN, HISTORY_START_HEIGHT)
        payment.verify(wallet)
        wallet.wait_synced()
        rescanned = wallet.require_canonical()
        wallet.stop()
    finally:
        wallet.kill()
    return rescanned


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--zallet-root', type=Path, required=True)
    parser.add_argument('--backend-binary', type=Path, required=True,
                        help='zallet-zinder built with the bounded-scan-certification feature')
    parser.add_argument('--ready-receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True, help='new evidence directory')
    args = parser.parse_args()

    fixture = Fixture(args.ready_receipt)
    require(fixture.stores_full_blocks, 'the fixture must store full blocks')
    output = args.output.resolve()
    output.mkdir(mode=0o700)
    binaries = output / 'bin'
    binaries.mkdir()
    launcher = binaries / 'zallet'
    shutil.copy2(args.zallet_root / 'target/debug/zallet', launcher)
    shutil.copy2(args.backend_binary, binaries / 'zallet-zinder')
    evidence = {
        'zinder_revision': ZINDER_REVISION,
        'zallet_revision': git_revision(args.zallet_root),
        'binaries': {path.name: digest(path) for path in sorted(binaries.iterdir())},
        'status': 'failed',
    }

    wallet = Wallet(fixture, launcher, output / 'wallet')
    try:
        wallet.command('generate-mnemonic')
        miner_address = wallet.command('regtest', 'generate-account-and-miner-address')
        wallet.start()
        wallet.wait_synced()
        first, = wallet.rpc.z_listaccounts(INCLUDE_ADDRESSES)
        account = first['account_uuid']
        shielded = unified_address_for(
            wallet.rpc, account, SHIELDED_DIVERSIFIER, receivers=(Receiver.ORCHARD,))
        fund_account(fixture, wallet, miner_address, account, shielded)
        created = create_live_account(fixture, wallet, first['seedfp'], account, shielded)
        evidence['live_account'] = created

        payment = TransparentPayment(wallet, account, created, shielded)
        # The copy knows the addresses, but neither of the payments that follow.
        wallet.stop()
        discoverer = Wallet(fixture, launcher, output / 'discoverer', copy_of=wallet)
        wallet.start()

        spend_transparent(fixture, wallet, payment)
        evidence['reorg'] = move_spend(fixture, wallet, payment)
        evidence['transparent_payment'] = vars(payment)
        evidence['wallet_chain'] = wallet.require_canonical()
        evidence['discovered_chain'] = discover_payment(discoverer, payment, payment.verify(wallet))

        sapling = SaplingPayment(fixture, wallet, account, created, payment.shielded)
        evidence['sapling_payment'] = {'txid': sapling.txid, 'mined_height': sapling.height}
        wallet.stop()
        evidence['import'] = import_history(fixture, launcher, output, sapling)
        evidence['rescan'] = rescan_history(fixture, launcher, output, sapling)
        evidence['status'] = 'passed'
    except Exception as error:
        evidence['error'] = repr(error)
        fixture.save_logs(output)
        raise
    finally:
        wallet.kill()
        write_json(output / 'result.json', evidence)
    print(output / 'result.json')


if __name__ == '__main__':
    main()
