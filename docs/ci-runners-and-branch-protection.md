# CI policy: self-hosted runners and branch protection

Owner-approved 2026-12-01 (Sprint C, "ทำหมดเลย"). Applies to every `montionugera/*` repo. The repos sit under a user
account, not an org, so runners are registered **per repo**.

## Why

GitHub Actions bills only **private** repos (public repos on standard hosted runners cost $0). Private repos used up
the included minutes plus the ~$10 spending cap in Oct and Nov 2026; after that every hosted job fails in ~3 s and
the PR gate is off.

## Runners

- **Where:** one Linux container per private repo on the Mac's OrbStack Docker host (Ubuntu 24.04, **linux/arm64**),
  image `joy-data-platform/github-runner:latest` (built from `joy-data-platform/deploy/github-runner`). Never macOS
  runners. No actions-runner-controller in the prod cluster.
- **Manage:** `gh-repo-runner montionugera/<repo> start|status|logs|stop`. quant and joy-data-platform keep their own
  `deploy/github-runner/manage-runner.sh` (labels `quant-nas` / `joy-nas`); same method.
- **Registration token:** minted with `gh api -X POST repos/<r>/actions/runners/registration-token` straight into the
  container env, never printed. Never put a PAT in a runner container: every job step would inherit it.
- **Not ephemeral:** an ephemeral runner needs a fresh token per job, which means a PAT inside the container or a host
  supervisor loop. Persistent `--restart unless-stopped` containers are accepted; revisit if a repo gets outside
  collaborators.
- **Trust model, read this first:** a self-hosted job has the power of the Mac user. Through the mounted
  `docker.sock` any step can start a container that mounts `/Users` (OrbStack shares it) and read `~/.kube`, `~/.ssh`
  and file-stored tokens, and it can `docker exec` into other repos' runner containers. So every dependency of every
  private repo with a runner is trusted code, the repos are not isolated from each other, and keeping deploy jobs on
  hosted runners protects the CI secrets only, not the Mac's own credentials. This is accepted while the owner is the
  only collaborator; a socket proxy or a separate VM with no `/Users` share is the upgrade path.
- The registration token stays in the container env (and so in every job step's env) until it expires (~1 h).
- **Public repos never get a self-hosted runner** (`gh-repo-runner start` refuses them, `status` fails loudly if a
  repo has gone public): a fork PR could run code on this host. Run `gh-repo-runner <repo> stop` **before** making a
  repo public. Public repos stay on hosted runners; they are free.

## Which jobs run where

| Job | Runner |
|---|---|
| test, lint, typecheck, build, e2e, PR image builds, GHCR pushes that only use `GITHUB_TOKEN` | `${{ fromJSON(vars.CI_RUNNER \|\| '["self-hosted","linux"]') }}` |
| anything that decodes a kubeconfig, deploys to prod, or reads other prod secrets | GitHub-hosted (`ubuntu-latest` / `ubuntu-24.04`) |
| Android SDK / Java mobile builds | GitHub-hosted (the host is arm64) |

## Fallback when the runner host is down

```bash
gh-repo-runner montionugera/<repo> use-hosted        # CI_RUNNER='["ubuntu-24.04"]' (billed)
gh-repo-runner montionugera/<repo> use-self-hosted   # back to the runner
```

`ubuntu-24.04`, not `ubuntu-latest`: `ubuntu-latest` is 26.04, where Playwright cannot install chromium.

## Writing workflows for the containerised runner

- Ports of containers started with `docker run -p` or `docker compose` bind on the Docker host, not the runner's
  `localhost`, and `--network host` is the Docker VM. Start datastores with `--network container:$(hostname)`
  (fall back to `-p` when not containerised), name them with `run_id-run_attempt`, remove them in an `if: always()`
  step. Reference: quant `ci.yml` job `test-api`.
- `platforms: linux/amd64` builds and amd64 binaries run through OrbStack's Rosetta emulation; a plain Linux arm64
  host would need `docker/setup-qemu-action` first.
- Assume only what the image installs (git, jq, make, python3, build-essential, node 22, docker CLI/buildx/compose).
  Use `actions/setup-*` for the rest.
- One runner runs one job at a time; jobs queue.

## Minimum branch protection

Every repo that deploys to prod has, on `main` (`gh api -X PUT repos/<r>/branches/main/protection`, read back after):

- a PR is required, **0 approvals** (solo owner);
- the repo's main CI checks are required (skip this only when the workflow has a `paths:` filter on
  `pull_request`, which would leave the check pending forever; joy-signal today);
- `enforce_admins: false`, so the owner can still push the psrw cleanup commit and use the budget fallback below;
- force-push and deletion blocked.

**Budget fallback:** when Actions will not run because of billing or a runner outage, run every command of the CI
workflow plus Gate 1 and Gate 2 locally, then `gh pr merge --squash --admin`, and say in the report that CI was
bypassed and why. A check that ran and failed still blocks the merge.
