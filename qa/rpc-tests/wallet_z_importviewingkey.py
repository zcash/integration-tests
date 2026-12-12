#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Test z_importviewingkey RPC against the Z3 stack (zebrad + zallet).
#
# Alice holds the spending keys and funds four of her accounts. Bob imports
# their viewing keys, as unified full viewing keys and as a Sapling extended
# full viewing key, into a wallet that is already running, and must see each
# account's history without a restart and without a new block being mined.
#
# Most of the funds are buried only a few blocks deep, so the rescan an import
# triggers falls inside the range closest to the chain tip. A running wallet
# used to leave that part of a queued rescan unscanned until about 100 more
# blocks had been mined (zcash/zallet#588). Two payments lie deeper than that,
# where only a rescan from an early enough height finds them: a running wallet
# did not rescan at all for a key it already had (zcash/zallet#578).
#

from decimal import Decimal

from test_framework.config import ZebraArgs
from test_framework.test_framework import BitcoinTestFramework
from test_framework.ufvk_decode import orchard_only_ufvk
from test_framework.util import (
    MIN_CONFIRMATIONS,
    INTERNAL_FEE,
    Pool,
    PrivacyPolicy,
    Receiver,
    RpcProxy,
    account_balance_zat,
    assert_equal,
    assert_in_message,
    expect_rpc_error,
    nu_activation_all_at_1,
    shield_coinbase,
    start_nodes,
    stop_wallets,
    unified_address_for,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_account_balance,
    wait_for_tx_scanned,
    wait_for_wallet_status_synced,
    wait_zallets,
    zat,
)

# Every pool a unified full viewing key of these wallets can see.
VIEWED_POOLS = (Pool.TRANSPARENT, Pool.SAPLING, Pool.ORCHARD)

# What Alice pays into each account before Bob imports its viewing key. The
# amounts are all different, so a balance Bob reports identifies the note it
# came from.
SAPLING_KEY_AMOUNT = Decimal('2')
UFVK_ORCHARD_AMOUNT = Decimal('3')
UFVK_SAPLING_AMOUNT = Decimal('1.5')
UFVK_TRANSPARENT_AMOUNT = Decimal('0.75')
NO_RESCAN_HISTORIC_AMOUNT = Decimal('1.25')
NO_RESCAN_LATER_AMOUNT = Decimal('0.5')
START_HEIGHT_EARLIER_AMOUNT = Decimal('0.6')
START_HEIGHT_LATER_AMOUNT = Decimal('0.4')

# How deep the funds are buried when Bob imports the keys. Small on purpose: it
# keeps the whole rescan inside the blocks nearest the tip, which is the range
# zcash/zallet#588 left unscanned on a running wallet.
BURIAL_DEPTH = 5

# How many blocks separate the two payments that only a rescan from an early
# enough height may find from everything else. A running wallet scans the 100
# blocks nearest the tip again when it gets a new key, whatever birthday the
# import gave it, so these payments have to lie below that range for
# `rescan="no"` and `startHeight` to be told apart from a full rescan.
HISTORIC_DEPTH = 110

# The policy strings z_importviewingkey accepts for its `rescan` argument.
RESCAN_YES = 'yes'
RESCAN_NO = 'no'
RESCAN_WHEN_KEY_IS_NEW = 'whenkeyisnew'

# A `rescan` argument that is not one of the accepted policies.
RESCAN_INVALID = 'always'

# The lowest `startHeight`, rescanning the whole chain.
START_HEIGHT_GENESIS = 0

# A `startHeight` above the largest block height Zcash can represent.
START_HEIGHT_OUT_OF_RANGE = 999999999

# The `address_type` z_importviewingkey reports for each kind of key.
ADDRESS_TYPE_SAPLING = 'sapling'
ADDRESS_TYPE_UNIFIED = 'unified'

# Viewing keys for mainnet, which a regtest wallet must refuse. They are the
# keys of ZIP 32 account 0 of the seed made of 32 bytes of 0x07.
MAINNET_UFVK = (
    'uview1h33e92pf0xut2lw9ppvd92tnj9r9d4zwusxzs3389ldgry0ztdtch0'
    'v24hlmerxzrwc9zn6683ff2aq69pgp76auskwulgm0ydjha3v2ta60jc37mw'
    '24ax3l5cepzftwtq22kk88cqx27rsvyxml2q78qv2vvjnf0j6z8cfnrd3m0n'
    'gzzst6j2gypmz2k6xjnp35q0qvkl8gwa9j2c7rr2erqc6klukm957srfryt8'
    'afj7jh0ea5jaxf98ea9hgfstyefpgp0uf67v4rn2uxj7xrrq3rjg70drgawf'
    'y2u3mrpyf8c3727a7wn4wwje749ayw7kkn46cpzh6wjnpalzvpa7r9dhrcn2'
    'lz3nuephc2ywfeqfn5gz84w82y8jtm6hypk5zfjpflkqpan6en9u9yyg65tf'
    '0l4x3r2ckzylfp7p4f8jk8wx3r39s800dzm7wendqsl48n42rc4ctq83rr8w'
    'jumhrmhpqeuzf3g8dnvmqse5vayduy')
MAINNET_SAPLING_EXTFVK = (
    'zxviews1qwnm7hz6qqqqpqr7gh7ns8cgukjnpg0w3ss2uz07d0p99r229v62'
    'tzctemqqlwzynun6n4d0mja26yxwtakek7guzfz7f0nquwfgkja50pxd4zzl'
    '9rv7s3ldkdsg2negppw8fv7cqglg9s4mxhn43ek3zhkfd3pjp7fu4c7lupp7'
    'ygrwz5p7zc8s44ps77rzwyvk3gy7ufnwkf2ch8zj6ug3rzhh8y8w4g05l68z'
    'rpgkjqt2qgfnvy928kufvs3az035f4ruwsfvkkgsvju7m')

# How long to wait for a rescan that needs no new block. The rescan covers only
# a few hundred regtest blocks, so this is generous.
RESCAN_TIMEOUT_SECS = 120


class WalletZImportViewingKeyTest(BitcoinTestFramework):
    """
    Test the z_importviewingkey RPC method.

    Uses 2 nodes and 2 wallets:
      - wallet 0 (alice): holds the spending keys, funds the accounts
      - wallet 1 (bob):   imports viewing keys for watch-only access
    """

    def __init__(self):
        super().__init__()
        self.num_nodes = 2
        self.num_wallets = 2
        self.cache_behavior = 'clean'

    def setup_nodes(self):
        args = [
            ZebraArgs(
                miner_address=addr,
                activation_heights=nu_activation_all_at_1(),
            ) for addr in self.miner_addresses
        ]
        return start_nodes(self.num_nodes, self.options.tmpdir, args)

    def pay(self, source_ua: str, address: str, amount: Decimal) -> int:
        """Pay `amount` from Alice's `source_ua` to `address`, mine it, and
        return the height of the block it was mined in."""
        alice = self.wallets[0]
        opid = alice.z_sendmany(
            source_ua, [{'address': address, 'amount': amount}],
            MIN_CONFIRMATIONS, INTERNAL_FEE, PrivacyPolicy.NO_PRIVACY)
        txid = wait_and_assert_operationid_status(alice, opid)
        self.nodes[0].generate(1)
        self.sync_all()
        wait_for_tx_scanned(alice, txid)
        wait_account_settled(alice, self.funding_account)
        return self.nodes[0].getblockcount()

    def import_new_key(self, vkey: str, *args) -> tuple[dict, str]:
        """Import a viewing key Bob does not have yet. Returns the RPC result
        and the UUID of the account the import created."""
        bob = self.wallets[1]
        before = {a['account_uuid'] for a in bob.z_listaccounts()}
        result = bob.z_importviewingkey(vkey, *args)
        created = [a['account_uuid'] for a in bob.z_listaccounts()
                   if a['account_uuid'] not in before]
        assert_equal(1, len(created), "the import should create one account")
        return result, created[0]

    def assert_already_tracked(self, vkey: str, expected: dict, *args) -> None:
        """Import a viewing key Bob already tracks, and check that it reports
        `expected` and leaves his accounts as they were."""
        bob = self.wallets[1]
        before = bob.z_listaccounts()
        assert_equal(expected, bob.z_importviewingkey(vkey, *args))
        assert_equal(before, bob.z_listaccounts())

    def assert_bob_sees_only(self, bob_account: str, expected: dict) -> None:
        """Block until Bob's `bob_account` holds exactly `expected` (zatoshis
        by pool) and nothing in any other pool, without a new block being
        mined, and check that it still does once his wallet reports itself
        fully synced."""
        node = self.nodes[1]
        bob = self.wallets[1]
        tip = node.getblockcount()
        for pool in VIEWED_POOLS:
            wait_for_account_balance(
                bob, bob_account, pool, expected.get(pool, 0),
                timeout=RESCAN_TIMEOUT_SECS)
        wait_for_wallet_status_synced(node, bob, timeout=RESCAN_TIMEOUT_SECS)
        for pool in VIEWED_POOLS:
            assert_equal(expected.get(pool, 0),
                         account_balance_zat(bob, bob_account, pool))
        assert_equal(tip, node.getblockcount(),
                     "the history must appear without a new block")

    def assert_bob_sees(self, bob_account: str, alice_account: str,
                        expected: dict) -> None:
        """Like `assert_bob_sees_only`, and also check that `expected` is
        everything Alice holds in `alice_account`."""
        alice = self.wallets[0]
        self.assert_bob_sees_only(bob_account, expected)
        for pool in VIEWED_POOLS:
            assert_equal(expected.get(pool, 0),
                         account_balance_zat(alice, alice_account, pool))

    def restart_bob(self) -> RpcProxy:
        """Stop and restart both wallets on their existing databases and block
        until Bob's reports itself fully synced. Returns Bob's new handle."""
        stop_wallets(self.wallets)
        wait_zallets()
        self.wallets = self.setup_wallets()
        self.sync_all()
        wait_for_wallet_status_synced(
            self.nodes[1], self.wallets[1], timeout=RESCAN_TIMEOUT_SECS)
        return self.wallets[1]

    def run_test(self):
        node = self.nodes[0]
        alice = self.wallets[0]
        bob = self.wallets[1]

        self.sync_all()

        # ----- Alice's accounts -----

        # The account created at wallet initialisation holds the coinbase, and
        # pays every other amount in this test from its Orchard balance.
        self.funding_account = alice.z_listaccounts()[0]['account_uuid']
        funding_ua = alice.z_getaddressforaccount(
            self.funding_account, [Receiver.ORCHARD])['address']

        def new_account(name: str) -> tuple[str, dict]:
            """Create an account for Alice. Returns its UUID and one receiver
            of each type that its viewing keys cover.

            The Sapling receiver comes from an address of its own. Only about
            half of all diversifier indices have a Sapling receiver, and an
            address with a transparent receiver must stay inside the
            transparent gap window, so asking for both at once fails whenever
            the account's first valid Sapling index lies beyond that window.
            """
            uuid = alice.z_getnewaccount(name)['account_uuid']
            receivers = {}
            for requested in ([Receiver.ORCHARD, Receiver.P2PKH],
                              [Receiver.SAPLING]):
                ua = unified_address_for(alice, uuid, receivers=requested)
                receivers.update(alice.z_listunifiedreceivers(ua))
                receivers.setdefault('unified', ua)
            return uuid, receivers

        # Viewed through its Sapling extended full viewing key.
        sapling_account, sapling_addrs = new_account('sapling-key')
        # Viewed through its unified full viewing key, in all three pools.
        ufvk_account, ufvk_addrs = new_account('ufvk')
        # Imported with rescan="no", then rescanned as a key Bob already has.
        no_rescan_account, no_rescan_addrs = new_account('no-rescan')
        # Imported with a start height between two of its payments.
        start_height_account, start_height_addrs = new_account('start-height')

        sapling_extfvk = alice.z_exportviewingkey(sapling_addrs[Receiver.SAPLING])
        sapling_account_ufvk = alice.z_exportviewingkey(sapling_addrs['unified'])
        ufvk = alice.z_exportviewingkey(ufvk_addrs['unified'])
        ufvk_sapling_extfvk = alice.z_exportviewingkey(ufvk_addrs[Receiver.SAPLING])
        export_incoming = True
        uivk = alice.z_exportviewingkey(ufvk_addrs['unified'], export_incoming)
        no_rescan_ufvk = alice.z_exportviewingkey(no_rescan_addrs['unified'])
        start_height_ufvk = alice.z_exportviewingkey(start_height_addrs['unified'])

        # ----- Fund them, then bury the funds a few blocks deep -----

        print("Funding Alice's accounts...")
        shield_coinbase(node, alice, self.miner_addresses[0], funding_ua,
                        self.funding_account, Pool.ORCHARD)
        self.sync_all()

        # These two payments end up below the range a running wallet scans
        # again for a new key, so only a rescan that reaches their heights
        # finds them.
        self.pay(funding_ua, no_rescan_addrs[Receiver.ORCHARD],
                 NO_RESCAN_HISTORIC_AMOUNT)
        self.pay(funding_ua, start_height_addrs[Receiver.ORCHARD],
                 START_HEIGHT_EARLIER_AMOUNT)
        node.generate(HISTORIC_DEPTH)
        self.sync_all()

        self.pay(funding_ua, sapling_addrs[Receiver.SAPLING], SAPLING_KEY_AMOUNT)
        self.pay(funding_ua, ufvk_addrs[Receiver.ORCHARD], UFVK_ORCHARD_AMOUNT)
        self.pay(funding_ua, ufvk_addrs[Receiver.SAPLING], UFVK_SAPLING_AMOUNT)
        self.pay(funding_ua, ufvk_addrs[Receiver.P2PKH], UFVK_TRANSPARENT_AMOUNT)
        later_payment_height = self.pay(
            funding_ua, start_height_addrs[Receiver.ORCHARD],
            START_HEIGHT_LATER_AMOUNT)

        node.generate(BURIAL_DEPTH)
        self.sync_all()
        wait_for_wallet_status_synced(self.nodes[1], bob)

        # ================================================================
        # Test 1: keys the wallet must refuse, leaving it unchanged
        # ================================================================
        print("Test 1: invalid viewing keys and arguments are rejected...")
        accounts_before = bob.z_listaccounts()

        for not_a_key in ['', 'not-a-valid-key', ufvk_addrs['unified'],
                          ufvk_addrs[Receiver.SAPLING], ufvk[:-1]]:
            assert_in_message(
                expect_rpc_error(bob.z_importviewingkey, not_a_key),
                "Invalid viewing key")

        assert_in_message(
            expect_rpc_error(bob.z_importviewingkey, uivk),
            "unified incoming viewing keys are not supported")

        for other_network_key in [MAINNET_UFVK, MAINNET_SAPLING_EXTFVK]:
            assert_in_message(
                expect_rpc_error(bob.z_importviewingkey, other_network_key),
                "Invalid viewing key")

        for key in [ufvk, sapling_extfvk]:
            assert_in_message(
                expect_rpc_error(bob.z_importviewingkey, key, RESCAN_INVALID),
                "Invalid rescan value")
            assert_in_message(
                expect_rpc_error(bob.z_importviewingkey, key, RESCAN_YES,
                                 START_HEIGHT_OUT_OF_RANGE),
                "Block height out of range")

        assert_equal(accounts_before, bob.z_listaccounts())
        print("  PASSED")

        # ================================================================
        # Test 2: a new Sapling extended full viewing key
        # ================================================================
        print("Test 2: import a Sapling extended full viewing key...")
        sapling_result, bob_sapling_account = self.import_new_key(sapling_extfvk)
        assert_equal(ADDRESS_TYPE_SAPLING, sapling_result['address_type'])
        # The key's default address is a bare Sapling address the same account
        # of Alice's also recognises.
        assert_equal(
            sapling_extfvk,
            alice.z_exportviewingkey(sapling_result['address']))
        assert_equal(['address', 'address_type'], sorted(sapling_result))

        # The key sees the account's Sapling funds only.
        self.assert_bob_sees(bob_sapling_account, sapling_account,
                             {Pool.SAPLING: zat(SAPLING_KEY_AMOUNT)})
        print("  PASSED")

        # ================================================================
        # Test 3: a new unified full viewing key
        # ================================================================
        print("Test 3: import a unified full viewing key...")
        ufvk_result, bob_ufvk_account = self.import_new_key(ufvk)
        assert_equal(ADDRESS_TYPE_UNIFIED, ufvk_result['address_type'])
        assert_equal(['address', 'address_type'], sorted(ufvk_result))
        # The default unified address has a receiver for each component of the
        # key, and belongs to the same account of Alice's.
        assert_equal(
            sorted([Receiver.ORCHARD, Receiver.SAPLING, Receiver.P2PKH]),
            sorted(bob.z_listunifiedreceivers(ufvk_result['address'])))
        assert_equal(
            ufvk_sapling_extfvk,
            alice.z_exportviewingkey(
                bob.z_listunifiedreceivers(ufvk_result['address'])[Receiver.SAPLING]))
        # Bob can export the key he imported.
        assert_equal(ufvk, bob.z_exportviewingkey(ufvk_result['address']))

        self.assert_bob_sees(bob_ufvk_account, ufvk_account, {
            Pool.ORCHARD: zat(UFVK_ORCHARD_AMOUNT),
            Pool.SAPLING: zat(UFVK_SAPLING_AMOUNT),
            Pool.TRANSPARENT: zat(UFVK_TRANSPARENT_AMOUNT),
        })
        print("  PASSED")

        # ================================================================
        # Test 4: importing a key the wallet already tracks changes nothing
        # ================================================================
        print("Test 4: re-importing tracked keys is idempotent...")
        for policy in [(), (RESCAN_WHEN_KEY_IS_NEW,), (RESCAN_NO,),
                       (RESCAN_NO, START_HEIGHT_GENESIS)]:
            self.assert_already_tracked(sapling_extfvk, sapling_result, *policy)
            self.assert_already_tracked(ufvk, ufvk_result, *policy)

        # The Sapling component of a unified key Bob tracks is tracked too. It
        # reports that component's own default address.
        component_result = bob.z_importviewingkey(ufvk_sapling_extfvk)
        assert_equal(ADDRESS_TYPE_SAPLING, component_result['address_type'])
        self.assert_already_tracked(ufvk_sapling_extfvk, component_result)
        print("  PASSED")

        # ================================================================
        # Test 5: a unified key cannot extend an account that tracks only
        #         part of it
        # ================================================================
        print("Test 5: a unified key over a tracked Sapling key is rejected...")
        accounts_before = bob.z_listaccounts()
        for policy in [(), (RESCAN_YES,), (RESCAN_NO,)]:
            assert_in_message(
                expect_rpc_error(
                    bob.z_importviewingkey, sapling_account_ufvk, *policy),
                "already tracks a different viewing key that shares a component")
        assert_equal(accounts_before, bob.z_listaccounts())
        print("  PASSED")

        # ================================================================
        # Test 6: rescan="no" still tracks new funds; then
        #         rescan="yes" on the key the wallet now has finds the history
        # ================================================================
        print("Test 6: rescan=no, then rescan=yes for the existing key...")
        no_rescan_result, bob_no_rescan_account = self.import_new_key(
            no_rescan_ufvk, RESCAN_NO)
        assert_equal(ADDRESS_TYPE_UNIFIED, no_rescan_result['address_type'])

        # A payment made after the import is seen.
        self.pay(funding_ua, no_rescan_addrs[Receiver.ORCHARD],
                 NO_RESCAN_LATER_AMOUNT)
        self.assert_bob_sees_only(
            bob_no_rescan_account,
            {Pool.ORCHARD: zat(NO_RESCAN_LATER_AMOUNT)})

        # Importing the key again without asking for a rescan changes nothing.
        for policy in [(), (RESCAN_WHEN_KEY_IS_NEW,), (RESCAN_NO,),
                       (RESCAN_NO, START_HEIGHT_GENESIS)]:
            self.assert_already_tracked(
                no_rescan_ufvk, no_rescan_result, *policy)
        self.assert_bob_sees_only(
            bob_no_rescan_account,
            {Pool.ORCHARD: zat(NO_RESCAN_LATER_AMOUNT)})

        # zcash/zallet#578: this used to return without rescanning. Now the
        # account's whole history is there and the wallet converges again.
        self.assert_already_tracked(
            no_rescan_ufvk, no_rescan_result, RESCAN_YES, START_HEIGHT_GENESIS)
        self.assert_bob_sees(bob_no_rescan_account, no_rescan_account, {
            Pool.ORCHARD: zat(NO_RESCAN_HISTORIC_AMOUNT + NO_RESCAN_LATER_AMOUNT),
        })

        # Rescanning for one key does not disturb the other accounts.
        self.assert_bob_sees(bob_sapling_account, sapling_account,
                             {Pool.SAPLING: zat(SAPLING_KEY_AMOUNT)})
        self.assert_bob_sees(bob_ufvk_account, ufvk_account, {
            Pool.ORCHARD: zat(UFVK_ORCHARD_AMOUNT),
            Pool.SAPLING: zat(UFVK_SAPLING_AMOUNT),
            Pool.TRANSPARENT: zat(UFVK_TRANSPARENT_AMOUNT),
        })
        print("  PASSED")

        # ================================================================
        # Test 7: an explicit startHeight covers everything from that height
        # ================================================================
        print("Test 7: startHeight between two payments...")
        _, bob_start_height_account = self.import_new_key(
            start_height_ufvk, RESCAN_YES, later_payment_height)
        self.assert_bob_sees_only(
            bob_start_height_account,
            {Pool.ORCHARD: zat(START_HEIGHT_LATER_AMOUNT)})

        # Rescanning the same key from genesis covers the earlier payment.
        bob.z_importviewingkey(
            start_height_ufvk, RESCAN_YES, START_HEIGHT_GENESIS)
        self.assert_bob_sees(bob_start_height_account, start_height_account, {
            Pool.ORCHARD: zat(START_HEIGHT_EARLIER_AMOUNT
                              + START_HEIGHT_LATER_AMOUNT),
        })
        print("  PASSED")

        # ================================================================
        # Test 8: a wallet holding the spending key refuses its viewing keys
        # ================================================================
        print("Test 8: viewing keys of a spending account are rejected...")
        accounts_before = alice.z_listaccounts()
        for own_key in [ufvk, sapling_extfvk]:
            for policy in [(), (RESCAN_YES,), (RESCAN_NO,)]:
                assert_in_message(
                    expect_rpc_error(alice.z_importviewingkey, own_key, *policy),
                    "already contains the private key")
        assert_equal(accounts_before, alice.z_listaccounts())
        print("  PASSED")

        # ================================================================
        # Test 9: an imported viewing key cannot spend
        # ================================================================
        print("Test 9: view-only accounts cannot spend...")
        for view_only_address in [ufvk_result['address'],
                                  sapling_result['address']]:
            expect_rpc_error(
                bob.z_sendmany, view_only_address,
                [{'address': funding_ua, 'amount': Decimal('0.1')}],
                MIN_CONFIRMATIONS, INTERNAL_FEE, PrivacyPolicy.NO_PRIVACY)
        print("  PASSED")

        # ================================================================
        # Test 10: a key whose components are split across two accounts
        # ================================================================
        print("Test 10: a key split across two tracked accounts is rejected...")
        # A fresh account whose Orchard and Sapling components Bob tracks as two
        # separate view-only accounts: the Orchard component via an Orchard-only
        # unified FVK (reduced from the full key, which is all z_exportviewingkey
        # can return), the Sapling component via the Sapling extended FVK.
        _, split_addrs = new_account('split')
        split_ufvk = alice.z_exportviewingkey(split_addrs['unified'])
        split_sapling_extfvk = alice.z_exportviewingkey(
            split_addrs[Receiver.SAPLING])
        split_orchard_ufvk = orchard_only_ufvk(split_ufvk)

        # Neither single-component key shares a component with the other, so each
        # import creates its own account.
        self.import_new_key(split_orchard_ufvk, RESCAN_NO)
        self.import_new_key(split_sapling_extfvk, RESCAN_NO)

        # The full key now matches both accounts, on different components. The
        # wallet cannot merge separate accounts, so it refuses the import,
        # leaving them untouched, rather than surfacing the clash as corrupted
        # data.
        accounts_before = bob.z_listaccounts()
        for policy in [(), (RESCAN_YES,), (RESCAN_NO,)]:
            assert_in_message(
                expect_rpc_error(bob.z_importviewingkey, split_ufvk, *policy),
                "tracks components of this viewing key as separate accounts")
        assert_equal(accounts_before, bob.z_listaccounts())
        print("  PASSED")

        # ================================================================
        # Test 11: imported accounts and their history survive a restart
        # ================================================================
        print("Test 11: imported keys persist across a wallet restart...")
        accounts_before = bob.z_listaccounts()
        bob = self.restart_bob()
        alice = self.wallets[0]
        assert_equal(accounts_before, bob.z_listaccounts())

        self.assert_bob_sees(bob_sapling_account, sapling_account,
                             {Pool.SAPLING: zat(SAPLING_KEY_AMOUNT)})
        self.assert_bob_sees(bob_ufvk_account, ufvk_account, {
            Pool.ORCHARD: zat(UFVK_ORCHARD_AMOUNT),
            Pool.SAPLING: zat(UFVK_SAPLING_AMOUNT),
            Pool.TRANSPARENT: zat(UFVK_TRANSPARENT_AMOUNT),
        })
        self.assert_bob_sees(bob_no_rescan_account, no_rescan_account, {
            Pool.ORCHARD: zat(NO_RESCAN_HISTORIC_AMOUNT + NO_RESCAN_LATER_AMOUNT),
        })
        self.assert_bob_sees(bob_start_height_account, start_height_account, {
            Pool.ORCHARD: zat(START_HEIGHT_EARLIER_AMOUNT
                              + START_HEIGHT_LATER_AMOUNT),
        })

        self.assert_already_tracked(ufvk, ufvk_result)
        self.assert_already_tracked(sapling_extfvk, sapling_result)
        print("  PASSED")

        print("\nAll z_importviewingkey tests passed!")


if __name__ == '__main__':
    WalletZImportViewingKeyTest().main()
