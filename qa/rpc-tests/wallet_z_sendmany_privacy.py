#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# `z_sendmany`'s privacy policy, enforced against the account's real per-pool
# balances, against the Z3 stack (zebrad + zaino + zallet).
#
# Before proposing a transfer, zallet asks of each recipient: can this payment be
# funded without crossing between shielded pools? A crossing shows up in the
# transaction's public value balances, so it reveals the amount that crossed, and
# needs `AllowRevealedAmounts` or weaker. Under the default `FullPrivacy` the send
# must be refused, and refused FOR THAT REASON -- naming the policy that would
# permit it -- rather than as a generic failure to build a transaction.
#
# zallet used to ask that question against MAX_MONEY in every pool, which is
# always enough, so it never refused for this reason: the conflict surfaced only
# after input selection had run, either as a different privacy error raised
# against the proposal or as a bare "failed to propose transaction". This covers
# the fix (zcash/zallet#257), in both directions:
#
#   1. A payment that can only be funded by crossing pools is refused under
#      FullPrivacy (phases 1-4), and permitted once the caller allows revealed
#      amounts (phase 6) -- so the refusal is about the policy, not about the
#      funds.
#
#   2. A payment the paying pool CAN cover on its own still goes through under
#      FullPrivacy, and arrives (phase 5). This is the anti-regression
#      direction: reading real balances must not start refusing sends that
#      reveal nothing.
#
# `pczt_create` shares the proposal path with `z_sendmany`, so phase 3 checks it
# too: a policy enforced on one and not the other would let a caller build the
# very transaction it had just been refused.
#
# Two rules decide which pool has to cover a payment:
#
#   * The source address. zallet spends only the pools the `fromaddress` has
#     receivers for, so the crossing phases send from an address carrying both
#     shielded receivers, and phase 4 from one carrying Sapling alone.
#
#   * The recipient address. A unified address with an Orchard receiver is paid
#     at that receiver; its Sapling receiver is never used instead. Sapling
#     funds therefore reach it only by crossing, however ample they are.
#
# The pools are funded by shielding matured coinbase, which is the only way to
# get value into a shielded pool on a fresh chain (consensus requires coinbase be
# spent to a single shielded output, and `z_sendmany` will not select it).
# Amounts are then derived from the balances READ BACK, not computed, so this
# test does not depend on the block subsidy or on the fee schedule.
#
# NU6.3 is inactive here (the framework's default activation heights), so an
# Orchard receiver is paid in the Orchard pool.
# `wallet_z_sendmany_privacy_ironwood.py` covers the era after activation.
#

from decimal import Decimal

from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    COINBASE_MATURITY,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    Pool,
    PrivacyPolicy,
    Receiver,
    account_spendable_zat,
    assert_equal,
    assert_in_message,
    assert_not_in_message,
    assert_true,
    expect_rpc_error,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_account_spendable,
    wait_for_mature_coinbase_count,
    wait_for_tx_scanned,
    zat,
    zec,
)

# Blocks mined past the maturity depth, so several mature coinbase outputs are
# available to shield into each pool.
SPARE_BLOCKS = 20

# Mature coinbase outputs swept into each shielded pool. Two, so that each pool
# is funded well enough to pay from on its own, while a payment sized above
# either one still fits inside the two combined.
UTXOS_PER_POOL = 2

# How far above a pool's balance to place a payment that pool cannot cover, and
# the size of the single-pool payments. Fees are orders of magnitude smaller, so
# `balance + MARGIN` is beyond that pool's reach whatever fee the builder
# settles on.
MARGIN = Decimal('0.01')

# The `privacyPolicy` argument left unset, which zallet reads as FullPrivacy.
DEFAULT_PRIVACY_POLICY = None

# The distinguishing clause of each rejection. The rendered messages wrap across
# several lines and carry a trailing recommendation sentence, so matching them
# whole would break on rewording that does not change what was refused.
CROSSING_POOLS = 'which would reveal transaction amounts'
UNIFIED_RECEIVER = 'Could not send to a shielded receiver of a unified address'
WEAKEN_TO_REVEALED_AMOUNTS = "'AllowRevealedAmounts' or weaker"

# The post-proposal message, which names the pool crossed INTO. Its presence
# means the pre-flight let the send through and the proposal was built and only
# then rejected -- the late failure the pre-flight exists to replace.
CROSSED_INTO_ORCHARD = 'Could not send to the Orchard shielded pool'


def shielded_balances(wallet, account_uuid):
    """The account's spendable Sapling and Orchard balances, in zatoshis.

    Also asserts that the Ironwood pool is empty, so a chain that unexpectedly
    activated NU6.3 fails here rather than silently changing what the test
    covers: from NU6.3 it is Ironwood, not Orchard, that pays an Orchard
    receiver.
    """
    assert_equal(
        account_spendable_zat(wallet, account_uuid, Pool.IRONWOOD), 0,
        "NU6.3 is inactive here, so no funds should reach the Ironwood pool")
    return (account_spendable_zat(wallet, account_uuid, Pool.SAPLING),
            account_spendable_zat(wallet, account_uuid, Pool.ORCHARD))


class WalletZSendmanyPrivacyTest(BitcoinTestFramework):

    def __init__(self):
        super().__init__()
        self.num_nodes = 1
        self.num_wallets = 1
        self.cache_behavior = 'clean'

    def fund_pool(self, wallet, node, taddr, toaddress, expected_mature):
        """Sweep `UTXOS_PER_POOL` matured coinbase outputs into whichever pool
        `toaddress` receives into.

        `expected_mature` is how many mature coinbase UTXOs the wallet should be
        holding: the sweep waits for its view to settle on that count first,
        because z_listunspent sees a new tip before the proposal builder's
        spendable view does.
        """
        wait_for_mature_coinbase_count(wallet, expected_mature)
        result = wallet.z_shieldcoinbase(
            taddr, toaddress, INTERNAL_FEE, UTXOS_PER_POOL)
        assert_equal(result['shieldingUTXOs'], UTXOS_PER_POOL)

        txid = wait_and_assert_operationid_status(wallet, result['opid'])
        assert_true(txid is not None, "shielding should have produced a transaction")
        node.generate(1)
        wait_for_tx_scanned(wallet, txid)
        return txid

    def send(self, node, wallet, from_addr, to_addr, amount, policy):
        """z_sendmany one recipient, confirm it, and return the txid."""
        opid = wallet.z_sendmany(
            from_addr,
            [{'address': to_addr, 'amount': amount}],
            MIN_CONFIRMATIONS,
            INTERNAL_FEE,
            policy,
        )
        txid = wait_and_assert_operationid_status(wallet, opid)
        assert_true(txid is not None, "the send should have produced a transaction")
        node.generate(1)
        wait_for_tx_scanned(wallet, txid)
        return txid

    def run_test(self):
        node = self.nodes[0]
        wallet = self.wallets[0]
        taddr = self.miner_addresses[0]

        # Account-mutating RPCs need a chain height to anchor a birthday to, so
        # the wallet must have committed a block before they are called.
        self.sync_all()
        sender = wallet.z_listaccounts()[0]['account_uuid']

        # Recipients live in a second account, so that a payment is a real
        # transfer rather than an account paying itself.
        recipient = wallet.z_getnewaccount("privacy-test-recipient")['account_uuid']

        # A bare Sapling address names one pool: it can be paid out of Sapling,
        # or by crossing into Sapling from elsewhere and revealing the amount.
        recipient_sapling_ua = wallet.z_getaddressforaccount(
            recipient, [Receiver.SAPLING])['address']
        recipient_sapling = wallet.z_listunifiedreceivers(
            recipient_sapling_ua)[Receiver.SAPLING]

        # A unified address with BOTH shielded receivers is paid at its Orchard
        # receiver, so it is the Orchard pool that has to cover the payment.
        recipient_dual = wallet.z_getaddressforaccount(
            recipient, [Receiver.SAPLING, Receiver.ORCHARD])['address']

        print("Mining blocks to mature coinbase...")
        node.generate(COINBASE_MATURITY + SPARE_BLOCKS)
        self.sync_all()

        print("Funding the sender's Sapling and Orchard pools from coinbase...")
        sender_sapling_ua = wallet.z_getaddressforaccount(
            sender, [Receiver.SAPLING])['address']
        sender_orchard_ua = wallet.z_getaddressforaccount(
            sender, [Receiver.ORCHARD])['address']
        # The source for the sends that may draw on either pool: zallet spends
        # only the pools the source address has receivers for.
        sender_dual = wallet.z_getaddressforaccount(
            sender, [Receiver.SAPLING, Receiver.ORCHARD])['address']
        # Every block pays its coinbase to the miner address, so the count of
        # mature outputs is a function of the tip and of how many have been
        # swept already.
        mature_spent = 0

        def expected_mature():
            return node.getblockcount() - COINBASE_MATURITY + 1 - mature_spent

        self.fund_pool(wallet, node, taddr, sender_sapling_ua, expected_mature())
        mature_spent += UTXOS_PER_POOL
        self.fund_pool(wallet, node, taddr, sender_orchard_ua, expected_mature())
        mature_spent += UTXOS_PER_POOL

        # A shielded note becomes spendable only once its witness has been
        # built, which lands after the confirming transaction itself is scanned.
        wait_for_account_spendable(wallet, sender, Pool.SAPLING)
        wait_for_account_spendable(wallet, sender, Pool.ORCHARD)
        wait_account_settled(wallet, sender)
        sapling, orchard = shielded_balances(wallet, sender)
        print("  sender holds {} zat in Sapling, {} zat in Orchard".format(
            sapling, orchard))

        # Above either pool alone, below the two together: paying this has to
        # cross between pools, and so reveals the amount that crossed.
        needs_crossing = max(sapling, orchard) + zat(MARGIN)
        assert_true(
            needs_crossing < sapling + orchard,
            "the payment must be affordable once both pools are combined")

        beyond_sapling = zec(sapling + zat(MARGIN))
        crossing_payment = [{'address': recipient_dual,
                             'amount': zec(needs_crossing)}]

        print("Phase 1: a Sapling recipient the Sapling pool cannot cover is refused...")
        # Both under the default policy and under FullPrivacy named explicitly:
        # a caller relying on the default must get the same protection as one
        # that spells it out.
        #
        # Note this phase does not by itself distinguish the pre-flight from the
        # post-proposal check: a bare Sapling recipient can only be paid by
        # crossing INTO Sapling, so both checks report a crossing into the same
        # pool and the messages coincide. Phases 2-4 are what separate them.
        for policy in [DEFAULT_PRIVACY_POLICY, PrivacyPolicy.FULL_PRIVACY]:
            e = expect_rpc_error(
                wallet.z_sendmany,
                sender_dual,
                [{'address': recipient_sapling, 'amount': beyond_sapling}],
                MIN_CONFIRMATIONS,
                INTERNAL_FEE,
                policy,
            )
            assert_in_message(e, CROSSING_POOLS)
            # The refusal has to say what would let the send through, or the
            # caller has nothing to act on.
            assert_in_message(e, WEAKEN_TO_REVEALED_AMOUNTS)

        print("Phase 2: a unified recipient no single pool can cover is refused...")
        e = expect_rpc_error(
            wallet.z_sendmany,
            sender_dual,
            crossing_payment,
            MIN_CONFIRMATIONS,
            INTERNAL_FEE,
            PrivacyPolicy.FULL_PRIVACY,
        )
        assert_in_message(e, UNIFIED_RECEIVER)
        assert_in_message(e, WEAKEN_TO_REVEALED_AMOUNTS)
        assert_not_in_message(e, CROSSED_INTO_ORCHARD)

        print("Phase 3: pczt_create applies the same check...")
        e = expect_rpc_error(
            wallet.pczt_create,
            sender_dual,
            crossing_payment,
            MIN_CONFIRMATIONS,
            PrivacyPolicy.FULL_PRIVACY,
        )
        assert_in_message(e, UNIFIED_RECEIVER)
        assert_in_message(e, WEAKEN_TO_REVEALED_AMOUNTS)
        assert_not_in_message(e, CROSSED_INTO_ORCHARD)

        print("Phase 4: Sapling funds do not pay a unified recipient that has an "
              "Orchard receiver...")
        # The source may spend Sapling only, and Sapling covers the payment many
        # times over. The recipient is still paid at its Orchard receiver, so
        # the send crosses. A pre-flight that counted Sapling toward the
        # recipient's Sapling receiver would let this through and leave the
        # built proposal to be rejected, naming the Orchard pool.
        for call, args in [
            (wallet.z_sendmany, (MIN_CONFIRMATIONS, INTERNAL_FEE)),
            (wallet.pczt_create, (MIN_CONFIRMATIONS,)),
        ]:
            e = expect_rpc_error(
                call,
                sender_sapling_ua,
                [{'address': recipient_dual, 'amount': MARGIN}],
                *args,
                PrivacyPolicy.FULL_PRIVACY,
            )
            assert_in_message(e, UNIFIED_RECEIVER)
            assert_in_message(e, WEAKEN_TO_REVEALED_AMOUNTS)
            assert_not_in_message(e, CROSSED_INTO_ORCHARD)

        # This send is not then repeated under AllowRevealedAmounts: a crossing
        # returns its change to the destination pool, which would empty Sapling
        # ahead of the phases below. Phase 6 shows a crossing being accepted.

        print("Phase 5: a payment the paying pool covers is still permitted under "
              "FullPrivacy...")
        # The anti-regression case: reading real balances must not start refusing
        # sends that reveal nothing. Sapling pays a Sapling recipient, and
        # Orchard pays a unified recipient at its Orchard receiver.
        before_sapling, before_orchard = shielded_balances(wallet, recipient)
        self.send(node, wallet, sender_dual, recipient_sapling,
                  MARGIN, PrivacyPolicy.FULL_PRIVACY)
        wait_for_account_spendable(
            wallet, recipient, Pool.SAPLING, min_zat=before_sapling + zat(MARGIN))

        wait_account_settled(wallet, sender)
        self.send(node, wallet, sender_dual, recipient_dual,
                  MARGIN, PrivacyPolicy.FULL_PRIVACY)
        wait_for_account_spendable(
            wallet, recipient, Pool.ORCHARD, min_zat=before_orchard + zat(MARGIN))

        assert_equal(
            shielded_balances(wallet, recipient),
            (before_sapling + zat(MARGIN), before_orchard + zat(MARGIN)))
        print("  both payments arrived in the pool of the receiver paid")

        print("Phase 6: the refused send is permitted once revealed amounts are allowed...")
        # Nothing has changed except what the caller said it would accept, which
        # is what shows the refusals in phases 1-3 were about the policy and not
        # about the funds. The payment is re-sized against the balances as they
        # stand now, since the phases above spent from both pools.
        wait_account_settled(wallet, sender)
        sapling, orchard = shielded_balances(wallet, sender)
        needs_crossing = max(sapling, orchard) + zat(MARGIN)
        assert_true(
            needs_crossing < sapling + orchard,
            "the payment must still be affordable once both pools are combined")

        _, before_orchard = shielded_balances(wallet, recipient)
        self.send(node, wallet, sender_dual, recipient_dual,
                  zec(needs_crossing), PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        wait_for_account_spendable(
            wallet, recipient, Pool.ORCHARD, min_zat=before_orchard + needs_crossing)
        _, after_orchard = shielded_balances(wallet, recipient)
        assert_equal(after_orchard, before_orchard + needs_crossing)
        print("  cross-pool send accepted under AllowRevealedAmounts. PASSED")


if __name__ == '__main__':
    WalletZSendmanyPrivacyTest().main()
