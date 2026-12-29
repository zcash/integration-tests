#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Spending Sapling notes through Zallet's PCZT path (zcash/zallet#964).
#
# z_sendfromaccount, and pczt_create followed by pczt_prove, build a PCZT and
# then prove it. A Sapling spend can only be proven with the proof generation
# key of the scope its note was received under: the external key for a note
# paid to one of the account's addresses, the internal key for a change note.
# The external key on a change note proves, but the spend then fails to sign.
#
# The PCZT builder only handles Sapling once the ZIP 212 grace period is over,
# so the chain is first mined past it. NU8 is deferred to shortly after that,
# so the same chain also covers the case that matters most from NU8, when
# ZIP 219 makes Sapling withdrawal-only: getting funds out of it.
#
# Before NU8, spending notes paid to the account's Sapling address:
#   1. z_sendfromaccount from Sapling to an Orchard receiver.
#   2. pczt_create, pczt_prove, pczt_sign and pczt_extract from Sapling to
#      another account's Sapling address. This leaves a Sapling change note.
#
# After NU8, spending change notes:
#   3. The PCZT RPCs again, for more than the remaining received note holds,
#      so one transaction spends a received note and the change note together.
#   4. z_sendfromaccount to an Orchard receiver, when a change note is the only
#      Sapling note the account has left.
#
# Each transaction is broadcast and mined, and its Sapling spends are checked
# against the scope of the notes it was expected to spend.
#
# A proof generation key reveals the incoming viewing key of the scope it
# belongs to, and only the prover needs it. So every PCZT the wallet returns
# (created, proved, proved again, signed, and signed before proving) is also
# checked with pczt_inspect to carry none.
#
# The wallet derives those keys from its seed, so its age identity is encrypted
# with a passphrase here, which lets the test lock it. On a locked wallet,
# pczt_prove and pczt_sign of a PCZT that still needs the seed must ask for the
# wallet to be unlocked, rather than report a missing key or sign nothing, and
# pczt_prove of a PCZT that is already proved must still succeed.
#
# A second wallet, with a seed of its own, is handed the same PCZTs. Unlocking
# it cannot help, so locked or not it must report the missing key from
# pczt_prove, sign nothing in pczt_sign, and add no key to what it returns.
#

from collections import Counter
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
    RPC_VERIFY_ERROR,
    RPC_WALLET_UNLOCK_NEEDED,
    Receiver,
    RpcProxy,
    account_spendable_zat,
    assert_equal,
    assert_true,
    expect_rpc_error,
    nu_activation_nu8_at,
    outputs_in_pool,
    prepare_passphrase_wallets_for_mining,
    shield_coinbase,
    spends_in_pool,
    stop_wallets,
    sync_blocks,
    wait_account_settled,
    wait_and_assert_operationid_status,
    wait_for_tx_scanned,
    wait_zallets,
)
from test_framework.util_ironwood import IronwoodTestFramework

# The number of blocks after Canopy activation during which a Sapling or Orchard
# output may still use the pre-ZIP 212 note plaintext (ZIP 212's grace period).
# Zallet's PCZT builder refuses a transaction with a Sapling bundle until the
# grace period is over.
ZIP212_GRACE_PERIOD = 32256

# Canopy activates at height 1 in every schedule this framework uses, so the
# grace period is over for a transaction built once the tip is at this height.
CANOPY_HEIGHT = 1
ZIP212_GRACE_END = CANOPY_HEIGHT + ZIP212_GRACE_PERIOD

# Defer NU8 far enough past the grace period for the two pre-NU8 spends, each
# mined in a block of its own, with room to spare.
NU8_HEIGHT = ZIP212_GRACE_END + 20

# Blocks mined past the activation height before the post-NU8 spends, so NU8 is
# active at the tip and not only for the block being built.
BLOCKS_PAST_NU8 = 3

# How many blocks to mine per `generate` call while the wallet is stopped, and
# while it is running. A running wallet is given each batch to scan before the
# next is mined.
OFFLINE_MINING_BATCH = 500
ONLINE_MINING_BATCH = 25

# How long to wait for the wallet to scan the chain mined while it was stopped,
# and for its notes to be spendable again afterwards, in seconds.
CATCH_UP_TIMEOUT = 3600

# The Sapling notes the account is paid before the grace period ends, each in a
# transaction of its own: two for the pre-NU8 spends, and one for the post-NU8
# spend that must combine a received note with a change note. No more than
# that, because each further spend adds seconds of proving to one pczt_prove
# call, which has to finish inside the wallet's RPC timeout.
RECEIVED_NOTES = 3
NOTE_VALUE = Decimal('1')

# The amount of each pre-NU8 spend. Less than one note, so each spends exactly
# one, and the Sapling -> Sapling spend leaves change.
SINGLE_NOTE_SPEND = Decimal('0.5')

# The received notes still unspent after the two pre-NU8 spends, which spend one
# each.
UNSPENT_RECEIVED_NOTES = RECEIVED_NOTES - 2

# The amount of the post-NU8 Sapling -> Sapling spend. More than the remaining
# received note holds (1 ZEC), and less than it holds together with the change
# of phase 2 (just under 1.5 ZEC), so it must spend both.
MIXED_SCOPE_SPEND = Decimal('1.2')

# The amount of the final spend, which the change of phase 3 (just under
# 0.3 ZEC) covers on its own.
CHANGE_ONLY_SPEND = Decimal('0.1')

# Whether pczt_sign must fail when it cannot sign every input. The wallet holds
# the key for every spend in this test, so nothing may be left unsigned.
SIGN_STRICT = True

# The Sapling spends that may carry a proof generation key in a PCZT returned
# by pczt_create, pczt_prove or pczt_sign. The wallet sets the keys it needs
# from its seed, and removes them again before returning the PCZT.
SPENDS_WITH_PROOF_GENERATION_KEY = 0

# The name of the second account, which only receives.
OTHER_ACCOUNT_NAME = 'recipient'

# The passphrase the wallet's age identity is encrypted with.
WALLET_PASSPHRASE = 'wallet_sapling_pczt_spend'

# How long walletpassphrase keeps the wallet unlocked, in seconds. Longer than
# the test runs, so the wallet only locks when the test locks it.
UNLOCK_SECONDS = 24 * 60 * 60

# The message of the error a locked wallet returns.
WALLET_LOCKED_MESSAGE = 'Wallet is locked'

# The wallet that owns the funds and builds every transaction, and the wallet
# with another seed that is handed the first one's PCZTs.
SPENDING_WALLET = 0
FOREIGN_WALLET = 1

# What pczt_prove's error names when a Sapling spend has no proof generation
# key and the wallet could not derive one.
MISSING_PROOF_GENERATION_KEY = 'MissingProofGenerationKey'

# Whether pczt_sign may leave inputs unsigned, as the foreign wallet must.
SIGN_LENIENT = False


class NoteScope(str, Enum):
    """Which of an account's keys a Sapling note was received under."""
    # A note paid to one of the account's addresses.
    EXTERNAL = 'external'
    # A change note the wallet sent to itself.
    INTERNAL = 'internal'


def sapling_note_scopes(wallet: RpcProxy, acct: str) -> dict:
    """The scope of each of `acct`'s unspent Sapling notes, keyed by the
    `(txid, output index)` that created it."""
    return {
        (note['txid'], note['outindex']):
            NoteScope.INTERNAL if note['walletInternal']
            else NoteScope.EXTERNAL
        for note in wallet.z_listunspent(MIN_CONFIRMATIONS)
        if note['pool'] == Pool.SAPLING and note['account_uuid'] == acct
    }


class WalletSaplingPcztSpendTest(IronwoodTestFramework):

    def __init__(self) -> None:
        super().__init__()
        self.activation_heights = nu_activation_nu8_at(NU8_HEIGHT)
        # The framework runs one node per wallet.
        self.num_nodes = 2
        self.num_wallets = 2

    def prepare_wallets(self) -> None:
        zallet_args = [
            ZalletArgs(activation_heights=self.activation_heights)
            for _ in range(self.num_wallets)
        ]
        self.miner_addresses = prepare_passphrase_wallets_for_mining(
            self.num_wallets, self.options.tmpdir, WALLET_PASSPHRASE,
            zallet_args=zallet_args)

    def setup_wallets(self) -> list[RpcProxy]:
        """Start the wallets, which start locked, and unlock them."""
        wallets = super().setup_wallets()
        for wallet in wallets:
            wallet.walletpassphrase(WALLET_PASSPHRASE, UNLOCK_SECONDS)
        return wallets

    def assert_wallet_unlock_needed(self, rpc: Callable, *args) -> None:
        """Assert that `rpc(*args)` fails because the wallet is locked."""
        error = expect_rpc_error(rpc, *args).error
        assert_equal(error['code'], RPC_WALLET_UNLOCK_NEEDED)
        assert_equal(error['message'], WALLET_LOCKED_MESSAGE)

    def assert_foreign_wallet_cannot_prove_or_sign(
            self, pczt: str, num_spends: int, has_proofs: bool,
            policy: PrivacyPolicy) -> None:
        """Assert that the wallet with another seed, locked or unlocked,
        reports the missing key from pczt_prove of `pczt` (or has nothing to
        prove, if `has_proofs`), signs none of its `num_spends` Sapling spends,
        and adds no proof generation key to it."""
        foreign = self.wallets[FOREIGN_WALLET]
        for lock_wallet in (False, True):
            if lock_wallet:
                foreign.walletlock()

            if has_proofs:
                proved = foreign.pczt_prove(pczt)
                assert_true(not proved['sapling_proven'],
                            "a proven PCZT should need no further Sapling proofs")
                assert_equal(proved['pczt'], pczt)
            else:
                error = expect_rpc_error(foreign.pczt_prove, pczt).error
                assert_equal(error['code'], RPC_VERIFY_ERROR)
                assert_true(MISSING_PROOF_GENERATION_KEY in error['message'],
                            "unexpected pczt_prove error: %s" % error['message'])

            signed = foreign.pczt_sign(pczt, policy, SIGN_LENIENT)
            assert_equal(signed['sapling_signed'], 0)
            assert_equal(len(signed['unsigned_sapling']), num_spends)
            self.assert_no_proof_generation_keys(
                signed['pczt'], num_spends, has_proofs,
                "the foreign wallet's pczt_sign")

            error = expect_rpc_error(
                foreign.pczt_sign, pczt, policy, SIGN_STRICT).error
            assert_equal(error['code'], RPC_VERIFY_ERROR)
        foreign.walletpassphrase(WALLET_PASSPHRASE, UNLOCK_SECONDS)

    def mine_to_with_wallet_stopped(self, height: int) -> RpcProxy:
        """Mine to `height` with the wallets stopped, then restart them and
        block until they have scanned the new blocks. Returns the spending
        wallet's new RPC handle.

        The wallet is stopped because Zallet's chain follower can die when the
        node gains blocks much faster than it reads them, after which the
        wallet never advances (zcash/zallet#1060). It also makes the mining
        quicker."""
        node = self.nodes[0]
        stop_wallets(self.wallets)
        wait_zallets()
        while node.getblockcount() < height:
            node.generate(
                min(OFFLINE_MINING_BATCH, height - node.getblockcount()))
        self.wallets = self.setup_wallets()
        sync_blocks(self.nodes, self.wallets, timeout=CATCH_UP_TIMEOUT)
        return self.wallets[SPENDING_WALLET]

    def mine_to(self, height: int) -> None:
        """Mine to `height` with the wallet running."""
        node = self.nodes[0]
        while node.getblockcount() < height:
            node.generate(
                min(ONLINE_MINING_BATCH, height - node.getblockcount()))
            self.sync_all()

    def confirm(self, txid: str, acct: str, scopes: dict,
                expected_scopes: dict, output_pool: Pool) -> None:
        """Mine `txid` and assert that its Sapling spends are of notes with
        `expected_scopes` (a count per `NoteScope`), looked up in `scopes` as
        taken before the transaction was built, and that it pays into
        `output_pool`."""
        node = self.nodes[0]
        w = self.wallets[SPENDING_WALLET]
        assert_true(txid in node.getrawmempool(),
                    "the transaction should be in the mempool")
        node.generate(1)
        view = wait_for_tx_scanned(w, txid)
        assert_equal(node.getrawmempool(), [])

        spends = spends_in_pool(view, Pool.SAPLING)
        assert_equal(len(spends), len(view['spends']),
                     "every spend should be a Sapling spend")
        spent_scopes = Counter(
            scopes[(spend['txidPrev'], spend['outputPrev'])]
            for spend in spends)
        assert_equal(spent_scopes, Counter(expected_scopes))
        assert_true(len(outputs_in_pool(view, output_pool)) >= 1,
                    "the payment should be a {} output".format(
                        output_pool.value))
        wait_account_settled(w, acct)

    def send_from_account(self, acct: str, to_addr: str, amount: Decimal,
                          policy: PrivacyPolicy, expected_scopes: dict,
                          output_pool: Pool) -> None:
        """Spend `acct`'s Sapling funds with z_sendfromaccount and confirm the
        transaction (see `confirm`)."""
        w = self.wallets[SPENDING_WALLET]
        scopes = sapling_note_scopes(w, acct)
        result = w.z_sendfromaccount(
            acct, FundSource.SAPLING,
            [{'address': to_addr, 'amount': amount}],
            MIN_CONFIRMATIONS, policy)
        self.confirm(result['txid'], acct, scopes, expected_scopes,
                     output_pool)

    def assert_no_proof_generation_keys(self, pczt: str, num_spends: int,
                                        proofs_complete: bool,
                                        returned_by: str) -> None:
        """Assert that `pczt` has `num_spends` Sapling spends, none carrying a
        proof generation key, and that its Sapling proofs are present or not
        as `proofs_complete` says."""
        sapling = self.wallets[SPENDING_WALLET].pczt_inspect(pczt)['sapling']
        assert_equal(sapling['spends'], num_spends)
        assert_equal(sapling['proofs_complete'], proofs_complete)
        assert_equal(
            sapling['spends_with_proof_generation_key'],
            SPENDS_WITH_PROOF_GENERATION_KEY,
            "the PCZT returned by {} should carry no proof generation key"
            .format(returned_by))

    def send_with_pczt_rpcs(self, acct: str, from_addr: str, to_addr: str,
                            amount: Decimal, policy: PrivacyPolicy,
                            expected_scopes: dict, output_pool: Pool) -> None:
        """Spend from `from_addr` with pczt_create, pczt_prove, pczt_sign and
        pczt_extract, broadcast the result, and confirm the transaction (see
        `confirm`)."""
        node = self.nodes[0]
        w = self.wallets[SPENDING_WALLET]
        scopes = sapling_note_scopes(w, acct)
        num_spends = sum(expected_scopes.values())

        created = w.pczt_create(
            from_addr, [{'address': to_addr, 'amount': amount}],
            MIN_CONFIRMATIONS, policy)

        self.assert_no_proof_generation_keys(
            created['pczt'], num_spends, False, 'pczt_create')

        # Both RPCs need the seed for this PCZT, so a locked wallet must say
        # that it is locked.
        self.assert_foreign_wallet_cannot_prove_or_sign(
            created['pczt'], num_spends, False, policy)

        w.walletlock()
        self.assert_wallet_unlock_needed(w.pczt_prove, created['pczt'])
        self.assert_wallet_unlock_needed(
            w.pczt_sign, created['pczt'], policy, SIGN_STRICT)
        w.walletpassphrase(WALLET_PASSPHRASE, UNLOCK_SECONDS)

        proved = w.pczt_prove(created['pczt'])
        assert_true(proved['sapling_proven'],
                    "pczt_prove should have created the Sapling proofs")
        self.assert_no_proof_generation_keys(
            proved['pczt'], num_spends, True, 'pczt_prove')

        # Proving again is a no-op: the proofs are already in the PCZT, so the
        # keys that were removed from it are not needed again. That makes it
        # work on a locked wallet too, while signing still needs the seed.
        for lock_wallet in (False, True):
            if lock_wallet:
                w.walletlock()
            proved_again = w.pczt_prove(proved['pczt'])
            assert_true(not proved_again['sapling_proven'],
                        "a proven PCZT should need no further Sapling proofs")
            self.assert_no_proof_generation_keys(
                proved_again['pczt'], num_spends, True, 'a second pczt_prove')
            assert_equal(proved_again['pczt'], proved['pczt'])
        self.assert_wallet_unlock_needed(
            w.pczt_sign, proved_again['pczt'], policy, SIGN_STRICT)
        w.walletpassphrase(WALLET_PASSPHRASE, UNLOCK_SECONDS)

        self.assert_foreign_wallet_cannot_prove_or_sign(
            proved['pczt'], num_spends, True, policy)

        # pczt_sign needs the keys pczt_prove removed, and sets them itself.
        signed = w.pczt_sign(proved_again['pczt'], policy, SIGN_STRICT)
        assert_equal(signed['sapling_signed'], num_spends)
        assert_equal(signed['unsigned_sapling'], [])
        self.assert_no_proof_generation_keys(
            signed['pczt'], num_spends, True, 'pczt_sign')

        # Neither RPC relies on keys the other left behind, so the same PCZT
        # can also be signed first and proved afterwards. The transaction this
        # gives spends the same notes, so it is extracted, which verifies its
        # proofs and signatures, but not broadcast.
        signed_first = w.pczt_sign(created['pczt'], policy, SIGN_STRICT)
        assert_equal(signed_first['sapling_signed'], num_spends)
        assert_equal(signed_first['unsigned_sapling'], [])
        self.assert_no_proof_generation_keys(
            signed_first['pczt'], num_spends, False,
            'pczt_sign before proving')
        proved_last = w.pczt_prove(signed_first['pczt'])
        assert_true(proved_last['sapling_proven'],
                    "pczt_prove should have created the Sapling proofs")
        self.assert_no_proof_generation_keys(
            proved_last['pczt'], num_spends, True,
            'pczt_prove after signing')
        w.pczt_extract(proved_last['pczt'])

        extracted = w.pczt_extract(signed['pczt'])
        txid = node.sendrawtransaction(extracted['hex'])
        assert_equal(txid, extracted['txid'])
        self.confirm(txid, acct, scopes, expected_scopes, output_pool)

    def run_test(self) -> None:
        node = self.nodes[0]
        w = self.wallets[SPENDING_WALLET]
        taddr = self.miner_addresses[0]

        self.sync_all()

        acct = w.z_listaccounts()[0]['account_uuid']
        orchard_ua = w.z_getaddressforaccount(
            acct, [Receiver.ORCHARD])['address']
        sapling_ua = w.z_getaddressforaccount(
            acct, [Receiver.SAPLING])['address']
        sapling_addr = w.z_listunifiedreceivers(sapling_ua)[Receiver.SAPLING]

        # A second account to pay, so that a Sapling payment does not come back
        # to the spending account as another received note.
        other_acct = w.z_getnewaccount(OTHER_ACCOUNT_NAME)['account_uuid']
        other_orchard_ua = w.z_getaddressforaccount(
            other_acct, [Receiver.ORCHARD])['address']
        other_sapling_ua = w.z_getaddressforaccount(
            other_acct, [Receiver.SAPLING])['address']
        other_sapling_addr = w.z_listunifiedreceivers(
            other_sapling_ua)[Receiver.SAPLING]

        # ---- Setup -------------------------------------------------------
        print("Setup: paying the account {} Sapling notes...".format(
            RECEIVED_NOTES))
        shield_coinbase(node, w, taddr, orchard_ua, acct, Pool.IRONWOOD)
        for _ in range(RECEIVED_NOTES):
            opid = w.z_sendmany(
                orchard_ua, [{'address': sapling_addr, 'amount': NOTE_VALUE}],
                MIN_CONFIRMATIONS, INTERNAL_FEE,
                PrivacyPolicy.ALLOW_REVEALED_AMOUNTS)
            txid = wait_and_assert_operationid_status(w, opid)
            node.generate(1)
            wait_for_tx_scanned(w, txid)
            wait_account_settled(w, acct)
        assert_equal(account_spendable_zat(w, acct, Pool.SAPLING),
                     RECEIVED_NOTES * NOTE_VALUE * COIN)

        print("Setup: mining past the ZIP 212 grace period, to height {}..."
              .format(ZIP212_GRACE_END))
        w = self.mine_to_with_wallet_stopped(ZIP212_GRACE_END)
        wait_account_settled(w, acct, timeout=CATCH_UP_TIMEOUT)
        assert_equal(
            Counter(sapling_note_scopes(w, acct).values()),
            Counter({NoteScope.EXTERNAL: RECEIVED_NOTES}))

        # ---- Phase 1: z_sendfromaccount, a received note -----------------
        print("Phase 1: z_sendfromaccount spends a received Sapling note...")
        self.send_from_account(
            acct, other_orchard_ua, SINGLE_NOTE_SPEND,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS,
            {NoteScope.EXTERNAL: 1}, Pool.IRONWOOD)
        print("  PASSED")

        # ---- Phase 2: the PCZT RPCs, a received note ---------------------
        print("Phase 2: the PCZT RPCs spend a received Sapling note...")
        self.send_with_pczt_rpcs(
            acct, sapling_ua, other_sapling_addr, SINGLE_NOTE_SPEND,
            PrivacyPolicy.FULL_PRIVACY,
            {NoteScope.EXTERNAL: 1}, Pool.SAPLING)
        assert_equal(
            Counter(sapling_note_scopes(w, acct).values()),
            Counter({NoteScope.EXTERNAL: UNSPENT_RECEIVED_NOTES,
                     NoteScope.INTERNAL: 1}),
            "the remaining received notes and the change of this spend")
        print("  PASSED")

        print("Crossing NU8, to height {}...".format(
            NU8_HEIGHT + BLOCKS_PAST_NU8))
        assert_true(node.getblockcount() < NU8_HEIGHT,
                    "the spends so far must precede NU8")
        self.mine_to(NU8_HEIGHT + BLOCKS_PAST_NU8)
        wait_account_settled(w, acct)

        # ---- Phase 3: the PCZT RPCs, a received note and a change note ---
        print("Phase 3: the PCZT RPCs spend a received note and a change note "
              "together...")
        self.send_with_pczt_rpcs(
            acct, sapling_ua, other_sapling_addr, MIXED_SCOPE_SPEND,
            PrivacyPolicy.FULL_PRIVACY,
            {NoteScope.EXTERNAL: UNSPENT_RECEIVED_NOTES, NoteScope.INTERNAL: 1},
            Pool.SAPLING)
        print("  PASSED")

        # ---- Phase 4: z_sendfromaccount, a change note alone -------------
        print("Phase 4: z_sendfromaccount spends a change note on its own...")
        self.send_from_account(
            acct, other_orchard_ua, CHANGE_ONLY_SPEND,
            PrivacyPolicy.ALLOW_REVEALED_AMOUNTS,
            {NoteScope.INTERNAL: 1}, Pool.IRONWOOD)
        assert_equal(account_spendable_zat(w, acct, Pool.SAPLING), 0,
                     "the change of a Sapling -> Orchard receiver spend is not "
                     "returned to Sapling")
        print("  PASSED")


if __name__ == '__main__':
    WalletSaplingPcztSpendTest().main()
