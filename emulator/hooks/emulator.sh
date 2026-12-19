#!/bin/bash
# The `emulator` image's settings (factory.toml, image `emulator`): the account the emulator runs as and its
# service. The factory runs it in the image's chroot, with no network. No part of the Android SDK is here:
# android-sdk-install fetches it from Google on the user's machine (docs/android.md).
set -euo pipefail

# /dev/kvm reaches an instance as a device its owner adds, owned by a group of this image.
getent group kvm > /dev/null || groupadd --system kvm
useradd --create-home --user-group --shell /bin/bash emulator
for g in kvm render video; do
  if getent group "$g" > /dev/null; then usermod -aG "$g" emulator; fi
done
systemctl enable android-emulator.service
