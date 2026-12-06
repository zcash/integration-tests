#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

#
# Zallet's `z_validateaddress`, against the Z3 stack (zebrad + zallet).
#
# The method validates every kind of Zcash address (zcash/zallet#985). For a
# valid address it reports the address as given, its kind, the value pools it
# can receive funds in and, for a unified address, its ZIP 316 revision. It
# answers the same for every wallet, whoever the address belongs to. An address
# of another network is an error rather than an invalid address, and so is a
# unified address carrying expiry metadata.
#

from enum import Enum

from test_framework.authproxy import JSONRPCException
from test_framework.config import ZebraArgs
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    Pool,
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

# JSON-RPC error codes `z_validateaddress` fails with: zcashd's
# `RPC_INVALID_ADDRESS_OR_KEY` for an address of another network, and its
# `RPC_MISC_ERROR` for a unified address carrying expiry metadata.
RPC_INVALID_ADDRESS_OR_KEY = -5
RPC_MISC_ERROR = -1

# The ZIP 316 revisions of a unified address. Zallet issues Revision 0
# addresses.
REVISION_0 = 0
REVISION_2 = 2

# Addresses that are valid on mainnet, and so belong to another network here.
# The unified address is a Revision 2 test vector from zcash-test-vectors.
MAINNET_P2PKH = 't1VydNnkjBzfL1iAMyUbwGKJAF7PgvuCfMY'
MAINNET_P2SH = 't3Vz22vK5z2LcKEdg16Yv4FFneEL1zg9ojd'
MAINNET_UNIFIED = 'zu1wpmyzjrdtsw2n0kgku0pr6raf7jhwe70e45ucfcruk9qrxv59fxegvrlwmqs8uydq57re5rm79eth5hu5hzcqetl39nphtyp74qu5prrpwy8kzqlxagwz24f2c3z0939mwt3cngyfrx5nyk270q4eaj5jqdqepadhq4n6kmf0cdca58t'

# Revision 2 unified addresses from the zcash-test-vectors ZIP 316 vectors,
# encoded for regtest, which no wallet in the test owns. The first has Sapling
# and Orchard receivers and no metadata; the second also carries an expiry
# height.
REGTEST_UNIFIED_R2 = 'zuregtest13vg20kh3vmccrt2n3tur4pecp2l2l9ezjnvu2us5gpkjkzj8cng4nqx9hsrp3n6dcwfrygm56cmwsvgxfx2n6nkvn3vuz9ggllnwk724ytcxkcuutf0fj27wgum5zg62s8gfrszdj5khs5ngsrw00z2sfj4xydl4szcesxph4q9363ur'
REGTEST_UNIFIED_R2_EXPIRING = 'zuregtest1rsw429pnjqqxt2vtrat6q2hhewvvqvltq9kxmcgek8tg4lnhm20txs5swk02wujef0p8d6j2z5gcq3qe9yy4mdz8raz3sa2tdxpv87arazush6fpav'

# A Sapling address for regtest that no wallet in the test derives from its own
# seed.
FOREIGN_SAPLING_ADDRESS = 'zregtestsapling1ssqj3f3majnl270985gqcdqedd9t4nlttjqskccwevj2v20sc25deqspv3masufnwcdy67cydyy'

# A Sprout address for regtest: the Base58Check encoding of the testnet Sprout
# prefix, which regtest shares, followed by the 64 bytes 0x00 to 0x3f. No pool
# can pay a Sprout address, so it is valid with an empty pool list.
SPROUT_ADDRESS = 'ztJ1GEq3ss9HyHGpFL7xqGfgjtVQzRLgY8zxw91ngv5QkxCBmdC4JxmQKHmTbX8nvwXfXTw5EvH7xE2dBAFy4QFpRU7fB5b'

# Compressed secp256k1 public keys that no wallet in the test holds the private
# key for: the generator point multiplied by 1 and 2.
PUBKEY_1 = '0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798'
PUBKEY_2 = '02c6047f9441ed7d6d3045406e95c07cd85c778e4b8cef3ca7abac09b95c709ee5'

# Script opcodes used to build a multisig redeem script: `OP_2`, a push of a
# compressed public key, and `OP_CHECKMULTISIG`.
OP_2 = '52'
PUSH_COMPRESSED_PUBKEY = '21'
OP_CHECKMULTISIG = 'ae'

# A 2-of-2 multisig redeem script over the two public keys, imported to obtain
# a P2SH address.
MULTISIG_REDEEM_SCRIPT = (
    OP_2
    + PUSH_COMPRESSED_PUBKEY + PUBKEY_1
    + PUSH_COMPRESSED_PUBKEY + PUBKEY_2
    + OP_2
    + OP_CHECKMULTISIG)

# The pools `z_validateaddress` reports for an address, in the order it lists
# them. An Orchard receiver can also be paid from the Ironwood pool.
SPROUT_POOLS = []
TRANSPARENT_POOLS = [Pool.TRANSPARENT]
SAPLING_POOLS = [Pool.SAPLING]
ORCHARD_POOLS = [Pool.ORCHARD, Pool.IRONWOOD]


class AddressType(str, Enum):
    """The `address_type` values `z_validateaddress` reports."""
    P2PKH = 'p2pkh'
    P2SH = 'p2sh'
    SPROUT = 'sprout'
    SAPLING = 'sapling'
    UNIFIED = 'unified'
    TEX = 'tex'


def assert_address(wallet, address, address_type, pools, revision=None):
    """Check the whole of `wallet`'s `z_validateaddress` response for a valid
    `address`. `revision` is given for a unified address only."""
    expected = {
        'isvalid': True,
        'address': address,
        'address_type': address_type.value,
        'pools': [pool.value for pool in pools],
    }
    if revision is not None:
        expected['revision'] = revision
    assert_equal(expected, wallet.z_validateaddress(address), address)


def assert_invalid(wallet, address):
    """Check that `wallet` reports `address` as invalid and nothing else."""
    assert_equal({'isvalid': False}, wallet.z_validateaddress(address), address)


def assert_error(wallet, address, code):
    """Check that `wallet`'s `z_validateaddress` fails for `address` with the
    JSON-RPC error `code`."""
    try:
        result = wallet.z_validateaddress(address)
    except JSONRPCException as e:
        assert_equal(code, e.error['code'], address)
    else:
        raise AssertionError("expected error %d for %s, got %r"
                             % (code, address, result))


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
        of `(address, address_type, pools, revision)`."""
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
        p2sh = wallet.z_importaddress(
            account_uuid, MULTISIG_REDEEM_SCRIPT)['address']
        return [
            (ua_sapling, AddressType.UNIFIED, SAPLING_POOLS, REVISION_0),
            (ua_shielded, AddressType.UNIFIED,
             SAPLING_POOLS + ORCHARD_POOLS, REVISION_0),
            (ua_orchard, AddressType.UNIFIED, ORCHARD_POOLS, REVISION_0),
            (ua_transparent, AddressType.UNIFIED,
             TRANSPARENT_POOLS + ORCHARD_POOLS, REVISION_0),
            (sapling, AddressType.SAPLING, SAPLING_POOLS, None),
            (p2pkh, AddressType.P2PKH, TRANSPARENT_POOLS, None),
            (p2sh, AddressType.P2SH, TRANSPARENT_POOLS, None),
            (wallet.z_converttex(p2pkh), AddressType.TEX,
             TRANSPARENT_POOLS, None),
        ]

    def run_test(self):
        self.sync_all()
        alice, bob = self.wallets
        alice_account = alice.z_listaccounts()[0]['account_uuid']
        addresses = self.issue_addresses(alice, alice_account) + [
            (FOREIGN_SAPLING_ADDRESS, AddressType.SAPLING, SAPLING_POOLS, None),
            (SPROUT_ADDRESS, AddressType.SPROUT, SPROUT_POOLS, None),
            (REGTEST_UNIFIED_R2, AddressType.UNIFIED,
             SAPLING_POOLS + ORCHARD_POOLS, REVISION_2),
        ]

        print("Phase 1: strings that are not a Zcash address are invalid")
        for wallet in (alice, bob):
            assert_invalid(wallet, '')
            assert_invalid(wallet, 'not an address')
            for address, _, _, _ in addresses:
                assert_invalid(wallet, address[:-1])

        print("Phase 2: an address of another network is an error")
        for wallet in (alice, bob):
            for address in (MAINNET_P2PKH, MAINNET_P2SH, MAINNET_UNIFIED):
                assert_error(wallet, address, RPC_INVALID_ADDRESS_OR_KEY)

        print("Phase 3: a unified address with expiry metadata is an error")
        for wallet in (alice, bob):
            assert_error(wallet, REGTEST_UNIFIED_R2_EXPIRING, RPC_MISC_ERROR)

        print("Phase 4: every kind of address is valid, for the wallet that "
              "issued it and for one that has never seen it")
        for wallet in (alice, bob):
            for address, address_type, pools, revision in addresses:
                assert_address(wallet, address, address_type, pools, revision)

        # `validateaddress` is unchanged: it accepts transparent addresses only.
        for address, address_type, _, _ in addresses:
            is_transparent = address_type in (AddressType.P2PKH, AddressType.P2SH)
            assert_equal(
                is_transparent, alice.validateaddress(address)['isvalid'], address)

        print("Phase 5: the answers survive a restart")
        alice, bob = self.restart_wallets()
        for wallet in (alice, bob):
            for address, address_type, pools, revision in addresses:
                assert_address(wallet, address, address_type, pools, revision)
            assert_error(wallet, MAINNET_UNIFIED, RPC_INVALID_ADDRESS_OR_KEY)
            assert_error(wallet, REGTEST_UNIFIED_R2_EXPIRING, RPC_MISC_ERROR)

        print("\nAll z_validateaddress tests passed!")


if __name__ == '__main__':
    WalletZValidateAddressTest().main()
