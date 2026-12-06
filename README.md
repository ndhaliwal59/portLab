# PortLab

An experimental single-worker harness for accelerating Python library hotspots
with Rust while checking compatibility against the original library.

## Successful benchmark runs

| Library | Version | Primary mix speedup | 95% CI | Total cases |
|---|---|---:|---:|---:|
| Construct | 2.10.70 | 28.36× | 27.620–29.366× | 2 |
| PyPNG | 0.20220715.0 | 6.44× | 6.378–6.491× | 16 |
| Netaddr | 1.3.0 | 1.50× | 1.465–1.529× | 12 |

Each case has 405 paired process samples. Speedups describe the frozen primary
workload mixes. They are not universal library or application speedups.
Accepted wheels passed upstream correctness tests, native-routing checks and
independent model review before final measurement.

[Download the successful-run release](https://github.com/ndhaliwal59/portLab/releases/tag/benchmark-evidence-2026-12-06) for separate Construct, PyPNG and
Netaddr evidence archives. Each includes full logs, reports, witness receipts,
paired samples, and source/build evidence. Exact harness-source bundles are
included because the runs used different revisions and workspace changes.

- [Construct full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-construct-accepted-2026-12-04.tar.gz) — 90.33 MB; 19 retained witness receipts.
- [PyPNG full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-pypng-accepted-2026-12-04.tar.gz) — 53.74 MB; 38 retained witness receipts.
- [Netaddr full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-netaddr-accepted-2026-12-06.tar.gz) — 92.18 MB; 176 retained witness receipts.

Small versioned results and checksums: [results/2026-12-06](results/2026-12-06/README.md).
Large evidence archives are attached to the release. Download access follows the
repository's visibility and permissions.

## Workflow

```bash
.venv/bin/python -m harness.cli init LIBRARY
```

PortLab pins the release, chooses a test profile, starts one DigitalOcean VM,
profiles public workloads, and freezes their inputs. One worker ports operations
sequentially using restricted named tools. The controller owns checkpoints,
verification, review, paired measurement and acceptance. Successful changes use a
squash merge while preserving checkpoint history.

Once the VM controller is active, stopping the laptop command leaves the job
running. The controller packages evidence, waits up to two minutes for pickup,
attempts Postgres archival when configured, and deletes the VM. Recovery
snapshots can preserve paid implementation work after supported failures.

## Project status

PortLab is experimental. Netaddr required manual diagnosis and targeted repairs.
The corrected successful result is 1.50×; the older 8.68× cached candidate failed a
public IANA mutation regression and is excluded from the result summary.
Remaining work includes cooperative benchmark cancellation, clearer long-run
progress, more resilient archive pickup and Postgres storage capacity.
