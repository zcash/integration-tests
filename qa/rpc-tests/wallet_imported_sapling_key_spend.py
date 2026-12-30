#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Spending the Sapling funds of a key imported with z_importkey
# (zcash/zallet#582).
#
# z_importkey gives a Sapling spending key an account of its own, which holds
# that key and no seed. To send from the key's address, the wallet has to spend
# with the imported key itself: the key's external key for a note paid to its
# address, and its internal key for a change note.
#
# Such a key's funds are usually older than its import, and may be older than
# NU8, from which ZIP 219 lets funds leave the Sapling pool but not enter it
# from another pool. So the key's address is paid before NU8, and the key is
# imported after it, with the steps Zallet's book gives for moving the funds of
# old Sapling addresses:
#   1. z_importkey with no start height, a restart, and a wait until
#      z_getbalances shows the funds as spendable.
#   2. Part of the funds to an Orchard receiver of an account of the wallet's
#      own, which receives them in the Ironwood pool. The change stays with the
#      key's account, in Sapling, in as many notes as the wallet splits it into.
#   3. All that the key's account then holds, less the fee, to the same
#      receiver. This spends every change note of step 2, and leaves the
#      account empty.
# Each send is z_sendmany from the key's Sapling address with the
# AllowRevealedAmounts privacy policy, and is mined. Its fee is checked against
# ZIP 317, and every zatoshi of the note is accounted for.
#
# z_sendfromaccount is not covered: it derives the account's spending key from
# the wallet's seed, so it does not spend from such an account yet.
#

from decimal import Decimal

from test_framework.util import (
    COIN,
    COINBASE_MATURITY,
    INTERNAL_FEE,
    MIN_CONFIRMATIONS,
    NU8_BRANCH_ID,
    Pool,
    PrivacyPolicy,
    Receiver,
    RpcProxy,
    UpgradeStatus,
    account_balance_zat,
    assert_equal,
    assert_true,
    nu_activation_nu8_at_with_nu7_at_1,
    nustr,
    outputs_in_pool,
    shield_coinbase,
    spends_in_pool,
    wait_and_assert_operationid_status,
    wait_for_account_spendable,
    wait_for_wallet_sync,
    zat,
)
from test_framework.util_ironwood import IronwoodTestFramework

# A regtest Sapling spending key that the wallet's seed does not derive (the
# ZIP 32 master key of the all-zero seed), and the address z_importkey gives
# for it.
IMPORTED_KEY = "secret-extended-key-regtest1qqqqqqqqqqqqqq8n3zjjmvhhr854uy3qhpda3ml34haf0x388z5r7h4st4kpsf6qysqws3xh6qmha7gna72fs2n4clnc9zgyd22s658f65pex4exe56qjk5pqj9vfdq7dfdhjc2rs9jdwq0zl99uwycyrxzp86705rk687spn44e2uhm7h0hsagfvkk4n7n6nfer6u57v9cac84t7nl2zth0xpyfeg0w2p2wv2yn6jn923aaz0vdaml07l60ahapk6efchyxwysrvjsu94cs0"
IMPORTED_KEY_ADDRESS = "zregtestsapling180m058urhazk8j98zvz9fsq5zd0vd9dpsc8c6ednwd2xkc3l8z9thmxsezepzx4aascp6acpzje"

# The name z_importkey gives the account of an imported Sapling key, ahead of
# the start of the key's address.
IMPORTED_KEY_ACCOUNT_NAME = 'Imported Sapling key'

# The name of the wallet's own account that the funds are moved to.
OWN_ACCOUNT_NAME = 'own'

# `shield_coinbase` mines this many blocks past coinbase maturity before it
# shields.
SHIELD_EXTRA_BLOCKS = 20

# Defer NU8 until after the key's address is paid: the shield and the payment
# are mined in the two blocks that follow the maturity window.
NU8_HEIGHT = COINBASE_MATURITY + SHIELD_EXTRA_BLOCKS + 10

# Blocks mined past the activation height before the import, so that NU8 is
# active at the tip and not only for the block being built.
BLOCKS_PAST_NU8 = 3

# The one note the key's address is paid, before NU8.
NOTE_AMOUNT = Decimal('1')

# The first send: less than the note, so that it leaves change.
PART_AMOUNT = Decimal('0.3')

# ZIP 317's marginal fee from ZIP 2009 on, which on regtest is from the
# activation of NU7, at height 1 here. (`test_framework.zip317` holds the
# earlier one.)
REDUCED_MARGINAL_FEE = 1000

# ZIP 317 counts a Sapling bundle's spends or its outputs, whichever are more,
# and a Sapling bundle has at least two outputs. So the Sapling part of a send
# counts its notes spent or its outputs, whichever are more, and at least two.
MIN_SAPLING_ACTIONS = 2

# A payment to an Orchard receiver counts two logical actions, as an Orchard
# bundle has at least two actions.
ORCHARD_PAYMENT_ACTIONS = 2

# How long to wait, in seconds, for the restarted wallet to rescan the chain
# for the imported key: first until it is back at the tip, then until it
# reports the key's note as spendable.
RESCAN_TIMEOUT = 600


def send_fee_zat(spent: int, sapling_outputs: int = 0) -> int:
    """The ZIP 317 fee, in zatoshis, of a send to an Orchard receiver that
    spends `spent` Sapling notes and has `sapling_outputs` Sapling outputs."""
    return REDUCED_MARGINAL_FEE * (
        max(spent, sapling_outputs, MIN_SAPLING_ACTIONS)
        + ORCHARD_PAYMENT_ACTIONS)


def account_notes(wallet: RpcProxy, account_uuid: str) -> list[dict]:
    """The entries of `z_listunspent` that `account_uuid` holds."""
    return [note for note in wallet.z_listunspent(MIN_CONFIRMATIONS)
            if note['account_uuid'] == account_uuid]


def imported_key_account(wallet: RpcProxy) -> str:
    """The account z_importkey made for the key, found by its name."""
    accounts = [acct['account_uuid'] for acct in wallet.z_listaccounts()
                if (acct.get('name') or '').startswith(
                    IMPORTED_KEY_ACCOUNT_NAME)]
    assert_equal(len(accounts), 1,
                 "the wallet should have one account for the imported key")
    return accounts[0]


class WalletImportedSaplingKeySpendTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        # NU6.3 and NU7 stay at height 1; only NU8 is deferred.
        self.activation_heights = nu_activation_nu8_at_with_nu7_at_1(
            NU8_HEIGHT)

    def send(self, to_acct: str, to_addr: str, amount: Decimal,
             spendable_zat: int) -> tuple[str, dict]:
        """Send `amount` from the imported key's address to `to_addr`, an
        Orchard receiver of the account `to_acct`, with z_sendmany, and mine
        the transaction. Waits until `to_acct` can spend exactly
        `spendable_zat` in Ironwood, which it can only once the wallet has
        scanned the block. Returns the txid and its `z_viewtransaction`
        view."""
        node = self.nodes[0]
        w = self.wallets[0]
        opid = w.z_sendmany(
            IMPORTED_KEY_ADDRESS, [{'address': to_addr, 'amount': amount}],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        txid = wait_and_assert_operationid_status(w, opid)
        assert_true(txid in node.getrawmempool(),
                    "the transaction should be in the mempool")
        node.generate(1)
        # Not `wait_for_tx_scanned`: the view of a transaction the wallet made
        # has its fee before the block is scanned.
        assert_equal(
            wait_for_account_spendable(w, to_acct, Pool.IRONWOOD,
                                       min_zat=spendable_zat),
            spendable_zat)
        assert_equal(node.getrawmempool(), [])
        return txid, w.z_viewtransaction(txid)

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[0]
        taddr = self.miner_addresses[0]
        note_zat = zat(NOTE_AMOUNT)
        part_zat = zat(PART_AMOUNT)

        self.sync_all()

        funder = w.z_listaccounts()[0]['account_uuid']
        funder_ua = w.z_getaddressforaccount(
            funder, [Receiver.ORCHARD])['address']

        # ---- Setup ---------------------------------------------------------
        print("Setup: paying the key's address before NU8...")
        shield_coinbase(node, w, taddr, funder_ua, funder, Pool.IRONWOOD,
                        SHIELD_EXTRA_BLOCKS)
        opid = w.z_sendmany(
            funder_ua,
            [{'address': IMPORTED_KEY_ADDRESS, 'amount': NOTE_AMOUNT}],
            MIN_CONFIRMATIONS, INTERNAL_FEE,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
        funding_txid = wait_and_assert_operationid_status(w, opid)
        # Step 1 waits until the wallet has scanned this block for the key.
        node.generate(1)
        assert_equal(node.getrawmempool(), [])
        nu8 = node.getblockchaininfo()['upgrades'][nustr(NU8_BRANCH_ID)]
        assert_equal(nu8['status'], UpgradeStatus.PENDING)

        print("Crossing NU8, to height {}...".format(
            NU8_HEIGHT + BLOCKS_PAST_NU8))
        node.generate(NU8_HEIGHT + BLOCKS_PAST_NU8 - node.getblockcount())
        wait_for_wallet_sync(node, w)
        nu8 = node.getblockchaininfo()['upgrades'][nustr(NU8_BRANCH_ID)]
        assert_equal(nu8['status'], UpgradeStatus.ACTIVE)

        # ---- Step 1: the import --------------------------------------------
        print("Step 1: importing the key, restarting the wallet, and waiting "
              "until the key's funds are spendable...")
        imported = w.z_importkey(IMPORTED_KEY)
        assert_equal(imported['address'], IMPORTED_KEY_ADDRESS)
        w = self.restart_wallet(sync_timeout=RESCAN_TIMEOUT)
        key_acct = imported_key_account(w)
        assert_equal(
            wait_for_account_spendable(w, key_acct, Pool.SAPLING,
                                       min_zat=note_zat,
                                       timeout=RESCAN_TIMEOUT),
            note_zat)
        notes = account_notes(w, key_acct)
        assert_equal(
            [(note['txid'], note['address'], note['valueZat'])
             for note in notes],
            [(funding_txid, IMPORTED_KEY_ADDRESS, note_zat)])
        received_note = (notes[0]['txid'], notes[0]['outindex'])

        own = w.z_getnewaccount(OWN_ACCOUNT_NAME)['account_uuid']
        own_ua = w.z_getaddressforaccount(own, [Receiver.ORCHARD])['address']
        print("  PASSED")

        # ---- Step 2: part of the funds --------------------------------------
        print("Step 2: sending part of the key's funds; the change stays with "
              "the key's account...")
        part_txid, view = self.send(own, own_ua, PART_AMOUNT,
                                    spendable_zat=part_zat)
        spent = spends_in_pool(view, Pool.SAPLING)
        assert_equal(
            [(spend['txidPrev'], spend['outputPrev']) for spend in spent],
            [received_note])
        assert_equal(
            [(output['account_uuid'], output['valueZat'])
             for output in outputs_in_pool(view, Pool.IRONWOOD)],
            [(own, part_zat)])
        # How many notes the change is split into is the wallet's own policy,
        # so the change is checked as a whole, and the fee counts the Sapling
        # outputs the send has.
        sapling_outputs = outputs_in_pool(view, Pool.SAPLING)
        part_fee = send_fee_zat(len(spent), len(sapling_outputs))
        assert_equal(zat(view['fee']), part_fee)
        change = [output for output in sapling_outputs
                  if output.get('account_uuid') == key_acct
                  and output.get('walletInternal') is True]
        assert_true(len(change) >= 1, "the send should leave change")
        assert_equal(len(change), len(sapling_outputs),
                     "every Sapling output should be change of the key's "
                     "account")
        change_zat = sum(output['valueZat'] for output in change)
        assert_equal(change_zat, note_zat - part_zat - part_fee)
        assert_equal(
            wait_for_account_spendable(w, key_acct, Pool.SAPLING,
                                       min_zat=change_zat),
            change_zat)
        notes = account_notes(w, key_acct)
        assert_equal(
            sorted((note['txid'], note['outindex'], note['walletInternal'])
                   for note in notes),
            sorted((part_txid, output['output'], True) for output in change))
        print("  PASSED")

        # ---- Step 3: everything the key's account holds, less the fee -------
        print("Step 3: sending all that the key's account holds, less the "
              "fee...")
        total_zat = sum(note['valueZat'] for note in notes)
        rest_fee = send_fee_zat(len(notes))
        rest_zat = total_zat - rest_fee
        _, view = self.send(own, own_ua, Decimal(rest_zat) / COIN,
                            spendable_zat=part_zat + rest_zat)
        assert_equal(zat(view['fee']), rest_fee)
        assert_equal(
            sorted((spend['txidPrev'], spend['outputPrev'])
                   for spend in spends_in_pool(view, Pool.SAPLING)),
            sorted((note['txid'], note['outindex']) for note in notes),
            "the send should spend every change note of step 2")
        assert_equal(
            [(output['account_uuid'], output['valueZat'])
             for output in outputs_in_pool(view, Pool.IRONWOOD)],
            [(own, rest_zat)])
        # The wallet may add a change output worth 0 to the key's account, so
        # that a send without change can't be told apart from one with change.
        key_outputs = [output for output in view['outputs']
                       if output.get('account_uuid') == key_acct]
        assert_equal(sum(output['valueZat'] for output in key_outputs), 0,
                     "no funds should come back to the key's account")
        assert_true(all(output.get('walletInternal') is True
                        for output in key_outputs),
                    "every output to the key's account should be change")
        assert_equal(account_balance_zat(w, own, Pool.IRONWOOD),
                     part_zat + rest_zat)
        assert_equal(account_notes(w, key_acct), [])
        assert_equal(account_balance_zat(w, key_acct, Pool.SAPLING), 0)
        assert_equal(note_zat, part_zat + part_fee + rest_zat + rest_fee)
        print("  PASSED")


if __name__ == '__main__':
    WalletImportedSaplingKeySpendTest().main()
