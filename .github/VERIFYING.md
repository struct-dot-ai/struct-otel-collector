# Showing that a change works

Use a local candidate build and synthetic data. You can contribute without a hosted
Struct account: `tests/test_end_to_end.py` runs against a local ingest stand-in.
In the PR or a linked comment, explain how someone else can repeat the check.
Identify the commit or package digest, relevant environment, commands and inputs.
Compare the expected result with what you observed. Include a failure case or boundary
when relevant and say what remains unverified.

An existing CI run can supply this evidence. Link the exact step and point to the assertion
or output demonstrating the behavior. For a change to docs, tests, comments or formatting
alone, explain why runtime proof is unnecessary and say what you checked.

For the optional review trial, put the full commit SHA or successful Actions step
link and the observed result on one line, with the result last. For example,
replace the placeholder in `<full-head-sha> Installer exited 1 on mismatched SHA-256.`
with the tested commit and report your own measurement. Put earlier measurements and
planned checks on separate lines. A review submitted on that commit can supply
the revision through GitHub's review metadata.

For a deadline or resource bound, use the same subject in the expectation and the result.
Use seconds, milliseconds or bytes and write one unqualified measurement per line.
The reviewer leaves ambiguous comparisons open for a maintainer.

## Pick the shortest useful example

| Change | What to show |
| --- | --- |
| Base config or preset (`config/`) | Validate with the built collector image (`tests/test_configs.py`) and show telemetry arriving at the local stand-in (`tests/test_end_to_end.py`) or against a real service (`tests/manual_presets_live.py`). Exercise failure or boundary cases (e.g. missing required settings, oversized batches, unreachable ingest). |
| Helm chart (`chart/struct-otel-collector/`) | Lint and render the chart (`tests/test_chart.py`), validate the rendered DaemonSet and Deployment configs on the built image, and show any RBAC, mount, or environment edge cases. |
| Linux installer (`install/install.sh`, `scripts/build-installer.py`) | Run `tests/test_install.py` and, for behavioral changes, run `tests/manual_install_live.py` (real download, checksum verification, systemd unit start, uninstall) with sanitized output. |
| Dockerfile or release tooling (`Dockerfile`, `scripts/release.py`, `scripts/publish.sh`) | Run `tests/test_release.py`, build the candidate image, verify `check-contents` and version/digest lockstep across `Dockerfile`, `install/install.sh`, and `Chart.yaml`. |
| CI or review workflow (`.github/workflows/`, `.github/reviewer/`) | Run the reviewer unit tests and `mapper.py check`, validate workflows with `actionlint`, and link a CI run exercising the changed step. |
| Documentation (`README.md`, `.github/*.md`) | Check links and commands against the head revision and state why runtime proof is unnecessary. |

## Repository checks

CI ([`.github/workflows/ci.yml`](workflows/ci.yml), required check `test`) runs on
every pull request, merge queue entry (`merge_group`), and push to `main`:

```sh
uv run --group dev python -m pytest -q tests/test_release.py
python3 -I .github/reviewer/mapper.py check --root .
python3 -B -m unittest discover -s .github/reviewer
uv run python tests/test_install.py
uv run python tests/test_configs.py
uv run python tests/test_chart.py
uv run python tests/test_end_to_end.py
```

Manual live suites for installer and preset behavior changes:

- `tests/manual_install_live.py` — exercises the real Linux installer under systemd in a container.
- `tests/manual_presets_live.py` — runs presets against real backing services in containers.

## Share safe evidence

Use invented values. Remove ingest keys, headers, credentials, real traces, account
identifiers, customer data, internal hostnames and private links. Inspect logs and
screenshots before posting. Keep sensitive reports out of public threads.

If a dependency is unavailable, run the closest local simulation and say exactly what was
simulated. For hosted-only compatibility, ask a maintainer to run a separate private check.
Share only a sanitized result tied to the commit or package digest.

If a reviewer identifies a gap, reply in the thread with the missing scenario, result and
revision. Explain which earlier evidence still applies. The [review guide](REVIEW.md)
describes how to request another pass and resolve disagreements.
