# Connect GitHub once, then run reviews

You need three pieces of information: the repository and an open PR to review,
a model name/API endpoint, and a credential source. Start with a GitHub CLI login
for a first review; use a GitHub App for an automated deployment. The offline
`h4 demo` needs none of these.

## First review using an existing GitHub login

Install the pinned release using the README. Install GitHub CLI separately and
sign in to github.com. The explicit `--use-gh` option reuses its credentials without
asking you to copy a token into another environment variable. It follows gh's
credential resolution, including any GH_TOKEN/GITHUB_TOKEN environment override.

```sh
gh auth login --hostname github.com
mkdir -p "$HOME/.config/harness4"
h4 connect-github --use-gh --repository OWNER/REPO --pr 42 \
  --output "$HOME/.config/harness4/policy.json"
```

Replace `OWNER/REPO` and `42` with your repository and an open, nondraft PR from
that same repository. CI must already have created App-backed check runs. Setup
reads the pinned PR head, discovers exact check names/App IDs, verifies the PR did
not change and creates an observation-only policy. It never invents check IDs or
overwrites an existing policy. Review the discovered checks: optional/experimental
checks may need operator adjustment. Legacy commit statuses are not supported.

Set `H4_MODEL_KEY` through your environment/secret manager if your model endpoint
requires authentication. Use the exact model name supported by that endpoint.

```sh
h4 preflight --use-gh --policy "$HOME/.config/harness4/policy.json" \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1 --check-github --pr 42
h4 ship-github --use-gh --policy "$HOME/.config/harness4/policy.json" --pr 42 \
  --state-dir "$HOME/.local/state/harness4/github" \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1
```

The second command calls the model and may cost money. It produces review evidence
without modifying GitHub. CI must independently run the repository's tests.
For anonymous local inference, loopback HTTP endpoints are supported; a model key
is optional only when that server permits unauthenticated access.

## Automated deployment using a GitHub App

Install the optional App signing library, plus the HTTP server if using webhooks:

```sh
python -m pip install 'harness4[github-app,webhook] @ https://github.com/YangZhongqiHealth/harness4/releases/download/v0.6.0a0/harness4-0.6.0a0-py3-none-any.whl'
```

Register an App in [GitHub's App settings](https://github.com/settings/apps/new).
For CLI-only testing, webhooks can be disabled initially. For event-driven operation,
configure the HTTPS receiver URL and a webhook secret using the [webhook guide](WEBHOOKS.md).
Install the App on **selected repositories** you intend to automate.

| App repository permission | Registration for review/repair | Harness4's requested short-lived token |
|---|---|---|
| Contents | Read and write if repairs will be enabled | Read in observation or review-only posting; write requires both `--write` and policy repair permission. |
| Pull requests | Read and write if posting reviews/repairs | Read in observation; write with `--write` or for the approver. |
| Checks | Read | Read, for exact-head CI evidence and completion events. |
| Administration | Read only if approval will be enabled | Read only when branch protection must be verified. |
| Metadata | Implicit read | Read. |

Generate an RSA private key from the App settings. Move it outside reviewed
checkouts into a private operator directory; on POSIX it must be owned by the
running user and have no group/other permissions (`chmod 600 PATH_TO_KEY.pem`).
Keep its parent directory trusted. Symbolic links and nonregular/oversized keys
are rejected. The service expects an unencrypted key and trusts its local OS owner.

Create `/trusted/config/app.json` with two values (no installation ID needed):

```json
{
  "issuer": "YOUR_APP_CLIENT_ID",
  "private_key_file": "/trusted/keys/harness4.pem"
}
```

A numeric App ID represented as a string also works as the issuer. Relative key
paths resolve against the configuration file's directory, not the current checkout.
Never commit private keys. App config must be operator-owned and outside PR control.

```sh
h4 connect-github --github-app-config /trusted/config/app.json \
  --repository OWNER/REPO --pr 42 --output /trusted/config/policy.json
h4 ship-github --github-app-config /trusted/config/app.json \
  --policy /trusted/config/policy.json --pr 42 --state-dir /trusted/state/github \
  --model YOUR_MODEL --base-url https://YOUR_PROVIDER/v1
```

The client discovers the installation for the configured repository, signs a bounded
RS256 JWT, and requests a token narrowed to that single repository and the current
operation's permissions. It validates returned scope and expiry and refreshes before
expiry. Tokens stay in memory and are never placed in reports/state. Authentication
failures stop the workflow; repository writes are never automatically retried.
This follows GitHub's [JWT](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app)
and [installation-token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)
contracts. App token minting makes authenticated API POST requests, but does not
modify repository content or PRs.

Use the same `--github-app-config` option with `preflight` and `webhook work`.
Offline preflight reads/validates configuration and key permissions; only explicit
GitHub checks test installation access. Choose App config or `--use-gh`, not both.
Without either, the existing `H4_GITHUB_TOKEN` environment-variable mode remains available.

## Enable consequential actions separately

Keep the same policy and durable GitHub journal across CLI/worker runs. Follow the
[GitHub workflow guide](GITHUB_WORKFLOW.md) before enabling `allow_repair` and adding
`--write`. Approval additionally needs `allow_approval`, `--approve`, required classic
branch protection, and a separate approver identity.

The approver may be another user token (`H4_APPROVAL_TOKEN`) or a **different App**
configured with `--approval-app-config`. Bot identity is verified through GitHub;
the same App cannot approve its own repairs even through a different installation
or private key. PR-author self-approval remains blocked. App private keys can rotate
without changing issuer/key-path configuration. Worker profiles pin App configuration
identity; changing an issuer or auth source requires the documented queue transition.

Current boundary: github.com, selected same-repository text PRs, classic branch
protection, single-host queue. Public App registration/OAuth installation wizards,
GitHub Enterprise Server, fork writes and hosted multi-tenant operation are not
implemented. App authentication and the full workflow are HTTP-mock tested; live
provider/installation qualification is still required for a specific deployment.
