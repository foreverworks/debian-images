#!/bin/bash
# The `runner` image's settings (factory.toml, image `runner`): the account a GitHub Actions job runs as. The
# factory runs it in the image's chroot, with no network, after the packages, the vendor .debs and Node.js are in.
set -euo pipefail

# The job account.
useradd --create-home --user-group --shell /bin/bash runner
for g in sudo adm docker; do
  if getent group "$g" > /dev/null; then usermod -aG "$g" runner; fi
done
echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-runner
chmod 0440 /etc/sudoers.d/90-runner
visudo -cf /etc/sudoers.d/90-runner

# GitHub's Actions runner, unpacked by the module actions-runner before this hook. The account owns it, because a
# runner writes its registration, its logs and its own updates beside its binaries. It is registered with nobody:
# each instance registers itself (config.sh), and the image must hold no registration.
home=/home/runner/actions-runner
chown -R runner:runner /home/runner
for registration in .runner .credentials .credentials_rsaparams; do
  if [ -e "$home/$registration" ]; then echo "runner.sh: the image holds a runner registration: $registration" >&2; exit 1; fi
done
"$home/bin/Runner.Listener" --version   # its libraries are all there

# Tailscale's client is here for the jobs that join a network, and a job that does runs its own tailscaled.
# Masked, not only disabled: a unit without a preset is enabled at an instance's first boot, and a mask is a
# symlink to /dev/null that a preset does not replace.
systemctl disable tailscaled.service
systemctl mask tailscaled.service
test "$(systemctl is-enabled tailscaled.service)" = masked
