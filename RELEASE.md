# canvas-api-guard release

Guard: 1.29.0
Specialized Functions: 0.25.0
Commit: d0bdf8db62b02898d87d97163edc90b6ec95b66b
Date: 2027-01-01

Install or update: paste into Terminal

    curl -fsSL https://raw.githubusercontent.com/chiptoe-svg/canvas-api-guard/release/install-from-github.sh | sh

## Changes since the previous release

- fix: a next link the guard could not follow stops a Level 2 read instead of ending it
- feat(guard): 1.29.0 get --list-key reads a list Canvas wraps in one key; Level 2 0.25.0 uses it
- fix(level2): one timestamp reader, and the id docstring says what the code does
