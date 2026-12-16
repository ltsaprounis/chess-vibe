# chess-vibe

A development suite for building and testing chess engines — play games, run SPRT tests, and track progress. 

This project aims to have components that are either 100% AI generated or 100% human generated. The workfolow is heavily inspired by [marcgs/SplitVibe](https://github.com/marcgs/SplitVibe)

## Stack

| Component | Tech |
|---|---|
| Backend | Python 3.13+, FastAPI |
| SPRT Runner | Python 3.13+, asyncio + multiprocessing |
| Shared lib | Python 3.13+, python-chess |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS |
| Lab CLI | Python 3.13+, typer ([lab/README.md](lab/README.md)) |
| Agent hooks | Python 3.9+, standard library only |

## Running Tests

### Unit Tests

Unit tests run quickly and do not require any engine builds:

```bash
make test          # Run unit tests for all components
```

### Integration Tests

Integration tests require a built `random-engine` venv. To set up:

```bash
make setup         # Builds all components, and every engine in engines.json
```

`lab`'s integration tests run git in throwaway repositories and drive the real
SPRT runner through `sprt-runner/.venv`, which `make setup` builds.

`engines/lab-engine`'s integration tests check move generation against the
published perft counts up to 200 million nodes, and take about a minute on an
M4 Max (longer on slower machines).

Then run integration tests:

```bash
make test-integration   # Run integration tests only
make test-all           # Run both unit and integration tests
```

If the `random-engine` venv is not built, integration tests will skip automatically with a clear message.

### CI Behaviour

- **Pull requests**: CI runs unit tests only (`make test`).
- **Pushes to `main`**: CI runs both unit tests and integration tests.

## License

Licensed under [GPL-3.0-or-later](LICENSE), because the project builds on
[python-chess](https://github.com/niklasf/python-chess) and
[Stockfish](https://github.com/official-stockfish/Stockfish), both GPL-3.

The exception is the opening book in `books/`, which is CC0 1.0, as
[books/README.md](books/README.md) records.
