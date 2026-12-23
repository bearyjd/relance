#!/usr/bin/env bash
# Runs last: the end-to-end demo leaves items, notes and sends that other checks do not expect.
# Its audit covers every request the simulator was asked to deliver during the whole smoke run.
set -euo pipefail
bash demo.sh -p relance-smoke
