# Contributing to Struct Collector

Start with a small, reproducible example of the problem. Use synthetic data and a local
environment. You can contribute without a hosted Struct account: the end-to-end tests
run against a local ingest stand-in.

## Make a change

1. Read [README.md](README.md), the relevant configs in `config/`, and the tests in
   `tests/`. Compare the current behavior with what users should be able to do. For a
   new default, removed preset, or change in shipped permissions or telemetry, discuss
   the trade-off with a maintainer before building it.
2. Keep the change focused. Add a regression test for a bug and check the failure path
   as well as the successful one. Update affected documentation, examples, and config
   header comments in the same pull request.
3. Keep the upstream OpenTelemetry Collector version in lockstep across all three
   places that name it: `FROM` (tag and `sha256` digest) in `Dockerfile`,
   `UPSTREAM_VERSION` and its AMD64/ARM64 SHA-256 checksums in `install/install.sh`,
   and `version` / `appVersion` in `chart/struct-otel-collector/Chart.yaml`.
4. Run the checks that exercise the change. The [CI workflow](.github/workflows/ci.yml)
   lists the repository checks.

From the repository root, using Python 3.10+, [uv](https://docs.astral.sh/uv/), and
Docker with the Buildx plugin (`docker buildx version` must succeed):

```sh
uv run --group dev python -m pytest -q tests/test_release.py
uv run python tests/test_install.py
uv run python tests/test_configs.py
uv run python tests/test_chart.py
uv run python tests/test_end_to_end.py
```

For installer or preset behavior changes, also run `tests/manual_install_live.py` or
`tests/manual_presets_live.py` and include sanitized results in the PR.

## Before you push

Check that your commit email and co-author credits are suitable for publication.
You can use the noreply address in [GitHub email settings](https://github.com/settings/emails).
Keep private ticket references out of branches, commits, and PRs. Link to the PR from
your tracker. Check logs, screenshots, and file metadata for ingest keys, credentials,
or personal details.

## Ask for review

Open a draft while work is in progress. When ready, mark the PR ready for review and
request a maintainer. Describe what changed, why, how to reproduce it, what you
expected, what you saw, and any limits. Link the exact CI step if it already
demonstrates the case. For changes without runtime impact, a brief explanation and the
checks you ran are enough.

Reply in the relevant thread with the fix, evidence, or reason you disagree. For a
change in product intent or significant architecture, a maintainer with Maintain or
Admin access must explicitly confirm the specific choice. Independent code review is
still required.

A human maintainer listed in [CODEOWNERS](.github/CODEOWNERS) decides when to merge.
See [PR_REVIEW_POLICY.md](.github/PR_REVIEW_POLICY.md) for how automated review and
approvals work in this repository.
