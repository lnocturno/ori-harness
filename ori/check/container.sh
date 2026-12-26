#!/bin/bash
# Started over SSH by the controller. The compressed rootfs arrives on stdin
# only when installation is needed. All Podman state lives on host tmpfs.
set -euo pipefail
umask 077
base=/tmp/ori-check-runtime-$(id -u)
if [[ $1 == fingerprint ]] || ! mkdir -m700 -- "$base" 2>/dev/null; then
    [[ -d $base && ! -L $base && $(stat -c '%u:%a' "$base") == "$(id -u):700" ]]
fi
[[ $(stat -f -c %T "$base") == tmpfs ]]
pod=(podman --root "$base/store" --runroot "$base/run" --tmpdir "$base/tmp"
     --storage-driver=vfs --events-backend=file)
podctl() { "${pod[@]}" "$@" 9>&-; }
kernel=$(uname -r)
digest=$2
[[ $digest =~ ^[0-9a-f]{64}$ ]]
envdir="$base/rootfs-$kernel-$digest"
name="ori-check-${digest:0:24}"
# Inspect the live worker without provisioning or starting a stopped container.
if [[ $1 == fingerprint ]]; then
    test -d "$envdir"
    exec "${pod[@]}" exec "$name" python3 -c "$3"
fi
exec 9>"$base/provision.lock"
flock -w 60 -E 75 9
if [[ $1 == status ]]; then
    test -f "$envdir/usr/src/kernels/$kernel/Makefile"
    exit
fi
if [[ ! -d $envdir ]]; then
    scratch=$(mktemp -d "$base/unpack.XXXXXXXX")
    trap 'rm -rf -- "$scratch"' EXIT
    tar --zstd --numeric-owner --acls --xattrs --xattrs-include='security.capability' -xf - -C "$scratch"
    test -f "$scratch/usr/src/kernels/$kernel/Makefile"
    mv -T "$scratch" "$envdir"
    trap - EXIT
fi
leases="/run/lock/ori-check-$(id -u)"
mkdir -p "$base/work" "$leases"
if ! podctl container exists "$name"; then
    devices=()
    if [[ -c /dev/kvm ]]; then devices+=(--device=/dev/kvm); fi
    podctl run --detach --name "$name" --hostname ori-check --systemd=always \
        --cgroupns=private --network=none --log-driver=none --cap-add=SYS_ADMIN \
        --cap-add=SYS_RESOURCE --security-opt seccomp=unconfined "${devices[@]}" \
        --env UV_DEFAULT_INDEX=file:///root/.local/share/ori-check/python-index \
        --volume "$base/work:$base/work" --volume "$leases:/run/lock/ori-check-0" --rootfs "$envdir" /usr/lib/systemd/systemd --unit=basic.target >/dev/null
elif [[ $(podctl inspect -f '{{.State.Running}}' "$name") != true ]]; then
    podctl start "$name" >/dev/null
fi
for ((i=0; i<40; i++)); do
    if podctl exec "$name" systemctl -q is-active basic.target; then
        # Both guardian (host) and worker (container) see the same absolute paths.
        python3 -c 'import json,sys; print(json.dumps({"workspace":sys.argv[1],"exec":sys.argv[2:]}))' \
            "$base/work" "${pod[@]}" exec -i "$name"
        exit 0
    fi
    sleep .5
done
exit 1
