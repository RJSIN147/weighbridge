#!/bin/sh
# Compare the agent with one of the edits in changes/, as a pull request would.
#
#   ./try_change.sh kinder                  the agent, against the kinder prompt
#   ./try_change.sh bigger-model reworded   bigger-model as if merged, against reworded on top
set -eu
cd "$(dirname "$0")"

old="."
new=""
for change in "$@"; do
    if [ -n "$new" ]; then old="$new"; fi
    from="$old"
    new=".weighbridge/changes/$(echo "${new##*/}" | sed 's/$/+/;s/^+$//')$change"
    rm -rf "$new"
    mkdir -p "$new"
    (cd "$from" && cp agent.py prompt.md settings.json weighbridge.yaml cases.yaml "$OLDPWD/$new")
    patch -s -d "$new" -p1 <"changes/$change.patch"
done
exec uv run --project ../.. weighbridge compare --baseline "$old" --candidate "$new"
