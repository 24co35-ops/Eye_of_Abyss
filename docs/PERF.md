# EOB CLI Performance Measurements

Measured on Windows (Python 3.14.5, CPU-only PyTorch fallback, local SQLite storage) after commit `2674a24`.

## Cold-Start Latency (`eob --help`, `eob case list`)

Heavy ML and blockchain dependencies (`torch`, `transformers`, `librosa`, `web3`, `neo4j`) load inside command handlers rather than at CLI startup.

| Command | Wall Time (ms) | Notes |
| --- | ---: | --- |
| `python -m eob.cli --help` | 266.8 | Subprocess cold start including Python interpreter startup |
| `python -m eob.cli --db <tmp> --json case list` | 256.1 | Cold start + SQLite query against empty local DB |

## 60-Second WAV Audio Screening (`eob.core.audio.analyze`)

Measured on a 60-second mono 16 kHz PCM WAV (1,920,044 bytes, 60 sliding 2-second windows with 50% overlap) in heuristic spectral mode (`offline=True`, CPU):

| Metric | Observed Value | Method |
| --- | --- | --- |
| Wall-clock duration | 4.048 s (5.015 s first warm import) | `time.perf_counter()` around `analyze()` |
| Peak process working set (RSS) | 483.92 MB | Windows `K32GetProcessMemoryInfo` `PeakWorkingSetSize` |
| Provenance mode | `heuristic` | No signed external HuggingFace or ECAPA checkpoint loaded |
| Windows evaluated | 60 | MFCC, mel spectrogram, and spectral flatness per window |

## Test and Coverage Baseline (Commit `2674a24`)

- Full test suite (`pytest --cov=eob --cov=shared --cov-report=term-missing -q`): **161 passed** in `97.51 s`, `74%` statement coverage across `eob` and `shared` (`2,421` statements, `632` missed).
