"""scripts/release against stubs of the factory, cosign, oras and gh: what it runs, in which order, and when it stops.

The output directories are made up as in test_families.py: one per family, core in each of them.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_families as fixtures

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"

FACTORY = """#!/bin/sh
echo "factory $*" >> "$CALLS"
case "$*" in
  *"$FAIL_ON"*) [ -z "$FAIL_ON" ] || { echo "stub: failing $*" >&2; exit 1; } ;;
esac
"""
COSIGN = """#!/bin/sh
echo "cosign $*" >> "$CALLS"
if [ "$1" = sign-blob ]; then
  while [ "$#" -gt 0 ]; do
    [ "$1" != --bundle ] || echo bundle > "$2"
    shift
  done
fi
"""
ORAS = """#!/bin/sh
echo "oras $*" >> "$CALLS"
"""
GH = """#!/bin/sh
echo "gh $*" >> "$CALLS"
if [ "$1 $2" = "release view" ]; then
  [ -z "${GH_DOWN:-}" ] || { echo "HTTP 502" >&2; exit 1; }
  echo core.tar.gz
  [ -z "${HELD_INDEX:-}" ] || echo images.json
fi
if [ "$1 $2" = "release download" ]; then
  [ -n "${HELD_INDEX:-}" ] || exit 1
  while [ "$#" -gt 0 ]; do
    [ "$1" != --dir ] || cp "$HELD_INDEX" "$2/images.json"
    shift
  done
fi
"""

RELEASE = "github-release://example/images@v0.2.0"
SIGNER = "https://github.com/example/images/.github/workflows/release.yml@refs/tags/v0.2.0"


class ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("release", "jobs.sh", "images.py", "lockpin.py"):
            shutil.copy(SCRIPTS / name, scripts / name)
        (scripts / "factory").write_text(FACTORY, encoding="utf-8")
        (scripts / "factory").chmod(0o755)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, text in (("cosign", COSIGN), ("oras", ORAS), ("gh", GH)):
            (bin_dir / name).write_text(text, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        self.bin = bin_dir
        (self.root / "factory.toml").write_text(fixtures.DEFINITION, encoding="utf-8")
        lock = dict(fixtures.LOCK)
        (self.root / "lock.json").write_text(json.dumps(lock), encoding="utf-8")
        self.docker, self.incus, self.layer0 = (self.root / "out" / name for name in ("docker", "incus", "layer0"))
        for directory in (self.docker, self.incus, self.layer0):
            directory.mkdir(parents=True)
        self.core, self.core_digest = fixtures.add_file(self.docker, "core", "tar.gz", b"core")
        fixtures.add_layout(self.docker, "debian", "d" * 64)
        fixtures.add_layout(self.docker, "node-26", "e" * 64)
        fixtures.write_plan(self.docker, ["core", "debian", "node-26"])
        fixtures.add_file(self.incus, "core", "tar.gz", b"core")
        _, self.base = fixtures.add_incus(self.incus, "base", b"m", b"r")
        _, self.runner = fixtures.add_incus(self.incus, "runner", b"m2", b"r2")
        fixtures.write_plan(self.incus, ["core", "base", "runner"])
        fixtures.add_file(self.layer0, "core", "tar.gz", b"core")
        _, self.kit = fixtures.add_file(self.layer0, "layer0-installer", "tar", b"kit")
        _, self.os = fixtures.add_file(self.layer0, "layer0-os", "tar.gz", b"os")
        fixtures.write_plan(self.layer0, ["core", "layer0-installer", "layer0-os"])

    def release(self, *, release: str = RELEASE, sign: str = "keyless", fail_on: str = "", held: str = "") -> tuple[int, list[str], str]:
        calls = self.root / "calls"
        calls.write_text("", encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "FAIL_ON": fail_on,
            "SIGN": sign,
            "RELEASE": release,
            "LOCK": str(self.root / "lock.json"),
            "DEFINITION": str(self.root / "factory.toml"),
        }
        if held:
            env["HELD_INDEX"] = held
        result = subprocess.run(
            [str(self.root / "scripts" / "release"), "ghcr.io/example", str(self.docker), str(self.incus), str(self.layer0)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
        )
        return result.returncode, calls.read_text(encoding="utf-8").splitlines(), result.stderr + result.stdout

    @staticmethod
    def first(calls: list[str], start: str) -> int:
        return next(index for index, line in enumerate(calls) if line.startswith(start))

    def test_everything_in_order_signed(self) -> None:
        code, calls, output = self.release()
        self.assertEqual(code, 0, output)
        publish_oci = [c for c in calls if c.startswith("factory publish") and "oci://" in c]
        self.assertEqual(
            sorted(publish_oci),
            [
                f"factory publish {self.docker} --image debian --to oci://ghcr.io/example/debian",
                f"factory publish {self.docker} --image node-26 --to oci://ghcr.io/example/node",
            ],
        )
        publish_files = [c for c in calls if c.startswith("factory publish") and "github-release://" in c]
        self.assertEqual(
            publish_files,
            [
                f"factory publish {self.docker} --image core --to {RELEASE} --sign keyless",
                f"factory publish {self.incus} --image base --image runner --to {RELEASE} --sign keyless",
                f"factory publish {self.layer0} --image layer0-installer --image layer0-os --to {RELEASE} --sign keyless",
            ],
        )
        verifies = [c for c in calls if c.startswith("factory verify") and RELEASE in c]
        flags = "--require-checks --lock {lock} --definition {definition} --require-signature --certificate-identity {signer} --certificate-oidc-issuer https://token.actions.githubusercontent.com".format(
            lock=self.root / "lock.json", definition=self.root / "factory.toml", signer=SIGNER
        )
        self.assertEqual(
            sorted(verifies),
            sorted(
                f"factory verify {RELEASE} --pull --artifact sha256:{digest} {flags}"
                for digest in (self.core_digest, self.base, self.runner, self.kit, self.os)
            ),
        )
        oci_verifies = [c for c in calls if c.startswith("factory verify oci://")]
        self.assertEqual(len(oci_verifies), 2)
        self.assertTrue(all("--pull --require-checks" in c for c in oci_verifies))

        last_oci_verify = max(index for index, c in enumerate(calls) if c.startswith("factory verify oci://"))
        first_release_publish = self.first(calls, f"factory publish {self.docker} --image core")
        last_release_verify = max(index for index, c in enumerate(calls) if c.startswith("factory verify github-release://"))
        first_sign = self.first(calls, "cosign sign --yes")
        sign_blob = self.first(calls, "cosign sign-blob")
        bundle_upload = self.first(calls, "gh release upload v0.2.0 ")
        first_tag = self.first(calls, "oras tag")
        self.assertLess(max(index for index, c in enumerate(calls) if c in publish_oci), last_oci_verify)
        self.assertLess(last_oci_verify, first_release_publish)
        self.assertLess(first_release_publish, last_release_verify)
        self.assertLess(last_release_verify, first_sign)
        self.assertLess(first_sign, sign_blob)
        self.assertLess(sign_blob, bundle_upload)
        self.assertLess(bundle_upload, first_tag)

        self.assertEqual(
            sorted(c.split()[-1] for c in calls if c.startswith("cosign sign --yes")),
            ["ghcr.io/example/debian@sha256:" + "d" * 64, "ghcr.io/example/node@sha256:" + "e" * 64],
        )
        uploads = [c for c in calls if c.startswith("gh release upload")]
        self.assertEqual(len(uploads), 2)
        self.assertIn("images.json.sigstore.json", uploads[0])
        self.assertTrue(uploads[1].split()[4].endswith("/images.json"), uploads[1])
        self.assertIn("--repo example/images", uploads[1])
        tags = [c for c in calls if c.startswith("oras tag")]
        self.assertEqual(len(tags), 2)
        self.assertIn("ghcr.io/example/debian@sha256:" + "d" * 64, tags[0])

    def test_core_of_the_other_families_is_not_published(self) -> None:
        _, calls, _ = self.release()
        self.assertEqual([c for c in calls if "--image core" in c and str(self.docker) not in c], [])
        self.assertEqual(len([c for c in calls if c.startswith("factory publish") and "--image core" in c]), 1)

    def test_unsigned_release(self) -> None:
        code, calls, output = self.release(sign="none")
        self.assertEqual(code, 0, output)
        self.assertEqual([c for c in calls if c.startswith("cosign")], [])
        self.assertEqual(len([c for c in calls if c.endswith("--sign none")]), 3)
        self.assertTrue(all("--require-signature" not in c for c in calls))
        uploads = [c for c in calls if c.startswith("gh release upload")]
        self.assertEqual(len(uploads), 1)
        self.assertNotIn("sigstore", uploads[0])

    def test_nothing_moves_when_the_registry_verification_fails(self) -> None:
        code, calls, _ = self.release(fail_on="verify oci://ghcr.io/example/node")
        self.assertEqual(code, 1)
        self.assertEqual([c for c in calls if "github-release://" in c or c.startswith(("cosign", "oras", "gh"))], [])

    def test_nothing_moves_when_a_file_does_not_verify_from_the_release(self) -> None:
        code, calls, _ = self.release(fail_on=f"--artifact sha256:{self.kit}")
        self.assertEqual(code, 1)
        self.assertEqual([c for c in calls if c.startswith(("cosign", "oras", "gh"))], [])

    def test_a_failed_publish_of_a_file_image_stops_before_the_next(self) -> None:
        code, calls, _ = self.release(fail_on=f"publish {self.incus}")
        self.assertEqual(code, 1)
        self.assertEqual([c for c in calls if str(self.layer0) in c], [])
        self.assertEqual([c for c in calls if c.startswith(("cosign", "oras", "gh"))], [])

    def test_a_complete_release_is_left_as_it_is(self) -> None:
        code, calls, _ = self.release()
        self.assertEqual(code, 0)
        written = self.root / "held-images.json"
        document = json.loads(
            subprocess.run(
                ["python3", str(self.root / "scripts" / "images.py"), "index", "--tag", "v0.2.0", "--lock", str(self.root / "lock.json"),
                 "--definition", str(self.root / "factory.toml"), "--registry", "ghcr.io/example",
                 str(self.docker), str(self.incus), str(self.layer0)],
                capture_output=True, text=True, check=True,
            ).stdout
        )
        written.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        code, calls, output = self.release(held=str(written))
        self.assertEqual(code, 0, output)
        self.assertEqual([c for c in calls if c.startswith("gh release upload")], [])
        self.assertEqual([c for c in calls if c.startswith("cosign sign-blob")], [])
        self.assertEqual(len([c for c in calls if c.startswith("oras tag")]), 2)

    def test_a_different_images_json_on_the_release_stops_before_the_tags(self) -> None:
        other = self.root / "other.json"
        other.write_text("{}\n", encoding="utf-8")
        code, calls, output = self.release(held=str(other))
        self.assertEqual(code, 1)
        self.assertIn("differs", output)
        self.assertEqual([c for c in calls if c.startswith(("oras", "gh release upload"))], [])

    def test_assets_that_cannot_be_listed_stop_before_anything_is_uploaded(self) -> None:
        with mock.patch.dict(os.environ, {"GH_DOWN": "1"}):
            code, calls, output = self.release()
        self.assertEqual(code, 1)
        self.assertIn("could not be listed", output)
        self.assertEqual([c for c in calls if c.startswith(("oras", "gh release upload", "cosign sign-blob"))], [])

    def test_without_a_release_only_the_oci_images_go(self) -> None:
        code, calls, output = self.release(release="")
        self.assertEqual(code, 0, output)
        self.assertIn("RELEASE is empty", output)
        self.assertEqual([c for c in calls if "github-release://" in c or c.startswith("gh")], [])
        self.assertEqual(len([c for c in calls if c.startswith("oras tag")]), 2)

    def test_a_bad_release_or_sign(self) -> None:
        self.assertEqual(self.release(release="https://example.com")[0], 2)
        self.assertEqual(self.release(sign="maybe")[0], 2)


if __name__ == "__main__":
    unittest.main()
