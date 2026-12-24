#!/bin/sh
# Compare an example agent with one of the edits in its changes/ folder, as a
# pull request would.
#
#   ./try_change.sh practice_agent careless
#
# With several edits, all but the last are treated as already merged:
#
#   ./try_change.sh support_agent bigger-model reworded
set -eu
cd "$(dirname "$0")/$1"
shift

old="."
new=""
for change in "$@"; do
    if [ -n "$new" ]; then old="$new"; fi
    new=".weighbridge/changes/${new:+${new##*/}+}$change"
    rm -rf "$new"
    mkdir -p "$new"
    find "$old" -maxdepth 1 -type f -exec cp {} "$new" \;
    patch -s -d "$new" -p1 <"changes/$change.patch"
done
exec uv run --quiet --project ../.. weighbridge compare --baseline "$old" --candidate "$new"
