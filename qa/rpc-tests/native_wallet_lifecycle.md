# Native Zinder wallet lifecycle

This opt-in Regtest scenario exercises the public Zallet launcher and native
WalletQuery backend against released Zinder v0.34.0 at immutable source revision
`d95feddebfea5a4749d5100af778d86ba32abcec`. Run it only on a dedicated,
disposable chain where mining is authorized. The native endpoint must retain
full blocks and match this schedule: Overwinter through Canopy at 1, NU5 at 2,
NU6 at 3, NU6.1 at 4, NU6.2 at 5, NU6.3 at 6, and NU7 at 140.

Build Zallet's launcher with its pinned toolchain and the independent
`backends/zinder` workspace with Rust 1.100. Ordinary builds need no optional
features. `--backend-binary` can select a separately built binary.

The scenario funds a public test mnemonic, restores it into an independent
empty database, and checks the recovered full viewing key and known owned
Ironwood transaction. A separate native producer submits an incoming private
payment. The restored wallet must observe it before mining, restart while it
is pending, and actually scan the native mempool snapshot again. It then checks
canonical mining, scan-back, persisted balance and transaction state after
another process restart, and a fresh block after resuming. Transaction
fingerprints link the independent observations. Endpoint attribution is
configured-only, with snapshots filtered to sockets owned by the target wallet.
These snapshots are not a continuous process trace; no full trace or public-network
qualification is claimed. This opt-in replay requires Linux `/proc`.

## Replay

The lifecycle runner and runtime are pinned to the same Zinder v0.34.0 source
revision. Use its unified `zinder` release image or executable with the fixture
instructions in that release's `docs/runbooks/testing.md`; pass the revision
below as `--revision` and use `--raw-blob-policy all` to serve full blocks.
The fixture receipt must report that same commit for each running role:

```sh
git clone https://github.com/ZcashFoundation/zinder.git /absolute/path/to/runner
git -C /absolute/path/to/runner checkout --detach d95feddebfea5a4749d5100af778d86ba32abcec
python3 qa/rpc-tests/native_wallet_lifecycle_manifest.py \
  --zallet-root /absolute/path/to/zallet \
  --runner-root /absolute/path/to/runner \
  --backend-binary /absolute/path/to/zallet-zinder \
  --ready-receipt /absolute/path/to/ready.json \
  --output /absolute/path/to/manifest.json
python3 /absolute/path/to/runner/scripts/run-wallet-lifecycle.py \
  --manifest /absolute/path/to/manifest.json \
  --output /absolute/path/to/new-evidence-directory
```

The readiness receipt records the native endpoint, mining RPC, image identities,
and runtime-reported commits. Verify release asset provenance when selecting the
image or executable. The generator records the actual Zallet revision.
`--expected-zallet-revision` enforces a caller's source pin. The generator hashes
both wallet binaries, the interpreter, runner, adapter, configuration, and
fixture receipt. Optimized Python is rejected before wallet work, and the runner
removes disposable wallet scratch after cleanup. Run the lifecycle on this
fixture to qualify v0.34.0.

## Extended scenarios

`wallet_zinder_recovery.py` and `zinder_bounded_scan.py` retain the historical
v0.21.0 runtime fixture for import, rescan, paginated history, expiry, and reorg
scenarios. To replay that fixture, build the matching v0.21.0 clients from
Zallet revision `32488c5554e5e0275c3313b2fc06c00e6780746a` with the driver
builder from integration-tests revision
`485e7616f75b176ace08ac359cfd56d40dab951c`. Supply the staged artifacts through
`ZIT_ZALLET_*`, `ZIT_ZINDER_*`, their `_SHA256` variables, and
`ZIT_ZALLET_REVISION`. The current client requires contract revision 17.
The historical server advertises revision 14.

The current bounded-scan driver uses the same v0.34.0 client as the Zallet
backend so it can inspect typed errors. Build it against the current Zallet
checkout and run its individual tests against a v0.34.0 Regtest fixture:

```sh
python3 qa/rpc-tests/build_zinder_driver.py \
  --zallet-root /absolute/path/to/zallet \
  --build-dir /absolute/path/to/driver-build
```

The printed executable runs the network scenarios in `zinder_driver.rs`.
Zallet's `bounded-scan-certification` feature enables the scan seam and
controlled range barrier. The network tests run in the external driver.

For a bounded scan near the tip of an existing disposable chain, set
`ZIT_ZINDER_ENDPOINT`, `ZIT_ZALLET_CONFIG`, `ZIT_CERTIFICATION_DATADIR`,
`ZIT_CERTIFICATION_RESULT`, the backend executable `ZIT_ZALLET`, and the half-open range variables
`ZIT_REQUESTED_START_HEIGHT` and `ZIT_REQUESTED_END_HEIGHT_EXCLUSIVE`.
Use a config with `backend = "zinder"`, the Regtest activation schedule above,
and `[zinder].wallet_query_endpoint` set to the fixture.
The range must contain two to twenty blocks and end immediately after the
visible tip. Before the first scan, invoke the printed driver with
`--exact chain::tests::initialize_bounded_scan_wallet --ignored`.
This Regtest-only initializer requires a nonexistent database and creates a
public deterministic account whose birthday matches the requested start,
using the endpoint's actual predecessor tree state. It initializes Zallet's database
through the CLI and does not scan blocks.
The existing full-chain scenarios initialize their own wallets through the CLI.
