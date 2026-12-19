# What the catalog does not do yet

`base`, `runner` and `stack` are defined in `factory.toml`, locked in `lock.json` and built locally with
debian-image-factory 0.9.0 (checked at its `origin/main`, e8ac952). `base` is complete. `runner` and `stack` plan,
build and pass every check the factory can run on them, but the gaps below keep them from being published, and
`runner` is partial. Nothing here is worked around: where the factory lacks something, the image goes without it
or says so.

## In the factory

Each item names the file and line in `foreverworks/debian-image-factory` where the gap sits.

### 1. `locked-inputs` cannot run on an Incus image, so `runner` and `stack` can never be good

The checks an image needs are its kind's set plus `locked-inputs` as soon as it installs lock entries
(`src/debian_image_factory/definition.py:503-505`). For an Incus image the check has no implementation:
`run_incus_checks` (`checks/command.py:547`) reads the dpkg status in its `inside` set (`:564`) and dispatches
only package-set, no-machine-identity, sbom-complete, no-build-snapshot, ancestry and the two Incus-host checks
(`:572-616`). Anything else falls through to the fallback at `checks/command.py:920`, which reports
`locked-inputs not run: not a built-in check this release runs`.

`runner` and `stack` install lock entries (Docker, Tailscale and GitHub's `.deb` files, Node.js), so a
required check never gets a result. They stay candidates: `verify --require-checks` cannot pass for them, and a
plan would rebuild them every time. `base` installs no lock entry and is not affected. Dropping the check for
these two with a `[checks]` override would hide the one check that proves the vendor `.deb` files are installed
at their locked versions, so it is not done.

What it needs: a branch for `LOCKED_INPUTS` in `run_incus_checks`, reading the apt entries from the dpkg status
(as `boot_kind_locked_inputs` does, `checks/command.py:718`) and running a module's probe in the image. For a
probe, the rootfs can be imported as a container, as the OS root is (`checks/command.py:731`).

### 2. `builtin:file` refuses a tarball that has a `./` entry, so the Actions runner is not in `runner`

GitHub's `actions-runner-linux-x64-<version>.tar.gz` starts with a `./` member. `member_parts`
(`build/file_install.py:44-55`) drops empty and `.` parts and then raises `empty member name` when none is left
(`:53-54`), and `unpack` calls it for every member (`:164`), so the build of the image stops with
`file_install: '.': empty member name`. A root entry should be skipped, as a member that strips to nothing is
(`:165-166`).

Until then `runner` has the account, the libraries and the tools a job needs, and no Actions runner: the job's
own registration downloads it. To put it back once the factory takes the tarball, add

```toml
[modules.actions-runner]
use = "builtin:file"
path = "/home/runner/actions-runner"
unpack = true
```

to `factory.toml`, an `actions-runner` entry to `lock.json` (module `actions-runner`, `used_by` `["runner"]`, the
release's `sha256`, url `https://github.com/actions/runner/releases/download/v{version}/actions-runner-linux-x64-{version}.tar.gz`),
and a `chown -R runner:runner /home/runner` to `runner/hooks/runner.sh` after `useradd`.

### 3. The boot checks need an Incus host

`incus-boot` and `two-clones` import the image into an Incus server (`checks/incus_host.py`). They did not run
for `base`, `runner` or `stack` here: this box has no `incus`, no `/dev/kvm` and no QEMU, and the factory's
`scripts/incus-vm` would boot a VM on TCG without KVM. The other checks passed (see below). CI's runners have no
Incus host either, so a release of an Incus image needs a runner that has one.

### 4. A vendor repository that keeps one version breaks its pin within days

`builtin:deb` requires the locked version to be in the signed `Packages` index (`vendordeb.py:225`). GitHub's CLI
repository lists only its newest `gh`, so the version this catalog started from (2.105.0, from the
lock the images were first defined with) was gone from the index within days and the plan failed until it moved to 2.106.0 with
`lock checksums --entry gh`. Docker's and Tailscale's indices keep several versions. A Renovate pull request for
`gh` must merge soon after it opens, or the plan fails.

## In this repository

### 5. The scripts know OCI images and the core tarball only

`scripts/images.py` (`read_layouts`, `repository_of`, `tags_of`), `scripts/release` and the verify loop of
`.github/workflows/ci.yml` read `.oci` layouts and `core-*.tar.gz`. The Incus artifacts (`*.incus.tar.gz` and
`*.rootfs.squashfs`) are built and checked by the factory in CI, but they are not verified there and not
published: the factory can publish them to a `github-release://` target, and nothing here asks it to. This waits
on item 1 (a release must verify with `--require-checks`) and on the decision of where Incus images are served.

### 6. The snapshot feed

`renovate.json` reads `debian-snapshot.json` and `debian-security-snapshot.json` from the `snapshot-feed` branch of
this repository. The branch is not carried over: it is one orphan commit that `snapshot.yml` rewrites, and DESIGN.md
section 4 says how it is seeded. Seed it when the workflows are switched on.

## Left out on purpose

These are not factory gaps. The images this catalog started from carry more than a generic catalog should.

- `runner` has no per-repository cache volume script (`runner-cache`) and no packages that only one project's jobs
  use (`postgresql-client-17`, `age`, `poppler-utils`). A consumer adds them in an image of its own on `runner`.
- `runner-android` and `emulator` hold no part of the Android SDK, and `runner-android` does not hold Maestro: their
  licences do not let this repository redistribute them. The images carry tools that install them on the user's
  machine ([android.md](android.md)).
- `stack` keeps `tailnet-join`, which joins a Tailscale network with an auth key an instance's first boot supplies.
  It names no network and holds no key.
