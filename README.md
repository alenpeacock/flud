# flud backup

flud backup is experimental software. This release *is not* meant for use as a reliable backup mechanism. It is capable of performing backup and restore of data, especially among networks of trusted nodes, or for experiments and measurements on emulated flud networks contained on a single computer. The software is very much a work in progress, and major components of the architecture are not complete.

The next releases of flud backup will contain functional trust and fairness mechanisms that will allow, for the first time, the instantiation of the public flud network. Until then, this release serves as a preview and experimentation platform.

## Installation

See `INSTALL` for guidance on installing flud backup.

## Running

Start a flud node:

```sh
fludnode <bootstraphost> <bootstrapport>
```

If this is the first node in the flud network, you can omit the bootstrap host and port. When the public flud network becomes more generally available, an alternate mechanism will be used to automatically find and use it.

Other processes:

```sh
fludscheduler      # start the scheduler
fludlocalclient    # start a command-line client
```

All of the above commands honor the `FLUDHOME` environment variable for alternate locations of the `~/.flud` directory.
The shipped runtime is asyncio-native.

## Experimenting

For isolated experiments, set `FLUD_TEST_MODE=1` to allow the built-in test group and unpinned bootstrap.

Start an emulated flud network of N nodes:

```sh
start-fludnodes N
```

View storage consumed by flud nodes in an emulated flud network:

```sh
gauges-fludnodes ~/.flud 1-n
```

Stop the emulated flud network of N nodes:

```sh
stop-fludnodes N
```

Clean out data from all emulated flud nodes:

```sh
clean-fludnodes
```

## Recovery credentials

Run `python -m flud.RecoveryCredentials export FLUD_HOME BUNDLE` to write an encrypted recovery bundle. To initialize a fresh Flud home, run `python -m flud.RecoveryCredentials restore BUNDLE NEW_HOME`. The command prompts for the recovery passphrase and creates the new home with the original identity. Start Flud with that home and the pinned gateway, then retrieve the committed manifest. If you have an archived signed root pointer, `getm POINTER_FILE` loads that snapshot into the working manifest while preserving the current committed pointer.

A successful PUTF stages a file for publication. PUTM publishes the snapshot and advances its signed root only once every value the snapshot references has met the metadata replica target, either during this PUTM or within the last `FLUD_PUBLISH_FRESH_S` seconds (default: the republish interval, `FLUD_DHT_REPUBLISH_INTERVAL_S`, 6 hours). The background republish cycle republishes the whole committed snapshot every interval. `FLUD_METADATA_REPLICA_TARGET` defaults to 12 acknowledgments, bounded by the available target set. Outside test mode, both `FLUD_MIN_METADATA_REPLICAS` and `FLUD_MIN_INDEPENDENT_HOLDERS` default to two.

## Testing

Common test entry points are available through `make`:

```sh
make test
make test-integration
make test-stress
make test-all
make benchmark-dht
```

These map to:

- `make test`: native pytest suite excluding stress tests
- `make test-integration`: tests marked `integration`
- `make test-stress`: tests marked `stress`
- `make test-all`: all pytest-discovered tests
- `make benchmark-dht`: run the standalone DHT benchmark harness

The DHT benchmark also supports scheduler tuning options such as `--alpha`,
`--alpha-mode fixed|adaptive`, and `--value-policy first|majority|quorum`
(with `--write-quorum`/`--read-quorum`), plus `--dht-latency-ms` and
`--dht-latency-jitter-ms` to inject simulated WAN latency into DHT RPCs (the
emulated network otherwise runs at loopback speed), when run directly via
`poetry run python3 flud/test/dht_benchmark.py`.

For more detailed test commands, custom pytest options, and the retained manual
file-op system runner, see [flud/test/README.md](/Users/alenpeacock/code/flud/flud/test/README.md).

See http://www.flud.org/wiki/Emulated_flud_Networks for instructions and examples of how to run and test emulated flud networks.

## Feedback

All discussion, feedback, and bug reports should be directed to the flud-devel mailing list at `flud-devel@flud.org` (archive and subscriber information at http://flud.org/mailman/listinfo/flud-devel_flud.org).
