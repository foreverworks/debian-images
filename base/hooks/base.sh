#!/bin/bash
# The `base` image's settings (factory.toml, image `base`): what an instance wants beyond core and its
# packages. The factory runs it in the image's chroot, with no network. Nothing is booted to build base.
set -euo pipefail

ln -sf /usr/share/zoneinfo/Etc/UTC /etc/localtime
echo Etc/UTC > /etc/timezone

# /tmp on the instance's disk from its FIRST boot, never Debian 13's tmpfs of half the host's RAM: a file in
# a tmpfs is memory charged to whoever wrote it, and an instance made from an image that did not mask it ran
# its first boot on the tmpfs. Masked here, so every image built on base inherits it; an instance that wants
# the tmpfs back unmasks the unit.
systemctl mask tmp.mount
test "$(systemctl is-enabled tmp.mount)" = masked

# systemd-resolved answers on its stub; the link is the package's, checked because a child's build needs DNS.
test "$(readlink /etc/resolv.conf)" = ../run/systemd/resolve/stub-resolv.conf \
  || ln -sf ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
