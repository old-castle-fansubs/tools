# OldCastle fansub tools. Each one is a script in scripts/ that carries its
# own dependencies, run with uv in the directory you call it from.
# `just <tool> --help` explains a tool.

set positional-arguments

scripts := justfile_directory() / "scripts"
run := "uv run --quiet --script"

# the bubblesub2 checkout mux exports .bsub files with; the environment's
# OC_BUBBLESUB2 wins
export OC_BUBBLESUB2 := env("OC_BUBBLESUB2", home_directory() / "work/priv/bubblesub2")

[private]
default:
    @just --justfile {{ quote(justfile()) }} --list --unsorted

# Compare .ass files, commits or directories as an errata list
[group('subs')]
[no-cd]
ass-diff *args:
    @{{ run }} {{ quote(scripts / "ass-diff.py") }} "$@"

# Start an .ass file from a video and finished episodes
[group('subs')]
[no-cd]
create-ass *args:
    @{{ run }} {{ quote(scripts / "create-ass.py") }} "$@"

# Start a translation from subtitles finished in another language
[group('subs')]
[no-cd]
copy-ass-for-tl *args:
    @{{ run }} {{ quote(scripts / "copy-ass-for-tl.py") }} "$@"

# Pull subtitles or attachments out of a .mkv
[group('subs')]
[no-cd]
extract-ass *args:
    @{{ run }} {{ quote(scripts / "extract-ass.py") }} "$@"

# Pull the attachments (fonts) out of a .mkv, into -o (default: here)
[group('subs')]
[no-cd]
extract-attachments *args:
    @{{ run }} {{ quote(scripts / "extract-ass.py") }} attachments "$@"

# Print the dialogue of .ass files as plain text
[group('subs')]
[no-cd]
plain-text *args:
    @{{ run }} {{ quote(scripts / "plain-text.py") }} "$@"

# Print a spot's colour in a video, frame by frame, as ASS tags
[group('subs')]
[no-cd]
sample-color *args:
    @{{ run }} {{ quote(scripts / "sample-color.py") }} "$@"

# Print Japanese closed captions as plain dialogue
[group('subs')]
[no-cd]
strip-cc *args:
    @{{ run }} {{ quote(scripts / "strip-cc.py") }} "$@"

# OCR DVD subtitles into an .ass file
[group('subs')]
[no-cd]
vobsub *args:
    @{{ run }} {{ quote(scripts / "vobsub.py") }} "$@"

# Print the crop area of an episode's source video
[group('video')]
[no-cd]
detect-crop *args:
    @{{ run }} {{ quote(scripts / "detect-crop.py") }} "$@"

# Find camera pans in a video and stitch them into panoramas
[group('video')]
[no-cd]
pano *args:
    @{{ run }} {{ quote(scripts / "pano.py") }} "$@"

# Encode an episode's source video to a target size
[group('video')]
[no-cd]
encode *args:
    @{{ run }} {{ quote(scripts / "encode.py") }} "$@"

# Mux an episode into a release .mkv
[group('release')]
[no-cd]
mux *args:
    @{{ run }} {{ quote(scripts / "mux.py") }} "$@"

# Play an episode in mpv with its subtitles, without muxing
[group('release')]
[no-cd]
preview *args:
    @{{ run }} {{ quote(scripts / "preview.py") }} "$@"

# Hand a release to the site, which puts it out on nyaa.si; seeded from frost
[group('release')]
[no-cd]
release *args:
    @{{ run }} {{ quote(scripts / "release.py") }} "$@"

# Put the reannounce poller on frost; DSM's Task Scheduler runs it
[group('release')]
install-frost:
    ssh frost 'mkdir -p ~/bin && cat > ~/bin/oc-reannounce.sh && chmod 755 ~/bin/oc-reannounce.sh && echo "installed: $HOME/bin/oc-reannounce.sh"' \
        < {{ quote(justfile_directory() / "frost" / "reannounce.sh") }}

# Chart the progress of the ongoing projects
[group('tracking')]
progress *args:
    @{{ run }} {{ quote(scripts / "progress.py") }} "$@"

# Run ruff, ty and the pin check over the scripts
[group('dev')]
lint:
    @uvx prek@0.2.24 run --all-files

# Run the tests (default: all), each with its script's pinned dependencies
[group('dev')]
test *files:
    #!/usr/bin/env bash
    set -euo pipefail
    cd {{ quote(justfile_directory()) }}
    files=("$@")
    [ ${#files[@]} -gt 0 ] || files=(tests/test_*.py)
    status=0
    for file in "${files[@]}"; do
        name=$(basename "$file" .py)
        name=${name#test_}
        script="scripts/${name//_/-}.py"
        cutoff=$(sed -n 's/^# exclude-newer = "\(.*\)"$/\1/p' "$script")
        # exceptions, as `# exclude-newer-package = { name = "date", ... }`
        exceptions=()
        for exception in $(sed -n 's/^# exclude-newer-package = { *\(.*\) *}$/\1/p' "$script" \
            | tr -d ' "' | tr ',' ' '); do
            exceptions+=(--exclude-newer-package "$exception")
        done
        uv run --quiet --no-project ${cutoff:+--exclude-newer "$cutoff"} \
            ${exceptions[@]+"${exceptions[@]}"} \
            --with-requirements "$script" --with pytest==9.2.0 \
            pytest --quiet --no-header -p no:cacheprovider "$file" || status=1
    done
    exit $status

# Type-check scripts (default: all), each in its own uv environment
[group('dev')]
typecheck *files:
    #!/usr/bin/env bash
    set -euo pipefail
    cd {{ quote(justfile_directory()) }}
    files=("$@")
    [ ${#files[@]} -gt 0 ] || files=(scripts/*.py)
    status=0
    for file in "${files[@]}"; do
        uv sync --quiet --script "$file"
        if ! output=$(uvx ty@1.2.0 check --output-format concise \
            --python "$(uv python find --script "$file")" "$file" 2>&1); then
            echo "$output"
            status=1
        fi
    done
    exit $status
