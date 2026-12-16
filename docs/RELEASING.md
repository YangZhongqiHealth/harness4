# Publishing a release

GitHub Releases is the current installation channel. Python packages belong on
PyPI; GitHub Packages is reserved for future qualified container images. Do not
publish a container until its persistence, health checks and upgrade path work.

## GitHub Release

1. Update the version in `pyproject.toml` (the CLI reads installed metadata), add
   `docs/releases/v<VERSION>.md`, update the changelog and installation instructions.
2. Run CI and review the exact commit to publish. Use an alpha/beta/RC version until
   live qualification supports stronger claims. Never retarget a published tag.
3. Push a version tag such as `v0.6.0a0` pointing to the reviewed commit.
4. The `Release` workflow builds and validates wheel/source metadata, checks docs
   and package contents, checks PyPI metadata with Twine and runs the installed-wheel
   test suite plus demo on Python 3.11/3.12/3.13. Publication waits for all three.
5. The workflow publishes wheel, source archive and `SHA256SUMS` with versioned
   notes. Alpha/beta/RC/dev releases are marked prereleases, not latest stable.
   Verify the public release and install its wheel in a fresh environment.

Only the final publication job has `contents: write`. Checkouts do not retain Git
credentials. Actions are pinned to commits. The workflow never overwrites an
existing release; correct a published defect with a new version. If publication
fails after creating a partial release, inspect it before taking recovery action.

## PyPI: one-time owner setup

No upload API token is needed. The project owner must sign in to PyPI and register
an existing or pending Trusted Publisher at
[PyPI publishing settings](https://pypi.org/manage/account/publishing/):

| Field | Value |
|---|---|
| PyPI project | `harness4` |
| GitHub owner | `YangZhongqiHealth` |
| Repository | `harness4` |
| Workflow filename | `publish-pypi.yml` |
| Environment | `pypi` |

The package name must be available or owned by you; a pending publisher does not
reserve a name. Configure the GitHub `pypi` environment to allow only `main`, with
required reviewers where your account/plan supports them. Keep PyPI account recovery
and two-factor authentication under the owner's control. Never send credentials
through issues, chat, repository files or workflow inputs.

## Publish an existing tested release to PyPI

After the binding is configured, open Actions → **Publish to PyPI** → **Run workflow**.
Select `main`, then enter the exact existing release tag. The workflow downloads
published release assets, verifies their checksums, checks metadata and sends the
same distributions to PyPI using short-lived OIDC credentials and attestations.
Only the isolated publish job receives `id-token: write`; it does not check out or
execute repository code. Already published versions are never overwritten.

This is deliberately a separate explicit dispatch: a Release created with the
workflow's `GITHUB_TOKEN` does not trigger another `release`-event workflow. Once
published, verify PyPI's version and attestations, install from PyPI in a clean
environment, then switch README installation examples to `uv tool install` or
`pipx install` with an explicit prerelease version. Do not advertise an unpublished
PyPI command as working.

Official references: [Python publishing guide](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/),
[GitHub Packages formats](https://docs.github.com/en/packages/learn-github-packages/introduction-to-github-packages).
