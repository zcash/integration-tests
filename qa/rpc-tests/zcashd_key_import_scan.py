#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

"""Fund zcashd fixture keys before migration and check who owns each credit."""

import os
import sqlite3

from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from typing import NamedTuple
from uuid import UUID

from test_framework.config import ZalletArgs
from test_framework.ufvk_decode import (
    sapling_dfvk_from_extfvk,
    sapling_dfvk_from_unified_fvk,
)
from test_framework.util import (
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    Pool,
    PrivacyPolicy,
    Receiver,
    assert_equal,
    assert_true,
    indexer_rpc_port,
    node_dir,
    rpc_port,
    shield_coinbase,
    start_wallet,
    stop_wallets,
    sync_blocks,
    update_zallet_conf,
    wait_and_assert_operationid_status,
    wait_for_account_spendable,
    wait_for_tx_scanned,
    wait_zallets,
    wallet_dir,
    wallet_rpc_port,
    zallet_binary,
    zat,
)
from test_framework.util_ironwood import IronwoodTestFramework
from test_framework.zcashd_migration import (
    ImportedKeyKind,
    load_manifest,
    load_phase_manifests,
    run_migration,
    shielded_account_keys,
    test_wallet_path,
)

# The NU6.2 fixture accounts start scanning at height 1. Earlier unified
# accounts can retain birthdays from the original chain (e.g. 1156 at NU5),
# beyond the payment on our short regtest chain.
NU6_2_PHASE = 9

# Distinct amounts make even an exchange of two credits detectable.
HD_AMOUNT = Decimal('0.01')
IMPORTED_AMOUNT = Decimal('0.02')
VIEW_ONLY_AMOUNT = Decimal('0.04')
UA_SAPLING_AMOUNT = Decimal('0.08')
UA_TRANSPARENT_AMOUNT = Decimal('0.16')

# Include the view-only account in the confirmed output inventory.
INCLUDE_WATCH_ONLY = True
NO_MAX_CONFIRMATIONS = None


class Payment(NamedTuple):
    address: str
    amount: Decimal
    dfvk: bytes
    pool: Pool
    watch_only: bool = False


def fixture_payments(funder) -> list[Payment]:
    phases = load_phase_manifests(test_wallet_path())
    phase = next(p for p in phases if p['phase'] == NU6_2_PHASE)
    hd = phase['viewing_keys']['sapling'][0]
    imported = phase['imported_keys'][ImportedKeyKind.SAPLING_SPENDING]
    viewing = phase['imported_keys'][ImportedKeyKind.SAPLING_VIEWING]

    # The builder indexes unified addresses under 'orchard'. Pay the two
    # bare receivers separately so UA preference cannot route to Ironwood.
    unified = phase['viewing_keys']['orchard'][0]
    receivers = funder.z_listunifiedreceivers(unified['address'])
    ua_dfvk = sapling_dfvk_from_unified_fvk(unified['viewing_key'])
    assert_true(ua_dfvk is not None, "Fixture UA lacks a Sapling key")
    return [
        Payment(hd['address'], HD_AMOUNT,
                sapling_dfvk_from_extfvk(hd['viewing_key']), Pool.SAPLING),
        Payment(imported['address'], IMPORTED_AMOUNT,
                sapling_dfvk_from_extfvk(imported['viewing_key']), Pool.SAPLING),
        Payment(viewing['address'], VIEW_ONLY_AMOUNT,
                sapling_dfvk_from_extfvk(viewing['key']), Pool.SAPLING, watch_only=True),
        Payment(receivers[Receiver.SAPLING], UA_SAPLING_AMOUNT, ua_dfvk, Pool.SAPLING),
        Payment(receivers[Receiver.P2PKH], UA_TRANSPARENT_AMOUNT, ua_dfvk, Pool.TRANSPARENT),
    ]


def expected_credits(conn, payments, funding_height):
    # Resolve owners independently of both RPC balances and account order.
    accounts, _ = shielded_account_keys(conn)
    birthdays = {str(UUID(bytes=uuid)): height for uuid, height in conn.execute(
        "SELECT uuid, birthday_height FROM accounts")}
    credits = Counter()
    for payment in payments:
        matches = accounts.get(payment.dfvk, [])
        assert_equal(1, len(matches), "Expected one owner for " + payment.address)
        account, has_spend_key = matches[0]
        assert_equal(not payment.watch_only, has_spend_key, payment.address)
        assert_true(birthdays[account] <= funding_height,
                    "Account %s birthday %d is after funding at %d" % (
                        account, birthdays[account], funding_height))
        credits[account, payment.pool, zat(payment.amount), payment.watch_only, payment.address] += 1
    # Only the two receivers of the same UA share an account.
    assert_equal(4, len({account for account, *_ in credits}))
    return credits


def check_funding_outputs(outputs, txid, credits):
    # Include all accounts and retain multiplicity to catch double credit.
    funded = [o for o in outputs if o['txid'] == txid]
    actual = Counter((o['account_uuid'], o['pool'], o['valueZat'], o['is_watch_only'], o.get('address'))
                     for o in funded)
    assert_equal(credits, actual, "Confirmed outputs of " + txid)
    assert_equal(len(funded), len({(o['pool'], o['outindex']) for o in funded}),
                 "Duplicate output index within a pool for " + txid)
    for output in funded:
        assert_true(output['confirmations'] >= MIN_CONFIRMATIONS,
                    "Insufficient confirmations for " + txid)


def check_balances(wallet, credits, txid):
    expected = defaultdict(Counter)
    for (account, pool, value, _, _), count in credits.items():
        expected[account][pool] += value * count

    # Wait for confirmation and witnesses, including for the viewing key.
    for account, pools in expected.items():
        for pool, value in pools.items():
            wait_for_account_spendable(wallet, account, pool, min_zat=value)
    rows = wallet.z_getbalances(MIN_CONFIRMATIONS)['accounts']
    outputs = wallet.z_listunspent(
        MIN_CONFIRMATIONS, NO_MAX_CONFIRMATIONS, INCLUDE_WATCH_ONLY)
    check_funding_outputs(outputs, txid, credits)

    # This fixture also has confirmed regular transparent outputs from prior
    # transactions. Include them across all accounts, excluding pending history.
    inventory = defaultdict(Counter)
    for output in outputs:
        inventory[output['account_uuid']][output['pool']] += output['valueZat']
    for account, pools in expected.items():
        assert_equal(pools, inventory[account], account + " funded outputs")

    def spendable(balance):
        return 0 if balance is None else balance['spendable']['valueZat']

    seen = set()
    for row in rows:
        account = row['account_uuid']
        assert_true(account not in seen, "Duplicate balance for " + account)
        seen.add(account)
        pools = inventory[account]
        for pool in Pool:
            balance = row.get(pool)
            if pool == Pool.TRANSPARENT and balance is not None:
                assert_equal(0, spendable(balance.get('coinbase')), account + " coinbase")
                balance = balance.get('regular')
            assert_equal(pools[pool], spendable(balance), "%s %s balance" % (account, pool))
        assert_equal(sum(pools.values()), spendable(row['total']), account + " total")
    assert_equal(set(), inventory.keys() - seen, "Missing balances for confirmed outputs")


class ZcashdKeyImportScanTest(IronwoodTestFramework):
    def run_test(self):
        # NU6.3 is active for the fixture's branch IDs. NU8 is unscheduled
        # so coinbase can still be shielded into Sapling.
        self.sync_all()
        node = self.nodes[0]
        funder = self.wallets[0]
        payments = fixture_payments(funder)
        account = funder.z_listaccounts()[0]['account_uuid']
        source = funder.z_getaddressforaccount(account, [Receiver.SAPLING])['address']
        shield_coinbase(node, funder, self.miner_addresses[0], source, account, Pool.SAPLING)
        recipients = [{'address': p.address, 'amount': p.amount} for p in payments]
        opid = funder.z_sendmany(source, recipients, MIN_CONFIRMATIONS, INTERNAL_FEE,
                                PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        txid = wait_and_assert_operationid_status(funder, opid)
        node.generate(MIN_CONFIRMATIONS)
        wait_for_tx_scanned(funder, txid)
        funding_height = node.getblockcount()

        # The harness pairs wallet i with node i. Keep the same chain and
        # port, but retire the funding wallet before creating the recipient.
        stop_wallets(self.wallets)
        wait_zallets()

        # --no-scan retains mined heights from the original wallet. They
        # extend the scan queue past the payment block, so give the new
        # chain enough blocks for the recipient to reach its wallet tip.
        fixture_height = load_manifest(test_wallet_path())['final_chain_height']
        if funding_height < fixture_height:
            node.generate(fixture_height - funding_height)

        tmpdir = self.options.tmpdir
        datadir = wallet_dir(tmpdir, 0)
        os.rename(datadir, os.path.join(tmpdir, "funder"))
        args = ZalletArgs(activation_heights=self.activation_heights)
        update_zallet_conf(datadir, rpc_port(0), wallet_rpc_port(0), args,
                           indexer_port=indexer_rpc_port(0), zebra_state_dir=node_dir(tmpdir, 0))
        run_migration(zallet_binary(), datadir, os.path.join(test_wallet_path(), 'wallet.dat'))
        with closing(sqlite3.connect(os.path.join(datadir, 'wallet.db'))) as conn:
            expected = expected_credits(conn, payments, funding_height)

        wallet = start_wallet(0, tmpdir, zallet_args=args)
        self.wallets.append(wallet)
        sync_blocks(self.nodes, self.wallets, timeout=300)

        check_balances(wallet, expected, txid)


if __name__ == '__main__':
    ZcashdKeyImportScanTest().main()
