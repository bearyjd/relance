# Steps only you can do

The full list arrives with P1 and P5. These matter now.

## To finish the repository setup

1. Merge PR #1, then PR #2.
2. Run `ci/protect-main.sh`.

## Changing a gate

Workflows, `ci/`, scanner settings and existing invariant tests are frozen: `guard` fails any pull request that touches them (bumping a pinned action or image is allowed). To change one on purpose, remove `guard` from the required checks in the repository's branch settings, merge after reading the diff yourself, then run `ci/protect-main.sh` again.

## If the data check fails on a pushed branch

The repository is public, so treat the data as published: rewrite the branch, delete the pull request's refs through GitHub support, and rotate anything secret.

## Before the autonomous build

- Run it in a container that holds only a token for this repository and your Claude and Codex sign-ins. Do not run it with `--dangerously-skip-permissions` on a machine with other accounts signed in.

## Before any real messages

- Turn off model training: <https://claude.ai/settings/data-privacy-controls>, and "Improve the model for everyone" in ChatGPT settings.
