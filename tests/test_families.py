"""The families, the artifacts of an output directory, where each is published from, and images.json.

The definition here holds one image of every kind the factory builds, so the code that handles the installer
and the OS root is checked without a definition that has them: files made up in a temporary directory stand in
for a build's output.
"""

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import images

DEFINITION = """
schema = 1
[debian]
suite = "trixie"
[images.core]
kind = "core"
[images.debian]
kind = "oci"
parent = "core"
[images.node-26]
kind = "oci"
parent = "debian"
[images.base]
kind = "incus"
parent = "core"
[images.runner]
kind = "incus"
parent = "base"
[images.layer0-installer]
kind = "installer"
parent = "core"
[images.layer0-os]
kind = "os"
parent = "core"
"""

LOCK: dict[str, object] = {
    "debian_snapshots": {"debian": "20261121T203158Z", "debian-security": "20261121T005332Z"},
    "inputs": {
        "debian-image-factory": {"version": "0.10.0", "url": "https://example.com/{version}", "sha256": "a" * 64},
        "node-26": {"version": "26.13.1", "url": "https://example.com/{version}", "sha256": "a" * 64},
    },
}


def definition() -> dict[str, object]:
    return images.parse_definition(DEFINITION)


def identity_of(image: str) -> str:
    return hashlib.sha256(image.encode()).hexdigest()


def write_plan(out: Path, names: list[str]) -> None:
    table = {name: {"identity": identity_of(name), "state": "build"} for name in names}
    (out / "plan.json").write_text(json.dumps({"images": table}), encoding="utf-8")


def stem(image: str, digest: str) -> str:
    return f"{image}-trixie-amd64-{identity_of(image)[:16]}-{digest[:12]}"


def add_file(out: Path, image: str, extension: str, content: bytes, records: bool = True) -> tuple[str, str]:
    """A file artifact: its name carries its sha256, and its records file is named by it. (name, sha256)."""
    digest = hashlib.sha256(content).hexdigest()
    name = f"{stem(image, digest)}.{extension}"
    (out / name).write_bytes(content)
    if records:
        (out / f"{digest}.intoto.jsonl").write_text("records\n", encoding="utf-8")
    return name, digest


def add_incus(out: Path, image: str, metadata: bytes, rootfs: bytes, records: bool = True) -> tuple[str, str]:
    """An Incus image: two files named by the fingerprint, which is the sha256 of both one after the other."""
    fingerprint = hashlib.sha256(metadata + rootfs).hexdigest()
    base = stem(image, fingerprint)
    (out / f"{base}.incus.tar.gz").write_bytes(metadata)
    (out / f"{base}.rootfs.squashfs").write_bytes(rootfs)
    if records:
        (out / f"{fingerprint}.intoto.jsonl").write_text("records\n", encoding="utf-8")
    return f"{base}.incus.tar.gz", fingerprint


def add_layout(out: Path, image: str, digest: str) -> str:
    name = f"{stem(image, digest)}.oci"
    (out / name).mkdir()
    (out / name / "index.json").write_text(json.dumps({"manifests": [{"digest": f"sha256:{digest}"}]}), encoding="utf-8")
    (out / f"{digest}.intoto.jsonl").write_text("records\n", encoding="utf-8")
    return name


class FamilyTests(unittest.TestCase):
    def test_every_kind_has_a_family(self) -> None:
        self.assertEqual(
            {kind: images.family_of_kind(kind) for kind in ("core", "oci", "incus", "installer", "os")},
            {"core": "docker", "oci": "docker", "incus": "incus", "installer": "layer0", "os": "layer0"},
        )

    def test_a_kind_nobody_builds_yet_is_refused(self) -> None:
        with self.assertRaisesRegex(images.ImageError, "unknown image kind tarball"):
            images.family_of_kind("tarball")

    def test_the_families_with_images_in_workflow_order(self) -> None:
        self.assertEqual(images.definition_families(definition()), ["docker", "incus", "layer0"])
        only_oci = images.parse_definition('schema = 1\n[images.core]\nkind = "core"\n[images.x]\nkind = "oci"\nparent = "core"\n')
        self.assertEqual(images.definition_families(only_oci), ["docker"])
        no_docker = images.parse_definition(DEFINITION.replace('kind = "core"', 'kind = "incus"'))
        self.assertEqual(images.definition_families(no_docker), ["docker", "incus", "layer0"])

    def test_docker_has_core_and_the_oci_images_parents_first(self) -> None:
        self.assertEqual(images.family_images(definition(), "docker"), ["core", "debian", "node-26"])

    def test_incus_and_layer0_take_core_along(self) -> None:
        self.assertEqual(images.family_images(definition(), "incus"), ["core", "base", "runner"])
        self.assertEqual(images.family_images(definition(), "layer0"), ["core", "layer0-installer", "layer0-os"])

    def test_a_child_listed_before_its_parent_still_comes_after_it(self) -> None:
        text = DEFINITION.replace(
            '[images.base]\nkind = "incus"\nparent = "core"\n[images.runner]\nkind = "incus"\nparent = "base"',
            '[images.runner]\nkind = "incus"\nparent = "base"\n[images.base]\nkind = "incus"\nparent = "core"',
        )
        self.assertEqual(images.family_images(images.parse_definition(text), "incus"), ["core", "base", "runner"])

    def test_an_ancestor_of_another_family_is_included_but_not_own(self) -> None:
        text = DEFINITION + '[images.odd]\nkind = "incus"\nparent = "layer0-os"\n'
        found = images.parse_definition(text)
        self.assertEqual(images.family_images(found, "incus"), ["core", "base", "runner", "layer0-os", "odd"])
        self.assertEqual(images.own_family_images(found, "incus"), ["base", "runner", "odd"])

    def test_unknown_and_empty_families(self) -> None:
        with self.assertRaisesRegex(images.ImageError, "unknown family arm"):
            images.family_images(definition(), "arm")
        only_oci = images.parse_definition('schema = 1\n[images.core]\nkind = "core"\n')
        with self.assertRaisesRegex(images.ImageError, "no images in the layer0 family"):
            images.family_images(only_oci, "layer0")

    def test_a_missing_parent_and_a_cycle_are_named(self) -> None:
        lost = images.parse_definition('schema = 1\n[images.a]\nkind = "oci"\nparent = "nowhere"\n')
        with self.assertRaisesRegex(images.ImageError, "parent nowhere"):
            images.family_images(lost, "docker")
        loop = images.parse_definition(
            'schema = 1\n[images.a]\nkind = "oci"\nparent = "b"\n[images.b]\nkind = "oci"\nparent = "a"\n'
        )
        with self.assertRaisesRegex(images.ImageError, "cycle"):
            images.family_images(loop, "docker")

    def test_an_image_without_a_kind(self) -> None:
        with self.assertRaisesRegex(images.ImageError, "no kind"):
            images.definition_families(images.parse_definition("schema = 1\n[images.a]\nparent = 'b'\n"))


class PlanFamilyTests(unittest.TestCase):
    PLAN = json.dumps(
        {
            "images": {
                "core": {"state": "reuse", "artifact": "sha256:" + "a" * 64},
                "debian": {"state": "reuse", "artifact": "sha256:" + "b" * 64},
                "base": {"state": "build"},
                "layer0-os": {"state": "wait", "artifact": "sha256:" + "c" * 64},
            }
        }
    )

    def names(self, family: str) -> list[str]:
        full = DEFINITION.replace('[images.node-26]\nkind = "oci"\nparent = "debian"\n', "")
        return images.own_family_images(images.parse_definition(full), family)

    def test_changed_speaks_of_the_family_alone(self) -> None:
        self.assertEqual(
            images.plan_lines(self.PLAN, ["core", "debian"]),
            ["core reuse sha256:" + "a" * 64, "debian reuse sha256:" + "b" * 64, "changed=false"],
        )
        self.assertEqual(images.plan_lines(self.PLAN, ["base"]), ["base build", "changed=true"])
        self.assertEqual(
            images.plan_lines(self.PLAN, ["layer0-os"]), ["layer0-os wait sha256:" + "c" * 64, "changed=false"]
        )

    def test_without_a_family_the_whole_plan_speaks(self) -> None:
        self.assertEqual(images.plan_lines(self.PLAN)[-1], "changed=true")

    def test_an_image_the_plan_lacks_is_an_error(self) -> None:
        with self.assertRaisesRegex(images.ImageError, "no image runner"):
            images.plan_lines(self.PLAN, ["base", "runner"])

    def test_the_family_of_a_definition_names_its_own_images(self) -> None:
        self.assertEqual(self.names("docker"), ["core", "debian"])
        self.assertEqual(self.names("incus"), ["base", "runner"])


class ArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_every_kind_of_artifact_is_listed(self) -> None:
        core, core_digest = add_file(self.out, "core", "tar.gz", b"core")
        os_name, os_digest = add_file(self.out, "layer0-os", "tar.gz", b"os root")
        kit, kit_digest = add_file(self.out, "layer0-installer", "tar", b"kit")
        meta, fingerprint = add_incus(self.out, "base", b"metadata", b"rootfs")
        layout = add_layout(self.out, "debian", "d" * 64)
        write_plan(self.out, ["core", "debian"])
        (self.out / "core.build.log").write_text("log", encoding="utf-8")
        (self.out / f"{kit}.boot-1.serial.log").write_text("log", encoding="utf-8")
        self.assertEqual(
            images.artifact_lines(images.read_artifacts(self.out, definition())),
            [
                f"base incus sha256:{fingerprint} {meta}",
                f"core core sha256:{core_digest} {core}",
                f"debian oci sha256:{'d' * 64} {layout}",
                f"layer0-installer installer sha256:{kit_digest} {kit}",
                f"layer0-os os sha256:{os_digest} {os_name}",
            ],
        )

    def test_an_incus_fingerprint_covers_both_files_and_each_has_its_own_sha256(self) -> None:
        meta, fingerprint = add_incus(self.out, "base", b"metadata", b"rootfs")
        (artifact,) = images.read_artifacts(self.out, definition())
        self.assertEqual(artifact.digest, f"sha256:{fingerprint}")
        self.assertEqual(fingerprint, hashlib.sha256(b"metadatarootfs").hexdigest())
        self.assertEqual(
            sorted(artifact.files),
            sorted(
                [
                    images.FileInfo(meta, hashlib.sha256(b"metadata").hexdigest(), 8),
                    images.FileInfo(meta.replace("incus.tar.gz", "rootfs.squashfs"), hashlib.sha256(b"rootfs").hexdigest(), 6),
                ]
            ),
        )
        self.assertEqual(artifact.records, f"{fingerprint}.intoto.jsonl")

    def test_a_missing_records_file_is_an_error_for_a_file_as_for_a_layout(self) -> None:
        add_file(self.out, "layer0-os", "tar.gz", b"os", records=False)
        with self.assertRaisesRegex(images.ImageError, "records file .* is missing"):
            images.read_artifacts(self.out, definition())

    def test_an_incus_image_without_records_or_rootfs(self) -> None:
        meta, _ = add_incus(self.out, "base", b"m", b"r", records=False)
        with self.assertRaisesRegex(images.ImageError, "records file"):
            images.read_artifacts(self.out, definition())
        (self.out / meta.replace("incus.tar.gz", "rootfs.squashfs")).unlink()
        with self.assertRaisesRegex(images.ImageError, "rootfs .* is missing"):
            images.read_artifacts(self.out, definition())

    def test_a_name_that_does_not_carry_the_digest_is_refused(self) -> None:
        name, _ = add_file(self.out, "layer0-os", "tar.gz", b"os")
        wrong = f"layer0-os-trixie-amd64-{identity_of('layer0-os')[:16]}-{'0' * 12}.tar.gz"
        (self.out / name).rename(self.out / wrong)
        with self.assertRaisesRegex(images.ImageError, "the name says digest"):
            images.read_artifacts(self.out, definition())

    def test_an_image_the_definition_lacks_or_of_another_kind_is_refused(self) -> None:
        add_file(self.out, "stranger", "tar.gz", b"x")
        with self.assertRaisesRegex(images.ImageError, "stranger is not an image of the definition"):
            images.read_artifacts(self.out, definition())
        other = Path(tempfile.mkdtemp(dir=self.out))
        add_file(other, "layer0-installer", "tar.gz", b"x")
        with self.assertRaisesRegex(images.ImageError, "not a installer artifact"):
            images.read_artifacts(other, definition())
        third = Path(tempfile.mkdtemp(dir=self.out))
        add_layout(third, "base", "e" * 64)
        with self.assertRaisesRegex(images.ImageError, "not an oci image"):
            images.read_artifacts(third, definition())

    def test_a_directory_with_no_artifact_is_empty(self) -> None:
        write_plan(self.out, ["core"])
        self.assertEqual(images.read_artifacts(self.out, definition()), [])


class PublishPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.docker, self.incus, self.layer0 = (root / name for name in ("docker", "incus", "layer0"))
        for directory in (self.docker, self.incus, self.layer0):
            directory.mkdir()
        add_file(self.docker, "core", "tar.gz", b"core")
        add_layout(self.docker, "debian", "d" * 64)
        add_layout(self.docker, "node-26", "e" * 64)
        add_file(self.incus, "core", "tar.gz", b"core")
        add_incus(self.incus, "base", b"m", b"r")
        add_incus(self.incus, "runner", b"m2", b"r2")
        add_file(self.layer0, "core", "tar.gz", b"core")
        add_file(self.layer0, "layer0-installer", "tar", b"kit")
        add_file(self.layer0, "layer0-os", "tar.gz", b"os")

    def test_core_is_published_once_from_the_first_directory_and_the_rest_from_their_own(self) -> None:
        self.assertEqual(
            images.publish_lines([self.docker, self.incus, self.layer0], definition()),
            [
                f"{self.docker} oci:debian debian",
                f"{self.docker} oci:node node-26",
                f"{self.docker} release core",
                f"{self.incus} release base runner",
                f"{self.layer0} release layer0-installer layer0-os",
            ],
        )

    def test_the_foreign_ancestor_is_not_published_from_a_directory_that_comes_later(self) -> None:
        lines = images.publish_lines([self.incus, self.layer0], definition())
        self.assertEqual(lines, [f"{self.incus} release base core runner", f"{self.layer0} release layer0-installer layer0-os"])

    def test_a_shared_image_with_two_digests_is_refused(self) -> None:
        for path in self.incus.glob("core-*.tar.gz"):
            path.unlink()
        add_file(self.incus, "core", "tar.gz", b"another core")
        with self.assertRaisesRegex(images.ImageError, "must agree on the images they share"):
            images.publish_lines([self.docker, self.incus], definition())

    def test_a_directory_with_nothing_to_publish_gives_no_line(self) -> None:
        empty = self.docker.parent / "empty"
        empty.mkdir()
        self.assertEqual(images.publish_lines([empty], definition()), [])


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.docker, self.incus, self.layer0 = (root / name for name in ("docker", "incus", "layer0"))
        for directory in (self.docker, self.incus, self.layer0):
            directory.mkdir()
        self.core, self.core_digest = add_file(self.docker, "core", "tar.gz", b"core")
        add_layout(self.docker, "debian", "d" * 64)
        self.meta, self.fingerprint = add_incus(self.incus, "base", b"metadata", b"rootfs")
        add_file(self.incus, "core", "tar.gz", b"core")
        self.kit, self.kit_digest = add_file(self.layer0, "layer0-installer", "tar", b"kit")
        write_plan(self.docker, ["core", "debian"])
        write_plan(self.incus, ["core", "base"])
        write_plan(self.layer0, ["core", "layer0-installer"])

    def document(self, *outs: Path) -> dict[str, object]:
        return images.index_document("v0.2.0", LOCK, definition(), "ghcr.io/example", outs or (self.docker, self.incus, self.layer0))

    def test_the_document(self) -> None:
        found = self.document()
        self.assertEqual(
            {key: found[key] for key in ("schema", "tag", "snapshots", "factory")},
            {
                "schema": 1,
                "tag": "v0.2.0",
                "snapshots": {"debian": "20261121T203158Z", "debian-security": "20261121T005332Z"},
                "factory": "0.10.0",
            },
        )
        entries = found["images"]
        assert isinstance(entries, list)
        self.assertEqual([entry["name"] for entry in entries], ["base", "core", "debian", "layer0-installer"])
        by_name = {entry["name"]: entry for entry in entries}
        self.assertEqual(
            by_name["debian"],
            {
                "name": "debian",
                "kind": "oci",
                "digest": "sha256:" + "d" * 64,
                "identity": identity_of("debian"),
                "reference": "ghcr.io/example/debian@sha256:" + "d" * 64,
            },
        )
        self.assertEqual(
            by_name["core"],
            {
                "name": "core",
                "kind": "core",
                "digest": f"sha256:{self.core_digest}",
                "identity": identity_of("core"),
                "files": [{"name": self.core, "sha256": self.core_digest, "size": 4}],
                "records": f"{self.core_digest}.intoto.jsonl",
            },
        )
        self.assertEqual(by_name["base"]["digest"], f"sha256:{self.fingerprint}")
        self.assertEqual(
            [file["name"] for file in by_name["base"]["files"]],
            [self.meta, self.meta.replace("incus.tar.gz", "rootfs.squashfs")],
        )
        self.assertEqual(by_name["layer0-installer"]["files"][0]["size"], 3)

    def test_the_bytes_are_stable_and_sorted(self) -> None:
        first = images.index_text(self.document())
        second = images.index_text(self.document(self.layer0, self.incus, self.docker))
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("}\n"))
        decoded = json.loads(first)
        self.assertEqual(list(decoded), sorted(decoded))
        self.assertEqual(first, json.dumps(decoded, indent=2, sort_keys=True) + "\n")

    def test_a_tag_that_is_not_a_version_is_refused(self) -> None:
        for tag in ("latest", "v1.2", "stage2-0123456789abcdef", "v01.2.3", ""):
            with self.subTest(tag=tag), self.assertRaisesRegex(images.ImageError, "not a version tag"):
                images.index_document(tag, LOCK, definition(), "ghcr.io/example", [self.docker])

    def test_a_plan_without_the_identity_is_refused(self) -> None:
        write_plan(self.layer0, ["core"])
        with self.assertRaisesRegex(images.ImageError, "no identity"):
            self.document()
        (self.layer0 / "plan.json").unlink()
        with self.assertRaisesRegex(images.ImageError, "cannot read the plan"):
            self.document()

    def test_a_lock_without_snapshots_or_factory_is_refused(self) -> None:
        with self.assertRaisesRegex(images.ImageError, "debian_snapshots"):
            images.index_document("v0.2.0", {}, definition(), "ghcr.io/example", [self.docker])


class MainTests(unittest.TestCase):
    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = images.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_the_commands(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "factory.toml").write_text(DEFINITION, encoding="utf-8")
            (root / "lock.json").write_text(json.dumps(LOCK), encoding="utf-8")
            definition_flag = ["--definition", str(root / "factory.toml")]
            self.assertEqual(self.run_main("families", *definition_flag), (0, '["docker", "incus", "layer0"]\n', ""))
            self.assertEqual(self.run_main("family", "incus", *definition_flag), (0, "core\nbase\nrunner\n", ""))
            self.assertEqual(self.run_main("family", "arm", *definition_flag)[0], 1)

            out = root / "out"
            out.mkdir()
            name, digest = add_file(out, "layer0-os", "tar.gz", b"os root")
            write_plan(out, ["layer0-os"])
            self.assertEqual(
                self.run_main("artifacts", str(out), *definition_flag),
                (0, f"layer0-os os sha256:{digest} {name}\n", ""),
            )
            self.assertEqual(
                self.run_main("publish-plan", str(out), *definition_flag), (0, f"{out} release layer0-os\n", "")
            )
            code, text, _ = self.run_main(
                "index", "--tag", "v0.2.0", "--lock", str(root / "lock.json"), *definition_flag, str(out)
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(text)["images"][0]["name"], "layer0-os")

            plan = root / "plan.json"
            plan.write_text(json.dumps({"images": {"core": {"state": "build"}, "layer0-os": {"state": "build"},
                                                   "debian": {"state": "reuse", "artifact": "sha256:" + "a" * 64},
                                                   "node-26": {"state": "build"}, "base": {"state": "build"},
                                                   "runner": {"state": "build"}, "layer0-installer": {"state": "build"}}}),
                            encoding="utf-8")
            code, text, _ = self.run_main("plan", str(plan), "--family", "docker", *definition_flag)
            self.assertEqual(text.splitlines()[-1], "changed=true")
            self.assertEqual(text.splitlines()[:3], ["core build", "debian reuse sha256:" + "a" * 64, "node-26 build"])


if __name__ == "__main__":
    unittest.main()
