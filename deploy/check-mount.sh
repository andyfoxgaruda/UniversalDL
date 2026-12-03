#!/bin/sh
set -eu
mount_dir="${UDL_MOUNT_POINT:-/mnt/media}"
downloads="${UDL_DOWNLOAD_PATH:-$mount_dir/downloads}"
marker="${UDL_STORAGE_MARKER:-.universaldl-storage}"
expected="${UDL_STORAGE_ID:?Export the expected HDD marker value}"
actual_mount=$(findmnt --mountpoint "$mount_dir" -n -o TARGET,FSTYPE)
[ "$actual_mount" = "$mount_dir btrfs" ] || { echo "The Btrfs HDD is not mounted at $mount_dir" >&2; exit 1; }
resolved_mount=$(realpath -e -- "$mount_dir")
resolved_downloads=$(realpath -e -- "$downloads")
case "$resolved_downloads" in
  "$resolved_mount"/*) ;;
  *) echo "Download directory must be on the mounted volume" >&2; exit 1 ;;
esac
[ "$(findmnt --target "$resolved_downloads" -n -o TARGET)" = "$mount_dir" ] || { echo "Download directory is on a different mount" >&2; exit 1; }
[ ! -L "$resolved_downloads/$marker" ] && [ "$(cat -- "$resolved_downloads/$marker")" = "$expected" ] || { echo "Unexpected HDD marker" >&2; exit 1; }
echo "Verified Btrfs storage at $resolved_downloads"
