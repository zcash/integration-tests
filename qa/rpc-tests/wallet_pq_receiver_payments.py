#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Paying post-quantum P2SH receivers (ZIP 273, NU8) with z_sendmany,
# z_sendfromaccount and the PCZT RPCs (zcash/zallet#1045).
#
# A post-quantum receiver is carried by a `tu` unified address and is paid by a
# post-quantum transparent output, which only a v7 transaction can hold and
# which follows the P2PKH/P2SH outputs in the transaction's output numbering.
# The wallet in this test only pays such receivers; it never owns one.
#
# NU8 is deferred to a height H, so one chain has an era in which the receiver
# cannot be paid (heights < H) and one in which it can (>= H). A transaction is
# built for the block after the tip, so the first payable request is the one
# made while the tip is H - 1.
#
# Before the boundary:
#   1. Every RPC refuses an address whose only receiver is post-quantum, with
#      an `InvalidParameter` error saying it needs NU8, whatever the privacy
#      policy, up to and including the last pre-NU8 block. An address that also
#      has an Orchard receiver is paid in the shielded pool.
#
# From the boundary:
#   2. The first request is mined in the activation block as a v7 transaction.
#   3. z_sendfromaccount and the PCZT RPCs pay from shielded funds.
#   4. One transaction pays two post-quantum receivers, a P2PKH address and a
#      shielded address; the post-quantum outputs are numbered after the P2PKH
#      output, through z_sendmany and through the PCZT RPCs.
#   5. All three pay from the account's transparent funds, with P2PKH change.
#   6. Requests that must fail still fail, with the error of the rule they
#      break: too strict a privacy policy, dust, a memo, more than the balance,
#      the same receiver twice, z_shieldcoinbase to the receiver, and a Sapling
#      deposit (ZIP 219). None of them changes a balance or the mempool.
#   7. An address with an Orchard and a post-quantum receiver is still paid in
#      the shielded pool.
#   8. The node credits each receiver with exactly what was sent to it, and
#      z_listtransactions reports the payments.
#   9. Payments work after a wallet restart.
#
# Before broadcasting, z_sendmany and z_sendfromaccount check the transaction
# they built against the request:
#  10. With the wallet database made to return a transaction whose
#      post-quantum output pays a different receiver, both refuse and nothing
#      reaches the mempool.
#

import os
import sqlite3
import time
from decimal import Decimal

from test_framework.util import (
    COIN,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    RPC_INVALID_PARAMETER,
    FundSource,
    OperationStatus,
    Pool,
    PrivacyPolicy,
    Receiver,
    account_balance_zat,
    assert_equal,
    assert_in_message,
    assert_true,
    expect_rpc_error,
    nu_activation_nu8_at_with_nu7_at_1,
    outputs_in_pool,
    shield_coinbase,
    stop_wallets,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_tx_scanned,
    wait_for_wallet_sync,
    wait_zallets,
    wallet_dir,
)
from test_framework.util_ironwood import IronwoodTestFramework

# Defer NU8 past one coinbase-maturity window, which the shield that funds the
# account needs, with room for the pre-NU8 checks after it.
NU8_HEIGHT = 160

# The 32-byte script commitments of three post-quantum P2SH receivers, as hex.
# No key stands behind them: the wallet only pays these receivers, and the test
# identifies each on chain by its commitment.
COMMITMENT_A = '11' * 32
COMMITMENT_B = '22' * 32
COMMITMENT_C = '33' * 32

# The regtest unified addresses holding only the receiver with each commitment
# above (ZIP 316 typecode 0x04), hence the `tu` prefix.
PQ_A = ('turegtest1nd07f5znyhefhlujwjav98k5dykcyhgjjh94qvdg3c5tceh34ffmukmuxatch0'
        '5370dn9x3vmw2xay9mvsrkq6n4')
PQ_B = ('turegtest1j80ln5xfav58ta6sm55auns3q5lfledzhc4yywwc526krdz8s3mg8e9ng2khn'
        '8mr9tgwqkxa4dgyv4f4hsc532mu')
PQ_C = ('turegtest1g4x8pfdq3sg53cgcmqddl2sc784ydsqpphpqywdmsxgt7y5wejjeljyw9ufvg'
        'fu73ylrw6gcklkrl5qyts8zk62v')
COMMITMENTS = {PQ_A: COMMITMENT_A, PQ_B: COMMITMENT_B, PQ_C: COMMITMENT_C}

# A regtest unified address holding the COMMITMENT_A receiver and an Orchard
# receiver that belongs to no wallet in this test. A sender with shielded funds
# pays its Orchard receiver.
ORCHARD_AND_PQ = (
    'turegtest1474z2j3lhrxjeslpdzhx6r9vwq53jgsquar7w6sq2dsgp4w5m7h6rl3p8q6tg8gt'
    '8jyunzgwjglta6s9dsd8w924af7rc2uwht7x3f8q2xkgc4ped0knhwmry795hz7qmlf9py5tfr'
    'wrlyhtlpnj26ka0vq54588')

# A commitment no payment in this test is made to. Phase 10 rewrites the
# wallet's stored transactions to pay it instead of COMMITMENT_A.
SUBSTITUTE_COMMITMENT = '44' * 32

# The transaction version that can hold a post-quantum output (ZIP 248).
V7_TX_VERSION = 7

# The amount of each single payment, small against the shielded coinbase.
PAYMENT = Decimal('1')

# The amounts of the payments of one multi-recipient transaction. They differ so
# that each output can be told apart by value as well as by address.
MIXED_PQ_A = Decimal('0.3')
MIXED_PQ_B = Decimal('0.4')
MIXED_P2PKH = Decimal('0.2')
MIXED_SHIELDED = Decimal('0.1')

# The value and number of the transparent outputs the account pays itself to
# fund phase 5, one for each of its three payments.
TRANSPARENT_FUNDING = Decimal('2')
NUM_TRANSPARENT_FUNDINGS = 3

# One zatoshi, below the transparent dust threshold.
DUST = Decimal('0.00000001')

# A memo, which a transparent recipient cannot receive (hex for "pq").
MEMO = '7071'

# Whether pczt_sign must fail when it cannot sign every input. The wallet holds
# the key for every spend in this test, so nothing may be left unsigned.
SIGN_STRICT = True

# Shielded pools whose balances a refused request must leave unchanged. The
# transparent balance is left out: the account also receives the coinbase of
# every block mined.
SHIELDED_POOLS = (Pool.SAPLING, Pool.ORCHARD, Pool.IRONWOOD)

# How long to wait for an asynchronous operation to finish, in seconds.
OPERATION_TIMEOUT = 300

# The name of the second account, which only receives.
RECIPIENT_ACCOUNT = 'recipient'

# The file name of the wallet database inside the wallet's data directory.
WALLET_DB = 'wallet.db'


def zat(amount: Decimal) -> int:
    return int(amount * COIN)


def payment(address: str, amount: Decimal) -> dict:
    return {'address': address, 'amount': amount}


def assert_needs_nu8(err) -> None:
    """Assert that `err` is the refusal of a post-quantum-only address before
    NU8: an `InvalidParameter` error that names the upgrade."""
    assert_equal(err.error['code'], RPC_INVALID_PARAMETER)
    assert_in_message(err, 'post-quantum')
    assert_in_message(err, 'NU8')


def assert_invalid_parameter(err, needle: str) -> None:
    assert_equal(err.error['code'], RPC_INVALID_PARAMETER)
    assert_in_message(err, needle)


def redirect_stored_pq_outputs(db_path: str, commitment: str,
                               substitute: str) -> None:
    """Make the wallet database at `db_path` replace `commitment` with
    `substitute` in every raw transaction stored from now on.

    The wallet stores the transaction it built and reads it back to check it
    before broadcasting, so this stands in for a database that returns
    something other than what was requested. The wallet must be stopped."""
    con = sqlite3.connect(db_path)
    for name, event in (('insert', 'INSERT'), ('update', 'UPDATE OF raw')):
        con.execute(
            "CREATE TRIGGER redirect_pq_on_{name} AFTER {event} ON transactions "
            "WHEN instr(hex(NEW.raw), '{old}') > 0 BEGIN "
            "UPDATE transactions "
            "SET raw = unhex(replace(hex(NEW.raw), '{old}', '{new}')) "
            "WHERE id_tx = NEW.id_tx; END".format(
                name=name, event=event, old=commitment.upper(),
                new=substitute.upper()))
    con.commit()
    con.close()


class WalletPqReceiverPaymentsTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        self.activation_heights = nu_activation_nu8_at_with_nu7_at_1(NU8_HEIGHT)

    def balances(self, acct: str) -> dict:
        w = self.wallets[0]
        return {pool: account_balance_zat(w, acct, pool)
                for pool in SHIELDED_POOLS}

    def node_balance(self, address: str) -> int:
        return self.nodes[0].getaddressbalance({'addresses': [address]})['balance']

    def confirm(self, txid: str, acct: str, pq_payments: list,
                num_legacy_outputs: int) -> dict:
        """Mine `txid` and check it against `pq_payments`, the (address, amount)
        pairs it must pay to post-quantum receivers, in request order.

        The node must hold a transaction that commits to each receiver, as v7
        if it pays any. z_viewtransaction must report `num_legacy_outputs`
        P2PKH/P2SH outputs followed by exactly the post-quantum payments, each
        outgoing and numbered after the legacy outputs. Returns the view."""
        node = self.nodes[0]
        w = self.wallets[0]
        assert_true(txid in node.getrawmempool(),
                    "the transaction should have been broadcast")
        node.generate(1)
        view = wait_for_tx_scanned(w, txid)
        assert_equal(node.getrawmempool(), [])
        # A transaction that spends only transparent funds leaves the shielded
        # balance settled throughout, so also wait for the block itself.
        wait_for_wallet_sync(node, w)
        wait_account_settled(w, acct)

        raw = node.getrawtransaction(txid, 1)
        assert_equal(raw['confirmations'], 1)
        for address, _ in pq_payments:
            assert_true(COMMITMENTS[address] in raw['hex'],
                        "the mined transaction should commit to the receiver")
        if pq_payments:
            assert_equal(raw['version'], V7_TX_VERSION)
            assert_equal(view['version'], V7_TX_VERSION)

        transparent = sorted(outputs_in_pool(view, Pool.TRANSPARENT),
                             key=lambda o: o['tOut'])
        assert_equal([o['tOut'] for o in transparent],
                     list(range(num_legacy_outputs + len(pq_payments))))
        for output in transparent[:num_legacy_outputs]:
            assert_true(output.get('address') not in COMMITMENTS,
                        "P2PKH/P2SH outputs come first")
        pq_outputs = transparent[num_legacy_outputs:]
        assert_equal(
            sorted((o['address'], o['valueZat']) for o in pq_outputs),
            sorted((address, zat(amount)) for address, amount in pq_payments))
        for output in pq_outputs:
            assert_true(output['outgoing'], "the payment leaves the wallet")
            assert_true(not output['walletInternal'],
                        "the payment is not change")
        return view

    def send_many(self, acct: str, from_addr: str, recipients: list,
                  policy: PrivacyPolicy, num_legacy_outputs: int = 0) -> dict:
        """Pay `recipients` with z_sendmany and confirm (see `confirm`)."""
        w = self.wallets[0]
        opid = w.z_sendmany(
            from_addr, recipients, MIN_CONFIRMATIONS, INTERNAL_FEE, policy)
        txid = wait_and_assert_operationid_status(w, opid)
        return self.confirm(txid, acct, self.pq_payments(recipients),
                            num_legacy_outputs)

    def send_from_account(self, acct: str, source: FundSource, recipients: list,
                          policy: PrivacyPolicy,
                          num_legacy_outputs: int = 0) -> dict:
        """Pay `recipients` with z_sendfromaccount and confirm (see
        `confirm`)."""
        w = self.wallets[0]
        result = w.z_sendfromaccount(
            acct, source, recipients, MIN_CONFIRMATIONS, policy)
        return self.confirm(result['txid'], acct, self.pq_payments(recipients),
                            num_legacy_outputs)

    def send_with_pczt_rpcs(self, acct: str, from_addr: str, recipients: list,
                            policy: PrivacyPolicy,
                            num_legacy_outputs: int = 0) -> dict:
        """Pay `recipients` with pczt_create, pczt_prove, pczt_sign and
        pczt_extract, broadcast the result, and confirm (see `confirm`)."""
        node = self.nodes[0]
        w = self.wallets[0]
        created = w.pczt_create(from_addr, recipients, MIN_CONFIRMATIONS, policy)
        proved = w.pczt_prove(created['pczt'])
        signed = w.pczt_sign(proved['pczt'], policy, SIGN_STRICT)
        pq_payments = self.pq_payments(recipients)
        inspected_fees = {
            self.inspected_fee(pczt, pq_payments, num_legacy_outputs)
            for pczt in (created['pczt'], proved['pczt'], signed['pczt'])}
        extracted = w.pczt_extract(signed['pczt'])
        txid = node.sendrawtransaction(extracted['hex'])
        assert_equal(txid, extracted['txid'])
        view = self.confirm(txid, acct, pq_payments, num_legacy_outputs)
        # A signer reviews the PCZT with pczt_inspect, so the fee it shows
        # must be the fee the transaction pays.
        assert_equal(inspected_fees, {zat(Decimal(view['fee']))})
        return view

    def inspected_fee(self, pczt: str, pq_payments: list,
                      num_legacy_outputs: int) -> int:
        """Check what pczt_inspect reports for `pczt` against `pq_payments`
        (see `confirm`) and return the fee it reports, in zatoshis.

        `transparent.outputs` must hold `num_legacy_outputs` P2PKH/P2SH
        outputs followed by exactly the post-quantum payments. A payment
        missing from that list would be counted as fee."""
        inspected = self.wallets[0].pczt_inspect(pczt)
        outputs = inspected['transparent']['outputs']
        assert_equal(len(outputs), num_legacy_outputs + len(pq_payments))
        for output in outputs[:num_legacy_outputs]:
            assert_true(output.get('address') not in COMMITMENTS,
                        "P2PKH/P2SH outputs come first")
        assert_equal(
            sorted((o['address'], o['value_zat'])
                   for o in outputs[num_legacy_outputs:]),
            sorted((address, zat(amount)) for address, amount in pq_payments))
        return inspected['fee_zat']

    @staticmethod
    def pq_payments(recipients: list) -> list:
        return [(r['address'], r['amount']) for r in recipients
                if r['address'] in COMMITMENTS]

    def failed_operation_message(self, opid: str) -> str:
        """Wait for the asynchronous operation `opid` to fail and return its
        error message."""
        w = self.wallets[0]
        deadline = time.time() + OPERATION_TIMEOUT
        while time.time() < deadline:
            results = w.z_getoperationresult([opid])
            if results:
                assert_equal(results[0]['status'], OperationStatus.FAILED)
                return results[0]['error']['message']
            time.sleep(1)
        raise AssertionError("operation {} did not finish".format(opid))

    def assert_refused_on_every_rpc(self, acct: str, from_addr: str,
                                    recipients: list, policy: PrivacyPolicy,
                                    check) -> None:
        """Assert that z_sendmany, z_sendfromaccount and pczt_create each refuse
        to pay `recipients`, with an error accepted by `check`."""
        w = self.wallets[0]
        check(expect_rpc_error(
            w.z_sendmany, from_addr, recipients, MIN_CONFIRMATIONS,
            INTERNAL_FEE, policy))
        check(expect_rpc_error(
            w.z_sendfromaccount, acct, FundSource.ORCHARD, recipients,
            MIN_CONFIRMATIONS, policy))
        check(expect_rpc_error(
            w.pczt_create, from_addr, recipients, MIN_CONFIRMATIONS, policy))

    def restart_wallet(self):
        self.wallets = self.setup_wallets()
        wait_for_wallet_sync(self.nodes[0], self.wallets[0])
        return self.wallets[0]

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[0]
        taddr = self.miner_addresses[0]

        self.sync_all()

        acct = w.z_listaccounts()[0]['account_uuid']
        orchard_ua = w.z_getaddressforaccount(
            acct, [Receiver.ORCHARD])['address']
        own_p2pkh = w.z_listunifiedreceivers(w.z_getaddressforaccount(
            acct, [Receiver.P2PKH, Receiver.ORCHARD])['address'])[Receiver.P2PKH]

        other = w.z_getnewaccount(RECIPIENT_ACCOUNT)['account_uuid']
        other_orchard_ua = w.z_getaddressforaccount(
            other, [Receiver.ORCHARD])['address']
        other_p2pkh = w.z_listunifiedreceivers(w.z_getaddressforaccount(
            other, [Receiver.P2PKH, Receiver.ORCHARD])['address'])[Receiver.P2PKH]
        other_sapling = w.z_listunifiedreceivers(w.z_getaddressforaccount(
            other, [Receiver.SAPLING])['address'])[Receiver.SAPLING]

        pay_a = [payment(PQ_A, PAYMENT)]
        sent = {PQ_A: 0, PQ_B: 0, PQ_C: 0}

        def record(recipients: list) -> None:
            for address, amount in self.pq_payments(recipients):
                sent[address] += zat(amount)

        shield_coinbase(node, w, taddr, orchard_ua, acct, Pool.IRONWOOD)
        assert_true(node.getblockcount() < NU8_HEIGHT - 2,
                    "the shield must be mined well before NU8")

        # ---- Phase 1: before NU8, the receiver cannot be paid ------------
        print("Phase 1: a post-quantum-only address is refused before NU8...")
        before = self.balances(acct)
        for policy in (PrivacyPolicy.FULL_PRIVACY,
                       PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
                       PrivacyPolicy.NO_PRIVACY):
            self.assert_refused_on_every_rpc(
                acct, orchard_ua, pay_a, policy, assert_needs_nu8)
        expect_rpc_error(w.z_shieldcoinbase, taddr, PQ_A)

        # An address that also has an Orchard receiver is payable today.
        view = self.send_many(
            acct, orchard_ua, [payment(ORCHARD_AND_PQ, PAYMENT)],
            PrivacyPolicy.FULL_PRIVACY)
        assert_equal(outputs_in_pool(view, Pool.TRANSPARENT), [])
        before[Pool.IRONWOOD] -= zat(PAYMENT) + zat(Decimal(view['fee']))

        # The last request that targets a pre-NU8 block is the one made while
        # the tip is NU8_HEIGHT - 2.
        node.generate(NU8_HEIGHT - 2 - node.getblockcount())
        self.sync_all()
        wait_account_settled(w, acct)
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, pay_a, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
            assert_needs_nu8)
        assert_equal(node.getrawmempool(), [])
        assert_equal(self.balances(acct), before)
        assert_equal(self.node_balance(PQ_A), 0)
        print("  PASSED")

        # ---- Phase 2: the first payable request ---------------------------
        print("Phase 2: the first payment is mined in the NU8 activation "
              "block...")
        node.generate(1)
        self.sync_all()
        wait_account_settled(w, acct)
        assert_equal(node.getblockcount(), NU8_HEIGHT - 1)
        view = self.send_many(
            acct, orchard_ua, pay_a, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        record(pay_a)
        assert_equal(node.getblockcount(), NU8_HEIGHT)
        after = self.balances(acct)
        assert_equal(
            before[Pool.IRONWOOD] - after[Pool.IRONWOOD],
            zat(PAYMENT) + zat(Decimal(view['fee'])))
        print("  PASSED")

        # ---- Phase 3: the other RPCs, from shielded funds ----------------
        print("Phase 3: z_sendfromaccount and the PCZT RPCs pay the "
              "receiver...")
        recipients = [payment(PQ_B, PAYMENT)]
        self.send_from_account(
            acct, FundSource.ORCHARD, recipients,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        record(recipients)
        recipients = [payment(PQ_C, PAYMENT)]
        self.send_with_pczt_rpcs(
            acct, orchard_ua, recipients,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        record(recipients)
        print("  PASSED")

        # ---- Phase 4: several kinds of recipient in one transaction ------
        print("Phase 4: post-quantum outputs are numbered after the P2PKH "
              "output...")
        mixed = [
            payment(PQ_A, MIXED_PQ_A),
            payment(other_p2pkh, MIXED_P2PKH),
            payment(PQ_B, MIXED_PQ_B),
            payment(other_orchard_ua, MIXED_SHIELDED),
        ]
        for send in (
            lambda: self.send_many(
                acct, orchard_ua, mixed,
                PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS, num_legacy_outputs=1),
            lambda: self.send_with_pczt_rpcs(
                acct, orchard_ua, mixed,
                PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS, num_legacy_outputs=1),
        ):
            p2pkh_before = self.node_balance(other_p2pkh)
            view = send()
            record(mixed)
            legacy = [o for o in outputs_in_pool(view, Pool.TRANSPARENT)
                      if o['tOut'] == 0]
            assert_equal([(o['address'], o['valueZat']) for o in legacy],
                         [(other_p2pkh, zat(MIXED_P2PKH))])
            assert_equal(self.node_balance(other_p2pkh) - p2pkh_before,
                         zat(MIXED_P2PKH))
        print("  PASSED")

        # ---- Phase 5: from transparent funds -----------------------------
        print("Phase 5: all three RPCs pay the receiver from transparent "
              "funds...")
        for _ in range(NUM_TRANSPARENT_FUNDINGS):
            self.send_many(
                acct, orchard_ua, [payment(own_p2pkh, TRANSPARENT_FUNDING)],
                PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS, num_legacy_outputs=1)

        # Transparent funds paying a transparent output reveal both sides.
        err = expect_rpc_error(
            w.z_sendmany, own_p2pkh, pay_a, MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        assert_invalid_parameter(err, PrivacyPolicy.ALLOW_FULLY_TRANSPARENT)

        # Each payment leaves P2PKH change, which is numbered first.
        self.send_many(
            acct, own_p2pkh, pay_a, PrivacyPolicy.ALLOW_FULLY_TRANSPARENT,
            num_legacy_outputs=1)
        record(pay_a)
        recipients = [payment(PQ_B, PAYMENT)]
        self.send_from_account(
            acct, FundSource.ANY_TRANSPARENT, recipients,
            PrivacyPolicy.NO_PRIVACY, num_legacy_outputs=1)
        record(recipients)
        recipients = [payment(PQ_C, PAYMENT)]
        self.send_with_pczt_rpcs(
            acct, own_p2pkh, recipients, PrivacyPolicy.NO_PRIVACY,
            num_legacy_outputs=1)
        record(recipients)
        print("  PASSED")

        # ---- Phase 6: requests that must still fail ----------------------
        print("Phase 6: invalid requests are refused and change nothing...")
        wait_account_settled(w, acct)
        before = self.balances(acct)

        # Paying a transparent receiver from shielded funds reveals the
        # recipient and the amount.
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, pay_a, PrivacyPolicy.FULL_PRIVACY,
            lambda err: assert_invalid_parameter(
                err, PrivacyPolicy.ALLOW_REVEALED_AMOUNTS))
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, pay_a, PrivacyPolicy.ALLOW_REVEALED_AMOUNTS,
            lambda err: assert_invalid_parameter(
                err, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS))

        self.assert_refused_on_every_rpc(
            acct, orchard_ua, [payment(PQ_A, DUST)],
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
            lambda err: assert_invalid_parameter(err, 'dust threshold'))

        with_memo = [{'address': PQ_A, 'amount': PAYMENT, 'memo': MEMO}]
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, with_memo,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
            lambda err: assert_invalid_parameter(err, 'memo'))

        # The same receiver may not appear twice in one request.
        twice = [payment(PQ_B, PAYMENT), payment(PQ_B, PAYMENT)]
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, twice, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
            lambda err: assert_invalid_parameter(err, 'duplicated recipient'))

        # The whole balance leaves nothing for the fee.
        whole = [payment(PQ_A, Decimal(before[Pool.IRONWOOD]) / COIN)]
        self.assert_refused_on_every_rpc(
            acct, orchard_ua, whole, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS,
            lambda err: assert_in_message(err, 'Insufficient balance'))

        # Coinbase can only be shielded, and the receiver is transparent.
        expect_rpc_error(w.z_shieldcoinbase, taddr, PQ_A)

        # ZIP 219 still forbids a Sapling output funded from another pool.
        err = expect_rpc_error(
            w.z_sendmany, orchard_ua, [payment(other_sapling, PAYMENT)],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        assert_invalid_parameter(err, 'ZIP 219')

        assert_equal(node.getrawmempool(), [])
        wait_account_settled(w, acct)
        assert_equal(self.balances(acct), before)
        print("  PASSED")

        # ---- Phase 7: a shielded receiver is preferred -------------------
        print("Phase 7: an Orchard + post-quantum address is paid in the "
              "shielded pool...")
        view = self.send_many(
            acct, orchard_ua, [payment(ORCHARD_AND_PQ, PAYMENT)],
            PrivacyPolicy.FULL_PRIVACY)
        assert_equal(outputs_in_pool(view, Pool.TRANSPARENT), [])
        print("  PASSED")

        # ---- Phase 8: what the node and the wallet report ----------------
        print("Phase 8: the node credits each receiver with what was sent...")
        for address, total in sent.items():
            assert_true(total > 0, "every receiver should have been paid")
            assert_equal(self.node_balance(address), total)

        recipients = [payment(PQ_C, PAYMENT)]
        view = self.send_many(
            acct, orchard_ua, recipients,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        record(recipients)
        listed = [tx for tx in w.z_listtransactions(acct)
                  if tx['txid'] == view['txid']]
        assert_equal(len(listed), 1)
        assert_equal(listed[0]['mined_height'], node.getblockcount())
        assert_equal(listed[0]['account_balance_delta'],
                     -(zat(PAYMENT) + zat(Decimal(view['fee']))))
        assert_equal(
            [(o['pool'], o['output_index'], o['value'])
             for o in listed[0]['outputs'] if o['pool'] == Pool.TRANSPARENT],
            [(Pool.TRANSPARENT, 0, zat(PAYMENT))])
        print("  PASSED")

        # ---- Phase 9: after a restart ------------------------------------
        print("Phase 9: payments work after a wallet restart...")
        stop_wallets(self.wallets)
        wait_zallets()
        w = self.restart_wallet()
        wait_account_settled(w, acct)
        recipients = [payment(PQ_B, PAYMENT)]
        self.send_many(
            acct, orchard_ua, recipients,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        record(recipients)
        for address, total in sent.items():
            assert_equal(self.node_balance(address), total)
        print("  PASSED")

        # ---- Phase 10: a built transaction that differs from the request -
        # Last, because the inputs of a refused transaction stay locked until
        # it expires.
        print("Phase 10: a transaction paying another receiver is not "
              "broadcast...")
        stop_wallets(self.wallets)
        wait_zallets()
        redirect_stored_pq_outputs(
            os.path.join(wallet_dir(self.options.tmpdir, 0), WALLET_DB),
            COMMITMENT_A, SUBSTITUTE_COMMITMENT)
        w = self.restart_wallet()
        wait_account_settled(w, acct)
        height = node.getblockcount()

        opid = w.z_sendmany(
            orchard_ua, pay_a, MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        message = self.failed_operation_message(opid)
        assert_true('post-quantum output' in message, message)
        assert_true('has not been broadcast' in message, message)
        assert_equal(node.getrawmempool(), [])

        err = expect_rpc_error(
            w.z_sendfromaccount, acct, FundSource.ORCHARD, pay_a,
            MIN_CONFIRMATIONS, PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        assert_in_message(err, 'post-quantum output')
        assert_in_message(err, 'has not been broadcast')
        assert_equal(node.getrawmempool(), [])

        # One redirected output is enough to refuse a transaction whose other
        # outputs are as requested.
        opid = w.z_sendmany(
            orchard_ua, [payment(PQ_A, MIXED_PQ_A), payment(PQ_B, MIXED_PQ_B)],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_RECIPIENTS)
        message = self.failed_operation_message(opid)
        assert_true('post-quantum output' in message, message)
        assert_equal(node.getrawmempool(), [])

        node.generate(1)
        self.sync_all()
        assert_equal(node.getblockcount(), height + 1)
        for address, total in sent.items():
            assert_equal(self.node_balance(address), total)
        print("  PASSED")


if __name__ == '__main__':
    WalletPqReceiverPaymentsTest().main()
