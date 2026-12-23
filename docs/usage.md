# Using Whitney

This is the reference for running Whitney. For what the numbers mean, read [methodology.md](methodology.md).

All commands run from the repo root through `uv run`. Without uv, use a plain venv and drop the `uv run` prefix:

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
. .venv/bin/activate
```

## Prerequisites

- An AWS account with On-Demand vCPU quota for the R family. The largest published scenario, `exec-scaling-l3`, needs 8 `r8a.16xlarge` and 3 `r8a.24xlarge` at once: 800 vCPUs.
- A region, and an availability zone in it, that offers every instance type of the scenario.
- AWS credentials for the `aws` CLI (see [AWS credentials](#aws-credentials)), an EC2 key pair, and an S3 bucket in the run's region. Whitney uploads the build archive there and gives the hosts a presigned URL.
- Docker on an x86_64 Linux host, for `whitney build` only. To run the CLI from another machine (for example a Mac), build elsewhere and pass `--archive`.
- [OpenTofu](https://opentofu.org) (`tofu`) 1.9 or newer.
- Python 3.11 or newer, and [uv](https://docs.astral.sh/uv/).

Set `TF_PLUGIN_CACHE_DIR` to a local directory, so that OpenTofu does not download the AWS provider again for each cluster.

## AWS credentials

If `aws sts get-caller-identity` works in your shell, Whitney works too. This includes `aws login` and IAM Identity Center (SSO) sessions.

The OpenTofu AWS provider cannot read `aws login` credentials, and exported temporary credentials can expire after 15 minutes. So by default (`--aws-creds process`) Whitney gives `tofu` its own profile:

- Whitney writes a private config file (mode 0600) under `.whitney-cache/aws/` with one profile, `whitney`. Its `credential_process` runs `aws configure export-credentials --format process` with your normal config, credentials file, and profile.
- Each `tofu` call uses that profile with an empty shared-credentials file and without the static `AWS_*` key variables. When the credentials expire, the provider gets new ones.
- Whitney's own `aws` calls (S3 upload and presign) use your normal environment. Whitney does not change your `~/.aws` files.

Before any build, upload, or apply, Whitney checks the credentials once with the `whitney` profile. If the check fails, it stops and spends nothing. It never prints credential values.

Use `--aws-creds env` for static keys in your environment. Then `tofu` gets your environment as is. If `AWS_CREDENTIAL_EXPIRATION` is set and comes sooner than `--max-hours` plus 30 minutes, Whitney stops before any spend.

Each run dir gets `aws.json` with the mode and the caller, without the account ID.

**Your login session must outlive the sweep.** The profile refreshes the short-lived credentials, but not the `aws login` or SSO session behind them. If that session ends, the later applies and destroys fail. See [Cost and cleanup](#cost-and-cleanup).

## Scenarios

The files in `scenarios/` are the published scenarios, the signature-scheme comparison (`-pq-`), and two smoke tests. Before you use one, set three values in a copy, or with `--set`:

- `hogd_ref`: the `hogd` tag to build. The files ship with `hogd_ref = "SET-ME"`, and Whitney refuses to run until you change it. The tag must have the `HOGD_EXTRA_BENCH_DIRS` CMake hook in `hogd/hog_exec/bench/CMakeLists.txt`, which builds `whitney-runner` inside the `hogd` tree, daemons that accept `--metrics-port`, `LoadgenRpc::generate_erc20_payments_experiment`, which `whitney-runner` uses to pick the signature scheme, and the `HOGD_MLDSA_NATIVE` CMake option. Without one of these, the build stops before any EC2 spend. To rebuild an older published `hogd_ref`, use the Whitney revision that published it. With `--archive`, `hogd_ref` must match the ref in the archive's manifest, and the archive must come from the same `runner/` and `build/` sources as this checkout (its key must match `build/build.sh --print-key`). Whitney checks this before it launches hosts.
- `availability_zone`: a zone that offers every instance type of the scenario. List the zones with:

  ```sh
  aws ec2 describe-instance-type-offerings --location-type availability-zone \
    --filters Name=instance-type,Values=r8a.16xlarge,r8a.24xlarge --region <region>
  ```

- `ami_id`: the Canonical Ubuntu 26.04 AMI ID for the region. The Canonical AMI locator or its SSM parameters give it.

| Scenario | What it is |
|---|---|
| `exec-cores-l3` | One executor host (N = 1), `hog-exec` limited to K = 1, 2, 4, ..., 64 cores, one `hog-exec` per L3 cache domain. 100 accounts, 29,000 txs per core per block. Every host `r8a.16xlarge`. |
| `exec-scaling-l3` | N = 1 to 8 executor hosts, all 64 cores of each (8 `hog-exec`s of 8 cores). 100 accounts, 4,000,000 txs per block. Executor hosts `r8a.16xlarge`; runner, db, and event `r8a.24xlarge`. |
| `exec-cores-l3-wide`, `exec-scaling-l3-wide` | The same with 10,000 accounts. |
| `exec-cores-l3-pq-ed25519` | `exec-cores-l3` with 7,500 txs per core per block: the Ed25519 baseline of the signature-scheme comparison. |
| `exec-cores-l3-pq-mldsa` | The same with ML-DSA-65 wallets (`signature_scheme = "mldsa65"`), with AVX2 verification as `hogd`'s `znver5` release runs it. |
| `exec-cores-l3-pq-mldsa-portable` | The same with portable verification (`mldsa_portable = true`), as `hogd`'s `x86-64-v2` release runs it, at K = 8, 32 and 64 only. |
| `ec2-smoke-single` | Smoke test: every role on one `m8a.2xlarge`, tiny workload. |
| `ec2-smoke-multi` | Smoke test: every host `r8a.large`, `ebs` storage with a 20 GiB gp3 volume, tiny workload. |
| `auth-ec2-ed25519`, `auth-ec2-mldsa65` | The auth tier (`kind = "auth"`): `whitney-auth-server` on N hosts under `whitney-auth-load` on M hosts, every host `r8a.16xlarge`. See [Auth tier (EC2)](#auth-tier-ec2). |

The `-pq-` scenarios are not published yet. For 10,000 accounts, add `--set accounts=10000 --set 'name="<scenario>-wide"'`. The `hogd_ref` of an ML-DSA scenario must have the `simple_wallet_mldsa` contract. Keep ML-DSA blocks under about 575,000 txs ([methodology](methodology.md#signature-schemes)).

All published scenarios use tmpfs, batch size 5, 1 warm-up and 10 timed blocks, 3 repetitions, and jemalloc in `hog-exec`. Any key can be changed with `--set key=value`, for example `--set 'accounts=1000'`. The resolved scenario is saved in each run dir.

### Scenario keys

| Key | Default | Meaning |
|---|---|---|
| `n_list` | (required) | Executor host counts of a sweep. |
| `accounts` | `100` | Funded sender accounts. |
| `txs_per_block` | `1000000` | Txs per block, the same at every N. |
| `txs_per_block_per_exec` | `0` (off) | Txs per executor host per block (× N), so a block takes about the same time at every N. Set it or `txs_per_block`, not both. |
| `txs_per_block_per_core` | `0` (off) | Txs per core per block (× N × K). It needs `exec_cores`. Not with the two keys above. |
| `exec_cores` | `[]` (no limit) | Core counts per executor host. Each run limits `hog-exec` to K cores, and a sweep runs every (N, K) pair. |
| `exec_per_l3` | `false` | Run one `hog-exec` per L3 cache domain on each executor host. It needs `exec_cores`. See the [methodology](methodology.md#one-executor-per-l3). |
| `exec_allocator` | `"system"` | `"system"`: glibc malloc, as `hogd` ships. `"jemalloc"`: preload jemalloc into `hog-exec` only. See the [methodology](methodology.md#allocator). |
| `batch_sizes` | `[1, 5, 10]` | Txs per propose call. Each batch size is its own run on a fresh genesis. |
| `warmup_blocks`, `timed_blocks` | `0`, `5` | Blocks per batch-size run. |
| `connections_per_exec`, `coros_per_connection` | `10`, `100` | Runner connections per executor and coroutines per connection. |
| `signature_scheme` | `"ed25519"` | How the wallets sign the work txs: `"ed25519"` or `"mldsa65"`. See the [methodology](methodology.md#signature-schemes). |
| `mldsa_portable` | `false` | Build `hogd` with `HOGD_MLDSA_NATIVE=OFF`: ML-DSA verification with the portable C code, not AVX2. It needs `signature_scheme = "mldsa65"`. |
| `uniquifier_layout` | `"per-sender"` | How the runner gives txs fresh uniquifiers. `"global"` is the original runner's layout; use it only to compare with it. See the [methodology](methodology.md#workload). |
| `indexer` | `false` | Run `hog-indexer` on a fourth support host. |
| `storage` | `"tmpfs"` | Where db, event, and indexer keep their data. See [Storage](#storage). |
| `instance_types` | all `r8a.16xlarge` | Instance type per role: `runner`, `exec`, `db`, `event`, `indexer`, and `single`. |
| `single_host`, `cpu_layout` | `false`, `{}` | Put every role on one host, with a CPU set per role. Not with `exec_cores`, `exec_per_l3`, or `exec_allocator = "jemalloc"`. |
| `repetitions` | `1` | Repetitions of a sweep, each on a fresh cluster. |

The replay cache limits the block count: S × (`warmup_blocks` + `timed_blocks`) must stay under 4,000, where S is the expiry heights per sender per block. Whitney estimates S before the cluster starts, and the runner checks the exact value before the first work block. Long runs also need a larger `--runner-timeout` (default 7,200 s). See the [methodology](methodology.md#run-shape).

### Storage

| Mode | What it is |
|---|---|
| `tmpfs` (default) | RAM-backed tmpfs on every host. fsyncs cost almost nothing. The published results use it: the benchmark targets contract execution, not storage. |
| `ebs` | One EBS data volume (xfs, `noatime`) each for db, event, and indexer, on the same `r8a` hosts. |
| `nvme` | The local NVMe drive of `x8aedz` db and event hosts, for example `--set 'storage="nvme"' --set 'instance_types={db="x8aedz.12xlarge", event="x8aedz.12xlarge"}'`. `x8aedz` capacity is scarce: create an On-Demand Capacity Reservation first. |

`ebs` takes these keys:

| Key | Default | Values |
|---|---|---|
| `ebs_volume_type` | `"gp3"` | `"gp3"` or `"io2"` |
| `ebs_volume_size_gib` | `200` | gp3 1 to 65,536, io2 4 to 65,536 |
| `ebs_iops` | `16000` | gp3 3,000 to 80,000, and at most max(3,000, 500 × size in GiB). io2 100 to 256,000, and at most 1,000 × size in GiB. |
| `ebs_throughput_mibps` | `1000` | gp3 125 to 2,000, and at most `ebs_iops` / 4. io2 ignores it. |

Whitney and OpenTofu check these AWS limits before the cluster starts. The volume is encrypted and is deleted with its instance.

## Commands

### Build

```sh
uv run whitney build --hogd-ref <tag> --out .whitney-cache
```

This builds `hogd` and `whitney-runner` from source at the ref, inside the `hogd` toolchain container, with the release `znver5` flags. `--arch znver4` builds for local tests on a Zen 4 machine. `--mldsa-portable` builds the variant for `mldsa_portable = true` scenarios. The archive and its `.sha256` go to `--out`. `run` and `sweep` build on their own when no archive exists.

### Run

```sh
uv run whitney run scenarios/exec-scaling-l3.toml --n 4 --cores 64 \
  --bucket <bucket> --ssh-key-name <key pair> \
  --operator-cidr <your ip>/32 --ssh-identity ~/.ssh/<key>.pem
```

One scenario at one executor count, on a fresh cluster. Options:

- `--cores <K>`: limit `hog-exec` to K cores per executor host. Scenarios with `exec_cores` need it, and others refuse it.
- `--operator-cidr <cidr>`: the hosts take SSH only from this CIDR. Repeat it for each outbound IP of your site. A site with two links can pick the link by destination address, so some hosts see one IP and some the other. A host that takes no SSH 5 minutes after the first host of its instance type is ready fails the cluster.
- `--archive <path>`: use a prebuilt archive and skip the build.
- `--arch znver5|znver4`: the build arch when no archive is given.
- `--runner-timeout <seconds>`: kill `whitney-runner` after this time. Default 7,200.
- `--max-hours <hours>`: each host powers off and terminates this long after boot. Default 8 (24 for `sweep`).
- `--aws-creds process|env`: see [AWS credentials](#aws-credentials).
- `--instance-create-timeout <duration>`, `--apply-timeout <duration>`: see [EC2 capacity](#ec2-capacity).
- `--metrics-remote-write <url>`: see [Remote write](#remote-write).
- `--keep`: leave the cluster up, until `--max-hours`. You must destroy it.
- `--set key=value`: override a scenario key. You can repeat it.

### Sweep

```sh
uv run whitney sweep scenarios/exec-scaling-l3.toml \
  --bucket <bucket> --ssh-key-name <key pair> \
  --operator-cidr <your ip>/32 --ssh-identity ~/.ssh/<key>.pem
```

A sweep runs each repetition on its own fresh cluster of the largest size. Each repetition runs every N (or every (N, K) pair) in random order; `--seed <int>` repeats an order. It takes the same options as `run`. A failed run is recorded and the sweep goes on. The exit code is 0 only if all runs are ok.

### Summarize and chart

```sh
uv run whitney summarize results/<sweep dir> --batch-size 5
uv run whitney chart results/<sweep dir> --batch-size 5
```

`summarize` writes `summary-b<B>.csv` and `.md` and prints the table. `chart` writes `scaling-b<B>.svg` and `.png`. The x-axis is N, or K when the runs vary in K at one N. A dashed line shows linear scaling from the smallest point.

The summary has one row per N (and K). `median_tps` is the headline: whole blocks, open and close included. It is the median of the per-repetition medians, and `min_tps` and `max_tps` are the band. The other columns break it down:

- `block_txs` and `median_block_ms`: the block size and the median block time.
- `median_exec_tps`: txs over the propose phase only.
- `median_open_ms` and `median_close_ms`: the open and close times.
- `median_runner_cores`: the runner's CPU time over the block time.
- `procs_per_host`: the `hog-exec`s per executor host.

Summaries refuse to pool runs that differ in the build or in any setting that changes the result (for example `accounts`, block size, `exec_allocator`, `instance_types`). The error names the fields. Each `ok` run is also checked against its scenario: block counts, indexes, warm-up flags, txs, executor count, and tps. A run that fails a check is listed as invalid and left out.

### Publish

```sh
uv run whitney publish results/<sweep dir> --out results/published/<name>
git add -f results/published/<name>
```

`results/` is not committed. `publish` makes a clean copy of one or more sweep or run dirs:

- **What it keeps:** the run files that define the result (scenario, manifest, status, trials, runner log, roles, host facts, exec setup), and `sweep.json`.
- **What it leaves out:** `sar`, daemon logs, raw metrics, and `aws.json`.
- **Placeholders:** IP addresses (v4 and v6), EC2 host and DNS names, instance ids, bucket names, S3 URLs, home paths, ARNs, the SSH key name, and the SSH identity file are replaced with placeholders (`<ip>`, `<host>`, `<instance-id>`, `<bucket>`, `<s3-url>`, `<home>`, `<arn>`, `<key-name>`, `<ssh-identity>`). Under `/home`, a path keeps only what follows its first dot dir (`<home>/.ssh/...`), or becomes `<path>`: a home can be more than one level down, so no user name is left. In JSON files only string values change: keys, numbers, and layout stay byte for byte.
- **`command.txt` is built, not redacted:** the `whitney` line is parsed with the CLI's own parser and written again. Only numbers (`--max-hours`, `--seed`, ...), choices (`--arch`, `--aws-creds`), `--set` values of scenario fields made of plain characters, a Whitney archive's file name (`whitney-<...>.tar.gz`, under `.whitney-cache/` as given), and the scenario are kept. The scenario is kept as given when it is `scenarios/<name>.toml` of a committed scenario, as its file name when that is a committed scenario's, and is `<scenario>` otherwise. Every other value is a placeholder (`<bucket>`, `<key-name>`, `<ssh-identity>`, `<ip>/<prefix>`, `<url>`, `<archive>`, `<value>`), and an unknown argument is `<arg>`. The `runner` line is kept when every word of it is plain, else it is `runner: <not published>`.
- **Failures are categories:** the `error` of `status.json`, and `abort_reason` and the cleanup notes of `sweep.json`, are published as their categories (`load failed`, `server not ready`, `collect timeout`, `cluster dirty`, `orphan check failed`, ...; `failed (details in the local run dir)` for an error no category names), never as their text: an error can quote a command line, a path, or a host's output. The auth summaries list failed runs the same way.
- **Recorded values:** before it writes anything, `publish` collects the private values the source dirs themselves record, whatever they look like, from the raw text of every file (also files it leaves out, or that do not parse): every address and host name (host facts, the `sar` host column, load results, a host name key at any depth), IPv6 addresses and instance ids also inside a longer word, account ids (also inside any bucket name), bucket names, the full AWS caller of `aws.json`, the dir names of any path under `/home` (user names at any depth), and, from the parsed `whitney` command in `command.txt`, the values of `--bucket`, `--ssh-key-name`, `--ssh-identity` (with its file name and dir names), `--operator-cidr`, the host of `--metrics-remote-write`, and every dir name of a path argument (`--archive ../confidential/a.tar.gz` too). A value with `<`, `>`, or non-ASCII letters in it is collected like any other: only Whitney's own placeholders are skipped. Each is replaced wherever it appears, also inside a longer word. None of this depends on who publishes.
- **Refusal:** a private value shorter than 4 characters, or too common to replace safely (`ubuntu`, `root`, a role name, ...), stops `publish` before it writes anything, for example `cannot publish safely: --ssh-key-name value 'qz' is too short to scrub`. Rename it and run the sweep again, or publish by hand.
- **Summary and index:** it makes the summary and chart again from the copy, and writes `INDEX.md` with the build, settings, run counts, summary, and chart of each sweep. It refuses when a summary made from the copy differs from the one made from the source dir: publishing changes only text.
- **Final scan:** it scans the copy, file and dir names and text, `INDEX.md` and the summaries and charts too, for private details, and for every recorded value as a plain substring (case ignored), and writes nothing if it finds one. Keys are never rewritten, so a private value that is part of a JSON key (an SSH key named `mean` is in `busy_cores_mean`) stops `publish` here instead of changing a measurement.
- **Index:** `INDEX.md` names only the files Whitney itself leaves out (`aws.json`, `daemon-logs/`, `metrics/`, `sar/`) and counts any other: a file name could be private.
- **Auth sweeps:** see [Publish auth sweeps](#publish-auth-sweeps).

Read the copy before you commit it.

## Cost and cleanup

Whitney prints no prices; check the On-Demand prices for your region.

| Run | Instances at once |
|---|---|
| `exec-scaling-l3` sweep | 8 `r8a.16xlarge` and 3 `r8a.24xlarge`, about 20 minutes per repetition. |
| `exec-cores-l3` sweep | 4 `r8a.16xlarge`, about 7 minutes per repetition. |
| `whitney run --n N` | N executor hosts and 3 support hosts (4 with the indexer). |
| `auth-ec2-*` sweep | 6 `r8a.16xlarge` (2 auth, 4 load), about 10 minutes per repetition. |

**Always destroy your clusters.**

- **Automatic destroy:** Whitney destroys each cluster after the run, also after a failure, Ctrl-C, `SIGTERM`, or `SIGHUP`.
- **When you must destroy it yourself:** with `--keep`, or when a destroy fails. Whitney prints the command, with the absolute workdir and the `whitney` profile:

  ```sh
  tofu -chdir=<workdir> destroy
  ```

- **Expired login:** a destroy fails when your login session has ended. Log in again and run the printed command.
- **Dead-man switch:**
  - Each host schedules its own power-off at boot, and EC2 then terminates it. A systemd timer checks the deadline every 2 minutes, so it holds after a reboot. A rebooted host is never used again.
  - The limit is `--max-hours`. Set it above the time the run needs.
  - The switch does not remove the VPC, security group, or placement group. They cost nothing, but run the destroy command to remove them.
- **Orphaned instances:** after each destroy, Whitney looks for instances with its cluster tag that OpenTofu does not know, for example from an apply that was cut off. It terminates them and records them in `status.json` (`cleanup`).

After any run, check the EC2 console for leftover instances.

## EC2 capacity

`InsufficientInstanceCapacity` means EC2 has no free hosts of that type in that zone at the moment. It is not a quota error. Large `r8a` sizes are often short in one zone and free in another.

EC2 returns this error as HTTP 500, so the provider retries while the hosts it already made bill you. Whitney limits this:

- `max_retries` is 5 (the provider default is 25).
- `--apply-timeout` (default `--instance-create-timeout` + 4m, so 10m) stops `tofu apply` with `SIGTERM`, then Whitney destroys.
- `--instance-create-timeout` (default `6m`) limits the wait for an instance to reach `running`.

The run is recorded as failed with `capacity: ...` (the error names the types and zone), `capacity or launch timeout: ...` (the apply ran out of time, most often still in a capacity retry), or `launch timeout: ...` (an instance did not start). In a sweep, the runs of that repetition fail and the sweep goes on.

Try another zone that offers every type, try later, or create an On-Demand Capacity Reservation before a large sweep.

## Metrics

Every run records per-second metrics of each host and each daemon on it:

- **Collector:** Vector 0.43.0 runs on every host, pinned by version and SHA-256 like the build archive.
- **What it reads:** every second, Vector reads the host metrics (CPU per core and mode, memory, network, disk, load) and scrapes each daemon's `/metrics` endpoint. `whitney-runner` starts each daemon with a fixed `--metrics-port`:
  - **Multi-host:** event 9101, db 9102, indexer 9103, executor 9104 on its host.
  - **Single host:** executor K on 9110 + K.
  - **`exec_per_l3`:** `hog-exec` i ≥ 1 of executor host h uses 9200 + 64 × h + i. Vector does not scrape those.
- **Labels:** `job="whitney"`, `whitney_cluster`, `role`, `instance_type`, `whitney_run`, `scenario`, `n`, and `rep`.
- **Where it goes:** after the runner exits, Whitney stops Vector and copies the file to `metrics/<role>.ndjson.gz` in the run dir. One line is one metric, as Vector's `metric_to_log` writes it.

### Remote write

To see metrics live, pass a Prometheus remote-write URL with `--metrics-remote-write`. Give the credentials in your environment:

- **Basic auth:** `WHITNEY_REMOTE_WRITE_USERNAME` and `WHITNEY_REMOTE_WRITE_PASSWORD`.
- **Bearer token:** `WHITNEY_REMOTE_WRITE_BEARER_TOKEN`.

Grafana Cloud is one such endpoint. Its Prometheus page gives the URL, the username (the instance ID), and a token.

How the credentials are handled:

- **On the hosts:** Whitney copies them to each host as `/etc/whitney/vector/remote.env` (mode 0600). They are never on a command line, in OpenTofu state, or in a result file. `metrics.json` records only that remote write was on, and the endpoint host.
- **If the endpoint is slow or down:** Vector drops what it cannot send. The local files are not affected.

## Results format

`run` writes one run dir to `results/`. `sweep` writes a sweep dir with one run dir per (N, repetition) or (N, K, repetition), and a `sweep.json` with the seed, the order, and each run's status. If a sweep stops early, `sweep.json` has `"aborted": true` and `abort_reason`.

A run dir is named `<YYYYMMDD-HHMM>-<scenario>-<hogd_ref>-n<N>-r<rep>`, or `...-n<N>-c<K>-r<rep>` with `exec_cores`. It holds:

| File | Content |
|---|---|
| `status.json` | `ok` or `failed`, the error, start and end times, and `cleanup`. |
| `trials.jsonl` | One line per block: executor count (`nexec`), batch size, block index, warm-up flag, txs, `elapsed_ns`, tps, work-tx hash, the open, propose, and close times (`open_ns`, `exec_ns`, `close_ns`), and the runner's CPU time (`runner_cpu_ns`). |
| `scenario.resolved.toml` | The scenario after `--set`. |
| `manifest.json`, `archive.sha256` | The build: `hogd` ref and commit, flags, toolchain versions and image digest, and the archive hash. |
| `command.txt` | The `whitney` command and the runner command. |
| `roles.json` | The role addresses and ports given to the runner. |
| `exec-setup.json` | Per executor host: the L3 groups used (`l3`), and per control unit the cpuset Whitney set (`want`), the effective cpuset (`cpus`), and the allocator (`allocator`). |
| `runner.log` | Raw runner output. |
| `host-facts/<role>.json` | Instance facts, mounts, the data volume, and the tuning that was applied or failed. |
| `metrics/<role>.ndjson.gz`, `metrics.json` | Per-second metrics, and the Vector version and remote-write state. |
| `sar/<role>.bin` | `sar` data per host. Read it with `sar -f`. |
| `daemon-logs/<role>/` | Daemon output from each host. |
| `aws.json` | The credential mode and the caller, without the account ID. |

Failed runs stay in the results. An interrupted run is recorded as failed (`interrupted: ...`), and Whitney spends up to 60 s collecting what is there before it destroys the cluster.

## Auth tier (EC2)

An auth scenario (`kind = "auth"`) runs the auth tier on its own: `whitney-auth-server` (the `hogd` auth server with a warm cache) on N auth hosts, driven by `whitney-auth-load` on M load hosts. [methodology.md](methodology.md#auth-tier) says what is measured. `auth_points` lists the points as `[N, K, M]`: N auth hosts, K server cores (`taskset -c 0-<K-1>`; a point fails before its server and load units start if an auth host has fewer than K CPUs), M load hosts. The shipped points are a K sweep at N = 1, M = 2 (`[1, 8, 2]` to `[1, 64, 2]`), `[1, 64, 4]`, which is the load headroom check against `[1, 64, 2]`, and N scaling from `[1, 64, 4]` to `[2, 64, 4]`. N scaling is measured to 2 auth hosts. Each repetition is a fresh cluster of max N auth hosts and max M load hosts (6 hosts for the shipped points), and runs every point in random order. There is no `whitney run` for auth scenarios.

| Key | Default | Meaning |
|---|---|---|
| `auth_points` | the 6 points above (18 runs per scheme at 3 repetitions) | `[N, K, M]` per point. K is 1 to 64. M must divide `auth_connections` and `auth_in_flight`. |
| `auth_connections` | `16` | Connections per server, split evenly over the M load hosts. |
| `auth_in_flight` | `1024` | Calls in flight per server, split the same way. |
| `auth_batch` | `64` | Transactions per call. |
| `auth_pattern` | `"cycle"` | `cycle` or `fixed`: which corpus transactions each call sends. |
| `auth_warmup`, `auth_seconds` | `5`, `30` | Warm-up and timed seconds of each load. `auth_seconds` is at least 10: the window loses 1 s at each end and needs two server reports. |
| `auth_accounts` | `16384` | Corpus accounts. Servers and loads get the same value and `--scheme`. |

To run both schemes and make the report (fill in the `<...>` values; `--archive <path>` skips the build):

```sh
uv run whitney sweep scenarios/auth-ec2-ed25519.toml --set 'hogd_ref="<tag>"' \
  --set 'availability_zone="<zone>"' --set 'ami_id="<ami>"' \
  --bucket <bucket> --ssh-key-name <key-pair> --operator-cidr <your-ip>/32 \
  --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75 \
  --budget-usd <usd> --usd-per-instance-hour <usd>
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml --set 'hogd_ref="<tag>"' \
  --set 'availability_zone="<zone>"' --set 'ami_id="<ami>"' \
  --bucket <bucket> --ssh-key-name <key-pair> --operator-cidr <your-ip>/32 \
  --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75 \
  --budget-usd <usd-left> --usd-per-instance-hour <usd>
uv run whitney auth-report results/<ed25519-sweep> results/<mldsa65-sweep> --out results/<report>
```

A failed point is recorded and the sweep goes on. Each point fails on its own: a server that never prints its ready line, dies, or prints `cache_miss`; a load that fails, abandons calls, or has failed txs; a unit whose result is not `success`; no measurement window; no `sar` samples in the window; fewer than two server reports in the window. The error and the stderr tail of the role it names are in `status.json`.

### Budget and cleanup

- **`--budget-usd <usd>` with `--usd-per-instance-hour <usd>`** (auth sweeps only): a planning guard, not a hard cap. It is an estimate, checked before each repetition (the spend so far, plus the larger of the last cluster's cost and the plan's 11 minutes) and before each point (the spend so far, the live cluster's cost, one more point, and the planned destroy of the cluster, which it reserves). When the estimate passes the budget, the sweep stops, destroys the cluster, and records `"abort_reason": "budget"`. A stalled host can still make the real spend pass the budget.
- **`--budget-usd` covers one `whitney sweep` only:** each sweep counts only its own clusters. For several sweeps under one cap (the smoke, both schemes, any rerun), give each one the cap minus the `budget.spent_usd` of every earlier sweep's `sweep.json`, the smoke and reruns included (`<usd-left>` above). A sweep that stopped early has its spend there too.

- **`--max-hours` is the hard backstop:** each host's own shutdown timer powers it off and terminates it that long after boot, whatever happens to Whitney. `0.75` fits the shipped points.
- **`--keep` cannot go with `--budget-usd`:** a kept cluster goes on costing after the sweep.
- **An interrupted auth sweep always destroys its cluster**, also with `--keep`, and so does a repetition whose cluster is dirty (units of a point could not be confirmed stopped). A dirty cluster ends its repetition: its other points are recorded as failed, not run.

`sweep.json` records each cluster's hosts, create-to-destroy time and estimated cost under `budget`.

### Rerun a failed repetition

Rerun a failed repetition whole: a new sweep with `repetitions = 1` (`--set repetitions=1`: a fresh cluster, every point), then leave the old repetition out of the report with `--exclude <sweep dir>:<rep>`:

```sh
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml --set repetitions=1 --set 'hogd_ref="<tag>"' \
  --set 'availability_zone="<zone>"' --set 'ami_id="<ami>"' \
  --bucket <bucket> --ssh-key-name <key-pair> --operator-cidr <your-ip>/32 \
  --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75 \
  --budget-usd <usd-left> --usd-per-instance-hour <usd>
uv run whitney auth-report results/<ed25519-sweep> results/<mldsa65-sweep> \
  results/<mldsa65-rerun-sweep> --exclude results/<mldsa65-sweep>:2 --out results/<report>
```

The report refuses more ok runs of a point than the scenario's `repetitions`, and an `--exclude` that matches no run.

### Report

`whitney auth-report <sweep dir>... --out <dir>` writes `auth-summary.csv`, `auth-summary.md` (and prints it), `auth-scaling.svg` and `auth-scaling.png`. `whitney summarize <auth sweep dir>` and `whitney chart <auth sweep dir>` write the same files into the sweep dir; auth results take no `--batch-size`.

The report pools runs per scheme. All ok runs of a scheme must share the archive, the auth and load instance types, and every `auth_*` load setting; the error names the setting and the runs. One row per scheme and point:

- `ok_runs`, `failed_runs`: failed runs are listed under the table with their error, and are not used.
- `median_tps`, `min_tps`, `max_tps`: the headline is the median of the per-repetition tx/s, the band their min and max. `per_rep_tps` lists them.
- `busy_cores`, `us_per_tx`: the mean over the auth hosts.
- `server_rx_gbps`: the highest auth host's mean receive rate. `rx_bytes_per_tx`: all auth hosts' receive bytes per second over tx/s.
- `load_tx_gbps`: the highest load host's mean send rate. `load_cpu_cores`: summed over the load hosts.
- `worst_p50_us`, `worst_p99_us`: the worst load host in the worst repetition.
- `ena_*`: the network allowance counter increases, summed over the hosts of the point, in the worst repetition.
- `load_headroom`: `shown` or `not shown`, with the reasons under the table (see [methodology](methodology.md#load-headroom)), and the paired `[1, 64, 4]` against `[1, 64, 2]` comparison.

Each column other than tx/s, latency and the counters is the median over the ok repetitions. The chart has both schemes: tx/s against K at N = 1 (left), and against N at K = 64 (right), each scheme at its own M (the M with the most points there, the largest tied M on a tie: M = 2 in the K panel and M = 4 in the N panel for the shipped points), the band, a dashed network cap per scheme (30 Gbps × N / the scheme's mean `rx_bytes_per_tx`), and an × at the baseline for each point with failed runs. A cap more than 1.5 times the panel's highest band is still drawn but stays off the y-axis, and the panel names its value in a note: "Ed25519 network cap ≈ ... tx/s per auth host, off scale". Points at another M (`[1, 64, 2]` in the N panel, `[1, 64, 4]` in the K panel, or an extra one such as `[1, 64, 8]`) are in the table only.

### Auth run dirs

An auth run dir is named `<YYYYMMDD-HHMM>-<scenario>-<hogd_ref>-n<N>-c<K>-m<M>-r<rep>`. The files are keyed by role (`auth0`.., `authload0`..), never by address:

| File | Content |
|---|---|
| `status.json`, `scenario.resolved.toml`, `manifest.json`, `archive.sha256`, `command.txt`, `aws.json` | As in an exec run. The manifest also has `whitney_checkout`: the commit and dirty state of the Whitney checkout that ran the sweep. |
| `summary.json` | The point, the measurement window, and per role and in total: tx/s, busy cores, us/tx, rx and tx Gbps, load CPU, p50 and p99, ENA deltas, and `load_headroom` with `load_headroom_reason`. |
| `server-<role>.jsonl`, `server-<role>.err` | Each server's ready, report and stop lines, and its stderr. |
| `load-<role>.json`, `load-<role>.err` | Each load's result JSON, and its stdout and stderr together. |
| `units.json` | Each systemd unit's `Result` and `ExecMainStatus`. |
| `ena.json` | ENA allowance counters per role, before and after the loads, and the deltas. |
| `sar/<role>.csv`, `sar/<role>.bin` | Network samples from `sadf -d -U` (epoch seconds), and the raw `sar` file. |
| `host-facts/<role>.json` | Instance facts, including the NIC. |

### Publish auth sweeps

```sh
uv run whitney publish results/<ed25519-sweep> results/<mldsa65-sweep> --out results/published/<name>
```

With a rerun, publish it too and give the same `--exclude` as the report:

```sh
uv run whitney publish results/<ed25519-sweep> results/<mldsa65-sweep> results/<mldsa65-rerun-sweep> \
  --exclude results/<mldsa65-sweep>:2 --out results/published/<name>
```

`publish` keeps the files above except `aws.json`, `sar/<role>.bin`, and the `.err` files (free text: `status.json` keeps the failure category), with the same placeholders and recorded-value check as for exec runs (see [Publish](#publish)), and makes each sweep's auth summary and chart again from the copy. It publishes less raw text than the run dir has:

- **Host facts:** only `role`, `instance_type`, `kernel`, `cpu_model`, `cpus` (from `lscpu`), `mem_total_kb`, `nic`, and `ethtool_l`.
- **`sar/<role>.csv`:** the host name column is the role.
- **A file that does not parse** (for example a load result cut off in a failed run) is left out, never copied, and `INDEX.md` names it. The run is still counted and listed; a `status.json` that does not parse is published as a failed run's (`unreadable status.json`).

Its `INDEX.md` lists each auth sweep's settings, the files it published (never the names of files it left out), and the command to run it again, with the sweep's own `--max-hours` as it was given (or a note when its `command.txt` has none). Two sweep dirs with the same name are an error, in `publish` and in `auth-report`. The summaries are keyed by role, so the copy gives the same tables as the original.

`--exclude <sweep dir>:<rep>` leaves a repetition out of the summaries, as in `auth-report`; its files are still published, `INDEX.md` records the exclusion in that sweep's section, and the sweep's `excluded.json` lists the excluded reps (`{"reps": [2]}`), so the summaries can be rebuilt from the published files. With two or more auth sweeps, `publish` also writes their combined `auth-summary.{csv,md}` and `auth-scaling.{svg,png}` (both schemes in one chart, the exclusions applied) at the top of the copy, and `INDEX.md` gives the `auth-report` command that makes them from the published sweep dirs. An `--exclude` that names no published auth sweep, or no run of it, is an error.

## Known limits

- Some EC2 tuning may not apply. Check `host-facts/` in each run.
- A support host can limit the curve. The per-host metrics and `sar` data name it.
- The runner checks per-tx results only. There is no balance read-back yet.
- End-to-end numbers (mempool and consensus) will follow.
