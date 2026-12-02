#!/usr/bin/env bash
set -euo pipefail

output=$1
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
export SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"

expected=$(PYTHONPATH=src python -c 'from agq import __version__; print(__version__)')
python -m build --outdir "$output"

# Install the released wheel and independently rebuild and install the sdist.
for kind in wheel sdist; do
    if [[ $kind == wheel ]]; then
        packages=("$output"/*.whl)
    else
        packages=("$output"/*.tar.gz)
    fi
    [[ ${#packages[@]} == 1 && -f ${packages[0]} ]]
    python -m venv "$scratch/$kind"
    "$scratch/$kind/bin/python" -m pip install --no-cache-dir --no-deps "${packages[0]}"
    actual=$("$scratch/$kind/bin/agq" --version)
    [[ $actual == "agq $expected" ]]
    "$scratch/$kind/bin/agq" --help >/dev/null
done
