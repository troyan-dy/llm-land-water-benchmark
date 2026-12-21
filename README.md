# LLM Land or Water Benchmark

[![CI](https://github.com/troyan-dy/llm-land-water-benchmark/actions/workflows/ci.yml/badge.svg)](https://github.com/troyan-dy/llm-land-water-benchmark/actions/workflows/ci.yml)

Can a language model reconstruct a world map from coordinates alone? This benchmark reproduces the land-or-water experiment by Celeste. Each request contains one latitude–longitude pair. The model replies with `Land` or `Water`. The benchmark plots the answers and compares them against Natural Earth. [Original experiment](https://x.com/celestepoasts/status/2103232383139057950)

## Full run results

`gpt-6.2-sol` at medium reasoning effort classified 16,200 points through a ChatGPT subscription. Web search, Codex memory, and skill discovery were disabled. [Answer CSV](artifacts/sol-6.2-medium-clean/answers.csv) · [HTML report](artifacts/sol-6.2-medium-clean/index.html)

| Reference class | Correct | Total | Accuracy |
| --- | ---: | ---: | ---: |
| Land | 5,244 | 5,378 | 97.51% |
| Water | 10,722 | 10,822 | 99.08% |
| All points | 15,966 | 16,200 | **98.56%** |

There were 234 disagreements with the reference and no format errors. Median response time through Codex was 10.8 seconds with 16 workers. The run resumed from SQLite after two interruptions.

![Reference map, model predictions, and disagreements for GPT-6.2 Sol at medium reasoning effort](screenshots/sol-6.2-medium-clean.png)

[Prediction and disagreement maps at full size](screenshots/sol-6.2-medium-maps.png)

An earlier run had Codex memory and the skill catalog enabled. Its results are available separately. [Earlier screenshot](screenshots/sol-6.2-medium.png) · [Earlier answer CSV](artifacts/sol-6.2-medium/answers.csv)

[Sol and Astra comparison on a 10° grid](screenshots/demo-comparison.png)

## Getting started

Use Python 3.10+ and a recent Codex CLI on your `PATH`. The benchmark downloads two Natural Earth layers to `.cache/` the first time it builds a grid. It uses the Python standard library.

```sh
codex login status
python bench.py models
python bench.py run
```

If you need to sign in, run `codex login` and choose ChatGPT. The benchmark checks the account type before sending requests through the local Codex App Server. Requests count against your Codex usage limit. [Codex App Server authentication](https://learn.chatgpt.com/docs/app-server#authentication)

The default run tests 12 points from a 30° grid on the recommended model and writes to `results/smoke`. Repeat `--model` to compare models on the same sample. Add `:low`, `:high`, or another reasoning effort listed by `python bench.py models`.

```sh
python bench.py run --model gpt-6.2-sol:low --model gpt-6.2-astra:low --step 10 --limit 12 --out results/demo
```

Each request starts a fresh, temporary chat and sends the classification prompt and coordinates. The benchmark disables web search, Codex memory, skill discovery and search, shell access, plugins, and configured MCP servers. It stops if Codex loads an instruction file, calls a tool, or switches models. App Server still supplies its built-in context. In one control request, disabling memory and skills reduced the input from 18,396 to 8,994 tokens. Both settings produced the same answer.

## Full grid and reference data

The full grid contains 90 × 180 points at the centers of 2° × 2° cells. Latitudes range from −89° to 89° and longitudes from −179° to 179°. The grid is evenly spaced in degrees, so cells cover less area near the poles. [Reference CSV](data/land-water-2deg.csv)

To regenerate the reference, run `python bench.py reference data/land-water-2deg.csv`. The benchmark assigns `Land` to points inside a land polygon and outside lake and reservoir polygons. All other points are `Water`. The reference uses the public-domain Natural Earth 1:110m layers, version 5.1.2. Coastlines and small bodies of water depend on the reference scale. [Natural Earth data](https://www.naturalearthdata.com/downloads/110m-physical-vectors/) · [Terms of use](https://www.naturalearthdata.com/about/terms-of-use/)

```sh
python bench.py run --model gpt-6.2-sol:medium --step 2 --full --out results/sol-6.2-medium-clean --workers 16 --wait-for-quota
```

Each model and reasoning effort combination sends one request per point. Use `--full` for the whole grid. To extend a sample, raise `--limit` in the same output directory and keep `--step` and `--seed` unchanged.

The benchmark saves each answer to `run.sqlite3`. It retries after a Codex timeout up to three times, starting with the missing points. Rerunning the same command also resumes the run. Use a new `--out` for an independent run. Requests are sequential by default. With `--workers`, each concurrent request still uses a separate chat under the same subscription. With `--wait-for-quota`, the run resumes after a quota reset if Codex reports the reset time.

## Output files

- `index.html` shows the reference map, prediction and disagreement maps, accuracy by class, coverage, and median response time. Open it in a browser.
- `answers.csv` contains the coordinates, reference label, prediction, response time, and CLI version. An empty `predicted` field indicates a format error.
- `run.sqlite3` also stores the raw model responses.

The benchmark builds the maps when the run ends. To rebuild the report from saved data without calling the model, run `python bench.py report results/demo`. Use `--dest` to snapshot a running benchmark to a separate directory. Compare accuracy at the same coverage.

## Testing

Run the unit test suite (requires only the Python standard library, no Codex login or network access):

```sh
python -m unittest discover -v
```
