#!/usr/bin/env bash
# Fetch every file of a model repository of the Hugging Face hub in pieces, a few at a time, check the
# big files against the checksums the hub publishes, and write the outcome to DEST/.parts/done.
# Can be stopped and started again: pieces that are complete are not fetched twice.
#
#   fetch_model.sh REPO DEST STREAMS PYTHON
#
# Made for a line that gives about 0.4 MB/s per connection: one stream would
# need half a day for 19 GB. STREAMS is how many pieces are fetched at once (6 is gentle on a shared line).
# Example: scripts/fetch_model.sh nvidia/Gemma-4-26B-A4B-NVFP4 models/gemma-4-26b-a4b-nvfp4 6 .venv/bin/python
set -uo pipefail
REPO=$1; DEST=$2; STREAMS=${3:-6}; PY=${4:-python3}
CHUNK=${CHUNK_BYTES:-$((32 * 1024 * 1024))}             # CHUNK_BYTES: smaller pieces, to try the script on a small repository
mkdir -p "$DEST/.parts"; cd "$DEST" || exit 1
rm -f .parts/done .parts/errors .parts/todo.tsv
echo "$(date '+%F %T') start: $REPO, $STREAMS streams" >> .parts/log
curl -s -m 60 --retry 5 "https://huggingface.co/api/models/$REPO?blobs=true" > .parts/files.json || { echo "failed: file list" > .parts/done; exit 1; }
"$PY" -I - .parts/files.json > .parts/list.tsv <<'PYEOF' || { echo "failed: file list unreadable" > .parts/done; exit 1; }
import json, sys
d = json.load(open(sys.argv[1]))
for s in d["siblings"]:
    print(s["rfilename"], s.get("size") or 0, (s.get("lfs") or {}).get("sha256") or "-", sep="\t")
PYEOF

piece() {  # file start end index
  local out=".parts/$(echo "$1" | tr '/' '_').$(printf '%05d' "$4")" want=$(( $3 - $2 + 1 )) try
  [ -f "$out" ] && [ "$(stat -c %s "$out")" = "$want" ] && return 0
  for try in 1 2 3 4 5 6 7 8 9 10; do
    curl -s -L -m 900 --connect-timeout 20 -r "$2-$3" -o "$out.tmp" "https://huggingface.co/$REPO/resolve/main/$1" \
      && [ "$(stat -c %s "$out.tmp" 2>/dev/null)" = "$want" ] && mv "$out.tmp" "$out" && return 0
    sleep 5
  done
  echo "piece $4 of $1 could not be fetched" >> .parts/errors
  return 0                                   # the others go on; the end says what is missing
}
export -f piece; export REPO

while IFS=$'\t' read -r name size sha; do
  mkdir -p "$(dirname "$name")"
  [ -f "$name" ] && [ "$(stat -c %s "$name")" = "$size" ] && continue
  if [ "$size" -lt "$CHUNK" ]; then
    curl -s -L -m 300 --retry 5 -o "$name" "https://huggingface.co/$REPO/resolve/main/$name" || echo "$name could not be fetched" >> .parts/errors
    continue
  fi
  n=$(( (size + CHUNK - 1) / CHUNK ))
  for i in $(seq 0 $((n - 1))); do
    a=$((i * CHUNK)); b=$((a + CHUNK - 1)); [ "$b" -ge "$size" ] && b=$((size - 1))
    printf '%s\n%s\n%s\n%s\n' "$name" "$a" "$b" "$i"
  done >> .parts/todo.tsv
done < .parts/list.tsv
[ -s .parts/todo.tsv ] && xargs -a .parts/todo.tsv -P "$STREAMS" -n 4 bash -c 'piece "$0" "$1" "$2" "$3"'

status=ok
if [ -s .parts/errors ]; then
  status="failed: $(wc -l < .parts/errors) pieces missing (run again to fetch them)"
else
  while IFS=$'\t' read -r name size sha; do
    [ "$size" -lt "$CHUNK" ] && continue
    if [ ! -f "$name" ] || [ "$(stat -c %s "$name")" != "$size" ]; then
      cat .parts/"$(echo "$name" | tr '/' '_')".[0-9][0-9][0-9][0-9][0-9] > "$name.joining" && mv "$name.joining" "$name"
    fi
    if [ "$sha" != "-" ] && [ "$(sha256sum "$name" | cut -d' ' -f1)" != "$sha" ]; then
      status="failed: checksum of $name is wrong"; echo "$status" >> .parts/errors
    fi
  done < .parts/list.tsv
fi
[ "$status" = ok ] && rm -f .parts/*.[0-9][0-9][0-9][0-9][0-9] .parts/todo.tsv
echo "$(date '+%F %T') $status" | tee -a .parts/log > .parts/done
