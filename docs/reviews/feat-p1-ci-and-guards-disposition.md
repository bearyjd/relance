# After review round 3

Three rounds is the limit in the brief, and round 3 still said **block**. This is labelled `needs-human`: the changes below answer round 3 but **have not been reviewed**.

| Round 3 finding | Change made after the review |
|---|---|
| 1 High: `tests/invariants/__init__.py` can replace pytest's runner | the base branch's invariants run first, alone, in their own job; `guard` refuses new `__init__.py` under `tests/` |
| 2 High: earlier test steps can poison the invariant run | separate job and fresh checkout |
| 3 Medium: merge-resolution secrets skip gitleaks | `--diff-merges=separate` |
| 4 Medium: guard logs can show private paths | the whole path is replaced by an identifier |
| 5 Medium: a compose override can swap the service | `-f compose.yaml`, and the health response body is checked |

Each round found narrower ways for a change written to deceive to get past checks that run that change's own code. That class cannot be closed from inside the pull request. What the gates do reliably: stop accidental breakage, a deleted or edited invariant, a lowered floor or baseline, an edited workflow, and patterned personal data. They do not replace reading the diff.
