#!/bin/sh
# First install only. Use immutable files, independent of the working tree.
set -eu
umask 077
if [ "$#" -ne 1 ] || [ "$(git --no-replace-objects rev-parse --verify --end-of-options "$1^{commit}")" != "$1" ]; then
    echo 'Supply the full, accepted Git commit.' >&2
    exit 2
fi
version=$1
base=$HOME/.local/lib/agenthq-v2
state=$HOME/.local/share/agenthq-v2
units=$HOME/.config/systemd/user
unit=$units/agenthq-v2.service
for path in "$base" "$state" "$unit"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
        echo "Existing SWDEVAgentHQ v2 installation or data, review before proceeding." >&2
        exit 2
    fi
done
test "$(systemctl --user show -p LoadState --value agenthq-v2.service)" = not-found
mkdir -p "$HOME/.local/lib" "$HOME/.local/share" "$units"
mkdir "$base" "$state" "$base/$version"
git --no-replace-objects archive --format=tar --output="$base/package.tar" "$version" agenthq systemd/agenthq-v2.service
tar -xf "$base/package.tar" -C "$base/$version"
unlink "$base/package.tar"
ln -s "$version" "$base/current"
systemd-analyze --user verify "$base/current/systemd/agenthq-v2.service"
install -m 600 "$base/current/systemd/agenthq-v2.service" "$unit"
systemctl --user daemon-reload
systemctl --user enable --now agenthq-v2.service
systemctl --user is-active agenthq-v2.service
