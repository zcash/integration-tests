#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

from decimal import Decimal

from test_framework.test_framework import BitcoinTestFramework
from test_framework.authproxy import JSONRPCException
from test_framework.util import (
    COIN,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    Pool,
    Receiver,
    Rescan,
    account_balance_zat,
    assert_equal,
    assert_raises_message,
    assert_true,
    shield_coinbase,
    unified_address_for,
    wait_and_assert_operationid_status,
    wait_for_account_balance,
    wait_for_tx_scanned,
    wait_for_wallet_sync,
)

# Test vector: Sapling extended spending key derived from seed [0; 32] for regtest.
REGTEST_SAPLING_KEY = "secret-extended-key-regtest1qqqqqqqqqqqqqq8n3zjjmvhhr854uy3qhpda3ml34haf0x388z5r7h4st4kpsf6qysqws3xh6qmha7gna72fs2n4clnc9zgyd22s658f65pex4exe56qjk5pqj9vfdq7dfdhjc2rs9jdwq0zl99uwycyrxzp86705rk687spn44e2uhm7h0hsagfvkk4n7n6nfer6u57v9cac84t7nl2zth0xpyfeg0w2p2wv2yn6jn923aaz0vdaml07l60ahapk6efchyxwysrvjsu94cs0"
REGTEST_SAPLING_ADDR = "zregtestsapling180m058urhazk8j98zvz9fsq5zd0vd9dpsc8c6ednwd2xkc3l8z9thmxsezepzx4aascp6acpzje"

# Amount funded to REGTEST_SAPLING_ADDR before the rescan-on-import scenarios.
FUND_AMOUNT = Decimal('1')
FUND_AMOUNT_ZAT = int(FUND_AMOUNT * COIN)

# Blocks mined on top of the funding tx, so that an import birthday can sit
# above the funding height and miss the note. Kept well under the 100-block
# window that zallet's steady-state sync covers, so that the rescan scenario
# exercises the rewind of recently scanned blocks.
FUNDING_DEPTH = 20

# Blocks mined between the rescan scenario and the fresh-import scenario, to
# move the funding note out of that 100-block window and into the range that
# zallet's history recovery scans. The two scenarios therefore find the note
# through different sync paths.
BURY_DEPTH = 100

# The birthday of the fresh import: the first block, so that the whole chain is
# scanned for the imported key.
EARLIEST_BIRTHDAY = 1

# Above any height this test reaches, to check that z_importkey rejects a
# start height beyond the chain tip.
HEIGHT_ABOVE_TIP = 999999

# A rescan value that z_importkey does not accept.
INVALID_RESCAN = 'invalid_rescan'

# A well-formed Sapling address whose key no wallet in this test holds.
UNKNOWN_SAPLING_ADDR = "zregtestsapling1qqqqqqqqqqqqqqqqqqcguyvaw2vjk4sdyeg0lc970u659lvhqq7t0np6hlup5lusxle7505hlz3"

# Amount of the send that checks whether an imported key can be spent from.
SPEND_AMOUNT = Decimal('0.0001')

# Importing a key triggers a background "history recovery" re-scan that
# re-enhances transactions across the finalized region; on a chain this size
# that can take a few minutes, and the wallet tip dips until it catches back up.
# Give the scan-dependent waits plenty of headroom over the 60s/120s defaults.
SCAN_TIMEOUT = 450


class WalletImportExportKeyTest(BitcoinTestFramework):

    def __init__(self):
        super().__init__()
        self.cache_behavior = 'clean'
        # Two wallets, each on its own zebrad node (num_wallets == num_nodes).
        # Wallet 0 is the funder and target of the "found immediately" cases;
        # wallet 1 is a bystander used for isolation and the rewind scenario. We
        # deliberately keep the node count low: a larger mesh regularly fails to
        # converge at setup because a freshly-added peer link is not yet
        # gossip-ready when the first block is mined (zebra #10329).
        self.num_nodes = 2
        self.num_wallets = 2

    def run_test(self):
        node0 = self.nodes[0]
        node1 = self.nodes[1]
        w0 = self.wallets[0]
        w1 = self.wallets[1]

        # ---- Phase A: fund the external Sapling address --------------------
        # Neither wallet holds REGTEST_SAPLING_KEY yet, so the funded note is
        # opaque to both until the key is imported.
        funding_height = self.fund_external_sapling_address()
        self.sync_all()
        wait_for_wallet_sync(node0, w0, timeout=SCAN_TIMEOUT)
        wait_for_wallet_sync(node1, w1, timeout=SCAN_TIMEOUT)

        # ---- Phase B: rescan="yes" rewinds to find a missed note -----------
        # Scenario (zallet #578): import the key into wallet 1 with a birthday
        # ABOVE the funding height, so the note is missed; then re-import the
        # same key with rescan="yes" from the funding height. The wallet rewinds
        # to just before that height, lowers the account's birthday to it, and
        # re-scans, surfacing the previously-missed note.
        before1 = {a['account_uuid'] for a in w1.z_listaccounts()}
        result1 = w1.z_importkey(
            REGTEST_SAPLING_KEY, Rescan.WHEN_KEY_IS_NEW, funding_height + 1)
        assert_equal(result1['address_type'], 'sapling')
        assert_equal(result1['address'], REGTEST_SAPLING_ADDR)
        imported1 = self.new_account(w1, before1)
        # The note sits below the import birthday, so the imported account starts
        # empty.
        assert_equal(
            account_balance_zat(w1, imported1, Pool.SAPLING), 0,
            "a note funded before the import birthday must NOT be seen yet")

        # Isolation: wallet 1 holds the key now, wallet 0 does not.
        self.assert_cannot_export_key(w0)

        # Re-import the SAME key with rescan="yes" from the funding height.
        before_rewind = {a['account_uuid'] for a in w1.z_listaccounts()}
        w1.z_importkey(REGTEST_SAPLING_KEY, Rescan.YES, funding_height)
        assert_equal({a['account_uuid'] for a in w1.z_listaccounts()}, before_rewind,
                     "re-importing a known key must not create a new account")
        self.mine_to_resume_sync(node0)
        assert_equal(
            wait_for_account_balance(w1, imported1, Pool.SAPLING, FUND_AMOUNT_ZAT,
                                     timeout=SCAN_TIMEOUT),
            FUND_AMOUNT_ZAT,
            "rescan='yes' should rewind and surface the previously-missed note")
        assert_equal(w1.z_exportkey(REGTEST_SAPLING_ADDR), REGTEST_SAPLING_KEY)

        # ---- Phase C: bury the funding note ---------------------------------
        node0.generate(BURY_DEPTH)
        wait_for_wallet_sync(node0, w0, timeout=SCAN_TIMEOUT)

        # ---- Phase D: fresh import with an early birthday finds the note ----
        # First, the input-validation cases, while wallet 0 still holds no key
        # (so start_height validation takes the new-key path).

        assert_raises_message(
            JSONRPCException, "Block height out of range",
            w0.z_importkey, REGTEST_SAPLING_KEY, Rescan.YES, HEIGHT_ABOVE_TIP)
        assert_raises_message(
            JSONRPCException, "Invalid rescan value",
            w0.z_importkey, REGTEST_SAPLING_KEY, INVALID_RESCAN)
        assert_raises_message(
            JSONRPCException, "Invalid spending key",
            w0.z_importkey, "not-a-valid-spending-key")
        assert_raises_message(
            JSONRPCException, "does not hold the spending key",
            w0.z_exportkey, UNKNOWN_SAPLING_ADDR)

        # Scenario (zallet #579): wallet 0 mined past the funding height while
        # holding no key for REGTEST_SAPLING_ADDR. Importing with an early
        # birthday must reload the keys and surface the now-historical note.
        before0 = {a['account_uuid'] for a in w0.z_listaccounts()}
        result0 = w0.z_importkey(
            REGTEST_SAPLING_KEY, Rescan.WHEN_KEY_IS_NEW, EARLIEST_BIRTHDAY)
        assert_equal(result0['address_type'], 'sapling')
        assert_equal(result0['address'], REGTEST_SAPLING_ADDR)
        imported0 = self.new_account(w0, before0)
        self.mine_to_resume_sync(node0)
        assert_equal(
            wait_for_account_balance(w0, imported0, Pool.SAPLING, FUND_AMOUNT_ZAT,
                                     timeout=SCAN_TIMEOUT),
            FUND_AMOUNT_ZAT,
            "a fresh import with an early birthday should find the historical note")

        # The imported key appears in listaddresses as a unified address with a
        # sapling receiver under the "imported_watchonly" source.
        assert_true(self.count_imported_sapling_uas(w0) == 1,
                    "Imported key should appear as exactly one imported_watchonly "
                    "unified address with a sapling receiver")

        # Importing the same key again succeeds and returns the same address,
        # without creating a duplicate account.
        before_reimport = {a['account_uuid'] for a in w0.z_listaccounts()}
        result0b = w0.z_importkey(REGTEST_SAPLING_KEY)
        assert_equal(result0b['address'], REGTEST_SAPLING_ADDR)
        assert_equal(result0b['address_type'], 'sapling')
        assert_equal({a['account_uuid'] for a in w0.z_listaccounts()}, before_reimport,
                     "re-importing a known key must not create a new account")
        assert_equal(self.count_imported_sapling_uas(w0), 1)

        # Export the key back from wallet 0.
        assert_equal(w0.z_exportkey(REGTEST_SAPLING_ADDR), REGTEST_SAPLING_KEY)

        # ---- Phase E: spending from an imported key ------------------------
        self.assert_spend_from_imported_key_fails(w0)

    # -- helpers ------------------------------------------------------------

    def mine_to_resume_sync(self, node):
        """Mine a block after an import that rewound the wallet.

        The rewind removes the wallet's most recent blocks, and zallet scans
        them again only once the chain tip changes (zcash/zallet#588). On a
        static regtest chain that never happens, so the wallet would stay
        behind the node and report none of the rescanned balance.
        """
        node.generate(1)

    def new_account(self, wallet, before_uuids):
        """Return the single account_uuid added since `before_uuids`.

        z_importkey returns only {address, address_type}, so the imported
        account is identified by diffing z_listaccounts() around the import.
        """
        new = {a['account_uuid'] for a in wallet.z_listaccounts()} - before_uuids
        assert_equal(len(new), 1,
                     "import should create exactly one new account, got %s" % new)
        return new.pop()

    def count_imported_sapling_uas(self, wallet):
        """Count imported_watchonly unified addresses with a sapling receiver."""
        count = 0
        for source in wallet.listaddresses():
            if source.get('source') != 'imported_watchonly':
                continue
            for ua_group in source.get('unified', []):
                for ua in ua_group.get('addresses', []):
                    if 'sapling' in ua.get('receiver_types', []):
                        count += 1
        return count

    def assert_cannot_export_key(self, wallet):
        """Assert `wallet` does not hold REGTEST_SAPLING_KEY's spending key."""
        assert_raises_message(
            JSONRPCException, "does not hold the spending key",
            wallet.z_exportkey, REGTEST_SAPLING_ADDR)

    def fund_external_sapling_address(self):
        """Fund REGTEST_SAPLING_ADDR with FUND_AMOUNT and return its block height.

        Wallet 0 (the "funder") shields its own mined coinbase, then sends
        FUND_AMOUNT from that Sapling balance to the external REGTEST_SAPLING_ADDR
        whose spending key no wallet holds yet. FUNDING_DEPTH blocks are mined
        afterwards.
        """
        funder = self.wallets[0]
        fnode = self.nodes[0]
        ftaddr = self.miner_addresses[0]

        self.sync_all()
        # Account 0 pre-exists and is seed-derived (i.e. spendable); remember it
        # so assert_spend_from_imported_key_fails can mint a valid destination
        # after the imported (non-spendable) account is added to this wallet.
        facct = funder.z_listaccounts()[0]['account_uuid']
        self.funder_acct = facct
        fua = unified_address_for(funder, facct, receivers=[Receiver.SAPLING])

        shield_coinbase(fnode, funder, ftaddr, fua, facct, Pool.SAPLING)

        # Send FUND_AMOUNT from the funder's Sapling to the external address.
        recipients = [{'address': REGTEST_SAPLING_ADDR, 'amount': FUND_AMOUNT}]
        opid = funder.z_sendmany(fua, recipients, MIN_CONFIRMATIONS, INTERNAL_FEE)
        fund_txid = wait_and_assert_operationid_status(funder, opid)
        assert_true(fund_txid is not None, "funding send should have succeeded")
        fnode.generate(1)
        wait_for_tx_scanned(funder, fund_txid)
        funding_height = fnode.getblockcount()

        fnode.generate(FUNDING_DEPTH)
        self.sync_all()
        return funding_height

    def assert_spend_from_imported_key_fails(self, wallet):
        """Spending from an imported key currently fails (suspected zallet bug).

        The imported account is stored as AccountPurpose::Spending
        { derivation: None }, and the spend path only rebuilds authority from
        seed + ZIP-32 derivation, so z_sendmany bails before signing. This is
        NOT part of zallet #578 (rescan-on-import); it is a separate bug tracked as
        zcash/zallet#582, where an imported *spending* key's funds cannot be
        spent. Asserted as a regression bracket: it should fail now, and once
        fixed this assertion flips. If it unexpectedly succeeds, fail loudly so
        we notice.
        """
        # Mint the destination on the wallet's own (seed-derived) account, not
        # the imported one, so the send can only fail on the *source* address.
        dest = unified_address_for(
            wallet, self.funder_acct, receivers=[Receiver.SAPLING])
        recipients = [{'address': dest, 'amount': SPEND_AMOUNT}]
        try:
            opid = wallet.z_sendmany(
                REGTEST_SAPLING_ADDR, recipients, MIN_CONFIRMATIONS, INTERNAL_FEE)
        except JSONRPCException as e:
            assert_true(
                "Invalid from address, no payment source found for address."
                in e.error['message'],
                "unexpected error spending from imported key: %s"
                % e.error['message'])
            return

        # No exception: the send was accepted. The suspected bug may be fixed —
        # surface that loudly so the regression bracket gets updated.
        assert_true(
            False,
            "z_sendmany from an imported key unexpectedly succeeded (opid=%s); "
            "the imported-key spend bug appears fixed — update this test." % opid)


if __name__ == '__main__':
    WalletImportExportKeyTest().main()
