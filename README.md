# rbac_latency_probe

Measures how much latency RBAC adds to model inference on JFrog ML, with a
focus on the feature-store path. Built to investigate a customer fraud-model
incident where ~11% of inferences timed out client-side (300 ms client
budget vs P95 ≈ 334 ms model latency).

Compares two deployed test models on the same cluster:

- `echo_model` — does no FS work; baseline for "platform overhead, no FS".
- `fs_probe` — does an FS lookup via `@frogml.api(feature_extraction=True)`.

Each model is exercised over **REST** under a configurable load profile
(concurrent by default, sequential opt-in). RBAC is toggled manually via your
tenant's RBAC feature flag between runs, and each run is tagged so `compare`
can diff them.

The interesting deltas after a two-cell sweep (rbac-off then rbac-on):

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
│   ├── creditrisk_offline_sample.csv   ← seed (kept for reference)
│   └── online_keys.txt                 ← written by `discover` (gitignored)
├── results/                       ← per-tag run output (gitignored)
└── rbac_latency_probe/            ← Python package; one responsibility per file
    ├── __init__.py
    ├── __main__.py                # so `python -m rbac_latency_probe` works
    ├── cli.py                     # argparse, subcommands, validation flow
    ├── config.py                  # YAML loader + dataclasses
    ├── keys.py                    # online_keys.txt I/O
    ├── payloads.py                # payload templating + factory
    ├── transports.py              # RestTransport, CallResult
    ├── runner.py                  # warmup / sequential / concurrent passes
    ├── metrics.py                 # GroupSummary, percentile aggregation
    ├── persistence.py             # raw.jsonl + summary.json + RunMeta
    ├── output.py                  # console rendering (run + delta tables)
    ├── plotting.py                # matplotlib PNG plots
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

### 1. (Optional) Validate a known-online user_id

For `fs_probe` to actually exercise the feature-store path, the `user_id` we
send must exist in the **online** store. The `discover` subcommand probes a
single `user_id` and writes it to `keys/online_keys.txt` if it has features
attached.

```bash
python -m rbac_latency_probe discover \
  --model fs_probe \
  --user-id 05d6d696-5a75-47fc-9436-db988384249d
```

Output (success case):

```
user_id   : 05d6d696-5a75-47fc-9436-db988384249d
model     : fs_probe (credit_risk_test_feature_store)
http      : 200
feature_count   : 10
non_null_values : 9
rtt_ms    : 287.5
error     : —

Online. Wrote /Users/.../keys/online_keys.txt
```

You only need to run `discover` once per cluster/featureset (whenever you
want to refresh which `user_id` the benchmark uses by default). For one-off
runs you can skip it entirely and pass `--user-id` directly to `run`.

### 2. Run the benchmark

Toggle your tenant's RBAC feature flag manually between runs. Tag each run
so we can diff them.

```bash
# Cell 1: RBAC off
python -m rbac_latency_probe run \
  --models <SIMPLE_MODEL_NAME>,<FEATURE_STORE_MODEL_NAME> \
  --rbac off --cloud <CLOUD_PROVIDER> --cluster <CLUSTER_NAME> \
  --tag <RBAC-OFF-RUN-TAG>

# (toggle the RBAC flag ON in the UI)

# Cell 2: RBAC on
python -m rbac_latency_probe run \
  --models <SIMPLE_MODEL_NAME>,<FEATURE_STORE_MODEL_NAME> \
  --rbac on --cloud <CLOUD_PROVIDER> --cluster <CLUSTER_NAME> \
  --tag <RBAC-ON-RUN-TAG> \
  --compare-to <RBAC-OFF-RUN-TAG>
```

For example:

```bash
# Cell 1: RBAC off
python -m rbac_latency_probe run \
  --models echo_model,fs_probe \
  --rbac off --cloud azure --cluster jml-saas-aks-westeurope \
  --tag rbac-off-azure

# (toggle the RBAC flag ON in the UI)

# Cell 2: RBAC on
python -m rbac_latency_probe run \
  --models echo_model,fs_probe \
  --rbac on --cloud azure --cluster jml-saas-aks-westeurope \
  --tag rbac-on-azure \
  --compare-to rbac-off-azure
```

The same `user_id` is sent to `fs_probe` for every request so we measure
*platform/network/RBAC* latency, not feature-cache variance across keys. The
`user_id` is sourced in this order:

1. `--user-id <uuid>` on the CLI (validated against the model before warmup
   — same logic as `discover`; aborts the run if it isn't online)
2. First non-empty line of `keys/online_keys.txt` (trusted, since `discover`
   wrote it)
3. Otherwise: error, telling you to do one of the above

### 3. View the delta later

```bash
python -m rbac_latency_probe compare \
  --base rbac-off-azure --against rbac-on-azure
```

## CLI reference

### `discover` — validate a single user_id

```
python -m rbac_latency_probe discover
    --model <name>           # FS-extracting model from config.yaml
    --user-id <uuid>         # the user_id to validate
    [--threshold 2]          # min non_null_values to count as 'online'
```

Exit codes: `0` = online (and persisted to `online_keys.txt`); non-zero =
not online or probe errored.

### `run` — execute the benchmark

```
python -m rbac_latency_probe run
    --models <a,b,...>                       # comma-separated model names from config.yaml
    --rbac on|off                            # tag only — you toggle the flag manually
    --cloud azure|aws|gcp                    # tag only
    --cluster <name>                         # tag only
    --tag <run-tag>                          # output dir name: results/<tag>/

    [--user-id <uuid>]                       # FS user_id (defaults to first line of online_keys.txt)
    [--num-requests N]                       # default 1000 (config.yaml: defaults.num_requests)
    [--warmup N]                             # default 10
    [--concurrency N]                        # default 10
    [--load concurrent|sequential|both]      # default 'concurrent'
    [--compare-to <prior-tag>]               # render delta table + comparison plot at end
```

#### Notes on each flag

- **`--rbac` / `--cloud` / `--cluster`** are recorded into the output for
  later filtering; the script does not change cluster state or the RBAC flag.
- **`--load concurrent`** (default) sends `--num-requests` requests in parallel,
  `--concurrency` at a time. This is the realistic load shape — multiple
  inflight inferences contend for the model's gunicorn workers, exposing
  queueing.
- **`--load sequential`** sends one request at a time. Useful as a clean
  baseline (no contention) but not representative of production.
- **`--load both`** runs both back-to-back, producing two rows in the table
  per model.
- **`--compare-to <prior-tag>`** prints a delta table at the end of the run
  AND drops a `comparison_vs_<prior-tag>.png` into the run's plots directory.

### `compare` — re-render a delta from prior runs

```
python -m rbac_latency_probe compare
    --base <baseline-tag>
    --against <other-tag>
```

Reads `results/<tag>/summary.json` from each and prints the same table that
`run --compare-to ...` prints. Useful for re-comparing previous runs without
re-benchmarking.

The output is laid out so you don't need to remember which tag is `base` and
which is `against`:

- The headline reads `Δ = <against> - <base>    (positive = <against> is slower)`,
  spelling out the sign convention in plain language.
- Column headers carry the actual tag, e.g. `p50 rbac-off-baseline-v2` /
  `p50 rbac-on-baseline-v2` (truncated with `…` if the tag is too long).
- The Δ cells are **red when positive** (against is slower) and **green when
  negative** (against is faster), so a quick glance tells you the direction.

## Output

Per run, written under `results/<tag>/`:

- `raw.jsonl` — one JSON object per request (`rtt_ms`, `http_status`,
  `compute_ms`, `non_null_values`, `error`, `started_at_ms`, plus the run
  metadata). **Failed requests have `rtt_ms = NaN`** — their wall-clock
  duration is not real service latency, so it's recorded as not-a-number
  rather than letting it pollute aggregates.
- `summary.json` — aggregations per `(model, transport, load_profile)`.
- `plots/` — PNG charts (see below).

The console renders a table grouped by run:

```
n   ok  ok%   p50  p95  p99  mean  max  err  compute  miss%
```

- `n` — attempted requests
- `ok` / `ok%` — successful requests + success rate
- latency stats (`p50`...`max`) are computed **over `ok` requests only**
- `err` — error count
- `compute` — median `compute_ms` reported by the FS-probe model itself
  (should be ~0 — confirms the model code isn't the bottleneck)
- `miss%` — fraction of FS calls returning empty features (should be 0% if
  `online_keys.txt` is fresh / `--user-id` is online)

Rows with `ok% < 99` or `miss% > 5` are highlighted red.

### Plots (`results/<tag>/plots/`)

Auto-generated at the end of every `run`:

- `percentiles.png` — grouped bar chart of P50 / P90 / P95 / P99 per
  `(model, load)`. Quickest at-a-glance view of relative latency.
- `rtt_over_time.png` — line chart, one series per `(model, load)`. X-axis
  is **elapsed time in ms** (each line starts at 0 from its own first
  request) — rather than wall-clock — so request rate and run length are
  directly comparable across runs. Useful for spotting cold-start effects
  and ramp behavior.
- `rtt_histogram.png` — log-y histograms, one subplot per `(model, load)`.
  Reveals **bimodal distributions** that percentiles hide — bimodality
  usually means request queueing, not service latency.
- `error_timeline.png` — only generated if there were any errors. Shows when
  in time each error happened (wall-clock — kept absolute so it can be
  cross-referenced with kubectl/Coralogix logs), annotated with type.
- `comparison_vs_<base-tag>.png` — only generated when `--compare-to` is
  set. Side-by-side P50 / P95 bars for the two runs.
- `comparison_lines_<model>_vs_<base-tag>.png` — only generated when
  `--compare-to` is set, **one PNG per model**. Each chart overlays the
  RTT-over-elapsed-ms lines for that single model from both runs,
  color-coded by run (rbac-on vs rbac-off) and linestyled by load profile
  (solid = concurrent, dashed = sequential). Splitting per model means
  each chart has at most ~2 lines, which is the only way the overlay is
  actually readable. Best visual for spotting whether RBAC adds a constant
  offset, a multiplicative slowdown, or a different tail shape, separately
  per model.

## How to read the results

In order, every time:

1. **Look at `echo_model` first.** If echo's P50 differs significantly between
   the rbac-off and rbac-on runs, the cluster baseline moved between runs
   and any `fs_probe` delta is unreliable until the baseline stabilizes.
2. **Read the histogram, not just P50/P95.** A multimodal histogram for
   `fs_probe` usually means queueing (gunicorn workers saturated), not
   service latency. Reduce `--concurrency` to match the model's worker
   count to isolate per-request cost.
3. **Errors at exactly the timeout value** mean you're capping the tail.
   Either raise `defaults.request_timeout_s` in `config.yaml`, or treat the
   percentiles as a lower bound.
4. **`compute_ms ≈ 0`** confirms the model code is not the bottleneck.
   Latency lives in the platform layer (network, ingress, queueing, RBAC, FS).
5. **A delta smaller than between-run variance is not a signal.** Run
   rbac-off twice back-to-back; if those two agree within ~10 ms on echo,
   then a 50 ms fs_probe delta means something. Otherwise it's noise.

## Configuring more models / a different tenant

Edit `config.yaml`. Two model roles are supported:

- `simple` — uses a constant `payload`. Echo-style models.
- `feature_store` — sends `payload_template` with `{key}` substituted by the
  resolved `user_id`.

```yaml
defaults:
  num_requests: 1000           # per (model, load) cell
  warmup_requests: 10
  concurrency: 10              # only used when --load concurrent / both
  request_timeout_s: 5.0

tenant:
  id: <tenant-id>
  base_url: https://<tenant>.ml.jfrog.io
  token_env: JFROG_TOKEN

models:
  my_simple_model:
    role: simple
    model_id: my_model
    payload:
      columns: [foo]
      index: [0]
      data: [["bar"]]

  my_fs_model:
    role: feature_store
    model_id: another_model
    payload_template:
      columns: [user_id]
      index: [0]
      data: [["{key}"]]
```

## Design notes

- We do not retry failed inferences — retries skew P95. Errors are recorded
  with `rtt_ms=NaN` and excluded from latency aggregates; the table shows
  the count and success rate explicitly.
- We do not toggle the RBAC flag from the script. That keeps the benchmark
  honest: you toggle once via the UI, the run is tagged with that state,
  and `compare` does the math.
- We send the same `user_id` for every `fs_probe` request. The goal is to
  measure platform overhead (network + ingress + RBAC + FS lookup), not to
  produce useful predictions or exercise FS cache misses.
- The `miss%` column is a sanity check: if it's > 0 you're either using a
  user_id whose online entry got evicted, or `discover` was run against a
  different cluster than `run`.
