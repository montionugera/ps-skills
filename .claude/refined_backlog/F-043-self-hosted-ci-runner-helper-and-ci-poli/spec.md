---
title: "Self-hosted CI runner helper and CI policy (runners + branch protection)"
id: F-043
status: refined
from_idea: I-059
---

# Self-hosted CI runner helper and CI policy (runners + branch protection)

## Problem

GitHub Actions minutes run out every month (net spend hit the ~$10 cap in Oct and Nov 2026; CI then fails in ~3 s).
quant and joy-data-platform already run CI on a self-hosted Linux container runner on the Mac/OrbStack host, but the
method lives in two repo-specific `manage-runner.sh` scripts with hardcoded names and volumes. On 2026-12-01 quant's
runner container did not exist, so every quant PR check sat `queued`. There is no written cross-repo rule for which
jobs may run self-hosted, which may not, or what the minimum branch protection on prod repos is.

## Why now

Sprint C (2026-12-01, approved "ทำหมดเลย"): move the top private minute burners to self-hosted runners and add
minimum branch protection on every repo that deploys to prod.

## Sketch

- `bin/gh-repo-runner <owner/repo> start|status|stop|logs|use-hosted|use-self-hosted`: the quant method made
  generic. One container per repo (`<repo>-runner`), per-repo volumes, image `joy-data-platform/github-runner:latest`
  (built from joy-data-platform `deploy/github-runner` when missing), labels `self-hosted,linux`, restart
  `unless-stopped`. The registration token goes from `gh api` into the container env without being printed.
- `docs/ci-runners-and-branch-protection.md`: the policy (which jobs go self-hosted, the `CI_RUNNER` fallback, public
  repos never self-hosted, deploy jobs that decode a kubeconfig stay hosted, containerised-runner networking,
  minimum branch protection and the `--admin` budget fallback).
- README entry for the new CLI.

## Acceptance criteria

- [ ] `bin/gh-repo-runner` refuses a public repo, refuses a missing/unknown command, and never prints the token
      (a stub-`gh`/stub-`docker` unit test in `tests/` proves all three).
- [ ] `gh-repo-runner montionugera/<repo> status` lists the registered runner as `online` for each repo it started.
- [ ] `docs/ci-runners-and-branch-protection.md` exists and states the job placement rules, the fallback command, the
      public-repo ban and the branch-protection minimum.
- [ ] README lists `gh-repo-runner`.
