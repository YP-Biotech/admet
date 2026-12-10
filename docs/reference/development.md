# Development

## Setup

```bash
make setup     # uv sync --all-extras
make dev       # run admet control (admet serve --gui control)
```

## Make targets

| Target | Does |
|---|---|
| `make setup` | Install every extra |
| `make dev` | Run `admet control` |
| `make build` | Build the wheel and sdist |
| `make test` | Core and control tests |
| `make test-integration` | Simulated end-to-end runs, protocols and the desktop backend |
| `make test-analyze` | Analysis engines and the analyze app |
| `make test-all` | All of the above |
| `make lint` / `make fmt` | Ruff check / format |
| `make docs-dev` | Serve this documentation locally |
| `make docs-build` | Build the documentation site |
| `make clean` | Remove build and cache folders |

Tests use the Fluigent simulator and mocked cameras; no physical device is
needed. Simulation does not validate wiring, liquid calibration or Windows
drivers — check those on the instrument PC.

## Layout

```text
src/admet/
  app.py          # the admet command: serve, control, analyze, exec, install-sdk
  agent.py        # the kernel behind admet serve: jobs, console, HTTP, the analysis
  kernel/         # the command registry, the one-shot client, the word lists and ids, the jobs index
  core/           # the home and its admet.db, runs, sessions, the service, plans
  engines/        # acquisition (Fluigent, camera), OpenCV, Cellpose
  workflows/      # protocol format, calculations, analysis runner
  ui/             # control (Qt) and analyze (NiceGUI)
templates/        # bundled protocols
tests/
docs/             # this site (VitePress)
```

## Notices

The ids of runs and sessions are drawn from the Electronic Frontier Foundation's
short word lists, shipped in `src/admet/kernel/` as `eff_short_wordlist_1.txt`
(runs) and `eff_short_wordlist_2_0.txt` (sessions), their dice numbers kept as
downloaded. They are © 2016 Electronic Frontier Foundation, published at
<https://www.eff.org/dice> under the [Creative Commons Attribution 3.0
license](https://creativecommons.org/licenses/by/3.0/).

## Adding a calculation

Register it in `CALCULATIONS` in `workflows/calculations.py` with a label,
version, `calculate` function and the run files it reads, add its schema to
`workflows/calculation_schema.py`, and give it a view in `result_view`. Protocols
then declare it in their `calculations` list.

## Documentation

The site is built with [VitePress](https://vitepress.dev) and [Bun](https://bun.sh):

```bash
cd docs
bun install
bun run dev        # http://localhost:5173
```
