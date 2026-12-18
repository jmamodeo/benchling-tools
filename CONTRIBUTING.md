# Contributing

Thanks for helping improve benchling-tools. This project is unofficial and not affiliated with Benchling, Inc.

## Development setup

```console
git clone https://github.com/jmamodeo/benchling-tools.git
cd benchling-tools
uv sync --extra dev
```

## Tests and linting

```console
uv run pytest --cov      # offline; no credentials needed; reports coverage
uv run ruff format .     # formatting is enforced in CI (ruff format --check)
uv run ruff check .      # must pass; use --fix for mechanical fixes
uv run mypy              # must pass; strict-ish config in pyproject.toml
```

Add or update tests for behavior you change. Keep them offline and credential-free. Exercise the MCP tools, client, services and planner against the stateful fake API in `tests/fake_benchling.py`. When a tool changes, update its schema, examples and discovery tests. Use one tenant per server and isolate local plan state between tests.

CI enforces a 96% coverage floor with branch coverage enabled, builds the sdist and wheel, runs `twine check`, and checks the installed stdio server without credentials (handshake, tool discovery, diagnostics and skill resource). It validates `SKILL.md` with `agentskills validate`.

## OpenAPI drift check

`contracts/openapi-manifest.json` records the SHA-256 of each vendored public spec, the URL that file came from, and the `routes_used` paths this toolkit calls.

`.github/workflows/openapi-drift.yml` runs every Monday at 12:00 UTC and when someone starts it with `workflow_dispatch`. The job downloads the public V3 spec from the V3 contract URL in the manifest and compares the SHA-256. The public spec needs no tenant and no credentials. The scheduled check covers the `benchling-v3` contract. The V2 snapshot stays in the manifest for offline request validation.

When the hash differs, the job fails. The log names each `routes_used` path whose operation or referenced definition changed. When the public file differs only outside those paths, the log says so and still fails.

Run the same check locally. Omit `--spec-file` to download the public spec:

```console
uv run python scripts/check_openapi_drift.py
uv run python scripts/check_openapi_drift.py --spec-file path/to/openapi.yaml
```

Unit tests for the script use fixture specs and do not download anything.

## Offline demo

Run the [MCP transcript](docs/demo.md) with synthetic fixtures. No live tenant or app is needed.

```console
uv run python scripts/demo.py
```

## Issues

Use the bug or feature form. Include the package version, MCP tool, what you tried, expected and actual behaviour, and a proposed solution with a supporting Benchling documentation link and quotation.

## Pull requests

- Branch from `main` and keep each PR focused.
- Describe what changed and why; link related issues.
- Update the README, docs, and `CHANGELOG.md` (under "Unreleased") when behavior changes.
- CI (ruff format and lint, mypy, pytest with coverage on Python 3.11–3.13, `agentskills validate` for `SKILL.md`, and the package build) must pass.
- Preserve the safety model: preview before apply, tenant and stale checks, single-use journals and no automatic write retries.

## Merging

I squash-merge focused pull requests from feature branches once CI passes.

## Releasing

I handle releases from `main`. In a release pull request I set the same version in `src/benchling_tools/__init__.py`, `CITATION.cff` and `SKILL.md`, and move the `CHANGELOG.md` entries under that version. After merging, I publish a GitHub release tagged `v` plus the version. The `Publish to PyPI` workflow builds the package and uploads it with PyPI trusted publishing (GitHub environment `pypi`); no token is stored in the repository.

## No secrets or real tenant data

Never include tokens, client secrets, real tenant URLs, real entry or record IDs, or sample data from a real lab in issues, pull requests, tests, or fixtures. Use placeholders such as `https://your-tenant-dev.benchling.com/` and `EXP-0001`.

## Licensing

Contributions are licensed under the project's [Apache License 2.0](LICENSE): inbound equals outbound, so by submitting a contribution you license it to the project and its users under the same terms (see section 5 of the license). No DCO sign-off or CLA is required.

## Conduct

Participation is governed by the [Code of Conduct](CODE_OF_CONDUCT.md).
