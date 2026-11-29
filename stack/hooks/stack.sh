#!/bin/bash
# The `stack` image's settings (factory.toml, image `stack`): Docker and Tailscale start at every boot. The
# factory runs it in the image's chroot, with no network. The packages never ran here, so the image holds
# no node key, no engine id and no machine identity: each instance makes its own at its first boot.
set -euo pipefail

systemctl enable docker.service containerd.service tailscaled.service
