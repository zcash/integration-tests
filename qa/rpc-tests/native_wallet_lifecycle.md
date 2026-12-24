# Native Zinder wallet scenarios

These scenarios test Zallet's `zallet-zinder` backend against
[Zinder v1.0.0-beta.1](https://github.com/ZcashFoundation/zinder/releases/tag/v1.0.0-beta.1).
The regular test suite does not run them. They mine and spend, so they accept
only loopback endpoints, and they need the disposable Regtest fixture described
below.

| Scenario | What it checks |
| --- | --- |
| [Lifecycle](#lifecycle) | An incoming private payment, from pending through mining, scanning, and restart |
| [Recovery](#recovery) | Live account creation, a transparent receive and spend, a reorg, and a viewing-key import and rescan |
| [Bounded scan](#bounded-scan) | A scan of a fixed range of blocks, and refusal of a server that does not store full blocks |
| [View expiry](#view-expiry) | A scan whose view of the chain expires before it finishes |

## Requirements

- Linux with Docker Compose, Bash, `curl`, `git`, `jq`, `ip` (iproute2),
  `script` (util-linux), and `strace`
- Python 3.12 or later, in an active virtual environment with
  [this repository's dependencies](../../README.md)
- Rust, through `rustup`, with the 1.100.0 toolchain

## Set up

Run every command from the root of this repository, in one shell. Choose where
the two checkouts and the results go. Use absolute paths:

```sh
export zinder_root="$HOME/zinder-native/zinder"
export zallet_root="$HOME/zinder-native/zallet"
export work="$HOME/zinder-native/work"
mkdir -p "$work"
```

Check out Zinder at the release commit. It provides the fixture and the
lifecycle runner:

```sh
zinder_revision=77f9ddd2a8600244486706f6c5aa93b01419e661
git clone https://github.com/ZcashFoundation/zinder.git "$zinder_root"
git -C "$zinder_root" checkout --detach "$zinder_revision"
```

Check out Zallet. The Zinder backend is in
[zcash/zallet#701](https://github.com/zcash/zallet/pull/701):

```sh
git clone https://github.com/zcash/zallet.git "$zallet_root"
git -C "$zallet_root" fetch origin pull/701/head
git -C "$zallet_root" checkout --detach FETCH_HEAD
```

Build Zallet's launcher and two versions of its backend. The second version adds
the `bounded-scan-certification` feature, which lets the recovery scenario pause
a request for blocks:

```sh
(cd "$zallet_root" && cargo build --locked --bin zallet)
(cd "$zallet_root/backends/zinder" && cargo +1.100.0 build --locked)
(cd "$zallet_root/backends/zinder" &&
  CARGO_TARGET_DIR="$zallet_root/target/certification" \
  cargo +1.100.0 build --locked --features bounded-scan-certification)
backend="$zallet_root/backends/zinder/target/debug/zallet-zinder"
certification_backend="$zallet_root/target/certification/debug/zallet-zinder"
```

Build the driver. It calls Zallet's scan code directly, so it can check the typed
errors that the Zinder client returns. The bounded scan and view expiry scenarios
use it:

```sh
driver=$(python3 qa/rpc-tests/build_zinder_driver.py \
  --zallet-root "$zallet_root" --build-dir "$work/driver")
```

Pull the images that the fixture runs:

```sh
docker pull ghcr.io/zcashfoundation/zinder:v1.0.0-beta.1
docker pull docker.io/zfnd/zebra:8.0.1@sha256:1b8419d93d1457eb21696d58d615ac1113ecab26c10208ce1768530408b609ad
echo '{"zinder": "ghcr.io/zcashfoundation/zinder:v1.0.0-beta.1"}' > "$work/images.json"
```

## Start and remove fixtures

A fixture is one Zebra node, `zinder index`, and `zinder serve`, on private Docker
networks. It activates every upgrade through NU7. These functions start and remove
one:

```sh
start_fixture() { # name, first port, full blocks to store (all or none)
  python3 "$zinder_root/scripts/regtest-fixture.py" up \
    --project "zinder-fixture-$1" --port-base "$2" --raw-blob-policy "$3" \
    --state-root "$work/fixtures" --images "$work/images.json" \
    --revision "$zinder_revision"
}
remove_fixture() { # name
  python3 "$zinder_root/scripts/regtest-fixture.py" down \
    --project "zinder-fixture-$1" --state-root "$work/fixtures"
}
receipt() { echo "$work/fixtures/zinder-fixture-$1/ready.initial.json"; }
```

Zallet needs a server that stores full blocks, so most scenarios pass `all`.

Use a new fixture for each scenario. To run a scenario again, choose a new fixture
name and a new output directory, because both keep their files. Fixtures that run
at the same time need first ports at least 100 apart.

## Lifecycle

```sh
start_fixture lifecycle 34800 all
python3 qa/rpc-tests/native_wallet_lifecycle_manifest.py \
  --zallet-root "$zallet_root" --runner-root "$zinder_root" \
  --backend-binary "$backend" \
  --ready-receipt "$(receipt lifecycle)" --output "$work/manifest.json"
python3 "$zinder_root/scripts/run-wallet-lifecycle.py" \
  --manifest "$work/manifest.json" --output "$work/lifecycle"
remove_fixture lifecycle
```

The scenario funds a wallet from a public test mnemonic, then restores the same
mnemonic into an empty database. A separate wallet process sends the restored
wallet a private payment. The restored wallet must:

1. Find the same transparent outputs and shielded balance as the first wallet.
2. See the payment before it is mined, and again after a restart.
3. Scan the block that mines it. The amount must be right, and only the fee may
   leave the balance, because both wallets hold the same account.
4. Keep its balance across another restart, and scan a new block.

`summary.json` in the output reports `"certified": true` when every step passes.
The runner also records the hashes of the binaries, the configuration, and the
fixture receipt. To require a specific Zallet commit, pass
`--expected-zallet-revision` to the manifest command.

After each step from the restore onward, the scenario checks which sockets the
restored wallet owns. It does not trace every connection that the process makes.

## Recovery

```sh
start_fixture recovery 35000 all
python3 qa/rpc-tests/native_wallet_recovery.py \
  --zallet-root "$zallet_root" --backend-binary "$certification_backend" \
  --ready-receipt "$(receipt recovery)" --output "$work/recovery"
remove_fixture recovery
```

The scenario takes about four minutes. It:

1. Creates an account on a running wallet, and pays it. The wallet must find the
   payment without a restart, and keep the account after one.
2. Receives on a transparent address, spends the output, and restarts the wallet
   while the spend is pending.
3. Replaces the block that mined the spend with an empty one. The wallet must
   report the spend as unmined, and then follow it into the next block.
4. Starts a copy of the wallet that was made before step 2. The copy must find
   both transactions on the chain, with the same balance changes.
5. Pays a Sapling address, and imports its viewing key into an empty wallet. The
   history is longer than 1,000 blocks, so the wallet reads it in two pages.
   Zinder restarts between the pages, and the wallet must read the range again.
6. Imports the same key into another empty wallet, from a height after the
   payment. The wallet must find nothing, and then find the payment when it
   rescans from the start.

After steps 3 to 6, the wallet must hold exactly one block per height, each with
the hash that Zebra reports. After steps 5 and 6, the imported account must hold
the Sapling payment and nothing else.

## Bounded scan

This scenario needs a second fixture, which does not store full blocks:

```sh
start_fixture scan 35200 all
start_fixture lean 35400 none
python3 qa/rpc-tests/native_bounded_scan.py \
  --driver "$driver" --backend-binary "$backend" \
  --ready-receipt "$(receipt scan)" --lean-ready-receipt "$(receipt lean)" \
  --output "$work/scan"
remove_fixture scan
remove_fixture lean
```

Zallet must refuse the second fixture before it creates a wallet database. On the
first fixture, it scans the newest 20 blocks into a new wallet. The stored block
hashes and note commitment tree sizes must match Zebra's, and a second process
must find them unchanged.

## View expiry

A wallet reads the chain through a view that Zinder keeps for a limited time. In
this scenario the view expires during a scan. The wallet must store nothing from
that scan, and complete a full retry with a new view. Zinder's script starts and
removes its own fixture:

```sh
python3 "$zinder_root/scripts/wallet-clients/native-expiry.py" \
  --driver "$driver" --driver-sha256 "$(sha256sum "$driver" | cut -d' ' -f1)" \
  --backend "$backend" --backend-sha256 "$(sha256sum "$backend" | cut -d' ' -f1)" \
  --images "$work/images.json" --revision "$zinder_revision" \
  --output "$work/expiry"
```

## When a scenario fails

- **Lifecycle:** each step writes `receipt.json`, and `failure.json` if it fails,
  under `$work/lifecycle/zallet-native/`. The runner deletes the wallet logs.
- **Recovery and bounded scan:** `result.json` in the output directory reports
  `"status": "passed"`, or the error. After a failure, the node and Zinder logs
  are there too, beside the wallet logs.
- **View expiry:** the results are in `$work/expiry/receipt.json`, and the logs
  are in `$work/expiry/private/`.
