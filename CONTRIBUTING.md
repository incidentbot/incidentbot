# How to contribute

## Development setup

Use Python 3.13 or newer and [Poetry](https://python-poetry.org/) to install dependencies:

```sh
poetry install --all-extras
```

## Validation

Run Ruff and the test suite before requesting review:

```sh
make lint
make tests
```

Most tests use in-memory SQLite and a fake Slack, so they need no services or credentials. Tests marked `postgres` cover migrations and simultaneous changes, and need a real database. They are skipped when none is reachable, and CI always runs them. To run them locally:

```sh
docker run --rm -d --name incidentbot-test-db -e POSTGRES_PASSWORD=pytest -p 5432:5432 postgres:17
make tests
```

Set `POSTGRES_PORT` and the other `POSTGRES_*` variables to use a different database. Each test makes its own schema and drops it afterwards.

`tests/flows/golden` holds a recording of every Slack call for common actions. If you change what people see in Slack on purpose, run `UPDATE_GOLDEN=1 poetry run pytest tests/test_slack_flows.py` and include the difference in your PR.

Use four spaces for indentation. `make format` runs Ruff's formatter; review its diff and keep unrelated formatting out of the PR.

Pull requests run lint, tests and an image build. For changes to the Dockerfile or dependency installation, also validate a local image build:

```sh
docker build --target app --build-arg APP_VERSION=dev -t incidentbot:dev .
```

## Submitting changes

Open a pull request and fill out its template. Link the related issue and describe the resulting behavior, relevant validation, and any configuration changes. Update documentation beside the feature it describes; keep unrelated cleanup separate.

Feature and bugfix branches do not need release naming. Releases use semantic version tags such as `v3.1.0`; coordinate release tags with the maintainers rather than bumping versions in each fix.
