# Successful-run evidence — December 6, 2026

[Release and separate downloads](https://github.com/ndhaliwal59/portLab/releases/tag/benchmark-evidence-2026-12-06)

| Library | Version | Primary mix speedup | 95% CI | Total cases |
|---|---|---:|---:|---:|
| Construct | 2.10.70 | 28.36× | 27.620–29.366× | 2 |
| PyPNG | 0.20220715.0 | 6.44× | 6.378–6.491× | 16 |
| Netaddr | 1.3.0 | 1.50× | 1.465–1.529× | 12 |

All cases retain 405 paired process samples. Primary-mix speedups are ratios of
summed workload medians; confidence intervals use paired bootstrap resampling.
Total case counts include configured targeted and regression/fallback cases.
See each report for the exact workload IDs, timings and acceptance evidence.

- [Construct full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-construct-accepted-2026-12-04.tar.gz) — 90.33 MB; 19 retained witness receipts.
- [PyPNG full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-pypng-accepted-2026-12-04.tar.gz) — 53.74 MB; 38 retained witness receipts.
- [Netaddr full evidence](https://github.com/ndhaliwal59/portLab/releases/download/benchmark-evidence-2026-12-06/portlab-netaddr-accepted-2026-12-06.tar.gz) — 92.18 MB; 176 retained witness receipts.

## Verify and inspect

Download an archive and `SHA256SUMS` from the release, then run:

```bash
shasum -a256 -c SHA256SUMS
```

On Linux, `sha256sum -c SHA256SUMS` provides the same verification. To verify one
archive without downloading the others, select its line from `SHA256SUMS`.
Each extracted archive also contains its own manifest/checksums and instructions.
Construct and PyPNG have separate archives; the original local combined archive
was preserved unchanged.

The payloads include full redacted model/tool transcripts and VM activity,
reports, all produced witness receipts, final paired samples, exact harness
source, configuration/provenance and source/build artifacts. Netaddr retains 176
receipts across its lineage, including 92 matching receipts for its final wheel.
Construct retains 19 receipts; PyPNG retains 38, including earlier rejected-wheel
findings preserved as evidence.

## Interpretation and limitations

Results apply to frozen benchmark workloads, not every use of each library.
Independent review is a separate model session. Some fixes were manual.
The archives record the exact source used in each run; this evidence release's
tag also includes these small result summaries and download links.

The earlier Netaddr 8.68× candidate is excluded because its warmed IANA cache
returned stale data after public updates. The accepted 1.50× implementation reads
live tables. An older historical Construct run lacks its complete logs; this
release uses the newer successful Construct run with complete recovered logs.

Postgres archival failed for the successful Netaddr run because storage was full;
the full verified local evidence is included in its release archive. Its original
VM was deleted after pickup. Known harness follow-ups are recorded in that bundle.

`summary.json` contains exact values, confidence intervals, job IDs, wheel hashes,
archive lengths, archive hashes and download URLs. `SHA256SUMS` hashes all three
archives. The release also includes a copy of this machine-readable summary.
