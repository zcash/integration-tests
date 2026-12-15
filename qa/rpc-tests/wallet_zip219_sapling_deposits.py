#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# ZIP 219 (NU8): a wallet must not create a transaction that has a Sapling
# output together with an input from outside the Sapling pool.
#
# NU8 is deferred to a height H > 1, so one chain has an era in which Sapling
# still accepts deposits (heights < H) and an era in which it does not (>= H).
# A transaction is built for the block after the tip, so the rule first applies
# to a request made while the tip is H - 1.
#
# Before the boundary, the wallet deposits into Sapling normally:
#   1. z_shieldcoinbase and a cross-pool z_sendmany into Sapling succeed, the
#      latter also in the last block before NU8.
#
# From the boundary, a request for such a transaction is refused when it is
# made, with an `InvalidParameter` error naming ZIP 219, rather than
# accepted and failed later by the transaction builder:
#   2. z_sendmany to a Sapling address and to a Sapling-only unified address,
#      under every privacy policy that reaches the check, including a zero-value
#      memo-only payment: the refusal is on the transaction's shape (a Sapling
#      output funded from another pool), not on the amount it adds.
#   3. z_shieldcoinbase to either form of Sapling address.
#   4. pczt_create and z_sendfromaccount, which share z_sendmany's proposal.
#   5. A refused request leaves balances and the mempool untouched.
#
# The rule is about what funds a Sapling output, not about Sapling recipients:
#   6. Sapling -> Sapling funded by Sapling notes still succeeds and is mined.
#   7. Withdrawing from Sapling (Sapling -> Orchard receiver) still succeeds.
#   8. z_shieldcoinbase to an Orchard receiver still succeeds.
#   9. A Sapling payment larger than the account's Sapling balance, sent from
#      an address that can also draw on another pool, is refused: the other
#      pool's funds cannot make up the difference.
#

from decimal import Decimal

from test_framework.util import (
    COIN,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    RPC_INVALID_PARAMETER,
    FundSource,
    Pool,
    PrivacyPolicy,
    Receiver,
    account_balance_zat,
    account_spendable_zat,
    assert_equal,
    assert_in_message,
    assert_true,
    expect_rpc_error,
    nu_activation_nu8_at,
    outputs_in_pool,
    shield_coinbase,
    spends_in_pool,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_tx_scanned,
)
from test_framework.util_ironwood import IronwoodTestFramework

# Defer NU8 past three coinbase-maturity windows: two pre-NU8 shields (one into
# Sapling, one into an Orchard receiver) must each mine a window of their own,
# and the boundary sends need room after them.
NU8_HEIGHT = 300

# The amount of each cross-pool payment into Sapling. Small against the shielded
# coinbase, so every pool can fund several of them.
DEPOSIT = Decimal('1')

# A memo for the zero-value payment of phase 2 (hex for "zip219"). A zero-value
# payment is memo-only, so it carries one.
ZERO_VALUE_MEMO = '7a6970323139'

# The amount of the Sapling -> Sapling and Sapling -> Orchard payments, which
# must remain possible after NU8.
SAPLING_SPEND = Decimal('0.5')

# How far the oversized Sapling payment of phase 9 exceeds the account's Sapling
# balance; the excess can only come from another pool.
SHORTFALL = Decimal('1')

# Blocks mined after the boundary checks so that the same requests are repeated
# with NU8 active at the tip, rather than only at the block being built.
BLOCKS_PAST_NU8 = 3

# Shielded pools whose balances a refused request must leave unchanged.
SHIELDED_POOLS = (Pool.SAPLING, Pool.ORCHARD, Pool.IRONWOOD)


def assert_zip219_rejected(err) -> None:
    """Assert that `err` is the ZIP 219 refusal: an `InvalidParameter` error
    that names the ZIP and the Sapling pool. The error names no amount: the
    wallet refuses on the shape of the transaction (a Sapling output funded from
    outside the Sapling pool), not on how much value it would add."""
    assert_equal(err.error['code'], RPC_INVALID_PARAMETER)
    assert_in_message(err, 'ZIP 219')
    assert_in_message(err, 'Sapling pool')


class WalletZip219SaplingDepositsTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        self.activation_heights = nu_activation_nu8_at(NU8_HEIGHT)

    def balances(self, acct: str) -> dict:
        w = self.wallets[0]
        return {pool: account_balance_zat(w, acct, pool)
                for pool in SHIELDED_POOLS}

    def send(self, from_addr: str, to_addr: str, amount: Decimal,
             policy: PrivacyPolicy) -> str:
        """z_sendmany `amount` from `from_addr` to `to_addr`, mine it, and
        return the txid once the wallet has scanned the confirming block."""
        node = self.nodes[0]
        w = self.wallets[0]
        opid = w.z_sendmany(
            from_addr, [{'address': to_addr, 'amount': amount}],
            MIN_CONFIRMATIONS, INTERNAL_FEE, policy)
        txid = wait_and_assert_operationid_status(w, opid)
        assert_true(txid is not None, "send should have succeeded")
        node.generate(1)
        wait_for_tx_scanned(w, txid)
        assert_equal(node.getrawmempool(), [])
        return txid

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[0]
        taddr = self.miner_addresses[0]

        self.sync_all()

        acct = w.z_listaccounts()[0]['account_uuid']
        orchard_ua = w.z_getaddressforaccount(
            acct, [Receiver.ORCHARD])['address']
        sapling_ua = w.z_getaddressforaccount(
            acct, [Receiver.SAPLING])['address']
        sapling_addr = w.z_listunifiedreceivers(sapling_ua)[Receiver.SAPLING]
        both_ua = w.z_getaddressforaccount(
            acct, [Receiver.ORCHARD, Receiver.SAPLING])['address']
        deposit = [{'address': sapling_addr, 'amount': DEPOSIT}]

        # ---- Phase 1: before NU8, Sapling accepts deposits ---------------
        print("Phase 1: deposits into Sapling succeed before NU8...")
        shield_coinbase(node, w, taddr, sapling_ua, acct, Pool.SAPLING)
        shield_coinbase(node, w, taddr, orchard_ua, acct, Pool.IRONWOOD)
        assert_true(node.getblockcount() < NU8_HEIGHT - 2,
                    "both shields must be mined well before NU8")

        txid = self.send(orchard_ua, sapling_addr, DEPOSIT,
                         PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        view = w.z_viewtransaction(txid)
        assert_true(len(outputs_in_pool(view, Pool.SAPLING)) >= 1,
                    "the payment should be a Sapling output")
        assert_equal(len(spends_in_pool(view, Pool.SAPLING)), 0)

        # The last block that may carry a deposit is NU8_HEIGHT - 1, built while
        # the tip is NU8_HEIGHT - 2.
        node.generate(NU8_HEIGHT - 2 - node.getblockcount())
        self.sync_all()
        wait_account_settled(w, acct)
        self.send(orchard_ua, sapling_addr, DEPOSIT,
                  PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_equal(node.getblockcount(), NU8_HEIGHT - 1)
        wait_account_settled(w, acct)
        print("  Deposits mined up to height {}. PASSED".format(NU8_HEIGHT - 1))

        # ---- Phases 2-5: at the boundary, deposits are refused -----------
        # The tip is NU8_HEIGHT - 1, so the next transaction targets NU8_HEIGHT.
        before = self.balances(acct)

        print("Phase 2: z_sendmany into Sapling is refused with ZIP 219...")
        for to_addr in (sapling_addr, sapling_ua):
            for policy in (PrivacyPolicy.ALLOW_REVEALED_AMOUNTS,
                           PrivacyPolicy.NO_PRIVACY,
                           PrivacyPolicy.FULL_PRIVACY):
                err = expect_rpc_error(
                    w.z_sendmany, orchard_ua,
                    [{'address': to_addr, 'amount': DEPOSIT}],
                    MIN_CONFIRMATIONS, INTERNAL_FEE, policy)
                assert_zip219_rejected(err)

        # A zero-value, memo-only payment into Sapling from an Orchard-funded
        # source is refused too: it adds no measurable value, but still creates a
        # Sapling output funded from another pool, which is the shape the rule
        # forbids.
        err = expect_rpc_error(
            w.z_sendmany, orchard_ua,
            [{'address': sapling_addr, 'amount': Decimal('0'),
              'memo': ZERO_VALUE_MEMO}],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_zip219_rejected(err)
        print("  PASSED")

        print("Phase 3: z_shieldcoinbase into Sapling is refused with ZIP 219...")
        for to_addr in (sapling_addr, sapling_ua):
            err = expect_rpc_error(w.z_shieldcoinbase, taddr, to_addr)
            assert_zip219_rejected(err)
        print("  PASSED")

        print("Phase 4: pczt_create and z_sendfromaccount are refused too...")
        err = expect_rpc_error(
            w.pczt_create, orchard_ua, deposit, MIN_CONFIRMATIONS,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_zip219_rejected(err)
        err = expect_rpc_error(
            w.z_sendfromaccount, acct, FundSource.ORCHARD, deposit,
            MIN_CONFIRMATIONS, PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_zip219_rejected(err)
        print("  PASSED")

        print("Phase 5: refused requests changed nothing...")
        assert_equal(node.getrawmempool(), [])
        wait_account_settled(w, acct)
        assert_equal(self.balances(acct), before)
        assert_equal(node.getblockcount(), NU8_HEIGHT - 1)

        # The refusal holds once NU8 is active on the chain, not only for the
        # activation block itself.
        node.generate(BLOCKS_PAST_NU8)
        self.sync_all()
        wait_account_settled(w, acct)
        assert_true(node.getblockcount() >= NU8_HEIGHT,
                    "NU8 must be active on the chain by now")
        err = expect_rpc_error(
            w.z_sendmany, orchard_ua, deposit, MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_zip219_rejected(err)
        err = expect_rpc_error(w.z_shieldcoinbase, taddr, sapling_ua)
        assert_zip219_rejected(err)
        assert_equal(self.balances(acct), before)
        print("  PASSED")

        # ---- Phase 6: Sapling -> Sapling still works ---------------------
        print("Phase 6: Sapling -> Sapling funded by Sapling notes succeeds...")
        txid = self.send(sapling_ua, sapling_addr, SAPLING_SPEND,
                         PrivacyPolicy.FULL_PRIVACY)
        view = w.z_viewtransaction(txid)
        assert_true(len(spends_in_pool(view, Pool.SAPLING)) >= 1,
                    "the payment should spend Sapling notes")
        assert_true(len(outputs_in_pool(view, Pool.SAPLING)) >= 1,
                    "the payment should be a Sapling output")
        wait_account_settled(w, acct)
        print("  PASSED")

        # ---- Phase 7: withdrawing from Sapling still works ---------------
        print("Phase 7: Sapling -> Orchard receiver succeeds...")
        txid = self.send(sapling_ua, orchard_ua, SAPLING_SPEND,
                         PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        view = w.z_viewtransaction(txid)
        assert_true(len(spends_in_pool(view, Pool.SAPLING)) >= 1,
                    "the payment should spend Sapling notes")
        assert_true(len(outputs_in_pool(view, Pool.IRONWOOD)) >= 1,
                    "the payment should be an Ironwood output")
        wait_account_settled(w, acct)
        print("  PASSED")

        # ---- Phase 8: shielding to an Orchard receiver still works -------
        print("Phase 8: z_shieldcoinbase to an Orchard receiver succeeds...")
        shield_coinbase(node, w, taddr, orchard_ua, acct, Pool.IRONWOOD,
                        extra=0)
        wait_account_settled(w, acct)
        print("  PASSED")

        # ---- Phase 9: another pool cannot top up a Sapling payment -------
        # The excess over the Sapling balance can only come from another pool,
        # so the transaction would have a Sapling output and a non-Sapling input.
        print("Phase 9: a Sapling payment exceeding the Sapling balance is "
              "refused...")
        sapling_zat = account_spendable_zat(w, acct, Pool.SAPLING)
        assert_true(sapling_zat > 0, "the account should hold Sapling funds")
        oversized = Decimal(sapling_zat) / COIN + SHORTFALL
        err = expect_rpc_error(
            w.z_sendmany, both_ua,
            [{'address': sapling_addr, 'amount': oversized}],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_zip219_rejected(err)
        print("  PASSED")


if __name__ == '__main__':
    WalletZip219SaplingDepositsTest().main()
