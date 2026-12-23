#!/bin/bash
# Run on a matching Fedora builder with dnf5 and rootful Podman.
set -euo pipefail
if [[ $# -lt 1 || $EUID != 0 ]]; then
    echo "Usage (as root): $0 NEW_ARCHIVE.tar.zst [--package NAME]... [SCRIPT_DIRECTORY ...]" >&2
    exit 2
fi
archive=$(realpath -m "$1")
shift
if [[ -e $archive ]]; then
    echo "Archive already exists: $archive" >&2
    exit 1
fi
packages=()
while [[ ${1-} == --package ]]; do
    if [[ ! ${2-} =~ ^[[:alnum:]][[:alnum:]_.+-]*$ ]]; then
        echo "Expected a package name after --package" >&2
        exit 2
    fi
    packages+=("$2")
    shift 2
done
mounts=()
sources=()
for directory in "$@"; do
    source_dir=$(realpath -e "$directory")
    if [[ ! -d $source_dir ]]; then
        echo "Not a script directory: $directory" >&2
        exit 1
    fi
    target="/scripts/${#sources[@]}"
    mounts+=(--volume "$source_dir:$target:ro")
    sources+=("$target")
done
here=$(dirname "$(realpath -e "$0")")
installer=$(realpath -e "$here/../install_analyzers.py")
umask 077
scratch=$(mktemp -d)
tmp_archive=$(mktemp "$(dirname "$archive")/.ori-check-archive.XXXXXXXX")
trap 'rm -rf -- "$scratch"; rm -f -- "$tmp_archive"' EXIT
root="$scratch/env"
kernel=$(uname -r)
release=$(rpm -E '%fedora')
mkdir -p "$root"
# The builder's repositories must contain signed RPMs matching the running kernel.
dnf5 --use-host-config --installroot="$root" --releasever="$release" \
    --setopt=install_weak_deps=False --setopt=tsflags=nodocs --repo=fedora --repo=updates -y install \
    fedora-release-container systemd systemd-udev dnf5 rpm-build kernel-rpm-macros \
    "kernel-core-$kernel" "kernel-devel-$kernel" "kernel-modules-$kernel" \
    "kernel-modules-core-$kernel" "kernel-modules-internal-$kernel" \
    gcc gcc-c++ git make pkgconf-pkg-config rsync \
    coreutils util-linux procps-ng which gawk python3-jsonschema python3-pip libyaml-devel \
    openssl-devel elfutils-libelf-devel binutils "${packages[@]}" \
    kmod busybox bash patch cpio diffutils findutils file bzip2 gzip tar xz zstd \
    uv virtme-ng virtiofsd qemu-system-x86-core hostname iproute dwarves
install -Dm644 "/boot/vmlinuz-$kernel" "$root/boot/vmlinuz-$kernel"
install -m644 "/boot/config-$kernel" "$root/boot/config-$kernel"
pod=(podman --root "$scratch/store" --runroot "$scratch/run" --tmpdir "$scratch/tmp" --storage-driver=vfs)
"${pod[@]}" run --rm --rootfs "$root" \
    --volume "$installer:/install_analyzers.py:ro" \
    --volume "$here/wheel_index.py:/wheel_index.py:ro" \
    --volume "$here/../../projects/patch_lint.py:/patch_lint.py:ro" \
    --volume "$here/../../projects/osa-k/project.toml:/osa-k/project.toml:ro" \
    "${mounts[@]}" \
    /bin/bash -ec 'python3 /install_analyzers.py install && python3 /wheel_index.py /osa-k "$@"' index "${sources[@]}"
tar --numeric-owner --acls --xattrs --one-file-system -C "$root" -cf - . | zstd -T2 -q > "$tmp_archive"
ln -- "$tmp_archive" "$archive"
