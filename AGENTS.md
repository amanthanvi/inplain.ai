# Local tests

From the repository root with the Python 3.13 dev environment active, run
`./scripts/test` for the full suite or pass pytest arguments to focus a run.
For example, `./scripts/test -q tests/test_detect.py` runs the detector tests.
The crawler and detector tests use real Git repositories. On macOS the
launcher avoids starting Apple's Git shim for each subprocess.
