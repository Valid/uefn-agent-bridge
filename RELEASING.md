# Releasing

1. Bump `VERSION` in `bridge/server.py` and `version` in `pyproject.toml` to the same `X.Y.Z`.
2. Run `python tools/write_release_manifest.py` and `python -m unittest discover -s tests`.
3. Merge the release changes into `main`.
4. Create and publish a GitHub release tagged `vX.Y.Z`. The publish workflow builds the distribution and uploads it to PyPI.

One-time PyPI setup: configure a trusted publisher with owner `Valid`, repository `uefn-agent-bridge`, workflow `publish.yml`, and environment `pypi`.
