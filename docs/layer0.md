# The layer0 images: a RAM installer and a root filesystem with ZFS

Two images for installing Debian 13 (trixie) on ZFS from a machine that is already running some other Linux, such as
a rescue system. They are defined in [`factory.toml`](../factory.toml) and built like every image of this repository,
from the pinned Debian snapshots, with an SBOM and records.

| Image | Kind | What it is |
|---|---|---|
| `layer0-installer` | installer, in two stages | A kernel and a root filesystem that run from RAM: ZFS, the disk and boot tools, an SSH server. A running Linux starts it with `kexec`. |
| `layer0-os` | os | The root filesystem to put on the disk: the same kernel line, ZFS, GRUB's programs, an SSH server. A tarball. |

Both carry Debian's `linux-image-amd64` and `linux-headers-amd64` at the version the lock's snapshot holds, and the
OpenZFS module that dkms builds from Debian's source package for that kernel. They come from `main`, `contrib` and
`non-free-firmware` (the `components` key of `factory.toml` is one list for every image of the repository).

## The installer

### Two stages

A `kexec` has to hold what it loads in the memory of the system that runs it, more than once while the new kernel
takes over, and a rescue system may have 1 GiB. So the installer is two archives (the factory's DESIGN.md, 8.1,
describes the mechanism):

- **Stage 1** is `vmlinuz` and `initrd.zst`, up to 44 MiB. It boots, starts `systemd-networkd` and the SSH server, and
  runs the factory's mount script.
- **Stage 2** is `stage2.squashfs`, up to 190 MiB: the ZFS module, Python, the tools, the firmware, the rest of the
  kernel's modules. The mount script finds it, checks its sha256 (stage 1 holds the digest of the one stage 2 it
  takes), and overlays it on stage 1's directories. It lives in RAM, under `/run`, whose tmpfs systemd limits to a
  fifth of the memory: the machine needs room for both stages and for what its operator does.

The kit is a tarball holding `kit.json`, `vmlinuz`, `initrd.zst` and `stage2.squashfs`.

### Where stage 2 comes from

The mount script tries these sources in order, `esp remote push`, and takes the first that gives a file with the right
digest:

1. **esp**: the file `factory/stage2-<first 16 hex digits of the digest>.squashfs` on an EFI system partition.
2. **remote**: the asset `stage2.squashfs` of the release `stage2-<first 16 hex digits of the digest>` of
   `github.com/foreverworks/debian-images`, fetched over HTTPS by `curl`. It needs the network (below).
3. **push**: waits, without a limit, for a file at `/run/factory/stage2.squashfs`. Write it as
   `stage2.squashfs.part` and rename it when it is whole. `/run/factory/stage2.waiting` says the wait has begun.

A line in `/etc/factory/stage2.sources` of the RAM disk (for example `push`) replaces that order. The script's own
header describes the rest: `/usr/lib/factory/stage2.sh` in stage 1.

### Starting it with kexec

On the running system, as root, with the kit unpacked in the current directory:

```sh
kexec -l vmlinuz --initrd=initrd.img --command-line="console=ttyS0,115200"
kexec -e        # jumps at once; on a system that has services to stop, `systemctl kexec` does it politely
```

`initrd.img` is `initrd.zst`, perhaps with something appended (next section). The command line is yours. Disks are
not touched: nothing in the environment imports a pool or mounts a disk by itself.

**A rescue system without `kexec`.** The installer carries `kexec` (the `kexec-tools` package) in stage 2. The file
`usr/lib/layer0/kexec-libs.txt` in stage 1 is the output of `ldd /usr/sbin/kexec` in the image: the loader and every
library the program needs, with their paths. Take `usr/sbin/kexec` and those files from `stage2.squashfs`
(`unsquashfs -d stage2 stage2.squashfs`, then copy them into one directory), and run
`<loader> --library-path <that directory> ./kexec -l ...`. A system with other libraries then runs it unchanged.

### An SSH key, a network, anything else: append a cpio archive

The image has no account with a password and no authorized key (see below), so a login needs a key in the RAM disk.
The kernel unpacks several archives in order, so a second `newc` archive appended to `initrd.zst` adds files and
replaces those of stage 1 that have the same path. The factory's own boot check does this to hand a RAM disk its
stage 2. Archives must start at a multiple of four bytes, and zeros between them are skipped:

```sh
mkdir -p overlay/root/.ssh overlay/etc/systemd/network
install -m 600 my-key.pub overlay/root/.ssh/authorized_keys
chmod 700 overlay/root overlay/root/.ssh
cat > overlay/etc/systemd/network/10-uplink.network <<'EOF'
[Match]
Name=en* eth*
[Network]
Address=192.0.2.10/24
Gateway=192.0.2.1
DNS=192.0.2.53
EOF
( cd overlay && find . -mindepth 1 | cpio -o -H newc --owner=0:0 ) > overlay.cpio

cp initrd.zst initrd.img
size=$(stat -c %s initrd.img); head -c $(( (4 - size % 4) % 4 )) /dev/zero >> initrd.img
cat overlay.cpio >> initrd.img
```

Then `kexec -l` as above. The SSH server allows `root` by key only, and creates its host keys at every boot, so the
host key differs each time: pin it through the console or another channel the first time. The same overlay can carry
a static address instead of DHCP, an `etc/factory/stage2.sources`, or a file `stage2.squashfs` to push. The
image asks for an address by DHCP on every wired interface (`/etc/systemd/network/99-dhcp.network`), so the
`.network` file above is only needed for something else: a file with a lower number wins for the interfaces it matches.

### What is in it

`dbus kmod iputils-ping openssh-server curl python3`, the kernel, the headers, `zfs-dkms zfsutils-linux zfs-zed`,
`gdisk dosfstools mdadm kexec-tools efibootmgr e2fsprogs nvme-cli procps less zstd xz-utils`, and the firmware of
network cards that cannot come up without it (`firmware-linux-free`, `firmware-realtek`, `firmware-bnx2`,
`firmware-bnx2x`). The build toolchain that dkms needed (compilers, binutils, perl, the headers) is in the image's package
list, so the package-set check holds the image to its plan, and is removed from both stages by `drop` in the stage
table: its files are not in the kit. Documentation, manual pages, locales and the kernel's own initramfs are dropped
the same way; each package's `copyright` file stays, in stage 2. The list of dropped packages is in `kit.json`.

Stage 1 holds the modules of the common network cards (Intel, Realtek, Broadcom, virtio), of the loop device,
squashfs, overlayfs, FAT, NVMe, AHCI and virtio disks, and EFI variables, and the firmware of Realtek and Broadcom
cards: what it needs to get an address and find a stage 2. All other modules are in stage 2 and load once it is
mounted. The `required` lists of the table are checks that the build runs: a module or file missing from the stage
that must hold it fails the build.

## The OS image

`layer0-os` is a root filesystem as a PAX tar (`.tar.gz`), sorted by path, with numeric owners. It holds the
packages above and `grub-pc-bin`, `grub-efi-amd64-bin`, `grub2-common`, `zfs-initramfs`, `systemd-timesyncd`,
`systemd-cryptsetup`, `incus-agent` (for running the root as an Incus virtual machine), CPU microcode, and
the userland of a standard Debian install. Its apt sources are the baseline snapshot for main and updates, and Debian's
live security archive.

What it sets: UTC; `LANG=C.UTF-8`; no `tmp.mount` (`/tmp` is on the root); `RESUME=none` for the initramfs;
`systemd-networkd` enabled; SSH by key only (`/etc/ssh/sshd_config.d/10-layer0.conf`); and `zfs-import-bpool.service`,
which imports a pool named `bpool` by partition UUID without a cache file, as the OpenZFS "Debian root on ZFS" guide
does, when the root is on ZFS. A machine whose boot pool has another name or layout masks that unit.

### Laying it on a disk

This is one sequence among others, not a tested installer. After the pools or filesystems exist and the root is
mounted at `/mnt`:

```sh
tar --numeric-owner --xattrs -xpzf os-....tar.gz -C /mnt
```

then, in a chroot with `/dev`, `/proc` and `/sys` bound in, what makes the root a machine: a host name, `/etc/fstab`
(or the ZFS mount properties), `zgenhostid`, a machine ID (`systemd-machine-id-setup`), a network configuration and
`/etc/resolv.conf` (the image has no resolver configuration), the first account or key, `update-initramfs -c -k all` so
the initramfs holds the machine's pool configuration, and the boot loader (`grub-install`, `update-grub`). The
`layer0-installer` has the tools to create the pools and partitions that come before.

### What is deliberately missing

- **No account, no password and no key.** Only the base system's accounts exist, and root's password is locked. Nobody can
  log in until whoever installs it adds a key or an account.
- **No host keys, no machine ID, no host name.** Every machine makes its own at first boot (the factory's
  `no-machine-identity` check refuses an image that has one). The ZFS host id and pool cache of the build are removed
  too, and so is the dkms module signing key.
- **No boot loader installed.** The OS has GRUB's programs and no `grub.cfg`, no EFI entry and no boot sector.
- **No partitioning or pool layout.** The images carry `gdisk`, `zpool` and the rest, and no opinion on how a disk is
  laid out. The one trace of a convention is the `bpool` unit above.
- **No network configuration in the OS image.** The machine needs its own. The installer has DHCP and nothing else.
- **No VPN, cloud or management agent.** An image that needs one is defined in the user's own repository. `layer0-os` can be
  its parent; an installer in two stages cannot be one (a child's additions belong to one of the stages), so the
  installer's definition is copied and extended.

## Licences

Facts about what the images contain. The images are Debian packages from the pinned snapshot; each package is under
its own licences, in its `copyright` file (`usr/share/doc/<package>/copyright`, in both images; the SBOM lists every package and its version). The
[LICENSE](../LICENSE) of this repository covers the files of this repository, not the packages in the images.

- **The kernel** is Debian's `linux-image-amd64` line, licensed under GPL-2.0 with the kernel's syscall exception.
- **OpenZFS** is licensed under CDDL-1.0. The kernel module is not part of the kernel image: dkms builds it at image
  build time, from Debian's `zfs-linux` source package (`zfs-dkms`), against the headers of the installed kernel, and
  installs it as a separate loadable module, `updates/dkms/zfs.ko`, which the kernel loads when it is asked to. The
  userland (`zfsutils-linux` and the rest) is separate programs. dkms signs the module with a key it makes during the
  build; that key is deleted from the image and is not one of the kernel's built-in trusted keys, so a machine that
  requires module signatures (Secure Boot with the kernel locked down) will not load the module.
- **Firmware and microcode** come from Debian's `non-free-firmware` component: `firmware-realtek`, `firmware-bnx2` and
  `firmware-bnx2x` in both images, `intel-microcode` and `amd64-microcode` in the OS image. These are binary files
  under their vendors' licences, each of which Debian redistributes under its own terms. `firmware-linux-free` is from
  `main`. The `copyright` file of each package has the text.
- **GRUB** (in the OS image) and the rest of the userland are free software under their packages' licences.
