# SQLParse pilot result

The pilot preserves SQLParse's behavior on the selected prepass and passes the
upstream test suite, but the measured whole-parser gains are too small to
justify porting the library based on this slice alone.

The prototype implements only the ASCII path of `find_delimited_spans` in
Rust. Unicode SQL falls back to the original Python function. Tests compare
opener and closer structures with the original implementation, including
deterministic randomized ASCII strings and non-ASCII fallback cases. The
unchanged upstream suite reports 506 passed, 2 expected failures, and 1
unexpected pass (the same existing XPASS as the reference suite). Including
the two pilot differential tests, the candidate run reports 508 passed, 2
expected failures, and 1 unexpected pass.

The library contains 4,363 Python source lines and 3,698 test lines in this
release. That puts source plus tests at 8,061 lines, within the previously
requested 5k–10k range, although library source alone is a little under 5k.

## Measurements

Warm, release-built, same-machine medians; import and extension build excluded.
The function-only 256 KB workloads use 9 repeats of 5 calls. End-to-end
microbenchmarks use the same schedule; the larger parse workloads use 7 single
calls. Raw samples are in the adjacent JSON files.

| Workload | Python | Rust candidate | Speedup |
| --- | ---: | ---: | ---: |
| 256 KB plain span scan | 0.281 ms | 0.277 ms | 1.01× |
| 252 KB comment-dense span scan | 6.654 ms | 6.525 ms | 1.02× |
| 157.5 KB dollar-quote-dense span scan | 12.00 ms | 2.778 ms | 4.32× |
| 270 KB ordinary tokenization | 877.9 ms | 858.0 ms | 1.02× |
| 100 complex statements, full parse | 235.7 ms | 233.5 ms | 1.01× |
| 100 dollar-quoted statements, full parse | 16.78 ms | 15.84 ms | 1.06× |
| 1,000 ordinary statements, full parse | 679.1 ms | 668.5 ms | 1.02× |
| 1,000 dollar-quoted statements, full parse | 161.6 ms | 156.6 ms | 1.03× |
| 1,000 comment statements, full parse | 267.7 ms | 259.9 ms | 1.03× |

Bootstrap intervals from 20,000 independent resamples of the nine
function/tokenization/short-parse samples place the dollar-heavy helper at
4.13×–4.52×. Ordinary and complex parsing remain near parity. The Rust prepass
moves only a small portion of complete parsing, which explains the limited
end-to-end result. The larger parsing measurements are medians of seven runs;
they show small changes but are not enough repetitions to claim a reliable
sub-5% gain.

## Broader lexer probe

I also tried moving the outer lexer cursor into a lazy Rust iterator while
calling SQLParse's existing Python regex matchers from Rust. The first draft
passed the upstream suite, but took 28.09 seconds where the reference suite
took roughly 3–4 seconds. After removing repeated Python dictionary and type
checks, the 270 KB tokenization benchmark still had not completed after more
than two minutes, so I stopped it and removed that implementation. This
approach adds costly Python/Rust crossings for regex matching and is not a
viable port boundary. The checked-in candidate remains the narrower,
verified span-prepass prototype.

## Recommendation and limits

Keep SQLParse as a possible future candidate, but do not start a broad port from
this evidence. A useful next pilot needs a native scanner that avoids repeated
Python regex calls, followed by compatibility and performance tests over the
whole upstream suite. This manual prototype does not establish M4 worker
reliability: the existing harness is netaddr-specific, and no live DeepSeek
call was made.
