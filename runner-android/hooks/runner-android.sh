#!/bin/bash
# The `runner-android` image's settings (factory.toml, image `runner-android`): the device groups of the job's
# account. The factory runs it in the image's chroot, with no network. The account `runner` is the parent's. No part
# of the Android SDK is here: android-sdk-install fetches it from Google on the user's machine (docs/android.md).
set -euo pipefail

# kvm: /dev/kvm, which an instance gets as a device its owner adds. plugdev and video: a phone on USB, a GPU.
getent group kvm > /dev/null || groupadd --system kvm
for g in kvm video plugdev; do
  if getent group "$g" > /dev/null; then usermod -aG "$g" runner; fi
done
