#!/usr/bin/env python3
"""What the factory built, and where each image goes.

Usage:
  images.py repository IMAGE
  images.py tags IMAGE --lock lock.json --definition factory.toml
  images.py layouts OUT
  images.py repositories OUT
  images.py plan PLAN [--family NAME] [--definition factory.toml]
  images.py families [--definition factory.toml]
  images.py family NAME [--definition factory.toml]
  images.py artifacts OUT [--definition factory.toml]
  images.py publish-plan [--definition factory.toml] OUT...
  images.py placements [--definition factory.toml] OUT...
  images.py index --tag TAG [--lock lock.json] [--definition factory.toml] [--registry REGISTRY] OUT...

`repositories` says which images of OUT go to which repository, for one `publish --image ... --to` per
repository. The factory's `{image}` template cannot say it: it names each image's own repository, and
the node-<N> images share one.

A family is a group of image kinds built and tested on the same kind of host: core and oci on Docker,
incus on an Incus host, installer and os on a host with KVM (the layer0 family). `families` lists the
ones the definition has images for and `family NAME` the images to build for one, parents first,
ancestors from other families included, so a family's job can build and test it alone.

`artifacts` lists every artifact of a build's output directory, OCI layouts and files alike, and
`publish-plan` says which directory publishes which images where, once each: an image that several
directories hold (core, which every family builds) must have the same digest in all of them and goes out
from the first. `placements` says the same one image to a line, with its kind, digest and file name.
`index` writes the release's images.json.
"""

import argparse
import hashlib
import json
import re
import sys
import tomllib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Final, NamedTuple

import lockpin

DEBIAN_MAJOR = {"trixie": "13"}
"""Debian suite to major version. A suite not listed here is refused, so a new release is added on purpose."""

NODE_IMAGE_RE = re.compile(r"node-([0-9]+)")
HEX_RE = re.compile(r"[0-9a-f]+")
ARTIFACT_RE = re.compile(r"sha256:[0-9a-f]{64}")
"""How plan.json names an artifact since factory 0.6.3, always."""
PLAN_STATES = ("build", "reuse", "wait")
ARCHIVES = ("debian", "debian-security")
"""The snapshot.debian.org archives the lock pins, each at its own snapshot, in tag order."""
SNAPSHOT_ID_RE = re.compile(r"[0-9]{8}T[0-9]{6}Z")

FAMILY_OF_KIND: Final[Mapping[str, str]] = {
    "core": "docker",
    "oci": "docker",
    "incus": "incus",
    "installer": "layer0",
    "os": "layer0",
}
"""The family each image kind is built and tested in."""
FAMILIES: Final = ("docker", "incus", "layer0")
"""The families in the order a workflow runs them and a release publishes them."""
FILE_KINDS_BY_EXTENSION: Final[Mapping[str, tuple[str, ...]]] = {
    "tar.gz": ("core", "os"),
    "tar": ("installer",),
    "incus.tar.gz": ("incus",),
}
"""The extension of each file artifact the factory writes (published.py and build/parents.py of the factory),
and the kinds that use it. An Incus image's rootfs (`rootfs.squashfs`) is never an artifact on its own."""
METADATA_EXTENSION: Final = "incus.tar.gz"
ROOTFS_EXTENSION: Final = "rootfs.squashfs"
VERSION_TAG_RE = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
FILE_NAME_RE = re.compile(
    r"(?P<image>[a-z0-9][a-z0-9._-]*)-(?P<suite>[a-z0-9.]+)-(?P<arch>[a-z0-9_]+)"
    r"-(?P<identity16>[0-9a-f]{16})-(?P<digest12>[0-9a-f]{12})\.(?P<ext>[a-z0-9]+(?:\.[a-z0-9]+)*)"
)
"""How the factory names an artifact file (published.parse_artifact_name)."""
CHUNK: Final = 1024 * 1024
DEFAULT_REGISTRY: Final = "ghcr.io/foreverworks"
INDEX_SCHEMA: Final = 1


class ImageError(Exception):
    """An image name, a definition or an output directory that cannot be used."""


class Layout(NamedTuple):
    image: str
    manifest_digest: str  # "sha256:<hex>"
    directory: str  # the layout directory's name inside OUT
    records: str  # the records file's name inside OUT


def repository_of(image: str) -> str:
    """The repository an image is published to: debian, or node for every node-<N>."""
    if image == "core":
        raise ImageError("core is not an OCI image: it publishes as a release asset")
    if image == "debian":
        return "debian"
    if NODE_IMAGE_RE.fullmatch(image):
        return "node"
    raise ImageError(f"unknown image {image}: no repository for it")


def parse_definition(text: str) -> dict[str, object]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ImageError(f"the definition is not valid TOML: {error}") from error


def load_definition(path: Path) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ImageError(f"cannot read the definition {path}: {error.strerror}") from error
    return parse_definition(text)


def definition_images(definition: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """The definition's [images.*] tables by name."""
    table = definition.get("images")
    if not isinstance(table, dict):
        raise ImageError("the definition has no images table")
    result: dict[str, dict[str, object]] = {}
    for name, body in table.items():
        if not isinstance(body, dict):
            raise ImageError(f"image {name} is not a table")
        result[str(name)] = {str(key): value for key, value in body.items()}
    return result


def suite_of(definition: Mapping[str, object]) -> str:
    """The Debian suite, which must be one DEBIAN_MAJOR knows."""
    section = definition.get("debian")
    suite = section.get("suite") if isinstance(section, dict) else None
    if not isinstance(suite, str):
        raise ImageError("the definition has no debian.suite")
    if suite not in DEBIAN_MAJOR:
        raise ImageError(f"unknown Debian suite {suite}: add it to DEBIAN_MAJOR")
    return suite


def node_majors(definition: Mapping[str, object]) -> list[int]:
    """The N of every node-<N> image of the definition, ascending."""
    majors: list[int] = []
    for name in definition_images(definition):
        match = NODE_IMAGE_RE.fullmatch(name)
        if match:
            majors.append(int(match.group(1)))
    return sorted(majors)


def node_version(lock: Mapping[str, object], image: str, major: int) -> str:
    version = lockpin.pin_of(lock, image).version
    if version.split(".")[0] != str(major):
        raise ImageError(f"lock entry {image} is version {version}, not a {major}.x release")
    return version


def snapshot_ids(lock: Mapping[str, object]) -> dict[str, str]:
    """The lock's snapshot ID of each archive in ARCHIVES, checked for its format."""
    table = lock.get("debian_snapshots")
    if not isinstance(table, dict):
        raise ImageError("the lock has no debian_snapshots")
    ids: dict[str, str] = {}
    for archive in ARCHIVES:
        value = table.get(archive)
        if not isinstance(value, str) or SNAPSHOT_ID_RE.fullmatch(value) is None:
            raise ImageError(f"debian_snapshots.{archive} is not a YYYYMMDDTHHMMSSZ snapshot ID")
        ids[archive] = value
    return ids


def tags_of(
    image: str, lock: Mapping[str, object], definition: Mapping[str, object]
) -> list[str]:
    """The friendly tags of an image, in a fixed order. The identity tag is the factory's own."""
    suite = suite_of(definition)
    if image == "debian":
        ids = snapshot_ids(lock)
        debian_major = DEBIAN_MAJOR[suite]
        built_at = "-".join(ids[archive] for archive in ARCHIVES)
        return [debian_major, suite, "latest", f"{debian_major}-{built_at}"]
    match = NODE_IMAGE_RE.fullmatch(image)
    if match is None:
        repository_of(image)  # names the problem for core and for unknown images
        raise ImageError(f"unknown image {image}")
    major = int(match.group(1))
    if major not in node_majors(definition):
        raise ImageError(f"image {image} is not in the definition")
    version = node_version(lock, image, major)
    tags = [str(major), version, f"{major}-{suite}", f"{version}-{suite}"]
    if major == max(node_majors(definition)):
        tags += ["lts", "latest"]
    return tags


def image_kind(name: str, body: Mapping[str, object]) -> str:
    kind = body.get("kind")
    if not isinstance(kind, str):
        raise ImageError(f"image {name} has no kind")
    return kind


def family_of_kind(kind: str) -> str:
    family = FAMILY_OF_KIND.get(kind)
    if family is None:
        raise ImageError(f"unknown image kind {kind}: add it to FAMILY_OF_KIND")
    return family


def definition_families(definition: Mapping[str, object]) -> list[str]:
    """The families the definition has images for, in FAMILIES order."""
    held = {family_of_kind(image_kind(name, body)) for name, body in definition_images(definition).items()}
    return [family for family in FAMILIES if family in held]


def family_images(definition: Mapping[str, object], family: str) -> list[str]:
    """The images to build for a family, parents first: its own images in the definition's order, each
    after its ancestors, the ancestors of other families (core, for incus and layer0) included."""
    if family not in FAMILIES:
        raise ImageError(f"unknown family {family}: one of {', '.join(FAMILIES)}")
    table = definition_images(definition)
    ordered: list[str] = []

    def add(name: str, below: tuple[str, ...]) -> None:
        if name in ordered:
            return
        if name in below:
            raise ImageError(f"the definition has a parent cycle: {' -> '.join((*below, name))}")
        body = table.get(name)
        if body is None:
            raise ImageError(f"image {below[-1]} has parent {name}, which the definition lacks")
        parent = body.get("parent")
        if parent is not None:
            if not isinstance(parent, str):
                raise ImageError(f"image {name} has a parent that is not a name")
            add(parent, (*below, name))
        ordered.append(name)

    own = [name for name, body in table.items() if family_of_kind(image_kind(name, body)) == family]
    if not own:
        raise ImageError(f"the definition has no images in the {family} family")
    for name in own:
        add(name, ())
    return ordered


def own_family_images(definition: Mapping[str, object], family: str) -> list[str]:
    """The images of a family without the ancestors that belong to others."""
    table = definition_images(definition)
    return [name for name in family_images(definition, family) if family_of_kind(image_kind(name, table[name])) == family]


def split_layout_name(name: str) -> tuple[str, str, str]:
    """(image, identity16, digest12) of `<image>-<suite>-<arch>-<identity16>-<digest12>.oci`, parsed from the right."""
    if not name.endswith(".oci"):
        raise ImageError(f"{name} is not a layout directory name")
    parts = name[: -len(".oci")].rsplit("-", 4)
    if len(parts) != 5 or not parts[0]:
        raise ImageError(f"{name} does not look like <image>-<suite>-<arch>-<identity16>-<digest12>.oci")
    image, _suite, _arch, identity, digest12 = parts
    if len(identity) != 16 or HEX_RE.fullmatch(identity) is None:
        raise ImageError(f"{name} has no 16 hex digit identity")
    if len(digest12) != 12 or HEX_RE.fullmatch(digest12) is None:
        raise ImageError(f"{name} has no 12 hex digit digest")
    return image, identity, digest12


def parse_layout_name(name: str) -> tuple[str, str]:
    """(image, digest12) of `<image>-<suite>-<arch>-<identity16>-<digest12>.oci`, parsed from the right."""
    image, _identity, digest12 = split_layout_name(name)
    return image, digest12


def manifest_digest(index_text: str, where: str) -> str:
    """The digest of the one manifest an OCI layout's index.json lists."""
    try:
        index: object = json.loads(index_text)
    except json.JSONDecodeError as error:
        raise ImageError(f"{where}: index.json is not valid JSON: {error}") from error
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list) or len(manifests) != 1:
        raise ImageError(f"{where}: index.json must list exactly one manifest")
    entry = manifests[0]
    digest = entry.get("digest") if isinstance(entry, dict) else None
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise ImageError(f"{where}: the manifest has no sha256 digest")
    hex_part = digest[len("sha256:") :]
    if len(hex_part) != 64 or HEX_RE.fullmatch(hex_part) is None:
        raise ImageError(f"{where}: malformed manifest digest {digest}")
    return digest


def read_layouts(out: Path) -> list[Layout]:
    """Every OCI layout directory of OUT, by name."""
    if not out.is_dir():
        raise ImageError(f"{out} is not a directory")
    layouts: list[Layout] = []
    for path in sorted(out.iterdir()):
        if not (path.is_dir() and path.name.endswith(".oci")):
            continue
        image, digest12 = parse_layout_name(path.name)
        try:
            index_text = (path / "index.json").read_text(encoding="utf-8")
        except OSError as error:
            raise ImageError(f"{path.name}: cannot read index.json: {error.strerror}") from error
        digest = manifest_digest(index_text, path.name)
        hex_part = digest[len("sha256:") :]
        if not hex_part.startswith(digest12):
            raise ImageError(f"{path.name}: the name says digest {digest12} but the manifest is {digest}")
        records = f"{hex_part}.intoto.jsonl"
        if not (out / records).is_file():
            raise ImageError(f"{path.name}: its records file {records} is missing")
        layouts.append(Layout(image, digest, path.name, records))
    return layouts


class FileInfo(NamedTuple):
    name: str
    sha256: str  # hex
    size: int


class Artifact(NamedTuple):
    """One artifact of a build's output directory."""

    image: str
    kind: str
    digest: str  # "sha256:<hex>": the manifest digest, the file's sha256 or an Incus image's fingerprint
    identity16: str
    name: str  # the layout directory, or the artifact's first file (an Incus image's metadata tarball)
    files: tuple[FileInfo, ...]  # empty for an OCI layout
    records: str


class Placement(NamedTuple):
    """An artifact and the output directory it is published from."""

    out: Path
    artifact: Artifact


def hash_files(paths: Sequence[Path]) -> tuple[list[FileInfo], str]:
    """Each file's name, sha256 and size, and the sha256 of all of them one after the other (for one file, its
    own: for an Incus image's metadata tarball and rootfs, its fingerprint)."""
    together = hashlib.sha256()
    infos: list[FileInfo] = []
    for path in paths:
        own = hashlib.sha256()
        size = 0
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(CHUNK):
                    own.update(chunk)
                    together.update(chunk)
                    size += len(chunk)
        except OSError as error:
            raise ImageError(f"cannot read {path}: {error.strerror}") from error
        infos.append(FileInfo(path.name, own.hexdigest(), size))
    return infos, together.hexdigest()


def read_artifacts(out: Path, definition: Mapping[str, object]) -> list[Artifact]:
    """Every artifact of OUT, by image name: its OCI layouts (read_layouts) and its files, each file
    artifact's digest read from its bytes and held to the digest its name carries. The definition says
    which kind a `tar.gz` is (core or os). A file named like an artifact whose records file is missing is
    an error, as for a layout."""
    table = definition_images(definition)
    kinds = {name: image_kind(name, body) for name, body in table.items()}
    found: list[Artifact] = []
    for layout in read_layouts(out):
        if kinds.get(layout.image) != "oci":
            raise ImageError(f"{layout.directory}: {layout.image} is not an oci image of the definition")
        _image, identity16, _digest12 = split_layout_name(layout.directory)
        found.append(Artifact(layout.image, "oci", layout.manifest_digest, identity16, layout.directory, (), layout.records))
    for path in sorted(out.iterdir()):
        parts = FILE_NAME_RE.fullmatch(path.name) if path.is_file() else None
        if parts is None or parts["ext"] not in FILE_KINDS_BY_EXTENSION:
            continue  # a log, the plan, a records file, a rootfs that belongs to its metadata tarball
        image, extension = parts["image"], parts["ext"]
        kind = kinds.get(image)
        if kind is None:
            raise ImageError(f"{path.name}: {image} is not an image of the definition")
        if kind not in FILE_KINDS_BY_EXTENSION[extension]:
            raise ImageError(f"{path.name}: a .{extension} file is not a {kind} artifact")
        paths = [path]
        if kind == "incus":
            rootfs = out / (path.name[: -len(METADATA_EXTENSION)] + ROOTFS_EXTENSION)
            if not rootfs.is_file():
                raise ImageError(f"{path.name}: its rootfs {rootfs.name} is missing")
            paths.append(rootfs)
        infos, digest = hash_files(paths)
        if not digest.startswith(parts["digest12"]):
            raise ImageError(f"{path.name}: the name says digest {parts['digest12']} but the files are {digest}")
        records = f"{digest}.intoto.jsonl"
        if not (out / records).is_file():
            raise ImageError(f"{path.name}: its records file {records} is missing")
        found.append(Artifact(image, kind, f"sha256:{digest}", parts["identity16"], path.name, tuple(infos), records))
    return sorted(found, key=lambda one: (one.image, one.name))


def placements(outs: Sequence[Path], definition: Mapping[str, object]) -> list[Placement]:
    """Where each image is published from: the first of OUTS that holds it. An image several hold (core, which
    every family builds) must have one digest in all of them: two builds of core give the same bytes, and a
    child built on another core than the published one would name a parent nobody can fetch."""
    first: dict[str, Placement] = {}
    for out in outs:
        for artifact in read_artifacts(out, definition):
            held = first.get(artifact.image)
            if held is None:
                first[artifact.image] = Placement(out, artifact)
            elif held.artifact.digest != artifact.digest:
                raise ImageError(
                    f"{artifact.image} is {artifact.digest} in {out} but {held.artifact.digest} in {held.out}: "
                    "the output directories must agree on the images they share"
                )
    return [first[name] for name in sorted(first)]


def destination_of(artifact: Artifact) -> str:
    """`oci:<repository>` for an OCI image, `release` for every file artifact."""
    return f"oci:{repository_of(artifact.image)}" if artifact.kind == "oci" else "release"


def publish_lines(outs: Sequence[Path], definition: Mapping[str, object]) -> list[str]:
    """`<out> <destination> <image>...` for each directory and destination that has something to publish, in
    the order of OUTS, then of the destinations."""
    chosen = placements(outs, definition)
    lines: list[str] = []
    for out in outs:
        for destination in sorted({destination_of(one.artifact) for one in chosen if one.out == out}):
            names = [one.artifact.image for one in chosen if one.out == out and destination_of(one.artifact) == destination]
            lines.append(" ".join([str(out), destination, *names]))
    return lines


def placement_lines(outs: Sequence[Path], definition: Mapping[str, object]) -> list[str]:
    """`<out> <destination> <image> <kind> <digest> <name>` for each image, once, in the order of OUTS then of the
    image names: what each directory publishes, with what a verify needs to name it."""
    chosen = placements(outs, definition)
    return [
        f"{out} {destination_of(one.artifact)} {one.artifact.image} {one.artifact.kind} {one.artifact.digest} {one.artifact.name}"
        for out in outs
        for one in chosen
        if one.out == out
    ]


def artifact_lines(artifacts: Sequence[Artifact]) -> list[str]:
    return [f"{one.image} {one.kind} {one.digest} {one.name}" for one in artifacts]


def plan_identities(out: Path) -> dict[str, str]:
    """The identity of each image of the plan a build ran from (OUT/plan.json)."""
    try:
        plan: object = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ImageError(f"cannot read the plan in {out}: {error}") from error
    table = plan.get("images") if isinstance(plan, dict) else None
    if not isinstance(table, dict):
        raise ImageError(f"{out}/plan.json has no images")
    found: dict[str, str] = {}
    for name, body in table.items():
        identity = body.get("identity") if isinstance(body, dict) else None
        if isinstance(identity, str) and len(identity) == 64 and HEX_RE.fullmatch(identity) is not None:
            found[str(name)] = identity
    return found


def index_document(
    tag: str,
    lock: Mapping[str, object],
    definition: Mapping[str, object],
    registry: str,
    outs: Sequence[Path],
) -> dict[str, object]:
    """The release's images.json (schema 1): the tag, the two snapshots and the factory version the images were
    built at, and every image once, by name: its kind, digest and identity, and either its OCI reference by
    digest or its files (sha256 and size) and the records file that goes with them."""
    if VERSION_TAG_RE.fullmatch(tag) is None:
        raise ImageError(f"{tag} is not a version tag, vMAJOR.MINOR.PATCH")
    entries: list[dict[str, object]] = []
    for one in placements(outs, definition):
        artifact = one.artifact
        identity = plan_identities(one.out).get(artifact.image)
        if identity is None or not identity.startswith(artifact.identity16):
            raise ImageError(f"{artifact.name}: the plan in {one.out} has no identity that its name carries")
        entry: dict[str, object] = {
            "name": artifact.image,
            "kind": artifact.kind,
            "digest": artifact.digest,
            "identity": identity,
        }
        if artifact.kind == "oci":
            entry["reference"] = f"{registry}/{repository_of(artifact.image)}@{artifact.digest}"
        else:
            entry["files"] = [
                {"name": info.name, "sha256": info.sha256, "size": info.size}
                for info in sorted(artifact.files, key=lambda info: info.name)
            ]
            entry["records"] = artifact.records
        entries.append(entry)
    return {
        "schema": INDEX_SCHEMA,
        "tag": tag,
        "snapshots": snapshot_ids(lock),
        "factory": lockpin.pin_of(lock, "debian-image-factory").version,
        "images": entries,
    }


def index_text(document: Mapping[str, object]) -> str:
    """The bytes of images.json: sorted keys, two spaces, one newline at the end. The same inputs give the same file."""
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def repositories(layouts: Sequence[Layout]) -> list[tuple[str, list[str]]]:
    """(repository, images) for every repository the layouts go to, repositories sorted, images in layout order."""
    grouped: dict[str, list[str]] = {}
    for layout in layouts:
        grouped.setdefault(repository_of(layout.image), []).append(layout.image)
    return sorted(grouped.items())


def plan_lines(plan_text: str, only: Collection[str] | None = None) -> list[str]:
    """`<image> <state> [<artifact>]` per image in plan order, then changed=true|false. With `only`, the
    images it names and no others, so that `changed` speaks of them alone."""
    try:
        plan: object = json.loads(plan_text)
    except json.JSONDecodeError as error:
        raise ImageError(f"the plan is not valid JSON: {error}") from error
    table = plan.get("images") if isinstance(plan, dict) else None
    if not isinstance(table, dict) or not table:
        raise ImageError("the plan has no images")
    if only is not None:
        missing = sorted(set(only) - set(table))
        if missing:
            raise ImageError(f"the plan has no image {', '.join(missing)}")
    lines: list[str] = []
    changed = False
    for name, body in table.items():
        if only is not None and name not in only:
            continue
        state = body.get("state") if isinstance(body, dict) else None
        if state not in PLAN_STATES:
            raise ImageError(f"image {name} has an unknown state {state!r}")
        if state == "build":
            changed = True
            lines.append(f"{name} {state}")
            continue
        artifact = body.get("artifact") if isinstance(body, dict) else None
        if not isinstance(artifact, str) or not artifact:
            raise ImageError(f"image {name} is {state} but the plan names no artifact")
        if ARTIFACT_RE.fullmatch(artifact) is None:
            raise ImageError(f"image {name} has artifact {artifact}, not sha256:<64 hex>")
        lines.append(f"{name} {state} {artifact}")
    lines.append(f"changed={'true' if changed else 'false'}")
    return lines


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="images.py")
    commands = parser.add_subparsers(dest="command", required=True)

    def with_definition(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--definition", type=Path, default=Path("factory.toml"))

    commands.add_parser("repository").add_argument("image")
    tags = commands.add_parser("tags")
    tags.add_argument("image")
    tags.add_argument("--lock", type=Path, default=Path("lock.json"))
    with_definition(tags)
    commands.add_parser("layouts").add_argument("out", type=Path)
    commands.add_parser("repositories").add_argument("out", type=Path)
    plan = commands.add_parser("plan")
    plan.add_argument("plan", type=Path)
    plan.add_argument("--family", help="speak only of this family's own images")
    with_definition(plan)
    with_definition(commands.add_parser("families"))
    family = commands.add_parser("family")
    family.add_argument("name")
    with_definition(family)
    artifacts = commands.add_parser("artifacts")
    artifacts.add_argument("out", type=Path)
    with_definition(artifacts)
    for name in ("publish-plan", "placements"):
        several = commands.add_parser(name)
        several.add_argument("outs", type=Path, nargs="+", metavar="OUT")
        with_definition(several)
    index = commands.add_parser("index")
    index.add_argument("outs", type=Path, nargs="+", metavar="OUT")
    index.add_argument("--tag", required=True)
    index.add_argument("--lock", type=Path, default=Path("lock.json"))
    index.add_argument("--registry", default=DEFAULT_REGISTRY, help="where the OCI images are published")
    with_definition(index)
    return parser


def run(arguments: argparse.Namespace) -> list[str]:
    command: str = arguments.command
    if command == "repository":
        return [repository_of(arguments.image)]
    if command == "tags":
        lock = lockpin.load_lock(arguments.lock)
        return tags_of(arguments.image, lock, load_definition(arguments.definition))
    if command == "layouts":
        return [
            f"{layout.image} {layout.manifest_digest} {layout.directory} {layout.records}"
            for layout in read_layouts(arguments.out)
        ]
    if command == "repositories":
        return [
            " ".join([repository, *names]) for repository, names in repositories(read_layouts(arguments.out))
        ]
    if command == "families":
        return [json.dumps(definition_families(load_definition(arguments.definition)))]
    if command == "family":
        return family_images(load_definition(arguments.definition), arguments.name)
    if command == "artifacts":
        return artifact_lines(read_artifacts(arguments.out, load_definition(arguments.definition)))
    if command == "publish-plan":
        return publish_lines(arguments.outs, load_definition(arguments.definition))
    if command == "placements":
        return placement_lines(arguments.outs, load_definition(arguments.definition))
    if command == "index":
        document = index_document(
            arguments.tag,
            lockpin.load_lock(arguments.lock),
            load_definition(arguments.definition),
            arguments.registry,
            arguments.outs,
        )
        return index_text(document).splitlines()
    try:
        text = arguments.plan.read_text(encoding="utf-8")
    except OSError as error:
        raise ImageError(f"cannot read the plan {arguments.plan}: {error.strerror}") from error
    if arguments.family is None:
        return plan_lines(text)
    return plan_lines(text, own_family_images(load_definition(arguments.definition), arguments.family))


def main(argv: Sequence[str]) -> int:
    arguments = _build_parser().parse_args(argv)
    try:
        lines = run(arguments)
    except (ImageError, lockpin.LockError) as error:
        print(f"images: {error}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
