# The Android images

Two Incus container images for Android work. Neither holds any part of the Android SDK, so neither can build an
app or start an emulator until you have run one command that downloads the SDK from Google to your machine.

| Image | Built on | What it is for |
|---|---|---|
| `runner-android` | `runner` | a GitHub Actions job that builds an Android app and drives it on an emulator |
| `emulator` | `base` | one Android emulator in one container, started by a systemd service |

## Why the SDK is not in them

The [Android SDK licence](https://developer.android.com/studio/terms) (section 3.4) does not let anyone
redistribute the SDK or a part of it. That covers the command-line tools, platform-tools, build-tools, platforms,
the NDK, the emulator and its system images, and a virtual device or snapshot made from them. Google's licence
text is not copied here either: the install tool reads it, and everything else it needs to write a
`package.xml`, from Google's repository when you run it.

[Maestro](https://github.com/mobile-dev-inc/maestro) is not in `runner-android` for a similar reason. Its source is
Apache-2.0, but its release zip also holds `simulator-server`, a proprietary program whose
[licence](https://github.com/mobile-dev-inc/simulator-server-releases/blob/main/LICENSE) allows it to be distributed only
as a part of Maestro's own releases. `maestro-install` downloads the pinned release on your machine.

## What they hold

Both images:

- a Java runtime (Debian's `default-jre-headless`) and the shared libraries an emulator without a window loads;
- `android-sdk-install` and its list of packages, `/etc/android-sdk/packages.json`;
- `android-avd-create`, which makes a virtual device and its quickboot snapshot;
- `/etc/android-emulator/flags`, the flags a snapshot is taken and loaded with;
- an account in the group `kvm`: `runner` (also in `video` and `plugdev`) or `emulator`.

`runner-android` adds `maestro-install` and its pin, `/etc/maestro/release.json`. `emulator` adds
`android-emulator.service`.

## A working emulator

You need an Incus host with `/dev/kvm`, about 20 GB of disk and 6 GB of free memory. The image is the two files the
factory builds, `emulator-*.incus.tar.gz` and `emulator-*.rootfs.squashfs`.

```sh
incus image import emulator-*.incus.tar.gz emulator-*.rootfs.squashfs --alias emulator
incus launch emulator phone
# /dev/kvm, for the image's own kvm group
incus config device add phone kvm unix-char source=/dev/kvm gid="$(incus exec phone -- getent group kvm | cut -d: -f3)"

incus exec phone -- sudo -Hu emulator android-sdk-install                     # prints Google's licence, downloads nothing
incus exec phone -- sudo -Hu emulator android-sdk-install --accept-licenses   # you accept it: about 3 GB from Google
incus exec phone -- sudo -Hu emulator android-avd-create android-37           # a device and its snapshot: some minutes
incus exec phone -- systemctl start android-emulator
```

From now on the service starts the device at every boot of the instance. Until there is an SDK and a device, the
service does not run, and says in its journal which of the commands above is next.

To reach the device from the host, forward the port its `adbd` listens on:

```sh
incus config device add phone adb proxy listen=tcp:127.0.0.1:5555 connect=tcp:127.0.0.1:5555
adb connect 127.0.0.1:5555
```

Keep that address private. These system images ask for no key, so whoever reaches the port controls the device.

With more than one device in an instance, name the one to start: `incus config set phone user.avd=android-37`, then
restart the service. A name that is not a device there is an error in the journal, not another device.

## A GitHub Actions job

`runner-android` is `runner` with the pieces above, and everything goes in the account `runner`. The SDK's place,
`~/.android/sdk`, is where `android-actions/setup-android` looks when no variable names another.

```sh
sudo -Hu runner android-sdk-install                     # prints the licence and stops: read it first
sudo -Hu runner android-sdk-install --accept-licenses
sudo -Hu runner maestro-install                         # ~/.maestro/bin/maestro
sudo -Hu runner android-avd-create test --cores 4 --ram 4096
```

Doing this in every job downloads about 3.5 GB each time, so do it once in an image of your own (next section).
What a workflow then needs to know:

- Nothing in the image sets `ANDROID_HOME`: set it to `/home/runner/.android/sdk`.
- `android-actions/setup-android` downloads its own version of the command-line tools unless
  `cmdline-tools-version` is the build the list installs: `17093898`, which is a link to it.
- `reactivecircus/android-emulator-runner` uses the device that is there with `avd-name: test` and
  `force-avd-creation: false`. Give it the flags of `/etc/android-emulator/flags` and `-no-snapshot-save` in
  `emulator-options`. If you set `cores` or `ram-size`, use the values the device was made with: an emulator
  refuses a snapshot taken with other hardware and boots cold, which takes minutes instead of seconds.

## An image of your own, with the SDK in it

Accepting the licence lets you use the SDK. It does not let you publish an image that has it, so keep such an image
private. Build it from a running instance, because taking the snapshot needs a booted system with `/dev/kvm`:

```sh
# after the commands of "A working emulator", in the instance `phone`
incus exec phone -- systemctl stop android-emulator
# the keys adb and the emulator made here must not be the same in every copy
incus exec phone -- sh -c 'rm -f /home/emulator/.android/adbkey* /home/emulator/.emulator_console_auth_token'
incus exec phone -- cloud-init clean --logs --machine-id
incus stop phone
incus publish phone --alias emulator-with-sdk
```

An instance of `emulator-with-sdk` needs only the `kvm` device. Take the snapshot on the kind of machine that will
run it: the emulator can refuse one that was taken on another CPU model.

## Your own list of packages

`/etc/android-sdk/packages.json` is a default. Replace it, or name another with `--packages`:

```json
{
  "schema": 1,
  "repository": "https://dl.google.com/android/repository/",
  "packages": {
    "ndk;27.1.12297006": {
      "version": "27.1.12297006",
      "url": "https://dl.google.com/android/repository/android-ndk-r27b-linux.zip",
      "sha256": "33e16af1a6bbabe12cad54b2117085c07eab7e4fa67cdd831805f0e94fd826c1"
    }
  }
}
```

A key is the package's SDK path and `version` its revision. Google publishes both, with the zip's name and its sha1,
in [`repository2-3.xml`](https://dl.google.com/android/repository/repository2-3.xml) and, for system images,
`sys-img/<tag>/sys-img2-3.xml`. An entry needs a `sha256` (compute it from your own download) or that `sha1`. `links`
are extra names for the package below the SDK root.

The tool checks every checksum before it unpacks anything, and replaces a package only once the new one is whole. It
does not use `sdkmanager`, which installs only a package's newest version. When Google replaces a version, its zip
stays, but the manifest no longer lists it: the tool then says so and takes the package's description from the
version that is listed.

`android-sdk-install --list` shows what is on the list and what is installed. An NDK, CMake and older platforms are
not on the default list. Gradle downloads what a build asks for and the SDK lacks, since the licence is recorded in the
SDK's `licenses` directory.

## How the pins move

`runner-android/files/etc/android-sdk/packages.json`, its subset in `emulator/files/etc/android-sdk/`, and
`runner-android/files/etc/maestro/release.json` are bumped by hand. They are not in `lock.json`, because that file
lists what the images contain, and these are files the images do not contain. The tests check that the two lists agree.

## What has been tested

- The unit tests run the tools against a local server and a stand-in SDK.
- In a plain Debian 13 container with the same packages and files, the tools installed the default lists from Google
  and Maestro from its release page; `sdkmanager` and Maestro ran, and Android 37.2 booted without acceleration.
- In the same container with `/dev/kvm`, on 8 cores, `android-avd-create` made a device with the default system image
  (Android 37.2) and its snapshot loaded: 84 seconds for the cold boot, 35 from the snapshot. Without `/dev/kvm` the
  emulator saves a snapshot it then cannot load, which the tool reports as the failure it is.
- This repository's CI boots both images in Incus, without the SDK in them.
