#!/bin/sh
# run a command in a python3.12 container with the project mounted (cwd=/src); deps installed to a tmp venv each time
exec docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e RUFF_NO_CACHE=true -e PYTEST_ADDOPTS="-p no:cacheprovider" -v "$PWD":/src -w /src python:3.12-slim sh -c "python -m venv /tmp/v >/dev/null && /tmp/v/bin/pip install -q -e '.[dev]' >/dev/null 2>&1; export PATH=/tmp/v/bin:\$PATH PYTHONDONTWRITEBYTECODE=1; $*"
