#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# NU8 activation boundary, against the Z3 stack (zebrad + zallet).
#
# From NU8, zebrad mines V7 coinbase transactions (ZIP 248), which have no
# transparent input, and transactions commit to the NU8 consensus branch ID.
# This test defers NU8 past the first coinbase maturity window so that a single
# wallet:
#   1. shields a pre-NU8 coinbase before activation;
#   2. keeps following the chain across the activation block;
#   3. spends that note after activation, in a transaction that zebrad accepts
#      under the NU8 rules; and
#   4. shields a V7 coinbase, which it has to recognize without the transparent
#      coinbase input that earlier coinbase transactions have.
#
# The version of the transactions that the wallet builds is not asserted: NU8
# accepts the earlier versions too, so which one the wallet picks is its choice.
#

from decimal import Decimal

from test_framework.util import (
    COIN,
    COINBASE_MATURITY,
    Pool,
    assert_equal,
    assert_true,
    nu_activation_nu8_at_with_nu7_at_1,
    self_send,
    shield_coinbase,
    wait_for_account_spendable,
    wait_for_wallet_sync,
)
from test_framework.util_ironwood import IronwoodTestFramework

# `shield_coinbase` mines this many blocks past coinbase maturity before it
# shields.
SHIELD_EXTRA_BLOCKS = 20

# Defer NU8 until after the first shield, which is mined in the block that
# follows the maturity window.
NU8_HEIGHT = COINBASE_MATURITY + SHIELD_EXTRA_BLOCKS + 10

# The transaction version that NU8 introduces (ZIP 248).
V7_TX_VERSION = 7


class WalletNu8ActivationTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        # NU6.3 and NU7 stay at height 1; only NU8 is deferred.
        self.activation_heights = nu_activation_nu8_at_with_nu7_at_1(NU8_HEIGHT)

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[0]
        taddr = self.miner_addresses[0]

        self.sync_all()

        acct = w.z_listaccounts()[0]['account_uuid']
        ua = w.z_getaddressforaccount(acct, ['orchard'])['address']

        print("Before NU8: shield a coinbase...")
        _, pre_zat = shield_coinbase(
            node, w, taddr, ua, acct, Pool.IRONWOOD, SHIELD_EXTRA_BLOCKS)
        assert_true(node.getblockcount() < NU8_HEIGHT,
                    "the first shield must be mined before NU8 activates")
        assert_true(pre_zat > 0, "the pre-NU8 shield must mint a note")

        print("Crossing the NU8 activation height...")
        node.generate(NU8_HEIGHT - node.getblockcount())
        assert_equal(node.getblockcount(), NU8_HEIGHT)
        wait_for_wallet_sync(node, w)
        nu8_coinbase = node.getblock(str(NU8_HEIGHT), 2)['tx'][0]
        assert_equal(nu8_coinbase['version'], V7_TX_VERSION)
        assert_equal(nu8_coinbase['vin'], [])

        print("After NU8: spend the pre-NU8 note...")
        amount = (Decimal(pre_zat) / COIN / 2).quantize(Decimal('0.0001'))
        send_txid, _ = self_send(node, w, ua, amount)
        assert_true(
            node.getrawtransaction(send_txid, 1)['height'] > NU8_HEIGHT,
            "the spend must be mined after NU8 activates")
        wait_for_account_spendable(w, acct, Pool.IRONWOOD, min_zat=1)

        print("After NU8: shield a V7 coinbase...")
        post_txid, post_zat = shield_coinbase(
            node, w, taddr, ua, acct, Pool.IRONWOOD, SHIELD_EXTRA_BLOCKS)
        assert_true(post_zat > 0, "the V7 coinbase shield must mint a note")
        post_tx = node.getrawtransaction(post_txid, 1)
        # Coinbases mined before NU8 have matured as well, so establish that
        # the shield spends at least one V7 coinbase output.
        spent_versions = {
            node.getrawtransaction(vin['txid'], 1)['version']
            for vin in post_tx['vin']
        }
        assert_true(V7_TX_VERSION in spent_versions,
                    "the second shield must spend a V7 coinbase output")


if __name__ == '__main__':
    WalletNu8ActivationTest().main()
