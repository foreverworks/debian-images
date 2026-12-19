"""The workflows and the action that build every family: the shape a ruleset and a release rely on.

The files are read as text, as scripts/policy.py reads them; what each rule protects is named in the test.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
ACTION = ROOT / ".github" / "actions" / "build-family" / "action.yml"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def job_text(workflow: str, job: str) -> str:
    """The lines of one job of a workflow, from its key to the next job's."""
    lines = workflow.splitlines()
    start = lines.index(f"  {job}:")
    end = next((index for index in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:", lines[index])), len(lines))
    return "\n".join(lines[start:end])


class CiTests(unittest.TestCase):
    ci = read(WORKFLOWS / "ci.yml")

    def test_the_required_checks_keep_their_names(self) -> None:
        # The ruleset `protect main` requires these two names.
        self.assertIn("    name: static checks\n", job_text(self.ci, "static"))
        self.assertIn("    name: build and test every image\n", job_text(self.ci, "images"))
        names = re.findall(r"^    name: build and test every image$", self.ci, flags=re.MULTILINE)
        self.assertEqual(len(names), 1)

    def test_the_last_job_fails_unless_every_family_succeeded(self) -> None:
        last = job_text(self.ci, "images")
        self.assertIn("needs: [matrix, family]", last)
        self.assertIn("always()", last)  # also when a family failed, was cancelled or was skipped
        self.assertIn("needs.family.result", last)
        self.assertIn('!= success', last)
        self.assertNotIn("continue-on-error", self.ci)

    def test_the_families_come_from_the_definition_and_do_not_stop_each_other(self) -> None:
        family = job_text(self.ci, "family")
        self.assertIn("fromJSON(needs.matrix.outputs.families)", family)
        self.assertIn("fail-fast: false", family)
        self.assertIn("uses: ./.github/actions/build-family", family)
        self.assertIn("scripts/images.py families", job_text(self.ci, "matrix"))

    def test_nothing_in_it_writes(self) -> None:
        self.assertNotRegex(self.ci, r"(?m)^\s+[a-z-]+: write")


class ReleaseTests(unittest.TestCase):
    release = read(WORKFLOWS / "release.yml")

    def test_every_family_builds_with_the_same_action_and_uploads_its_own_output(self) -> None:
        build = job_text(self.release, "build")
        self.assertIn("uses: ./.github/actions/build-family", build)
        self.assertIn("fromJSON(needs.matrix.outputs.families)", build)
        self.assertIn("name: images-${{ matrix.family }}", build)
        self.assertIn("path: work/out", build)

    def test_the_job_that_builds_holds_no_write_token_and_the_one_that_writes_never_builds(self) -> None:
        for job in ("matrix", "build"):
            self.assertNotRegex(job_text(self.release, job), r"(?m)^\s+[a-z-]+: write")
        publish = job_text(self.release, "publish")
        self.assertNotIn("build-family", publish)
        self.assertNotIn("scripts/factory build", publish)
        self.assertIn("needs: build", publish)
        self.assertIn("pattern: images-*", publish)
        self.assertIn("scripts/release ghcr.io/foreverworks work/out/images-*", publish)
        self.assertIn("RELEASE: github-release://${{ github.repository }}@${{ github.ref_name }}", publish)

    def test_the_tag_is_checked_before_any_family_builds(self) -> None:
        self.assertIn("is not vMAJOR.MINOR.PATCH", job_text(self.release, "matrix"))
        self.assertIn("needs: matrix", job_text(self.release, "build"))


class ActionTests(unittest.TestCase):
    action = read(ACTION)

    def test_the_steps_run_in_the_order_the_family_needs(self) -> None:
        steps = [
            "System packages",
            "cosign-installer",
            "scripts/factory install",
            "Incus on this runner",
            "scripts/factory vm",
            "scripts/factory plan --snapshot lock",
            'scripts/factory fetch work/plan.json "$@"',
            'scripts/factory build work/plan.json --out work/out "$@"',
            'scripts/factory test work/out "$@"',
            "scripts/factory verify",
        ]
        positions = [self.action.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))

    def test_every_family_gets_what_its_checks_need(self) -> None:
        self.assertIn("incus) packages=", self.action)
        self.assertIn("incus admin init --minimal", self.action)
        self.assertIn("DOCKER-USER", self.action)
        self.assertIn("layer0) packages=", self.action)
        self.assertIn("zstd", self.action)
        self.assertIn("/dev/kvm", self.action)
        self.assertIn('--vm-image "$VM_IMAGE"', self.action)

    def test_each_family_builds_only_its_own_images_and_verifies_every_artifact(self) -> None:
        self.assertIn("scripts/images.py family", self.action)
        self.assertIn("scripts/images.py artifacts work/out", self.action)
        self.assertIn("--require-checks --lock lock.json --definition factory.toml", self.action)


class NightlyTests(unittest.TestCase):
    nightly = read(WORKFLOWS / "nightly.yml")

    def test_it_stays_in_the_docker_family(self) -> None:
        self.assertIn("FAMILY: docker", self.nightly)
        self.assertIn('scripts/images.py plan work/plan.json --family "$FAMILY"', self.nightly)
        self.assertIn('scripts/factory fetch work/plan.json "$@"', self.nightly)
        self.assertIn('scripts/factory build work/plan.json --out work/out "$@"', self.nightly)


class SnapshotTests(unittest.TestCase):
    snapshot = read(WORKFLOWS / "snapshot.yml")

    def test_the_release_it_plans_against_is_a_version_release(self) -> None:
        self.assertNotIn("gh release view", self.snapshot)
        self.assertIn("scripts/release_next.py newest", self.snapshot)


if __name__ == "__main__":
    unittest.main()
