# What the catalog does not do yet

Every image of `factory.toml` is built, checked and booted in this repository's CI. What is left:

## A vendor repository that keeps one version breaks its pin within days

`builtin:deb` requires the locked version to be in the signed `Packages` index (`vendordeb.py:225`). GitHub's CLI
repository lists only its newest `gh`, so the version this catalog started from (2.105.0, from the
lock the images were first defined with) was gone from the index within days and the plan failed until it moved to 2.106.0 with
`lock checksums --entry gh`. Docker's and Tailscale's indices keep several versions. A Renovate pull request for
`gh` must merge soon after it opens, or the plan fails.

## The snapshot feed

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
