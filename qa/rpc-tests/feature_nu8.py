#!/usr/bin/env python3
# Copyright (c) 2026 The Zcash developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php .

from test_framework.config import ZebraArgs
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    NU7_BRANCH_ID,
    NU8_BRANCH_ID,
    UpgradeStatus,
    assert_equal,
    assert_true,
    nu_activation_nu8_at_with_nu7_at_1,
    nustr,
    start_nodes,
)

# NU8 activates a few blocks in, so the chain has both a pre-NU8 and an NU8
# coinbase transaction.
NU8_HEIGHT = 5

# The transaction version that NU8 introduces (ZIP 248).
V7_TX_VERSION = 7


class Nu8ActivationTest(BitcoinTestFramework):
    '''
    Test that zebrad activates NU8 on regtest at the configured height, and
    that its coinbase transactions change shape there: from NU8, a coinbase
    transaction is a V7 transaction with no transparent input and a
    `coinbase` object in its place.
    '''

    def __init__(self):
        super().__init__()
        self.num_nodes = 1
        self.num_wallets = 0
        self.cache_behavior = 'clean'

    def setup_nodes(self):
        args = [ZebraArgs(
            activation_heights=nu_activation_nu8_at_with_nu7_at_1(NU8_HEIGHT))]
        return start_nodes(self.num_nodes, self.options.tmpdir, args)

    def coinbase_tx(self, height):
        '''The decoded coinbase transaction of the block at `height`.'''
        return self.nodes[0].getblock(str(height), 2)['tx'][0]

    def run_test(self):
        node = self.nodes[0]

        print("Mining up to the block before NU8")
        node.generate(NU8_HEIGHT - 1)
        bci = node.getblockchaininfo()
        assert_equal(bci['blocks'], NU8_HEIGHT - 1)

        nu7 = bci['upgrades'][nustr(NU7_BRANCH_ID)]
        assert_equal(nu7['name'], 'NU7')
        assert_equal(nu7['activationheight'], 1)
        assert_equal(nu7['status'], UpgradeStatus.ACTIVE)

        nu8 = bci['upgrades'][nustr(NU8_BRANCH_ID)]
        assert_equal(nu8['name'], 'NU8')
        assert_equal(nu8['activationheight'], NU8_HEIGHT)
        assert_equal(nu8['status'], UpgradeStatus.PENDING)

        # The tip is still an NU7 block, and the next block is the first NU8 one.
        assert_equal(bci['consensus']['chaintip'], nustr(NU7_BRANCH_ID))
        assert_equal(bci['consensus']['nextblock'], nustr(NU8_BRANCH_ID))

        # Before NU8 a coinbase transaction has one transparent input that
        # holds the coinbase data.
        pre_nu8 = self.coinbase_tx(NU8_HEIGHT - 1)
        assert_true(pre_nu8['version'] < V7_TX_VERSION)
        assert_equal(len(pre_nu8['vin']), 1)
        assert_true('coinbase' in pre_nu8['vin'][0])
        assert_true('coinbase' not in pre_nu8)

        print("Activating NU8")
        node.generate(1)
        bci = node.getblockchaininfo()
        assert_equal(bci['blocks'], NU8_HEIGHT)
        assert_equal(
            bci['upgrades'][nustr(NU8_BRANCH_ID)]['status'],
            UpgradeStatus.ACTIVE)
        assert_equal(bci['consensus']['chaintip'], nustr(NU8_BRANCH_ID))
        assert_equal(bci['consensus']['nextblock'], nustr(NU8_BRANCH_ID))

        # From NU8 it is a V7 transaction without transparent inputs, and the
        # block height and subsidy are in its `coinbase` object.
        post_nu8 = self.coinbase_tx(NU8_HEIGHT)
        assert_equal(post_nu8['version'], V7_TX_VERSION)
        assert_equal(post_nu8['vin'], [])
        coinbase = post_nu8['coinbase']
        assert_equal(coinbase['blockHeight'], NU8_HEIGHT)
        assert_equal(
            coinbase['blockSubsidy'],
            node.getblocksubsidy(NU8_HEIGHT)['totalblocksubsidy'])

        # The node keeps mining on top of the activation block.
        node.generate(1)
        assert_equal(node.getblockcount(), NU8_HEIGHT + 1)
        assert_equal(self.coinbase_tx(NU8_HEIGHT + 1)['version'], V7_TX_VERSION)


if __name__ == '__main__':
    Nu8ActivationTest().main()
