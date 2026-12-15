#!/bin/sh
# Run in Terminal & SSH with the old recorder stopped. Do not move the source.
set -eu
set -o pipefail
umask 077
source_dir=/config/.storage/wittcam
target=/share/wittcam-import
[ -d "$source_dir/originals" ] || { echo "Missing original archive" >&2; exit 1; }
[ ! -e "$target" ] && [ ! -L "$target" ] || { echo "Import already staged" >&2; exit 1; }
if [ -n "$(find "$source_dir" ! -type f ! -type d -print -quit)" ]; then
    echo "Archive contains a link or special file" >&2
    exit 1
fi
stage=$(mktemp -d /share/.wittcam-import.XXXXXX)
manifest() {
    (cd "$1" && find . -type f -print0 | sort -z | xargs -0 sha256sum)
}
manifest "$source_dir" > "$stage/manifest.sha256"
cp -Rp "$source_dir" "$stage/archive"
manifest "$stage/archive" | cmp - "$stage/manifest.sha256"
manifest "$source_dir" | cmp - "$stage/manifest.sha256"
mv -T "$stage" "$target"
wc -l "$target/manifest.sha256"
sha256sum "$target/manifest.sha256"
