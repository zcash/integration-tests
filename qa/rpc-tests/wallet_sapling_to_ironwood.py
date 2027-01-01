#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Emptying a wallet's Sapling funds into Ironwood after NU8
# (zcash/integration-tests#245).
#
# From NU8, ZIP 219 makes Sapling withdrawal-only, so what a wallet still holds
# there has to be moved out. This test checks that an account's whole Sapling
# balance can be sent to an Orchard receiver, where it arrives as Ironwood
# notes, and that nothing is left behind in Sapling.
#
# Zallet has no way to send "everything": the caller names an amount and the
# wallet adds the fee. So an account is emptied by sending its balance less the
# fee of the transaction that spends all of its notes. For each account the
# test checks that
#   - the whole balance is refused, with an error naming what was needed;
#   - one zatoshi more than the balance less the fee is refused too;
#   - the balance less the fee is accepted, and the mined transaction spends
#     every Sapling note of the account and has no Sapling output;
#   - the account then has no Sapling balance and no unspent Sapling note, and
#     the recipient's Ironwood balance grew by exactly the amount sent.
#
# The accounts differ in what they hold and in the RPC that empties them:
#   1. one note, z_sendfromaccount, to another account;
#   2. several received notes, z_sendmany, to the account's own address;
#   3. received notes and change notes, z_sendfromaccount, to its own address;
#   4. several received notes, pczt_create, pczt_prove, pczt_sign and
#      pczt_extract, to its own address;
#   5. more notes than the fee's grace actions cover many times over,
#      z_sendmany, to its own address;
#   6. received notes and one note worth the marginal fee, z_sendmany, to its
#      own address. Spending that note would cost as much as it is worth, so
#      the wallet never selects it: it stays in Sapling, reported as dust;
#   7. one note worth the marginal fee and nothing else. The account has
#      nothing to spend, so every RPC refuses and the note stays.
#
# At the end the node's Sapling value pool must hold only what the wallet still
# reports in Sapling. After a restart the wallet must report the same, and
# every account must hold in Ironwood what it held before the restart.
#
# The PCZT builder only handles Sapling once the ZIP 212 grace period is over,
# so the chain is first mined past it, with NU8 deferred to shortly after.
#

from decimal import Decimal
from enum import Enum
from typing import Callable

from test_framework.config import ZalletArgs
from test_framework.util import (
    COIN,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    FundSource,
    Pool,
    PrivacyPolicy,
    Receiver,
    RpcProxy,
    account_balance_zat,
    account_spendable_zat,
    assert_equal,
    assert_true,
    expect_rpc_error,
    nu_activation_nu8_at,
    outputs_in_pool,
    shield_coinbase,
    spends_in_pool,
    start_wallets,
    stop_wallets,
    sync_blocks,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_account_balance,
    wait_for_account_spendable,
    wait_for_tx_scanned,
    wait_zallets,
    zat,
)
from test_framework.util_ironwood import (
    CATCH_UP_TIMEOUT,
    ZIP212_GRACE_END,
    IronwoodTestFramework,
)
from test_framework.zip317 import GRACE_ACTIONS, REVISION_2_MARGINAL_FEE

# Defer NU8 far enough past the grace period for the one pre-NU8 spend, mined
# in a block of its own, with room to spare. The schedule activates NU7 at the
# same height, from which the wallet applies the ZIP 317 Revision 2 fee.
NU8_HEIGHT = ZIP212_GRACE_END + 20

# Blocks mined past the activation height before the post-NU8 spends, so NU8 is
# active at the tip and not only for the block being built.
BLOCKS_PAST_NU8 = 3

# The value of each Sapling note an account is paid.
NOTE_VALUE = Decimal('0.1')

# A note worth exactly the marginal fee, which is what spending it adds to a
# transaction's fee. The wallet treats such a note as dust.
DUST_VALUE_ZAT = REVISION_2_MARGINAL_FEE

# The amount account 3 pays another account's Sapling address before NU8, to be
# left with Sapling change, which the wallet may split into several notes. Less
# than one note.
CHANGE_MAKING_SPEND = Decimal('0.03')

# The logical actions of a transaction that spends Sapling notes into Ironwood
# without Sapling change, besides its Sapling spends: the builder pads the
# Ironwood bundle to two actions.
IRONWOOD_ACTIONS = 2

# The Sapling logical actions of a transaction are the larger of its spends and
# its outputs. With no payment or change in Sapling, the builder still pads the
# Sapling bundle to two outputs.
MIN_SAPLING_ACTIONS = 2

# The JSON-RPC error code of a send the account cannot pay for
# (`RPC_WALLET_ERROR` in zcashd).
RPC_WALLET_ERROR = -4

# The key of the dust component of a `z_getbalances` Balance object.
DUST_BALANCE_KEY = 'dust'

# How long the wallet lets one RPC run, in seconds. `z_sendfromaccount` and
# `pczt_prove` create the Sapling proofs before they return, and on a loaded
# two-core host a four-note spend has outlasted the wallet's default of 30.
WALLET_RPC_TIMEOUT = 240

# The name of the account that funds the others, and of the one that only
# receives.
RECIPIENT_ACCOUNT_NAME = 'recipient'


class Via(str, Enum):
    """The RPCs an account's Sapling funds are sent with."""
    SEND_MANY = 'z_sendmany'
    SEND_FROM_ACCOUNT = 'z_sendfromaccount'
    PCZT = 'pczt_create, pczt_prove, pczt_sign, pczt_extract'


class Holder(str, Enum):
    """The accounts whose Sapling funds are emptied, by what they hold."""
    SINGLE_NOTE = 'single-note'
    RECEIVED_NOTES = 'received-notes'
    RECEIVED_AND_CHANGE = 'received-and-change'
    PCZT = 'pczt'
    MANY_NOTES = 'many-notes'
    WITH_DUST = 'with-dust'
    DUST_ONLY = 'dust-only'


# How many notes of `NOTE_VALUE` each account is paid. The largest count makes
# the fee depend on the number of spends well beyond the grace actions, and is
# kept at what one transaction proves in well under the wallet's RPC timeout.
RECEIVED_NOTES = {
    Holder.SINGLE_NOTE: 1,
    Holder.RECEIVED_NOTES: 4,
    Holder.RECEIVED_AND_CHANGE: 3,
    Holder.PCZT: 3,
    Holder.MANY_NOTES: 20,
    Holder.WITH_DUST: 2,
    Holder.DUST_ONLY: 0,
}

# The accounts that are also paid a note of `DUST_VALUE_ZAT`.
DUST_HOLDERS = (Holder.WITH_DUST, Holder.DUST_ONLY)


def emptying_fee_zat(num_notes: int) -> int:
    """The ZIP 317 fee, in zatoshis, of the transaction that spends `num_notes`
    Sapling notes into Ironwood with no Sapling output."""
    logical_actions = max(num_notes, MIN_SAPLING_ACTIONS) + IRONWOOD_ACTIONS
    return REVISION_2_MARGINAL_FEE * max(GRACE_ACTIONS, logical_actions)


def zec(zatoshis: int) -> Decimal:
    """`zatoshis` as the ZEC amount an RPC takes."""
    return (Decimal(zatoshis) / COIN).quantize(Decimal('0.00000001'))


def unspent_sapling_notes(wallet: RpcProxy, acct: str) -> list[dict]:
    """The unspent Sapling notes `z_listunspent` reports for `acct`."""
    return [
        note for note in wallet.z_listunspent(MIN_CONFIRMATIONS)
        if note['pool'] == Pool.SAPLING and note['account_uuid'] == acct
    ]


def sapling_dust_zat(wallet: RpcProxy, acct: str) -> int:
    """The value `z_getbalances` reports as Sapling dust for `acct`."""
    for account in wallet.z_getbalances(MIN_CONFIRMATIONS)['accounts']:
        if account['account_uuid'] == acct:
            dust = account.get(Pool.SAPLING, {}).get(DUST_BALANCE_KEY)
            return 0 if dust is None else dust['valueZat']
    raise AssertionError("no account {} in z_getbalances".format(acct))


def node_sapling_pool_zat(node: RpcProxy) -> int:
    """The value the node accounts to the Sapling pool."""
    for pool in node.getblockchaininfo()['valuePools']:
        if pool['id'] == Pool.SAPLING:
            return int(pool['chainValueZat'])
    raise AssertionError("no Sapling pool in valuePools")


class WalletSaplingToIronwoodTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        self.activation_heights = nu_activation_nu8_at(NU8_HEIGHT)
        # What each account should hold in Ironwood, in zatoshis, by account
        # UUID. Set when the account is first paid into, and kept up to date
        # by `empty_sapling`.
        self.ironwood_zat = {}

    def setup_wallets(self) -> list[RpcProxy]:
        zallet_args = [
            ZalletArgs(activation_heights=self.activation_heights,
                       rpc_timeout=WALLET_RPC_TIMEOUT)
            for _ in range(self.num_wallets)
        ]
        return start_wallets(
            self.num_wallets, self.options.tmpdir, zallet_args=zallet_args)

    def send(self, via: Via, acct: str, to_addr: str, amount: Decimal) -> str:
        """Send `amount` of `acct`'s Sapling funds to `to_addr` through `via`,
        and return the ID of the broadcast transaction. Raises the RPC's error
        if the transaction cannot be built."""
        node = self.nodes[0]
        w = self.wallets[0]
        recipients = [{'address': to_addr, 'amount': amount}]
        # A Sapling spend paying into Ironwood reveals the amount that crosses
        # between the pools.
        policy = PrivacyPolicy.ALLOW_REVEALED_AMOUNTS
        if via == Via.SEND_MANY:
            opid = w.z_sendmany(
                self.sapling_ua[acct], recipients, MIN_CONFIRMATIONS,
                INTERNAL_FEE, policy)
            return wait_and_assert_operationid_status(w, opid)
        if via == Via.SEND_FROM_ACCOUNT:
            return w.z_sendfromaccount(
                acct, FundSource.SAPLING, recipients, MIN_CONFIRMATIONS,
                policy)['txid']
        created = w.pczt_create(
            self.sapling_ua[acct], recipients, MIN_CONFIRMATIONS, policy)
        proved = w.pczt_prove(created['pczt'])
        signed = w.pczt_sign(proved['pczt'], policy)
        return node.sendrawtransaction(w.pczt_extract(signed['pczt'])['hex'])

    def assert_insufficient(self, via: Via, acct: str, to_addr: str,
                            amount_zat: int, have_zat: int,
                            fee_zat: int) -> None:
        """Assert that sending `amount_zat` is refused because the account has
        `have_zat` to spend and the payment and its `fee_zat` need more."""
        error = expect_rpc_error(
            self.send, via, acct, to_addr, zec(amount_zat)).error
        assert_equal(error['code'], RPC_WALLET_ERROR)
        expected = "Insufficient balance (have {}, need {} including fee)".format(
            have_zat, amount_zat + fee_zat)
        assert_true(expected in error['message'],
                    "expected '{}' in '{}'".format(expected, error['message']))

    def empty_sapling(self, via: Via, acct: str, recipient_acct: str,
                      left_behind_zat: int = 0) -> None:
        """Send all of `acct`'s spendable Sapling funds to `recipient_acct`'s
        Orchard receiver through `via`, and check what the transaction did.
        `left_behind_zat` is the Sapling value the wallet cannot spend."""
        node = self.nodes[0]
        w = self.wallets[0]
        to_addr = self.orchard_ua[recipient_acct]

        notes = unspent_sapling_notes(w, acct)
        spendable = account_spendable_zat(w, acct, Pool.SAPLING)
        assert_equal(sum(zat(note['value']) for note in notes), spendable)
        assert_equal(account_balance_zat(w, acct, Pool.SAPLING),
                     spendable + left_behind_zat)
        fee = emptying_fee_zat(len(notes))
        ironwood_before = account_balance_zat(w, recipient_acct, Pool.IRONWOOD)
        assert_equal(ironwood_before, self.ironwood_zat.get(recipient_acct, 0))

        # The wallet adds the fee to the amount, so the balance cannot be sent
        # whole, and neither can a zatoshi more than the balance less the fee.
        self.assert_insufficient(via, acct, to_addr, spendable, spendable, fee)
        self.assert_insufficient(
            via, acct, to_addr, spendable - fee + 1, spendable, fee)
        assert_equal(node.getrawmempool(), [])

        amount = spendable - fee
        txid = self.send(via, acct, to_addr, zec(amount))
        assert_equal(node.getrawmempool(), [txid])
        node.generate(1)
        view = wait_for_tx_scanned(w, txid)

        assert_equal(len(spends_in_pool(view, Pool.SAPLING)), len(notes),
                     "every Sapling note should be spent")
        assert_equal(len(view['spends']), len(notes),
                     "only Sapling notes should be spent")
        assert_equal(outputs_in_pool(view, Pool.SAPLING), [],
                     "nothing should be returned to Sapling")
        assert_equal(
            sum(zat(output['value'])
                for output in outputs_in_pool(view, Pool.IRONWOOD)),
            amount, "the Ironwood outputs should hold the amount sent")

        wait_for_account_spendable(
            w, recipient_acct, Pool.IRONWOOD, min_zat=ironwood_before + amount)
        assert_equal(account_balance_zat(w, recipient_acct, Pool.IRONWOOD),
                     ironwood_before + amount)
        self.ironwood_zat[recipient_acct] = ironwood_before + amount
        self.assert_sapling_emptied(acct, left_behind_zat)

    def assert_dust_only_unspendable(self, acct: str, to_addr: str) -> None:
        """Assert that `acct`, whose only Sapling note is dust, has nothing to
        send to `to_addr` through any RPC, and keeps the note."""
        node = self.nodes[0]
        self.assert_sapling_emptied(acct, DUST_VALUE_ZAT)
        for via in Via:
            error = expect_rpc_error(
                self.send, via, acct, to_addr, zec(1)).error
            assert_equal(error['code'], RPC_WALLET_ERROR)
            assert_true(
                "Insufficient balance (have 0, need " in error['message'],
                "unexpected error '{}'".format(error['message']))
        assert_equal(node.getrawmempool(), [])
        assert_equal(
            account_balance_zat(self.wallets[0], acct, Pool.IRONWOOD), 0)
        self.assert_sapling_emptied(acct, DUST_VALUE_ZAT)

    def assert_sapling_emptied(self, acct: str, left_behind_zat: int) -> None:
        """Assert that `acct` has no spendable Sapling value and no unspent
        Sapling note, and holds `left_behind_zat` of Sapling dust."""
        w = self.wallets[0]
        assert_equal(account_spendable_zat(w, acct, Pool.SAPLING), 0)
        assert_equal(account_balance_zat(w, acct, Pool.SAPLING),
                     left_behind_zat)
        assert_equal(sapling_dust_zat(w, acct), left_behind_zat)
        assert_equal(unspent_sapling_notes(w, acct), [])

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[0]
        taddr = self.miner_addresses[0]

        self.sync_all()

        funder = w.z_listaccounts()[0]['account_uuid']
        funder_ua = w.z_getaddressforaccount(
            funder, [Receiver.ORCHARD])['address']

        self.orchard_ua = {}
        self.sapling_ua = {}
        sapling_addr = {}
        accounts = {}
        for name in list(Holder) + [RECIPIENT_ACCOUNT_NAME]:
            acct = w.z_getnewaccount(name)['account_uuid']
            accounts[name] = acct
            self.orchard_ua[acct] = w.z_getaddressforaccount(
                acct, [Receiver.ORCHARD])['address']
            self.sapling_ua[acct] = w.z_getaddressforaccount(
                acct, [Receiver.SAPLING])['address']
            sapling_addr[acct] = w.z_listunifiedreceivers(
                self.sapling_ua[acct])[Receiver.SAPLING]
        recipient = accounts[RECIPIENT_ACCOUNT_NAME]
        # A second Sapling address of each account that is paid a dust note,
        # because one transaction cannot pay the same address twice.
        dust_addr = {
            holder: w.z_listunifiedreceivers(w.z_getaddressforaccount(
                accounts[holder], [Receiver.SAPLING])['address'])[
                    Receiver.SAPLING]
            for holder in DUST_HOLDERS}

        # ---- Setup -------------------------------------------------------
        print("Setup: paying the accounts their Sapling notes...")
        shield_coinbase(node, w, taddr, funder_ua, funder, Pool.IRONWOOD)
        for round_ in range(max(RECEIVED_NOTES.values())):
            recipients = [
                {'address': sapling_addr[accounts[holder]],
                 'amount': NOTE_VALUE}
                for holder, count in RECEIVED_NOTES.items() if round_ < count]
            if round_ == 0:
                recipients.extend(
                    {'address': dust_addr[holder],
                     'amount': zec(DUST_VALUE_ZAT)}
                    for holder in DUST_HOLDERS)
            opid = w.z_sendmany(
                funder_ua, recipients, MIN_CONFIRMATIONS, INTERNAL_FEE,
                PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
            txid = wait_and_assert_operationid_status(w, opid)
            node.generate(1)
            wait_for_tx_scanned(w, txid)
            wait_account_settled(w, funder)

        print("Setup: mining past the ZIP 212 grace period, to height {}..."
              .format(ZIP212_GRACE_END))
        self.mine_to_with_wallets_stopped(ZIP212_GRACE_END)
        w = self.wallets[0]
        for holder, count in RECEIVED_NOTES.items():
            wait_for_account_spendable(
                w, accounts[holder], Pool.SAPLING,
                min_zat=count * zat(NOTE_VALUE), timeout=CATCH_UP_TIMEOUT)
            assert_equal(len(unspent_sapling_notes(w, accounts[holder])),
                         count)

        # A dust note is held, but is neither spendable nor listed.
        for holder in DUST_HOLDERS:
            assert_equal(
                account_balance_zat(w, accounts[holder], Pool.SAPLING),
                RECEIVED_NOTES[holder] * zat(NOTE_VALUE) + DUST_VALUE_ZAT)
            assert_equal(sapling_dust_zat(w, accounts[holder]), DUST_VALUE_ZAT)

        print("Setup: a Sapling -> Sapling spend, for change notes...")
        with_change = accounts[Holder.RECEIVED_AND_CHANGE]
        txid = w.z_sendfromaccount(
            with_change, FundSource.SAPLING,
            [{'address': sapling_addr[recipient],
              'amount': CHANGE_MAKING_SPEND}],
            MIN_CONFIRMATIONS, PrivacyPolicy.FULL_PRIVACY)['txid']
        node.generate(1)
        view = wait_for_tx_scanned(w, txid)
        wait_account_settled(w, with_change)
        notes = unspent_sapling_notes(w, with_change)
        change_notes = [note for note in notes if note['walletInternal']]
        assert_true(len(change_notes) >= 1, "the spend should leave change")
        assert_true(len(notes) > len(change_notes),
                    "a received note should be left beside the change")
        assert_equal(
            len(notes),
            RECEIVED_NOTES[Holder.RECEIVED_AND_CHANGE]
            - len(spends_in_pool(view, Pool.SAPLING)) + len(change_notes))

        print("Crossing NU8, to height {}...".format(
            NU8_HEIGHT + BLOCKS_PAST_NU8))
        assert_true(node.getblockcount() < NU8_HEIGHT,
                    "the setup must precede NU8")
        self.mine_to(NU8_HEIGHT + BLOCKS_PAST_NU8)

        # ---- Emptying each account ---------------------------------------
        def run_phase(number: int, what: str, empty: Callable) -> None:
            print("Phase {}: {}...".format(number, what))
            empty()
            print("  PASSED")

        def own(holder: Holder, via: Via, left_behind_zat: int = 0) -> Callable:
            acct = accounts[holder]
            return lambda: self.empty_sapling(via, acct, acct, left_behind_zat)

        run_phase(1, "one note, z_sendfromaccount, to another account",
                  lambda: self.empty_sapling(
                      Via.SEND_FROM_ACCOUNT, accounts[Holder.SINGLE_NOTE],
                      recipient))
        run_phase(2, "received notes, z_sendmany",
                  own(Holder.RECEIVED_NOTES, Via.SEND_MANY))
        run_phase(3, "received notes and change notes, z_sendfromaccount",
                  own(Holder.RECEIVED_AND_CHANGE, Via.SEND_FROM_ACCOUNT))
        run_phase(4, "received notes, the PCZT RPCs",
                  own(Holder.PCZT, Via.PCZT))
        run_phase(5, "{} notes, z_sendmany".format(
                      RECEIVED_NOTES[Holder.MANY_NOTES]),
                  own(Holder.MANY_NOTES, Via.SEND_MANY))
        run_phase(6, "received notes beside a dust note, z_sendmany",
                  own(Holder.WITH_DUST, Via.SEND_MANY, DUST_VALUE_ZAT))
        dust_only = accounts[Holder.DUST_ONLY]
        run_phase(7, "a dust note alone, every RPC",
                  lambda: self.assert_dust_only_unspendable(
                      dust_only, self.orchard_ua[dust_only]))

        # ---- What is left in Sapling -------------------------------------
        print("Checking the Sapling pool and the wallet after a restart...")
        left_behind = {
            holder: DUST_VALUE_ZAT if holder in DUST_HOLDERS else 0
            for holder in Holder}
        recipient_sapling = zat(CHANGE_MAKING_SPEND)
        assert_equal(account_balance_zat(w, recipient, Pool.SAPLING),
                     recipient_sapling)
        assert_equal(account_balance_zat(w, funder, Pool.SAPLING), 0)
        assert_equal(node_sapling_pool_zat(node),
                     recipient_sapling + sum(left_behind.values()))

        ironwood_before_restart = {
            acct: account_balance_zat(w, acct, Pool.IRONWOOD)
            for acct in [funder] + list(accounts.values())}
        for acct in accounts.values():
            assert_equal(ironwood_before_restart[acct],
                         self.ironwood_zat.get(acct, 0))
        assert_true(ironwood_before_restart[funder] > 0,
                    "the funder should hold its Ironwood change")

        stop_wallets(self.wallets)
        wait_zallets()
        self.wallets = self.setup_wallets()
        w = self.wallets[0]
        sync_blocks(self.nodes, self.wallets)
        wait_for_account_balance(
            w, recipient, Pool.SAPLING, recipient_sapling)
        for holder in Holder:
            self.assert_sapling_emptied(accounts[holder], left_behind[holder])
        # The funds are where they were sent: a wallet that emptied Sapling
        # but lost track of what it paid into Ironwood would pass the checks
        # above.
        for acct, ironwood in ironwood_before_restart.items():
            wait_for_account_balance(w, acct, Pool.IRONWOOD, ironwood)
            assert_equal(
                account_spendable_zat(w, acct, Pool.IRONWOOD), ironwood)
        print("  PASSED")


if __name__ == '__main__':
    WalletSaplingToIronwoodTest().main()
