"""The Android images' tools, run as their users run them, against a local HTTP server and a fake SDK.

Nothing here touches Google or holds a byte of the SDK: the packages, the manifest and the licence are made up.
"""

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import tomllib
import unittest
import zipfile
from collections.abc import Iterator, Mapping
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "android/android-sdk-install"
AVD_CREATE = ROOT / "android/android-avd-create"
START = ROOT / "emulator/files/usr/local/sbin/android-emulator-start"
MAESTRO_INSTALL = ROOT / "runner-android/files/usr/local/bin/maestro-install"
IMAGES = ("emulator", "runner-android")
LICENCE = "Terms of the test.\n\n1. One line that is\nwrapped.\n  2. Amp &amp; ersand.\n"
LICENCE_SHA1 = hashlib.sha1(b"Terms of the test.\n\n1. One line that is wrapped. 2. Amp & ersand.").hexdigest()


def package_element(path: str, revision: str, channel: int = 0) -> str:
    numbers = zip(("major", "minor", "micro"), revision.split("."), strict=False)
    tags = "".join(f"<{name}>{value}</{name}>\n" for name, value in numbers)
    return f"""<remotePackage path="{path}">
    <type-details xsi:type="generic:genericDetailsType"/>
    <revision>{tags}</revision>
    <display-name>A test package</display-name>
    <uses-license ref="test-license"/>
    <channelRef ref="channel-{channel}"/>
    <archives><archive><complete><url>x.zip</url></complete></archive></archives>
  </remotePackage>"""


def manifest(*elements: str) -> str:
    return (
        '<?xml version="1.0"?>\n<sdk:sdk-repository xmlns:sdk="http://example.com/sdk" '
        'xmlns:generic="http://example.com/generic" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        f'<license id="test-license" type="text">{LICENCE}</license>\n' + "\n".join(elements) + "\n</sdk:sdk-repository>\n"
    )


def make_zip(path: Path, files: Mapping[str, str], revision: str | None, top: str = "thing/") -> str:
    """A package's zip, every file executable; returns its sha256."""
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            info = zipfile.ZipInfo(top + name)
            info.external_attr = 0o100755 << 16
            archive.writestr(info, text)
        if revision is not None:
            archive.writestr(top + "source.properties", f"Pkg.UserSrc=false\nPkg.Revision={revision}\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()


class QuietHandler(SimpleHTTPRequestHandler):
    requested: list[str] = []

    def do_GET(self) -> None:
        self.requested.append(self.path)
        super().do_GET()

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@contextlib.contextmanager
def served(directory: Path) -> Iterator[str]:
    QuietHandler.requested.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(directory)))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def snapshot(top: Path) -> dict[str, tuple[int, int, str]]:
    """Every path below `top` with its mode, modification time and content (or link target)."""
    found = {}
    for path in sorted(top.rglob("*")):
        info = path.lstat()
        what = os.readlink(path) if path.is_symlink() else path.read_text("utf-8") if path.is_file() else ""
        found[str(path.relative_to(top))] = (info.st_mode, info.st_mtime_ns, what)
    return found


class ToolTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.web = self.root / "web"
        self.home = self.root / "home"
        self.web.mkdir()
        self.home.mkdir()

    def call(self, *argv: str | Path, **environment: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(one) for one in argv],
            env={"PATH": os.environ["PATH"], "HOME": str(self.home), **environment},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=60,
        )  # fmt: skip


class InstallTests(ToolTest):
    def setUp(self) -> None:
        super().setUp()
        self.sdk = self.home / ".android/sdk"
        server = served(self.web)
        self.base = server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.sha256 = make_zip(self.web / "tool.zip", {"bin/tool": "#!/bin/sh\n"}, "24.0")
        (self.web / "repository2-3.xml").write_text(
            manifest(package_element("tools;24.0", "25.0.1", 2), package_element("tools;24.0", "24.0")), "utf-8"
        )
        self.entry: dict[str, object] = {
            "version": "24.0", "url": f"{self.base}tool.zip", "sha256": self.sha256, "links": ["tools/latest"],
        }  # fmt: skip

    def install(self, *arguments: str, **packages: dict[str, object]) -> subprocess.CompletedProcess[str]:
        listed = self.root / "packages.json"
        document = {"schema": 1, "repository": self.base, "packages": packages or {"tools;24.0": self.entry}}
        listed.write_text(json.dumps(document), "utf-8")
        return self.call(INSTALL, "--packages", listed, *arguments)

    def test_installs_and_a_second_run_changes_nothing(self) -> None:
        done = self.install("--accept-licenses")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        package = self.sdk / "tools/24.0"
        self.assertEqual((package / "bin/tool").stat().st_mode & 0o777, 0o755)
        self.assertEqual(os.readlink(self.sdk / "tools/latest"), "24.0")
        xml = (package / "package.xml").read_text("utf-8")
        self.assertIn('<localPackage path="tools;24.0" obsolete="false">', xml)
        self.assertIn("<major>24</major>", xml)
        self.assertIn(LICENCE, xml)
        for gone in ("remotePackage", "channelRef", "archives"):
            self.assertNotIn(gone, xml)
        self.assertEqual((self.sdk / "licenses/test-license").read_text("utf-8").split(), [LICENCE_SHA1])
        self.assertEqual([one.name for one in self.sdk.iterdir() if one.name.startswith(".")], [])

        before = snapshot(self.sdk)
        QuietHandler.requested.clear()
        again = self.install()  # nothing to download, so nothing to accept
        self.assertEqual((again.returncode, again.stderr), (0, ""))
        self.assertIn("tools;24.0 24.0: already installed", again.stdout)
        self.assertEqual(snapshot(self.sdk), before)
        self.assertEqual(QuietHandler.requested, [])

    def test_without_acceptance_it_shows_the_licence_and_changes_nothing(self) -> None:
        done = self.install()
        self.assertEqual(done.returncode, 3)
        self.assertIn("test-license, for tools;24.0", done.stdout)
        self.assertIn("2. Amp & ersand.", done.stdout)
        self.assertIn("--accept-licenses", done.stderr)
        self.assertFalse(self.sdk.exists())
        self.assertEqual(QuietHandler.requested, ["/repository2-3.xml"])

    def test_an_accepted_licence_stays_accepted_until_its_text_changes(self) -> None:
        (self.sdk / "licenses").mkdir(parents=True)
        (self.sdk / "licenses/test-license").write_text(f"\n{LICENCE_SHA1}", "utf-8")
        self.assertEqual(self.install().returncode, 0)
        shutil.rmtree(self.sdk / "tools")
        (self.sdk / "licenses/test-license").write_text(f"\n{'0' * 40}", "utf-8")
        self.assertEqual(self.install().returncode, 3)

    def test_a_wrong_checksum_installs_nothing(self) -> None:
        for name, value in (("sha256", "0" * 64), ("sha1", "0" * 40)):
            with self.subTest(name=name):
                done = self.install("--accept-licenses", **{"tools;24.0": {**self.entry, name: value}})
                self.assertEqual(done.returncode, 1)
                self.assertIn(f"{name} ", done.stderr)
                self.assertIn("not installed", done.stderr)
                self.assertEqual([one.name for one in self.sdk.iterdir()], ["licenses"])

    def test_a_failed_update_keeps_the_installed_version(self) -> None:
        self.assertEqual(self.install("--accept-licenses").returncode, 0)
        before = snapshot(self.sdk)
        newer = {**self.entry, "version": "25.0.1", "sha256": "0" * 64}
        self.assertEqual(self.install("--accept-licenses", **{"tools;24.0": newer}).returncode, 1)
        self.assertEqual(snapshot(self.sdk), before)

    def test_an_update_replaces_the_package(self) -> None:
        self.assertEqual(self.install("--accept-licenses").returncode, 0)
        digest = make_zip(self.web / "new.zip", {"bin/new": ""}, "25.0.1")
        newer = {**self.entry, "version": "25.0.1", "url": f"{self.base}new.zip", "sha256": digest}
        self.assertEqual(self.install(**{"tools;24.0": newer}).returncode, 0)
        self.assertEqual([one.name for one in (self.sdk / "tools/24.0/bin").iterdir()], ["new"])

    def test_a_version_google_replaced_keeps_its_own_revision(self) -> None:
        (self.web / "repository2-3.xml").write_text(manifest(package_element("tools;24.0", "26.1")), "utf-8")
        done = self.install("--accept-licenses")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("lists 26.1 now, not 24.0", done.stdout)
        self.assertIn("already installed", self.install().stdout)

    def test_a_system_image_has_the_manifest_of_its_tag(self) -> None:
        path = "system-images;android-36;google_apis;x86_64"
        (self.web / "sys-img/google_apis").mkdir(parents=True)
        (self.web / "sys-img/google_apis/sys-img2-3.xml").write_text(manifest(package_element(path, "7")), "utf-8")
        digest = make_zip(self.web / "image.zip", {"system.img": "x"}, "7", top="x86_64/")
        entry: dict[str, object] = {"version": "7", "url": f"{self.base}image.zip", "sha256": digest}
        done = self.install("--accept-licenses", **{path: entry})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((self.sdk / "system-images/android-36/google_apis/x86_64/system.img").is_file())

    def test_a_zip_that_is_not_the_listed_version(self) -> None:
        for revision, message in (("23.0", "its zip is version 23.0"), (None, "no source.properties")):
            with self.subTest(revision=revision):
                digest = make_zip(self.web / "other.zip", {"bin/tool": ""}, revision)
                entry = {**self.entry, "url": f"{self.base}other.zip", "sha256": digest}
                done = self.install("--accept-licenses", **{"tools;24.0": entry})
                self.assertEqual(done.returncode, 1)
                self.assertIn(message, done.stderr)
                self.assertFalse((self.sdk / "tools/24.0").exists())

    def test_refuses_a_bad_list(self) -> None:
        for change, message in (
            ({"url": "http://example.com/x.zip"}, "https"),
            ({"sha256": None}, "needs a sha256 or a sha1"),
            ({"sha256": "abc"}, "64 hex digits"),
            ({"version": "latest"}, "version must be"),
            ({"links": ["../../etc"]}, "links must be"),
            ({"licence": "x"}, "unknown fields"),
        ):
            with self.subTest(change=change):
                done = self.install("--accept-licenses", **{"tools;24.0": {**self.entry, **change}})
                self.assertEqual(done.returncode, 1)
                self.assertIn(message, done.stderr)
        self.assertEqual(self.install("--accept-licenses", **{"../x": self.entry}).returncode, 1)
        self.assertFalse(self.sdk.exists())

    def test_list_and_a_package_that_is_not_on_it(self) -> None:
        self.assertEqual(self.install("--list").stdout, "tools;24.0 24.0 missing\n")
        done = self.install("--accept-licenses", "ndk")
        self.assertEqual(done.returncode, 1)
        self.assertIn("not on the list: ndk", done.stderr)


FAKE_AVDMANAGER = """#!/bin/sh
while [ $# -gt 0 ]; do case $1 in -n) name=$2 ;; esac; shift; done
mkdir -p "$ANDROID_AVD_HOME/$name.avd"
printf 'hw.cpu.ncore = 1\\nhw.ramSize=1536M\\nhw.lcd.width = 1080\\nhw.lcd.height=2400\\nskin.name=pixel\\nhw.keyboard=no\\n' > "$ANDROID_AVD_HOME/$name.avd/config.ini"
touch "$ANDROID_AVD_HOME/$name.ini"
"""
# Runs until `adb emu kill`; saves the snapshot and says it loaded one as the real one does.
FAKE_EMULATOR = """#!/bin/bash
if [ "$1" = -accel-check ]; then echo "accel: $FAKE_ACCEL"; exit "$FAKE_ACCEL"; fi
echo "$*" >> "$HOME/starts"
snapshot="$ANDROID_AVD_HOME/$2.avd/snapshots/default_boot/snapshot.pb"
case " $* " in
  *" -no-snapshot-load "*) ;;
  *) [ "$FAKE_LOADS" != 1 ] || echo "Successfully loaded snapshot 'default_boot' using 100 ms" ;;
esac
touch "$HOME/up"
while [ -e "$HOME/up" ]; do sleep 0.05; done
case " $* " in *" -no-snapshot-save "*) ;; *) mkdir -p "${snapshot%/*}"; touch "$snapshot" ;; esac
"""
FAKE_ADB = """#!/bin/sh
case "$*" in
  *"emu kill") rm -f "$HOME/up" ;;
  *sys.boot_completed) [ -e "$HOME/up" ] && echo 1 ;;
  *version.release) echo 16 ;;
  *"wm size") echo "Physical size: 720x1600" ;;
esac
"""


class AvdTests(ToolTest):
    def setUp(self) -> None:
        super().setUp()
        self.avds = self.home / ".android/avd"
        sdk = self.home / ".android/sdk"
        for name, text in (
            ("cmdline-tools/latest/bin/avdmanager", FAKE_AVDMANAGER),
            ("emulator/emulator", FAKE_EMULATOR),
            ("platform-tools/adb", FAKE_ADB),
            ("system-images/android-36/google_apis/x86_64/package.xml", ""),
        ):
            path = sdk / name
            path.parent.mkdir(parents=True)
            path.write_text(text, "utf-8")
            path.chmod(0o755)
        self.flags = ROOT / "emulator/files/etc/android-emulator/flags"

    def create(self, *arguments: str, **environment: str) -> subprocess.CompletedProcess[str]:
        settings = {
            "ANDROID_EMULATOR_FLAGS": str(self.flags), "ANDROID_SETTLE_SECONDS": "0",
            "FAKE_ACCEL": "0", "FAKE_LOADS": "1", **environment,
        }  # fmt: skip
        return self.call(AVD_CREATE, *arguments, **settings)

    def test_creates_a_device_and_proves_its_snapshot(self) -> None:
        done = self.create("phone", "--cores", "2", "--ram", "2048", "--screen", "720x1600@280")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("phone: Android 16, system-images;android-36;google_apis;x86_64, its snapshot loads", done.stdout)
        flags = self.flags.read_text("utf-8").strip()
        self.assertEqual(
            (self.home / "starts").read_text("utf-8").splitlines(),
            [f"-avd phone -port 5554 {flags} -no-snapshot-load", f"-avd phone -port 5554 {flags} -no-snapshot-save"],
        )
        config = (self.avds / "phone.avd/config.ini").read_text("utf-8").splitlines()
        self.assertEqual(
            config,
            ["hw.keyboard=no", "hw.cpu.ncore=2", "hw.ramSize=2048M",
             "hw.lcd.width=720", "hw.lcd.height=1600", "hw.lcd.density=280"],
        )  # fmt: skip

    def test_a_snapshot_that_does_not_load_is_a_failure(self) -> None:
        done = self.create("phone", FAKE_LOADS="0")
        self.assertEqual(done.returncode, 1)
        self.assertIn("the snapshot did not load", done.stderr)

    def test_says_what_is_missing(self) -> None:
        done = self.create("phone", FAKE_ACCEL="3")
        self.assertEqual(done.returncode, 1)
        self.assertIn("cannot use /dev/kvm", done.stderr)
        self.assertFalse(self.avds.exists())
        done = self.create("phone", "--package", "system-images;android-1;google_apis;x86_64")
        self.assertIn("is not installed", done.stderr)
        shutil.rmtree(self.home / ".android/sdk/emulator")
        self.assertIn("run android-sdk-install first", self.create("phone").stderr)

    def test_keeps_a_device_unless_forced(self) -> None:
        self.assertEqual(self.create("phone").returncode, 0)
        self.assertIn("--force", self.create("phone").stderr)
        self.assertEqual(self.create("phone", "--force").returncode, 0)

    def test_refuses_bad_arguments(self) -> None:
        for arguments in (("a b",), ("x", "--ram", "4G"), ("x", "--screen", "720"), ("x", "--nope"), ("x", "y")):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.create(*arguments).returncode, 1)
        self.assertEqual(self.create().returncode, 2)


class StartTests(ToolTest):
    """The service's start script, with stand-ins for the account, Incus and runuser on PATH."""

    def setUp(self) -> None:
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.put(self.bin / "getent", f'#!/bin/sh\necho "emulator:x:1000:1000::{self.home}:/bin/bash"\n')
        self.put(self.bin / "curl", '#!/bin/sh\n[ -n "$FAKE_AVD" ] || exit 22\nprintf %s "$FAKE_AVD"\n')
        self.put(
            self.bin / "runuser", '#!/bin/sh\n[ "$1 $2 $3" = "-u emulator --" ] || exit 9\necho "runuser: $*"\nexit "$FAKE_KVM"\n'
        )

    def put(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
        path.chmod(0o755)

    def start(self, *arguments: str, avd: str = "", kvm: str = "0") -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:{os.environ['PATH']}"
        return self.call(START, *arguments, PATH=path, FAKE_AVD=avd, FAKE_KVM=kvm)

    def test_without_an_sdk_or_a_device_it_says_what_to_run(self) -> None:
        for arguments in ((), ("--check",)):
            done = self.start(*arguments)
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn("sudo -Hu emulator android-sdk-install --accept-licenses", done.stderr)
        self.put(self.home / ".android/sdk/emulator/emulator", "")
        done = self.start("--check")
        self.assertEqual(done.returncode, 1)
        self.assertIn("android-avd-create", done.stderr)

    def test_which_device(self) -> None:
        self.put(self.home / ".android/sdk/emulator/emulator", "")
        self.put(self.home / ".android/avd/one.ini", "")
        self.assertEqual(self.start("--check", avd="three").returncode, 0)  # an error of the start, not a skipped unit
        self.assertEqual(self.start(avd="three").returncode, 78)
        self.assertEqual(self.start(kvm="1").returncode, 78)
        self.put(self.home / ".android/avd/two.ini", "")
        self.assertEqual(self.start().returncode, 78)


@unittest.skipUnless(shutil.which("jq"), "maestro-install needs jq")
class MaestroTests(ToolTest):
    def install(self, base: str, sha256: str) -> subprocess.CompletedProcess[str]:
        release = self.root / "release.json"
        release.write_text(json.dumps({"version": "1.2.3", "url": f"{base}maestro.zip", "sha256": sha256}), "utf-8")
        return self.call(MAESTRO_INSTALL, release)

    def test_installs_once_and_checks_the_checksum(self) -> None:
        digest = make_zip(self.web / "maestro.zip", {"bin/maestro": "#!/bin/sh\n", "lib/a.jar": "a"}, None, "maestro/")
        with served(self.web) as base:
            done = self.install(base, "0" * 64)
            self.assertEqual(done.returncode, 1)
            self.assertIn("not installed", done.stderr)
            self.assertEqual(list(self.home.iterdir()), [])
            (self.home / ".maestro/lib").mkdir(parents=True)
            (self.home / ".maestro/lib/old.jar").touch()
            (self.home / ".maestro/settings").touch()
            done = self.install(base, digest)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(
                sorted(str(one.relative_to(self.home)) for one in self.home.rglob("*") if one.is_file()),
                [".maestro/.installed", ".maestro/bin/maestro", ".maestro/lib/a.jar", ".maestro/settings"],
            )
            before = snapshot(self.home)
            QuietHandler.requested.clear()
            self.assertIn("already", self.install(base, digest).stdout)
            self.assertEqual((snapshot(self.home), QuietHandler.requested), (before, []))


class ShippedFilesTests(unittest.TestCase):
    """What the two images ship: lists the tool reads, and nothing of the SDK."""

    def lists(self) -> dict[str, dict[str, dict[str, object]]]:
        found = {}
        for image in IMAGES:
            path = ROOT / image / "files/etc/android-sdk/packages.json"
            done = subprocess.run(
                [str(INSTALL), "--packages", str(path), "--sdk", "/nonexistent", "--list"],
                capture_output=True, text=True, check=False,
            )  # fmt: skip
            self.assertEqual(done.returncode, 0, done.stderr)
            found[image] = json.loads(path.read_text("utf-8"))["packages"]
        return found

    def test_the_lists_are_valid_and_pinned_by_sha256(self) -> None:
        for image, packages in self.lists().items():
            for path, entry in packages.items():
                with self.subTest(image=image, path=path):
                    self.assertIn("sha256", entry)
                    self.assertTrue(str(entry["url"]).startswith("https://dl.google.com/android/repository/"))

    def test_the_lists_agree_where_they_overlap(self) -> None:
        emulator, runner = (self.lists()[image] for image in IMAGES)
        for path in emulator:
            for field in ("version", "url", "sha256", "sha1"):
                self.assertEqual(emulator[path][field], runner[path][field], f"{path} {field}")

    def test_the_emulator_flags_are_the_same(self) -> None:
        one, other = ((ROOT / image / "files/etc/android-emulator/flags").read_bytes() for image in IMAGES)
        self.assertEqual(one, other)

    def test_no_lock_entry_brings_the_sdk_into_an_image(self) -> None:
        inputs = json.loads((ROOT / "lock.json").read_text("utf-8"))["inputs"]
        for name, entry in inputs.items():
            self.assertNotIn("dl.google.com/android", entry["url"], name)

    def test_both_images_carry_the_shared_tools(self) -> None:
        images = tomllib.loads((ROOT / "factory.toml").read_text("utf-8"))["images"]
        for image in IMAGES:
            self.assertEqual(images[image]["hooks"][:2], ["android/android-sdk-install", "android/android-avd-create"])


if __name__ == "__main__":
    unittest.main()
