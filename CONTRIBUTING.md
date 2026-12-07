# Contributing

Thanks for your interest. This repository documents a measured deployment, so contributions are most useful when they come with measurements.

## Development setup

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python3 -m pytest -q
```

The serving code and harnesses use only the Python standard library (Python 3.11 or newer). Tests do not need a GPU, a model or a running server.

## Reporting results

If you run the benchmarks on other hardware, please open an issue with:

- the Mac model, chip, memory and macOS version;
- the Splash commit and the full set of engine flags;
- the command you ran and the raw output file (for example from `bench/concurrency/four_agent_load.py`).

Please label numbers as **measured** or **projection**, as the docs here do.

## Pull requests

- Keep changes focused, and add or update tests for code changes.
- Do not commit API keys, hostnames, IP addresses, personal paths or model weights.
- Do not add benchmark task content (problem statements, hidden tests or reference solutions).
- Changes to Splash itself belong upstream at <https://github.com/incoai/splash>.
