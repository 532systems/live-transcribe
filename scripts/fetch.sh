#!/usr/bin/env bash
#
# fetch.sh — everything the transcription machine needs from the network, done ahead of the event.
# Safe to re-run: whatever is already there and intact is skipped. Does not use sudo and
# installs nothing outside this directory. Afterwards the service runs without a network.
#
#   1. .venv from requirements.lock, plus this package (editable)
#   2. models into models/<name>/, pinned to a revision, SHA-256 verified
#      (MODELS_DIR=<dir> puts them elsewhere, e.g. to try the download)
#   3. check that the Silero VAD weights are inside the installed package
#
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"

VENV=.venv
PY=$VENV/bin/python
TORCH_INDEX=https://download.pytorch.org/whl/cu130   # torch / torchaudio +cu130 wheels (see requirements.txt)

# repo | revision (commit) | file | bytes | sha256
# Revisions, sizes and checksums as the Hugging Face API reports them
# (https://huggingface.co/api/models/<repo>?blobs=true).
MODELS=(
    "nvidia/nemotron-3.5-asr-streaming-0.6b|ea30d66debe3740a08b573244286791d423d6b3e|nemotron-3.5-asr-streaming-0.6b.nemo|2368284501|210214ed94039bf6bfbb9a047c7fa289628db75b103e2bf6381fa78285436a74"
    "nvidia/parakeet-tdt-0.6b-v3|541d1f99c6b0c3cd0b11a95167540bb8edefd82b|parakeet-tdt-0.6b-v3.nemo|2509332480|3cbdc85877e668ca7b82d0d56770eb1fac76691f55d6b97545e8d61ca588d10d"
    "nvidia/canary-1b-v2|d455706339a6b32e1aa40f82c713a482a0c938e2|canary-1b-v2.nemo|6358958080|ae5ef1bf06812a95a1594a8f5f0ee9c51f35418e5ba96939fa6b98ab00431094"
)
MODELS_DIR=${MODELS_DIR:-models}
SUMS=$MODELS_DIR/SHA256SUMS

# This script is the online step: make sure offline switches from the caller's
# environment do not get in the way.
unset HF_HUB_OFFLINE TRANSFORMERS_OFFLINE HF_DATASETS_OFFLINE
export HF_HUB_DISABLE_TELEMETRY=1 PIP_DISABLE_PIP_VERSION_CHECK=1

step() { printf '\n== %s\n' "$*"; }
info() { printf '   %s\n' "$*"; }
die() {
    printf 'fetch: %s\n' "$*" >&2
    exit 1
}

# ---------------------------------------------------------------- 1. venv
fetch_venv() {
    step "Python environment ($VENV)"
    if [[ ! -x $PY ]]; then
        info "creating $VENV from requirements.lock"
        python3 -m venv "$VENV"
        "$PY" -m pip install --upgrade pip
        "$PY" -m pip install --extra-index-url "$TORCH_INDEX" -r requirements.lock
    else
        # Report drift, do not change an environment that is in use.
        local drift
        drift=$("$PY" -m pip freeze --exclude-editable 2>/dev/null | diff - <(grep -vE '^(#|-e )' requirements.lock) || true)
        if [[ -z $drift ]]; then
            info "present, matches requirements.lock"
        else
            info "WARNING: $VENV differs from requirements.lock (< installed, > lock):"
            printf '%s\n' "$drift" | sed 's/^/      /'
            info "to rebuild it: remove $VENV and run scripts/fetch.sh again"
        fi
    fi
    if "$PY" -c 'import livetx' 2>/dev/null; then
        info "livetx package installed"
    else
        info "installing this package (editable)"
        "$PY" -m pip install -e . --no-deps
    fi
}

# -------------------------------------------------------------- 2. models
recorded_sum() { # path relative to $MODELS_DIR -> checksum in SHA256SUMS, or nothing
    [[ -f $SUMS ]] || return 0
    awk -v f="$1" '$2 == f { print $1 }' "$SUMS"
}

record_sum() { # checksum, path relative to $MODELS_DIR
    local tmp
    tmp=$(mktemp "$SUMS.XXXXXX")
    { [[ -f $SUMS ]] && awk -v f="$2" '$2 != f' "$SUMS"; printf '%s  %s\n' "$1" "$2"; } | sort -k2 >"$tmp"
    chmod 644 "$tmp"
    mv "$tmp" "$SUMS"
}

fetch_model() {
    local repo rev file bytes sha name dest rel have_bytes have_sha recorded
    IFS='|' read -r repo rev file bytes sha <<<"$1"
    name=${repo##*/}
    dest=$MODELS_DIR/$name/$file
    rel=$name/$file

    if [[ -f $dest ]]; then
        have_bytes=$(stat -c %s "$dest")
    else
        have_bytes=-1
    fi
    if [[ $have_bytes != "$bytes" ]]; then
        info "$rel: downloading $repo@${rev:0:12} ($((bytes / 1000000)) MB)"
        "$VENV/bin/hf" download "$repo" "$file" --revision "$rev" --local-dir "$MODELS_DIR/$name"
        [[ -f $dest ]] || die "$rel: download finished but the file is missing"
        have_bytes=$(stat -c %s "$dest")
        [[ $have_bytes == "$bytes" ]] || die "$rel: size is $have_bytes bytes, expected $bytes"
    fi

    have_sha=$(sha256sum "$dest" | cut -d' ' -f1)
    [[ $have_sha == "$sha" ]] || die "$rel: SHA-256 is $have_sha, expected $sha (revision $rev). Delete the file and run scripts/fetch.sh again."
    recorded=$(recorded_sum "$rel")
    if [[ -n $recorded && $recorded != "$have_sha" ]]; then
        die "$rel: SHA-256 differs from the one recorded in $SUMS ($recorded)"
    fi
    record_sum "$have_sha" "$rel"
    info "$rel: ok ($((bytes / 1000000)) MB, revision ${rev:0:12}, sha256 ${have_sha:0:16}...)"
}

fetch_models() {
    step "Models ($MODELS_DIR/, checksums in $SUMS; verify by hand: cd $MODELS_DIR && sha256sum -c SHA256SUMS)"
    mkdir -p "$MODELS_DIR"
    local m
    for m in "${MODELS[@]}"; do
        fetch_model "$m"
    done
}

# ---------------------------------------------------------- 3. Silero VAD
check_silero() {
    step "Silero VAD weights (bundled in the silero_vad package, nothing to download)"
    "$PY" - <<'PY'
import sys
from importlib import metadata, resources

weights = resources.files("silero_vad.data") / "silero_vad.jit"   # what load_silero_vad() opens by default
if not weights.is_file() or weights.stat().st_size < 1_000_000:
    sys.exit(f"fetch: Silero VAD weights are missing from the package: {weights}")
print(f"   silero-vad {metadata.version('silero-vad')}: {weights} ({weights.stat().st_size} bytes)")
PY
}

fetch_venv
fetch_models
check_silero

step "Done. Everything needed offline is on disk; start with '.venv/bin/python -m livetx'."
