# rbac_latency_probe

Measures how much latency RBAC adds to model inference on JFrog ML, with a
focus on the feature-store path. Built to investigate a customer fraud-model
incident where ~11% of inferences timed out client-side (300 ms client
budget vs P95 ≈ 334 ms model latency).

Compares two deployed test models on the same cluster:

- `echo_model` — does no FS work; baseline for "platform overhead, no FS".
- `fs_probe` — does an FS lookup via `@frogml.api(feature_extraction=True)`.

Each model is exercised over **REST** under **two load profiles**
(sequential + concurrent). RBAC is toggled manually via your tenant's RBAC
feature flag between runs, and each run is tagged so `compare` can diff them.

The interesting deltas after a four-cell sweep:

```
fs(on)  - fs(off)    = RBAC cost inside the feature-store path  (the hypothesis)
echo(on) - echo(off) = RBAC cost on plain inference             (control)
fs(off) - echo(off)  = pure FS lookup cost with no RBAC
```

## Repo layout

```
rbac_latency_probe/                ← repo root
├── README.md
├── requirements.txt
├── config.yaml
├── keys/
│   └── creditrisk_offline_sample.csv
├── results/                       ← per-tag run output (gitignored)
└── rbac_latency_probe/            ← Python package; one responsibility per file
    ├── __init__.py
    ├── __main__.py                # so `python -m rbac_latency_probe` works
    ├── cli.py                     # argparse, subcommands
    ├── config.py                  # YAML loader + dataclasses
    ├── keys.py                    # CSV reader, key iterator, online_keys.txt I/O
    ├── payloads.py                # payload templating + factory
    ├── transports.py              # RestTransport, CallResult
    ├── runner.py                  # warmup / sequential / concurrent passes
    ├── metrics.py                 # GroupSummary, percentile aggregation
    ├── persistence.py             # raw.jsonl + summary.json + RunMeta
    ├── output.py                  # console rendering (run + delta tables)
    └── paths.py                   # shared filesystem paths + the rich console
```

## Setup

```bash
cd ~/rbac_latency_probe
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt   # one-time

# Get a token via the JFrog UI (Test model -> Generate token):
export JFROG_TOKEN="<paste here>"
```

All commands below assume your shell is at the repo root (`~/rbac_latency_probe`)
so that `python -m rbac_latency_probe` resolves.

## Workflow

### 1. Discover which keys exist in the online store

We have a CSV pulled from the offline store at
`keys/creditrisk_offline_sample.csv` (~700 rows), but only some of those
`user_id`s exist in the **online** store (the only one inference traffic
touches).

```bash
python -m rbac_latency_probe discover \
  --model fs_probe \
  --keys-csv keys/creditrisk_offline_sample.csv
```

This populates `keys/online_keys.txt` (real FS hits) and
`keys/offline_only_keys.txt` (fast-path misses), and prints the hit-rate.
Run once per cluster/featureset.

### 2. Run the four cells of the matrix

Toggle your tenant's RBAC feature flag manually between runs. Tag each run
so we can diff them.

```bash
# Cell 1: RBAC off
python -m rbac_latency_probe run \
  --models echo_model,fs_probe \
  --rbac off --cloud azure --cluster <your-cluster-name> \
  --tag rbac-off-azure

# (toggle the RBAC flag ON in the UI)

# Cell 2: RBAC on
python -m rbac_latency_probe run \
  --models echo_model,fs_probe \
  --rbac on --cloud azure --cluster <your-cluster-name> \
  --tag rbac-on-azure \
  --compare-to rbac-off-azure
```

Repeat for `--cloud aws` and `--cloud gcp` once you have models in those
clusters.

### 3. View the delta later

```bash
python -m rbac_latency_probe compare \
  --base rbac-off-azure --against rbac-on-azure
```

## Output

Per run, written under `results/<tag>/`:

- `raw.jsonl` — one JSON object per request (rtt_ms, http_status,
  compute_ms, non_null_values, error, plus the run metadata).
- `summary.json` — aggregations per `(model, transport, load_profile)`.

The console renders a table grouped by run with `count`, `p50`, `p95`,
`p99`, `mean`, `max`, error count, and (for FS models) median `compute_ms`
plus `miss%` (fraction of requests where the online store returned empty
data — should be 0% if `online_keys.txt` is fresh).

`summary.json` keeps a `transport: "rest"` field for backward compatibility
with older runs and the `compare` view.

## CLI quick reference

```
python -m rbac_latency_probe discover
    --model <name> --keys-csv <path>
    [--out keys/online_keys.txt] [--threshold 2] [--concurrency 10]

python -m rbac_latency_probe run
    --models <a,b,...> --rbac on|off --cloud azure|aws|gcp
    --cluster <name> --tag <run-tag>
    [--num-requests N] [--warmup N] [--concurrency N]
    [--load sequential|concurrent|both]
    [--compare-to <prior-tag>]

python -m rbac_latency_probe compare --base <tag> --against <tag>
```

## Configuring more models / a different tenant

Edit `config.yaml`. Two model roles are supported:

- `simple` — uses a constant `payload`. Echo-style models.
- `feature_store` — pulls keys from `keys_file` (one per line) and
  substitutes `{key}` into `payload_template`.

```yaml
models:
  my_simple_model:
    role: simple
    model_id: my_model
    payload:
      columns: [foo]
      data: [["bar"]]

  my_fs_model:
    role: feature_store
    model_id: another_model
    keys_file: keys/online_keys.txt
    keys_strategy: round_robin
    payload_template:
      columns: [user_id]
      data: [["{key}"]]
```

## Design notes

- We do not retry failed inferences — retries skew P95. We record errors
  and report the count.
- We do not toggle the RBAC flag from the script. That keeps the benchmark
  honest: you toggle once via the UI, the run is tagged with that state,
  and `compare` does the math.
- The `miss%` column is a sanity check: if it's > 0 you're mostly
  measuring fast-path misses, not real lookups, and `online_keys.txt`
  needs to be regenerated.
