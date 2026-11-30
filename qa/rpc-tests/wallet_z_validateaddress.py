#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Zallet's `z_validateaddress`, against the Z3 stack (zebrad + zallet).
#
# The method validates transparent, Sapling, unified and TEX addresses and
# reports the wallet's relationship to them (zcash/zallet#972): `ismine` when
# the wallet can spend from the address, `iswatchonly` when it only tracks it.
# This test checks every kind of address against a wallet that owns it, a
# wallet that watches it, and a wallet that has never seen it.
#

from enum import Enum

from test_framework.authproxy import JSONRPCException
from test_framework.config import ZebraArgs
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    Receiver,
    assert_equal,
    first_transparent_receiver,
    nu_activation_all_at_1,
    start_nodes,
    start_wallets,
    stop_wallets,
    unified_address_for,
    wait_for_wallet_sync,
    wait_zallets,
)

# The diversifier index from which the test looks for indices to issue shielded
# addresses at. It is past the transparent gap limit, so that these addresses do
# not use up the few indices a transparent receiver can be issued at.
FIRST_SHIELDED_DIVERSIFIER = 1000

# How many consecutive diversifier indices to try for an address with a Sapling
# receiver. About half of all indices yield no valid Sapling receiver, and which
# ones do depends on the wallet's seed, so all of these failing is as likely as
# 64 coin tosses landing the same way.
SAPLING_DIVERSIFIER_ATTEMPTS = 64

# How many of the addresses `issue_addresses` returns, counted from the front, a
# Sapling viewing key can recognise: those with no receiver other than Sapling.
NUM_SAPLING_VIEWABLE = 3

# Addresses that are valid on mainnet and so invalid on regtest.
MAINNET_P2PKH = 't1VydNnkjBzfL1iAMyUbwGKJAF7PgvuCfMY'
MAINNET_P2SH = 't3Vz22vK5z2LcKEdg16Yv4FFneEL1zg9ojd'

# A Sapling extended spending key for regtest and its default address, which no
# wallet in the test derives from its own seed.
SAPLING_KEY = 'secret-extended-key-regtest1qv62zt2fqyqqpqrh2qzc08h7gncf4447jh9kvnnnhjg959fkwt7mhw9j8e9at7attx8z6u3953u86vcnsujdc2ckdlcmztjt44x3uxpah5mxtncxd0mqcnz9eq8rghh5m4j44ep5d9702sdvvwawqassulktfegrcp4twxgqdxx4eww3lau0mywuaeztpla2cmvagr5nj98elt45zh6fjznadl6wz52n2uyhdwcm2wlsu8fnxstrk6s4t55t8dy6jkgx5g0cwpchh5qffp8x5'
SAPLING_KEY_ADDRESS = 'zregtestsapling1ssqj3f3majnl270985gqcdqedd9t4nlttjqskccwevj2v20sc25deqspv3masufnwcdy67cydyy'

# Compressed secp256k1 public keys that no wallet in the test holds the private
# key for: the generator point multiplied by 1, 2 and 3.
PUBKEY_1 = '0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798'
PUBKEY_2 = '02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5'
PUBKEY_3 = '02f9308a019258c31049344f85f89d5229b531c845836f99b08601f113bce036f9'

# Script opcodes used to build a multisig redeem script: `OP_2`, a push of a
# compressed public key, and `OP_CHECKMULTISIG`.
OP_2 = '52'
PUSH_COMPRESSED_PUBKEY = '21'
OP_CHECKMULTISIG = 'ae'

# A 2-of-2 multisig redeem script over the first two public keys.
MULTISIG_REDEEM_SCRIPT = (
    OP_2
    + PUSH_COMPRESSED_PUBKEY + PUBKEY_1
    + PUSH_COMPRESSED_PUBKEY + PUBKEY_2
    + OP_2
    + OP_CHECKMULTISIG)


class AddressType(str, Enum):
    """The `address_type` values `z_validateaddress` reports."""
    P2PKH = 'p2pkh'
    P2SH = 'p2sh'
    SAPLING = 'sapling'
    UNIFIED = 'unified'
    TEX = 'tex'


class Ownership(Enum):
    """A wallet's relationship to an address, as the `(ismine, iswatchonly)`
    pair `z_validateaddress` reports for it."""
    SPENDABLE = (True, False)
    WATCH_ONLY = (False, True)
    NOT_OWNED = (False, False)


def assert_address(wallet, address, address_type, ownership):
    """Check the whole of `wallet`'s `z_validateaddress` response for a valid
    `address`."""
    ismine, iswatchonly = ownership.value
    assert_equal({
        'isvalid': True,
        'address': address,
        'address_type': address_type.value,
        'ismine': ismine,
        'iswatchonly': iswatchonly,
    }, wallet.z_validateaddress(address), address)


def assert_invalid(wallet, address):
    """Check that `wallet` reports `address` as invalid and nothing else."""
    assert_equal({'isvalid': False}, wallet.z_validateaddress(address), address)


def sapling_unified_address(wallet, account_uuid, first_index, receivers):
    """Issue a unified address of `account_uuid` carrying `receivers`, which
    include Sapling, at the first diversifier index from `first_index` that has
    a valid Sapling receiver. Returns the address and the index it was issued
    at."""
    for index in range(first_index, first_index + SAPLING_DIVERSIFIER_ATTEMPTS):
        try:
            return unified_address_for(wallet, account_uuid, index, receivers), index
        except JSONRPCException:
            continue
    raise AssertionError(
        "no valid Sapling diversifier in %d indices from %d"
        % (SAPLING_DIVERSIFIER_ATTEMPTS, first_index))


class WalletZValidateAddressTest(BitcoinTestFramework):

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

    def restart_wallets(self):
        """Stop and restart both wallets on the same wallet databases."""
        stop_wallets(self.wallets)
        wait_zallets()
        self.wallets = start_wallets(self.num_wallets, self.options.tmpdir)
        for node, wallet in zip(self.nodes, self.wallets):
            wait_for_wallet_sync(node, wallet)
        return self.wallets

    def issue_addresses(self, wallet, account_uuid):
        """Issue one address of every kind from `account_uuid`, returning a list
        of `(address, address_type)`. The first `NUM_SAPLING_VIEWABLE` are those
        a Sapling viewing key can recognise."""
        ua_transparent = unified_address_for(wallet, account_uuid)
        ua_orchard = unified_address_for(
            wallet, account_uuid, FIRST_SHIELDED_DIVERSIFIER, [Receiver.ORCHARD])
        ua_sapling, sapling_index = sapling_unified_address(
            wallet, account_uuid, FIRST_SHIELDED_DIVERSIFIER + 1,
            [Receiver.SAPLING])
        ua_shielded, _ = sapling_unified_address(
            wallet, account_uuid, sapling_index + 1,
            [Receiver.SAPLING, Receiver.ORCHARD])
        sapling = wallet.z_listunifiedreceivers(ua_sapling)[Receiver.SAPLING]
        p2pkh = first_transparent_receiver(wallet, ua_transparent)
        return [
            (ua_sapling, AddressType.UNIFIED),
            (sapling, AddressType.SAPLING),
            (wallet.z_listunifiedreceivers(ua_shielded)[Receiver.SAPLING],
             AddressType.SAPLING),
            (ua_shielded, AddressType.UNIFIED),
            (ua_orchard, AddressType.UNIFIED),
            (ua_transparent, AddressType.UNIFIED),
            (p2pkh, AddressType.P2PKH),
            (wallet.z_converttex(p2pkh), AddressType.TEX),
        ]

    def run_test(self):
        self.sync_all()
        alice, bob = self.wallets
        alice_account = alice.z_listaccounts()[0]['account_uuid']
        bob_account = bob.z_listaccounts()[0]['account_uuid']

        print("Phase 1: addresses that are not valid on this network")
        alice_addresses = self.issue_addresses(alice, alice_account)
        bob_addresses = self.issue_addresses(bob, bob_account)
        for wallet in (alice, bob):
            assert_invalid(wallet, '')
            assert_invalid(wallet, 'not an address')
            assert_invalid(wallet, MAINNET_P2PKH)
            assert_invalid(wallet, MAINNET_P2SH)
            for address, _ in alice_addresses:
                assert_invalid(wallet, address[:-1])

        print("Phase 2: a wallet can spend from its own addresses and not from "
              "another wallet's")
        for address, address_type in alice_addresses:
            assert_address(alice, address, address_type, Ownership.SPENDABLE)
            assert_address(bob, address, address_type, Ownership.NOT_OWNED)
        for address, address_type in bob_addresses:
            assert_address(bob, address, address_type, Ownership.SPENDABLE)
            assert_address(alice, address, address_type, Ownership.NOT_OWNED)

        # `validateaddress` is unchanged: it accepts transparent addresses only
        # and says nothing about ownership.
        for address, address_type in alice_addresses:
            is_transparent = address_type == AddressType.P2PKH
            result = alice.validateaddress(address)
            assert_equal(is_transparent, result['isvalid'], address)
            assert 'ismine' not in result, result

        print("Phase 3: the address of an imported spending key is spendable")
        imported_key = [(SAPLING_KEY_ADDRESS, AddressType.SAPLING)]
        assert_address(
            alice, SAPLING_KEY_ADDRESS, AddressType.SAPLING, Ownership.NOT_OWNED)
        alice.z_importkey(SAPLING_KEY)
        assert_address(
            alice, SAPLING_KEY_ADDRESS, AddressType.SAPLING, Ownership.SPENDABLE)
        assert_address(
            bob, SAPLING_KEY_ADDRESS, AddressType.SAPLING, Ownership.NOT_OWNED)

        print("Phase 4: addresses of an imported viewing key are watch-only")
        # Alice imports the Sapling viewing key of Bob's first account. She now
        # tracks its Sapling addresses, but cannot spend from them. A unified
        # address with an Orchard receiver stays unrecognised, because a Sapling
        # viewing key cannot tell whose that receiver is.
        alice.z_importviewingkey(bob.z_exportviewingkey(bob_addresses[1][0]))
        for address, address_type in bob_addresses[:NUM_SAPLING_VIEWABLE]:
            assert_address(alice, address, address_type, Ownership.WATCH_ONLY)
            assert_address(bob, address, address_type, Ownership.SPENDABLE)
        for address, address_type in bob_addresses[NUM_SAPLING_VIEWABLE:]:
            assert_address(alice, address, address_type, Ownership.NOT_OWNED)

        print("Phase 5: transparent addresses imported without a private key "
              "are watch-only")
        imported_p2pkh = alice.z_importaddress(alice_account, PUBKEY_3)['address']
        imported_p2sh = alice.z_importaddress(
            alice_account, MULTISIG_REDEEM_SCRIPT)['address']
        imported = [
            (imported_p2pkh, AddressType.P2PKH),
            (alice.z_converttex(imported_p2pkh), AddressType.TEX),
            (imported_p2sh, AddressType.P2SH),
        ]
        for address, address_type in imported:
            assert_address(alice, address, address_type, Ownership.WATCH_ONLY)
            assert_address(bob, address, address_type, Ownership.NOT_OWNED)

        print("Phase 6: the answers survive a restart")
        alice, bob = self.restart_wallets()
        for address, address_type in alice_addresses:
            assert_address(alice, address, address_type, Ownership.SPENDABLE)
            assert_address(bob, address, address_type, Ownership.NOT_OWNED)
        for address, address_type in imported_key:
            assert_address(alice, address, address_type, Ownership.SPENDABLE)
            assert_address(bob, address, address_type, Ownership.NOT_OWNED)
        for address, address_type in bob_addresses[:NUM_SAPLING_VIEWABLE]:
            assert_address(alice, address, address_type, Ownership.WATCH_ONLY)
        for address, address_type in bob_addresses[NUM_SAPLING_VIEWABLE:]:
            assert_address(alice, address, address_type, Ownership.NOT_OWNED)
        for address, address_type in imported:
            assert_address(alice, address, address_type, Ownership.WATCH_ONLY)

        print("\nAll z_validateaddress tests passed!")


if __name__ == '__main__':
    WalletZValidateAddressTest().main()
