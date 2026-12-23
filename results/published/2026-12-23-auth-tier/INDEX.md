# Published Whitney results

Each section is one sweep or run, copied by `whitney publish`. The summary and chart are made again from the published files.

Left out: sar data, daemon logs, raw metrics (`metrics/`), and `aws.json`. IP addresses, EC2 host names, bucket names, S3 URLs, home paths, ARNs, and SSH key names are replaced with placeholders (`<ip>`, `<host>`, `<bucket>`, `<s3-url>`, `<home>`, `<arn>`, `<key-name>`).

`command.txt` is built again from the parsed command line: only numbers, choices, scenario settings, Whitney archive names, and committed scenario names are kept; every other value is a placeholder. A failure (`error` in `status.json`, `abort_reason` and cleanup notes in `sweep.json`) is given as its category, never as its text.

In auth sweeps the network samples are kept as text (`sar/<role>.csv`, from `sadf -d -U`, with the role in the host name column), and the binary `sar/<role>.bin` is left out. Each run also keeps its servers' and loads' output (`server-<role>.jsonl`, `load-<role>.json`), `units.json`, `ena.json`, and `summary.json`. Their stderr (`.err`) is left out; `status.json` has the failure category. `timings.json` has the wall time and ssh call count of each phase. Host facts keep only the role, instance type, kernel, CPU model, memory, NIC, and `ethtool -l` output. A file that does not parse is left out and named. Each section lists the files it published.

Every private value the sweep's own files record (addresses, host names, instance ids, the bucket, key, and identity file, paths, home and user names, account ids, the AWS caller) is also replaced wherever it appears (`<host>`, `<instance-id>`, `<ssh-identity>`, `<path>`, `<user>`, `<account>`, `<aws-id>`), and publish fails if one is left.

## 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-ed25519`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `f2480d5f6fec6838c91566768854cd35bec12ac2` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `ed25519`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `3`
- Runs: 0 ok, 0 failed
- Excluded from the summary: `--exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:1 --exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:2 --exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:3` (a rerun sweep replaces those repetitions; their files are still here; `excluded.json` lists them)
- Every repetition of this sweep is excluded from the summary.

Summary (`20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|

No chart: no points to chart

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-ed25519.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --bucket <bucket> --ssh-key-name <key-name> --operator-cidr <your-ip>/32 \
  --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 18 runs: `archive.sha256`, `command.txt`, `manifest.json`, `scenario.resolved.toml`, `status.json`.
Published from the sweep dir: `sweep.json`.

## 20261222-1856-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-mldsa65`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `f2480d5f6fec6838c91566768854cd35bec12ac2` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `mldsa65`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `3`
- Runs: 0 ok, 0 failed
- Excluded from the summary: `--exclude 20261222-1856-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:1` (a rerun sweep replaces those repetitions; their files are still here; `excluded.json` lists them)
- Every repetition of this sweep is excluded from the summary.
- The sweep stopped early. The reason is `abort_reason` in `sweep.json`.

Summary (`20261222-1856-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|

No chart: no points to chart

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --bucket <bucket> --ssh-key-name <key-name> --operator-cidr <your-ip>/32 \
  --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `manifest.json`, `scenario.resolved.toml`, `status.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0309-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-ed25519`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `ed25519`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0309-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ed25519 | 1 | 8 | 2 | 1 | 0 | 417683.2 | 417683.2 | 417683.2 | r1=417683.2 | 8.00 | 19.2 | 0.77 | 232 | 0.39 | 0.37 | 156893.5 | 171616.5 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 16 | 2 | 1 | 0 | 825779.2 | 825779.2 | 825779.2 | r1=825779.2 | 15.97 | 19.3 | 1.53 | 232 | 0.79 | 0.68 | 80083.1 | 172385.5 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 32 | 2 | 1 | 0 | 1634660.3 | 1634660.3 | 1634660.3 | r1=1634660.3 | 31.96 | 19.5 | 3.04 | 233 | 1.53 | 1.25 | 35336.3 | 115046.4 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 2 | 1 | 0 | 2961719.5 | 2961719.5 | 2961719.5 | r1=2961719.5 | 63.88 | 21.6 | 5.49 | 232 | 2.75 | 2.19 | 20340.2 | 55728.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 4 | 1 | 0 | 2936477.9 | 2936477.9 | 2936477.9 | r1=2936477.9 | 63.85 | 21.7 | 5.44 | 232 | 1.38 | 2.30 | 20673.7 | 56849.9 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 2 | 64 | 4 | 1 | 0 | 5840866.1 | 5840866.1 | 5840866.1 | r1=5840866.1 | 63.88 | 21.9 | 5.45 | 232 | 2.73 | 4.30 | 20817.9 | 56935.0 | 0 | 0 | 0 | 0 | shown |

Load host comparison:

- ed25519 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 -0.85%

![Auth tier scaling](20261223-0309-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-ed25519.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0316-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-mldsa65`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `mldsa65`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0316-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mldsa65 | 1 | 8 | 2 | 1 | 0 | 290410.7 | 290410.7 | 290410.7 | r1=290410.7 | 8.00 | 27.5 | 8.14 | 3506 | 4.67 | 0.49 | 209894.8 | 2496922.7 | 1754 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 16 | 2 | 1 | 0 | 577934.9 | 577934.9 | 577934.9 | r1=577934.9 | 15.98 | 27.6 | 16.19 | 3502 | 8.41 | 0.94 | 108381.7 | 305851.5 | 126532 | 3801 | 0 | 0 | shown |
| mldsa65 | 1 | 32 | 2 | 1 | 0 | 1070909.9 | 1070909.9 | 1070909.9 | r1=1070909.9 | 30.82 | 28.8 | 29.96 | 3497 | 16.21 | 2.05 | 52034.2 | 200143.1 | 14628708 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 2 | 1 | 0 | 1070920.5 | 1070920.5 | 1070920.5 | r1=1070920.5 | 34.62 | 32.3 | 29.96 | 3497 | 16.04 | 1.97 | 50020.9 | 143315.3 | 14602022 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 4 | 1 | 0 | 1070912.0 | 1070912.0 | 1070912.0 | r1=1070912.0 | 33.71 | 31.5 | 29.96 | 3497 | 8.33 | 2.02 | 67306.3 | 138430.6 | 14606163 | 0 | 0 | 0 | shown |
| mldsa65 | 2 | 64 | 4 | 1 | 0 | 2141832.5 | 2141832.5 | 2141832.5 | r1=2141832.5 | 34.59 | 32.3 | 29.96 | 3497 | 17.86 | 3.91 | 51723.9 | 193500.8 | 29209898 | 0 | 0 | 0 | shown |

Load host comparison:

- mldsa65 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 -0.00%

![Auth tier scaling](20261223-0316-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0324-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-ed25519`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `ed25519`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0324-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ed25519 | 1 | 8 | 2 | 1 | 0 | 417768.5 | 417768.5 | 417768.5 | r1=417768.5 | 8.00 | 19.1 | 0.78 | 232 | 0.39 | 0.37 | 156891.9 | 170455.4 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 16 | 2 | 1 | 0 | 825102.9 | 825102.9 | 825102.9 | r1=825102.9 | 15.97 | 19.4 | 1.53 | 232 | 0.79 | 0.68 | 81165.2 | 172729.5 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 32 | 2 | 1 | 0 | 1636571.7 | 1636571.7 | 1636571.7 | r1=1636571.7 | 31.96 | 19.5 | 3.05 | 233 | 1.53 | 1.25 | 35859.2 | 114639.1 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 2 | 1 | 0 | 2965139.2 | 2965139.2 | 2965139.2 | r1=2965139.2 | 63.88 | 21.5 | 5.49 | 232 | 2.76 | 2.17 | 20428.6 | 55857.7 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 4 | 1 | 0 | 2955965.9 | 2955965.9 | 2955965.9 | r1=2955965.9 | 63.86 | 21.6 | 5.48 | 232 | 1.38 | 2.26 | 20664.8 | 56313.2 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 2 | 64 | 4 | 1 | 0 | 5830752.0 | 5830752.0 | 5830752.0 | r1=5830752.0 | 63.88 | 21.9 | 5.47 | 232 | 2.71 | 4.37 | 20771.9 | 56576.8 | 0 | 0 | 0 | 0 | shown |

Load host comparison:

- ed25519 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 -0.31%

![Auth tier scaling](20261223-0324-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-ed25519.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0331-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-mldsa65`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `mldsa65`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0331-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mldsa65 | 1 | 8 | 2 | 1 | 0 | 289700.3 | 289700.3 | 289700.3 | r1=289700.3 | 8.00 | 27.6 | 8.13 | 3506 | 4.10 | 0.51 | 214346.8 | 540323.5 | 0 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 16 | 2 | 1 | 0 | 577553.1 | 577553.1 | 577553.1 | r1=577553.1 | 15.99 | 27.7 | 16.18 | 3503 | 8.26 | 0.93 | 110857.7 | 285093.0 | 153204 | 4821 | 0 | 0 | shown |
| mldsa65 | 1 | 32 | 2 | 1 | 0 | 1070909.9 | 1070909.9 | 1070909.9 | r1=1070909.9 | 31.17 | 29.1 | 29.96 | 3497 | 17.25 | 2.04 | 75016.9 | 152890.4 | 14635560 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 2 | 1 | 0 | 1070916.3 | 1070916.3 | 1070916.3 | r1=1070916.3 | 33.83 | 31.6 | 29.96 | 3497 | 15.32 | 2.00 | 59896.8 | 177332.6 | 14605736 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 4 | 1 | 0 | 1070912.0 | 1070912.0 | 1070912.0 | r1=1070912.0 | 33.95 | 31.7 | 29.96 | 3497 | 13.37 | 2.00 | 83872.9 | 207502.6 | 14610140 | 0 | 0 | 0 | shown |
| mldsa65 | 2 | 64 | 4 | 1 | 0 | 2141834.7 | 2141834.7 | 2141834.7 | r1=2141834.7 | 33.62 | 31.4 | 29.96 | 3497 | 16.61 | 4.00 | 60172.3 | 273550.5 | 29211673 | 0 | 0 | 0 | shown |

Load host comparison:

- mldsa65 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 -0.00%

![Auth tier scaling](20261223-0331-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0339-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-ed25519`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `ed25519`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0339-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ed25519 | 1 | 8 | 2 | 1 | 0 | 417175.5 | 417175.5 | 417175.5 | r1=417175.5 | 8.00 | 19.2 | 0.77 | 232 | 0.39 | 0.39 | 157099.6 | 175274.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 16 | 2 | 1 | 0 | 825527.5 | 825527.5 | 825527.5 | r1=825527.5 | 15.98 | 19.4 | 1.53 | 232 | 0.78 | 0.70 | 80435.0 | 170540.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 32 | 2 | 1 | 0 | 1633329.1 | 1633329.1 | 1633329.1 | r1=1633329.1 | 31.96 | 19.6 | 3.04 | 233 | 1.53 | 1.23 | 35247.5 | 115010.1 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 2 | 1 | 0 | 2907052.8 | 2907052.8 | 2907052.8 | r1=2907052.8 | 63.90 | 22.0 | 5.39 | 232 | 2.71 | 2.16 | 20850.7 | 57110.6 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 4 | 1 | 0 | 2904821.3 | 2904821.3 | 2904821.3 | r1=2904821.3 | 63.83 | 22.0 | 5.38 | 232 | 1.36 | 2.28 | 20947.8 | 56885.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 2 | 64 | 4 | 1 | 0 | 5914254.9 | 5914254.9 | 5914254.9 | r1=5914254.9 | 63.88 | 21.6 | 5.54 | 232 | 2.75 | 4.41 | 20502.5 | 55801.1 | 0 | 0 | 0 | 0 | shown |

Load host comparison:

- ed25519 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 -0.08%

![Auth tier scaling](20261223-0339-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-ed25519.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## 20261223-0346-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep

- Scenario: `auth-ec2-mldsa65`
- Kind: `auth`
- hogd_ref: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- hogd_commit: `34f8b3bf6eb3431f0118f10022a41e3e5995a34d`
- whitney_commit: `f385418458775af02219f2f742d06695fb8cb9be`
- Whitney checkout that ran the sweep: `e8b82e81d26c47fa5197f4b737b5d4ad92f0352c` (dirty: `false`)
- Archive SHA-256: `c6da1add92dbae5ae7108c7c9533b9e7d56a724d1857511b39d1ccc52be783ea`
- Instance types: `auth r8a.16xlarge, authload r8a.16xlarge`
- signature_scheme: `mldsa65`
- mldsa_portable: `false`
- auth_points: `[[1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4]]`
- auth_connections (per server, split over the M load hosts): `16`
- auth_in_flight (per server, split over the M load hosts): `1024`
- auth_batch: `64`
- auth_pattern: `cycle`
- auth_warmup: `5`
- auth_seconds: `30`
- auth_accounts: `16384`
- repetitions: `1`
- Runs: 6 ok, 0 failed

Summary (`20261223-0346-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| mldsa65 | 1 | 8 | 2 | 1 | 0 | 290517.3 | 290517.3 | 290517.3 | r1=290517.3 | 8.00 | 27.5 | 8.14 | 3503 | 4.38 | 0.51 | 192991.5 | 605766.0 | 0 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 16 | 2 | 1 | 0 | 577536.0 | 577536.0 | 577536.0 | r1=577536.0 | 15.99 | 27.7 | 16.18 | 3502 | 8.95 | 0.94 | 112800.5 | 353568.2 | 109850 | 4059 | 0 | 0 | shown |
| mldsa65 | 1 | 32 | 2 | 1 | 0 | 1068795.7 | 1068795.7 | 1068795.7 | r1=1068795.7 | 31.92 | 29.9 | 29.95 | 3503 | 15.37 | 1.90 | 52380.1 | 218145.6 | 14567397 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 2 | 1 | 0 | 1070918.4 | 1070918.4 | 1070918.4 | r1=1070918.4 | 34.84 | 32.5 | 29.95 | 3496 | 17.11 | 2.00 | 70793.6 | 179885.2 | 14608049 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 4 | 1 | 0 | 1070920.5 | 1070920.5 | 1070920.5 | r1=1070920.5 | 34.58 | 32.3 | 29.96 | 3497 | 8.91 | 2.06 | 62827.3 | 165427.3 | 14613627 | 0 | 0 | 0 | shown |
| mldsa65 | 2 | 64 | 4 | 1 | 0 | 2141845.3 | 2141845.3 | 2141845.3 | r1=2141845.3 | 34.02 | 31.8 | 29.96 | 3497 | 16.98 | 4.00 | 63427.7 | 234776.4 | 29203895 | 0 | 0 | 0 | shown |

Load host comparison:

- mldsa65 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): r1 +0.00%

![Auth tier scaling](20261223-0346-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep/auth-scaling.png)

Reproduce:

```sh
uv run whitney sweep scenarios/auth-ec2-mldsa65.toml \
  --set 'hogd_ref="34f8b3bf6eb3431f0118f10022a41e3e5995a34d"' \
  --set 'availability_zone="us-west-2c"' --set 'ami_id="ami-0fb2d44dcddd9fb1b"' \
  --set repetitions=1 --bucket <bucket> --ssh-key-name <key-name> \
  --operator-cidr <your-ip>/32 --ssh-identity ~/.ssh/<key>.pem --max-hours 0.75

uv run whitney auth-report results/<sweep-dir> --out results/<report-dir>
```

Published from 6 runs: `archive.sha256`, `command.txt`, `ena.json`, `host-facts/<role>.json`, `load-<role>.json`, `manifest.json`, `sar/<role>.csv`, `scenario.resolved.toml`, `server-<role>.jsonl`, `status.json`, `summary.json`, `timings.json`, `units.json`.
Published from the sweep dir: `sweep.json`.

## Combined auth report

Every auth sweep above in one summary and chart, as

    whitney auth-report 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261222-1856-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0309-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0316-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0324-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0331-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0339-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep 20261223-0346-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep --exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:1 --exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:2 --exclude 20261222-1851-auth-ec2-ed25519-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:3 --exclude 20261222-1856-auth-ec2-mldsa65-34f8b3bf6eb3431f0118f10022a41e3e5995a34d-sweep:1 --out <report>

makes it from the published sweep dirs (`auth-summary.md`):

| scheme | n | k | m | ok_runs | failed_runs | median_tps | min_tps | max_tps | per_rep_tps | busy_cores | us_per_tx | server_rx_gbps | rx_bytes_per_tx | load_tx_gbps | load_cpu_cores | worst_p50_us | worst_p99_us | ena_bw_in | ena_bw_out | ena_pps | ena_conntrack | load_headroom |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| ed25519 | 1 | 8 | 2 | 3 | 0 | 417683.2 | 417175.5 | 417768.5 | 20261223-0309-r1=417683.2;20261223-0324-r1=417768.5;20261223-0339-r1=417175.5 | 8.00 | 19.2 | 0.77 | 232 | 0.39 | 0.37 | 157099.6 | 175274.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 16 | 2 | 3 | 0 | 825527.5 | 825102.9 | 825779.2 | 20261223-0309-r1=825779.2;20261223-0324-r1=825102.9;20261223-0339-r1=825527.5 | 15.97 | 19.4 | 1.53 | 232 | 0.79 | 0.68 | 81165.2 | 172729.5 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 32 | 2 | 3 | 0 | 1634660.3 | 1633329.1 | 1636571.7 | 20261223-0309-r1=1634660.3;20261223-0324-r1=1636571.7;20261223-0339-r1=1633329.1 | 31.96 | 19.5 | 3.04 | 233 | 1.53 | 1.25 | 35859.2 | 115046.4 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 2 | 3 | 0 | 2961719.5 | 2907052.8 | 2965139.2 | 20261223-0309-r1=2961719.5;20261223-0324-r1=2965139.2;20261223-0339-r1=2907052.8 | 63.88 | 21.6 | 5.49 | 232 | 2.75 | 2.17 | 20850.7 | 57110.6 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 1 | 64 | 4 | 3 | 0 | 2936477.9 | 2904821.3 | 2955965.9 | 20261223-0309-r1=2936477.9;20261223-0324-r1=2955965.9;20261223-0339-r1=2904821.3 | 63.85 | 21.7 | 5.44 | 232 | 1.38 | 2.28 | 20947.8 | 56885.8 | 0 | 0 | 0 | 0 | shown |
| ed25519 | 2 | 64 | 4 | 3 | 0 | 5840866.1 | 5830752.0 | 5914254.9 | 20261223-0309-r1=5840866.1;20261223-0324-r1=5830752.0;20261223-0339-r1=5914254.9 | 63.88 | 21.9 | 5.47 | 232 | 2.73 | 4.37 | 20817.9 | 56935.0 | 0 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 8 | 2 | 3 | 0 | 290410.7 | 289700.3 | 290517.3 | 20261223-0316-r1=290410.7;20261223-0331-r1=289700.3;20261223-0346-r1=290517.3 | 8.00 | 27.5 | 8.14 | 3506 | 4.38 | 0.51 | 214346.8 | 2496922.7 | 1754 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 16 | 2 | 3 | 0 | 577553.1 | 577536.0 | 577934.9 | 20261223-0316-r1=577934.9;20261223-0331-r1=577553.1;20261223-0346-r1=577536.0 | 15.99 | 27.7 | 16.18 | 3502 | 8.41 | 0.94 | 112800.5 | 353568.2 | 153204 | 4821 | 0 | 0 | shown |
| mldsa65 | 1 | 32 | 2 | 3 | 0 | 1070909.9 | 1068795.7 | 1070909.9 | 20261223-0316-r1=1070909.9;20261223-0331-r1=1070909.9;20261223-0346-r1=1068795.7 | 31.17 | 29.1 | 29.96 | 3497 | 16.21 | 2.04 | 75016.9 | 218145.6 | 14635560 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 2 | 3 | 0 | 1070918.4 | 1070916.3 | 1070920.5 | 20261223-0316-r1=1070920.5;20261223-0331-r1=1070916.3;20261223-0346-r1=1070918.4 | 34.62 | 32.3 | 29.96 | 3497 | 16.04 | 2.00 | 70793.6 | 179885.2 | 14608049 | 0 | 0 | 0 | shown |
| mldsa65 | 1 | 64 | 4 | 3 | 0 | 1070912.0 | 1070912.0 | 1070920.5 | 20261223-0316-r1=1070912.0;20261223-0331-r1=1070912.0;20261223-0346-r1=1070920.5 | 33.95 | 31.7 | 29.96 | 3497 | 8.91 | 2.02 | 83872.9 | 207502.6 | 14613627 | 0 | 0 | 0 | shown |
| mldsa65 | 2 | 64 | 4 | 3 | 0 | 2141834.7 | 2141832.5 | 2141845.3 | 20261223-0316-r1=2141832.5;20261223-0331-r1=2141834.7;20261223-0346-r1=2141845.3 | 34.02 | 31.8 | 29.96 | 3497 | 16.98 | 4.00 | 63427.7 | 273550.5 | 29211673 | 0 | 0 | 0 | shown |

Load host comparison:

- ed25519 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): 20261223-0309-r1 -0.85%, 20261223-0324-r1 -0.31%, 20261223-0339-r1 -0.08%
- mldsa65 N=1 K=64: M=4 vs M=2, paired reps (limit +5%): 20261223-0316-r1 -0.00%, 20261223-0331-r1 -0.00%, 20261223-0346-r1 +0.00%

![Auth tier scaling, every auth sweep](auth-scaling.png)
