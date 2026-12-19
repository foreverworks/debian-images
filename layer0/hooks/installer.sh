#!/bin/bash
# layer0-installer, run by the factory in the image's chroot with no network, after its packages are in (zfs-dkms has
# built the module for the image's own kernel) and before the kit is packed. What every environment shares and no
# machine owns, and the units it runs. What the environment carries, and in which of its two stages, is not decided
# here: the [stages.layer0-installer] table of factory.toml declares it. What the factory's kind does itself (the /init
# link, no machine identity or SSH host keys, no apt lists) is not repeated.
set -euo pipefail

KEXEC_LIBS=usr/lib/layer0/kexec-libs.txt

kernels=(/usr/lib/modules/*)
[ "${#kernels[@]}" -eq 1 ] || { echo "the installer must carry exactly one kernel, found: ${kernels[*]}" >&2; exit 1; }
kver=${kernels[0]##*/}

# The zfs module dkms built for the only kernel.
ls "/usr/lib/modules/$kver"/updates/dkms/zfs.ko* >/dev/null ||
  { echo "no zfs module for $kver: dkms did not build it" >&2; exit 1; }

# dkms made itself a module signing key while it built zfs: a private key, one per build. No image carries it
# (a later dkms run on a machine makes its own), and the factory's no-machine-identity check refuses one.
rm -f /var/lib/dkms/mok.key /var/lib/dkms/mok.pub

# The ZFS packages gave the build its own host id and pool cache: a machine writes its own.
rm -f /etc/hostid /etc/zfs/zpool.cache
rm -rf /etc/zfs/zfs-list.cache

systemctl enable systemd-networkd ssh ssh-keygen-boot
# Nothing may import or mount a pool on its own: the environment starts without touching a disk, and what happens to
# the disks is for whoever logs in to decide.
systemctl mask zfs-import-cache zfs-import-scan zfs-mount zfs-share zfs-zed zfs-volume-wait
systemctl mask mdmonitor mdadm-waitidle 2>/dev/null || true

# Every library kexec needs, transitively, as the image's own loader resolves them: what a kexec taken from this
# environment needs to run on a system that has other libraries (docs/layer0.md).
mkdir -p /usr/lib/layer0
ldd /usr/sbin/kexec > "/$KEXEC_LIBS"

[ -s "/$KEXEC_LIBS" ] || { echo "kexec's library list is empty" >&2; exit 1; }
[ ! -e /var/lib/dkms/mok.key ] || { echo "dkms's signing key is still in the installer" >&2; exit 1; }
[ ! -e /etc/hostid ] || { echo "the build's host id is still in the installer" >&2; exit 1; }
