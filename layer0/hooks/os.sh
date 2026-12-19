#!/bin/bash
# layer0-os, run by the factory in the image's chroot with no network, after its packages are in (zfs-dkms has built the
# module for the image's own kernel). What every machine shares and no machine owns: the boot pool's import, UTC, no
# RAM-backed /tmp. The files are in layer0/files/os. A machine's identity and network, its accounts, its pools and its boot
# loader are not here (docs/layer0.md).
set -euo pipefail

kernels=(/usr/lib/modules/*)
[ "${#kernels[@]}" -eq 1 ] || { echo "the OS image must carry exactly one kernel, found: ${kernels[*]}" >&2; exit 1; }
kver=${kernels[0]##*/}
ls "/usr/lib/modules/$kver"/updates/dkms/zfs.ko* >/dev/null ||
  { echo "no zfs module for $kver: dkms did not build it" >&2; exit 1; }

# dkms made itself a module signing key while it built zfs: a private key, one per build. No image carries it
# (a later dkms run on a machine makes its own), and the factory's no-machine-identity check refuses one.
rm -f /var/lib/dkms/mok.key /var/lib/dkms/mok.pub

# The ZFS packages gave the build its own host id and pool cache: a machine writes its own.
rm -f /etc/hostid /etc/zfs/zpool.cache
rm -rf /etc/zfs/zfs-list.cache

ln -sf /usr/share/zoneinfo/Etc/UTC /etc/localtime
# The locale is /etc/locale.conf (files/os); /etc/default/locale is the link Debian 13's tmpfiles rule makes at every boot
# anyway (debian.conf, `L+ ... ../locale.conf`), made here so the root already holds what a boot would leave.
ln -sfn ../locale.conf /etc/default/locale
# No temporary filesystem in RAM: /tmp is a directory on the root from the first boot.
ln -sf /dev/null /etc/systemd/system/tmp.mount
systemctl enable systemd-networkd zfs-import-bpool.service

[ ! -e /etc/hostid ] || { echo "the build's host id is still in the OS image" >&2; exit 1; }
[ ! -e /var/lib/dkms/mok.key ] || { echo "dkms's signing key is still in the OS image" >&2; exit 1; }
[ "$(readlink /etc/systemd/system/tmp.mount)" = /dev/null ] || { echo "tmp.mount is not masked" >&2; exit 1; }
[ "$(readlink /etc/default/locale)" = ../locale.conf ] || { echo "/etc/default/locale is not a link to ../locale.conf" >&2; exit 1; }
[ -e /etc/systemd/system/multi-user.target.wants/systemd-networkd.service ] || { echo "systemd-networkd is not enabled" >&2; exit 1; }
for unit in grub-pc-bin grub-efi-amd64-bin grub2-common incus-agent systemd-cryptsetup; do
  dpkg-query -W -f '${Status}\n' "$unit" | grep -q ' installed$' || { echo "$unit is not installed" >&2; exit 1; }
done
