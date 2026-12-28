# EOB CLI Performance Measurements

Measured on Windows (Python 3.14.5, CPU-only PyTorch fallback, local SQLite storage) using the installed editable package.

## Cold-Start Latency (`eob --help`, `eob case list`)

Heavy ML and blockchain dependencies (`torch`, `transformers`, `librosa`, `web3`, `neo4j`) are imported inside command handlers rather than at CLI startup.

| Command | Wall Time (ms) | Notes |
| --- | ---: | --- |
| `python -m eob.cli --help` | 266.8 | Subprocess cold start including Python interpreter startup |
| `python -m eob.cli --db <tmp> --json case list` | 256.1 | Cold start + SQLite query against empty local DB |

## 60-Second WAV Audio Screening (`eob.core.audio.analyze`)

Measured on a 60-second mono 16 kHz PCM WAV (1,920,044 bytes, 60 sliding 2-second windows with 50% overlap) in heuristic spectral mode (`offline=True`, CPU):

| Metric | Observed Value | Method |
| --- | --- | --- |
| Wall-clock duration | 4.048 s (5.015 s warm-first run) | `time.perf_counter()` around `analyze()` |
| Peak process working set (RSS) | 483.92 MB | Windows `K32GetProcessMemoryInfo` `PeakWorkingSetSize` |
| Provenance mode | `heuristic` | No external HuggingFace/ECAPA checkpoint loaded |
| Windows evaluated | 60 | MFCC + mel spectrogram + spectral flatness per window |

## Reproduction

Run the timing probe inside the project virtual environment:

```powershell
.\.venv\Scripts\eob.exe doctor --json
```