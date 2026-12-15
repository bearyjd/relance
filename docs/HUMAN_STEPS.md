# Steps only you can do

The full list arrives with P1 and P5. These matter now.

## To finish the repository setup

1. Merge PR #1, then PR #2.
2. Run `ci/protect-main.sh`.

## Before the autonomous build

- Run it in a container that holds only a token for this repository and your Claude and Codex sign-ins. Do not run it with `--dangerously-skip-permissions` on a machine with other accounts signed in.

## Before any real messages

- Turn off model training: <https://claude.ai/settings/data-privacy-controls>, and "Improve the model for everyone" in ChatGPT settings.
