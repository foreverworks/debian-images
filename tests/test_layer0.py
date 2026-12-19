"""The layer0 images: the definition, its stage table, the hooks' rules and the files, checked offline.

The stage table is read with the factory's own parser when one can be imported (a source tree named by
DEBIAN_IMAGE_FACTORY_SRC, with the input-lock beside it, as a PYTHONPATH, or the release in .factory), and always against the rules written out here. The hooks run
against a made-up root, with stand-ins for systemctl, ldd and dpkg-query: nothing here builds an image.
"""

import importlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = tomllib.loads((ROOT / "factory.toml").read_text("utf-8"))
LOCK = json.loads((ROOT / "lock.json").read_text("utf-8"))
INSTALLER = "layer0-installer"
OS = "layer0-os"
HOOKS = {INSTALLER: ROOT / "layer0/hooks/installer.sh", OS: ROOT / "layer0/hooks/os.sh"}
REMOTE = re.compile(r"github:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/(?!\.{1,2}\Z)[A-Za-z0-9._-]+")


def table(value: object) -> dict[str, object]:
    assert isinstance(value, dict), value
    return {str(key): item for key, item in value.items()}


def strings(value: object) -> list[str]:
    assert isinstance(value, list), value
    assert all(isinstance(item, str) for item in value), value
    return [str(item) for item in value]


def image(name: str) -> dict[str, object]:
    return table(table(DEFINITION["images"])[name])


def stages() -> dict[str, object]:
    return table(table(DEFINITION["stages"])[INSTALLER])


def stage(name: str) -> dict[str, object]:
    return table(stages()[name])


def required(name: str) -> dict[str, object]:
    return table(stage(name)["required"])


def glob_regex(glob: str) -> re.Pattern[str]:
    """The factory's glob: `**` any characters, `*` any but `/`, `?` one but `/`."""
    out = ""
    index = 0
    while index < len(glob):
        if glob.startswith("**", index):
            out += ".*"
            index += 2
            while index < len(glob) and glob[index] == "*":
                index += 1
        elif glob[index] == "*":
            out += "[^/]*"
            index += 1
        elif glob[index] == "?":
            out += "[^/]"
            index += 1
        else:
            out += re.escape(glob[index])
            index += 1
    return re.compile(out)


def matches(globs: Sequence[str], path: str) -> bool:
    return any(glob_regex(glob).fullmatch(path) for glob in globs)


def factory_stagetable() -> ModuleType | None:
    """The factory's own parser of the table, or None when no release of it that has one is at hand."""
    places = [[one] for one in os.environ.get("DEBIAN_IMAGE_FACTORY_SRC", "").split(os.pathsep) if one]
    places += [[str(path)] for path in sorted((ROOT / ".factory").glob("*.pyz"))]
    for place in places:
        sys.path[:0] = place
        try:
            return importlib.import_module("debian_image_factory.stagetable")
        except ImportError:
            for name in [name for name in sys.modules if name.split(".")[0] == "debian_image_factory"]:
                del sys.modules[name]
        finally:
            del sys.path[: len(place)]
    return None


class DefinitionTests(unittest.TestCase):
    def test_components_hold_zfs_and_firmware(self) -> None:
        components = strings(table(DEFINITION["debian"])["components"])
        self.assertEqual(components, ["main", "contrib", "non-free-firmware"])

    def test_the_two_images(self) -> None:
        for name, kind in ((INSTALLER, "installer"), (OS, "os")):
            with self.subTest(name=name):
                self.assertEqual(image(name)["kind"], kind)
                self.assertEqual(image(name)["parent"], "core")
                self.assertEqual([ROOT / hook for hook in strings(image(name)["hooks"])], [HOOKS[name]])
                self.assertTrue(HOOKS[name].is_file())
                self.assertTrue((ROOT / str(image(name)["files"])).is_dir())

    def test_the_kernel_is_debians_metapackage_and_nothing_else(self) -> None:
        for name in (INSTALLER, OS):
            packages = strings(image(name)["packages"])
            with self.subTest(name=name):
                self.assertIn("linux-image-amd64", packages)
                self.assertIn("linux-headers-amd64", packages)
                self.assertFalse([one for one in packages if "{" in one], "a token the factory does not fill")
                self.assertFalse([one for one in packages if re.match(r"linux-(image|headers)-\d", one)])

    def test_zfs_is_in_both(self) -> None:
        for name in (INSTALLER, OS):
            packages = strings(image(name)["packages"])
            with self.subTest(name=name):
                self.assertTrue({"zfs-dkms", "zfsutils-linux", "zfs-zed"} <= set(packages))
        self.assertIn("zfs-initramfs", strings(image(OS)["packages"]))

    def test_no_package_is_listed_twice(self) -> None:
        for name in (INSTALLER, OS):
            packages = strings(image(name)["packages"])
            with self.subTest(name=name):
                self.assertEqual(sorted(set(packages)), sorted(packages))

    def test_the_os_pins_its_apt_sources_to_the_baseline_but_not_security(self) -> None:
        self.assertEqual(image(OS)["apt_sources"], "baseline-except-security")
        self.assertNotIn("apt_sources", image(INSTALLER))

    def test_the_hooks_requirements_are_in_the_os_package_list(self) -> None:
        text = HOOKS[OS].read_text("utf-8")
        units = re.search(r"for unit in ([^;]+); do", text)
        assert units is not None
        self.assertTrue(set(units.group(1).split()) <= set(strings(image(OS)["packages"])))

    def test_no_parameter_and_no_module_is_needed(self) -> None:
        self.assertNotIn("params", DEFINITION)
        for name in (INSTALLER, OS):
            self.assertNotIn("modules", image(name))
        self.assertFalse(required("stage2").get("if_package"))

    def test_the_lock_has_the_baseline(self) -> None:
        entry = table(table(LOCK["inputs"])["debian-baseline"])
        self.assertRegex(str(entry["version"]), r"^\d{8}T\d{6}Z$")
        self.assertRegex(str(entry["sha256"]), r"^[0-9a-f]{64}$")
        self.assertIn("{version}", str(entry["url"]))
        self.assertNotIn("used_by", entry)


class StageTableTests(unittest.TestCase):
    """The rules of the factory's stagetable.py, written out so that they hold without it."""

    def test_the_table_has_its_sections(self) -> None:
        self.assertEqual(set(stages()), {"remote", "drop", "stage1", "stage2"})
        self.assertEqual(set(table(stages()["drop"])), {"packages", "paths"})
        self.assertEqual(set(stage("stage1")), {"packages", "cut", "modules", "firmware", "paths", "required", "budget_mib"})
        self.assertEqual(set(stage("stage2")), {"paths", "required", "budget_mib"})

    def test_the_remote_is_this_repository(self) -> None:
        remote = str(stages()["remote"])
        self.assertRegex(remote, REMOTE)
        self.assertEqual(remote, "github:foreverworks/debian-images")

    def test_budgets_are_whole_numbers(self) -> None:
        for name in ("stage1", "stage2"):
            budget = stage(name)["budget_mib"]
            self.assertIsInstance(budget, int)
            assert isinstance(budget, int)
            self.assertGreaterEqual(budget, 1)

    def test_lists_hold_distinct_items(self) -> None:
        lists = [
            strings(table(stages()["drop"])[key]) for key in ("packages", "paths")
        ] + [strings(stage("stage1")[key]) for key in ("packages", "cut", "modules", "firmware", "paths")]
        lists += [strings(stage("stage2")["paths"])]
        for name in ("stage1", "stage2"):
            lists += [strings(required(name)[key]) for key in ("modules", "paths")]
        for items in lists:
            self.assertEqual(len(set(items)), len(items), items)

    def test_paths_are_relative_and_required_paths_are_not_globs(self) -> None:
        globs = strings(table(stages()["drop"])["paths"]) + strings(stage("stage2")["paths"])
        globs += [item for key in ("modules", "firmware", "paths") for item in strings(stage("stage1")[key])]
        plain = [item for name in ("stage1", "stage2") for item in strings(required(name)["paths"])]
        for path in globs + plain:
            self.assertFalse(path.startswith("/"), path)
            self.assertFalse({"", ".", ".."} & set(path.split("/")), path)
        for path in plain:
            self.assertIsNone(re.search(r"[*?]", path), path)

    def test_stage1_roots_and_cut_do_not_meet(self) -> None:
        roots = strings(stage("stage1")["packages"])
        self.assertTrue(roots)
        self.assertFalse(set(roots) & set(strings(stage("stage1")["cut"])))

    def test_the_factory_reads_the_table(self) -> None:
        parser = factory_stagetable()
        if parser is None:
            self.skipTest("no factory release with stagetable.py at hand (set DEBIAN_IMAGE_FACTORY_SRC)")
        parsed = parser.parse(stages(), "stages." + INSTALLER)
        self.assertEqual(parsed.remote, stages()["remote"])
        self.assertEqual(parsed.stage1.budget_mib, stage("stage1")["budget_mib"])


class DropTests(unittest.TestCase):
    patterns = strings(table(stages()["drop"])["packages"])

    def dropped(self, name: str) -> bool:
        return any(re.fullmatch(pattern, name) for pattern in self.patterns)

    def test_the_patterns_are_regular_expressions(self) -> None:
        for pattern in self.patterns:
            re.compile(pattern)

    def test_the_only_dropped_package_asked_for_is_what_dkms_builds_with(self) -> None:
        """The headers metapackage is installed so that dkms builds ZFS, and its files leave the kit: every other
        package the definition asks for stays."""
        asked = strings(image(INSTALLER)["packages"])
        self.assertEqual([one for one in asked if self.dropped(one)], ["linux-headers-amd64"])

    def test_no_dropped_package_is_a_root_of_stage_1(self) -> None:
        self.assertEqual([one for one in strings(stage("stage1")["packages"]) if self.dropped(one)], [])

    def test_the_kernel_metapackages(self) -> None:
        self.assertTrue(self.dropped("linux-headers-amd64"))
        self.assertTrue(self.dropped("linux-headers-6.12.118+deb13-amd64"))
        self.assertTrue(self.dropped("linux-headers-6.12.118+deb13-common"))
        self.assertTrue(self.dropped("linux-kbuild-6.12.118+deb13"))
        self.assertFalse(self.dropped("linux-image-amd64"))
        self.assertFalse(self.dropped("linux-image-6.12.118+deb13-amd64"))
        self.assertFalse(self.dropped("linux-base"))

    def test_what_stays_is_not_dropped(self) -> None:
        for name in ("zfs-dkms", "dkms", "zfsutils-linux", "libzfs6linux", "kexec-tools", "python3", "perl-base", "libgcc-s1"):
            self.assertFalse(self.dropped(name), name)

    def test_the_toolchain_is_dropped(self) -> None:
        for name in ("gcc-14", "cpp-14", "binutils", "make", "dpkg-dev", "perl", "libc6-dev", "libperl5.40", "libgcc-14-dev"):
            self.assertTrue(self.dropped(name), name)

    def test_required_items_are_not_under_a_dropped_path(self) -> None:
        drop = strings(table(stages()["drop"])["paths"])
        for name in ("stage1", "stage2"):
            for path in strings(required(name)["paths"]):
                self.assertFalse(matches(drop, path), path)

    def test_the_kernel_and_the_module_trees_are_not_dropped_by_path(self) -> None:
        drop = strings(table(stages()["drop"])["paths"])
        self.assertTrue(matches(drop, "boot/vmlinuz-6.12.118+deb13-amd64"))
        self.assertFalse(matches(drop, "usr/lib/modules/6.12.118+deb13-amd64/updates/dkms/zfs.ko.xz"))
        self.assertFalse(matches(drop, "usr/lib/firmware/rtl_nic/rtl8168d-1.fw"))
        self.assertFalse(matches(drop, "usr/lib/udev/hwdb.bin"))

    def test_the_boot_stage_holds_the_network_and_disk_drivers(self) -> None:
        modules = strings(stage("stage1")["modules"])
        for path in (
            "drivers/net/ethernet/intel/e1000e/e1000e.ko.xz",
            "drivers/net/virtio_net.ko.xz",
            "drivers/nvme/host/nvme.ko.xz",
            "drivers/ata/ahci.ko.xz",
            "fs/squashfs/squashfs.ko.xz",
            "fs/overlayfs/overlay.ko.xz",
        ):
            self.assertTrue(matches(modules, path), path)
        self.assertFalse(matches(modules, "fs/zfs/zfs.ko"))

    def test_the_mount_scripts_own_needs_are_not_repeated(self) -> None:
        """The factory requires of stage 1 whatever the script runs; the table lists what is beyond that."""
        script = {"usr/bin/cat", "usr/bin/mount", "usr/bin/flock", "usr/bin/curl", "usr/sbin/modprobe", "usr/bin/sh"}
        self.assertFalse(script & set(strings(required("stage1")["paths"])))
        self.assertFalse({"loop", "overlay", "squashfs"} & set(strings(required("stage1")["modules"])))


class FilesTests(unittest.TestCase):
    def test_the_file_trees_hold_exactly_these(self) -> None:
        found = {
            str(path.relative_to(ROOT / "layer0/files"))
            for path in (ROOT / "layer0/files").rglob("*")
            if path.is_file()
        }
        self.assertEqual(
            found,
            {
                "installer/etc/systemd/network/99-dhcp.network",
                "installer/etc/systemd/system/ssh-keygen-boot.service",
                "os/etc/initramfs-tools/conf.d/resume",
                "os/etc/locale.conf",
                "os/etc/ssh/sshd_config.d/10-layer0.conf",
                "os/etc/systemd/system/zfs-import-bpool.service",
            },
        )

    def test_nothing_of_a_machines_identity_or_access_is_shipped(self) -> None:
        for path in (ROOT / "layer0/files").rglob("*"):
            name = path.name
            self.assertFalse(name.startswith("ssh_host_") or name in ("authorized_keys", "passwd", "shadow", "hostname", "machine-id"))
            if path.is_file():
                text = path.read_text("utf-8")
                self.assertNotIn("PRIVATE KEY", text)
                self.assertNotRegex(text, r"ssh-(rsa|ed25519) AAAA")

    def test_ssh_is_key_only(self) -> None:
        text = (ROOT / "layer0/files/os/etc/ssh/sshd_config.d/10-layer0.conf").read_text("utf-8")
        settings = {line.split()[0]: line.split()[1] for line in text.splitlines() if line and not line.startswith("#")}
        self.assertEqual(
            settings,
            {"PasswordAuthentication": "no", "KbdInteractiveAuthentication": "no", "PermitRootLogin": "prohibit-password"},
        )

    def test_the_installer_makes_host_keys_each_boot(self) -> None:
        text = (ROOT / "layer0/files/installer/etc/systemd/system/ssh-keygen-boot.service").read_text("utf-8")
        self.assertIn("ExecStart=/usr/bin/ssh-keygen -A", text)
        self.assertIn("Before=ssh.service", text)

    def test_the_hooks_are_executable_bash(self) -> None:
        for hook in HOOKS.values():
            self.assertTrue(hook.stat().st_mode & stat.S_IXUSR, hook)
            self.assertEqual(hook.read_text("utf-8").splitlines()[0], "#!/bin/bash")

    def test_the_docs_say_how_it_starts(self) -> None:
        text = (ROOT / "docs/layer0.md").read_text("utf-8")
        for phrase in ("initrd.zst", "authorized_keys", "kexec-libs.txt", "stage2.sources", "newc", "CDDL", "GPL-2.0"):
            self.assertIn(phrase, text)
        self.assertNotIn("\u2014", text)


STUBS = {
    "systemctl": """#!/bin/sh
echo "systemctl $*" >> "$ROOT/calls"
verb=$1
shift
case $verb in
enable)
    mkdir -p "$ROOT/etc/systemd/system/multi-user.target.wants"
    for unit in "$@"; do
        case $unit in *.*) ;; *) unit=$unit.service ;; esac
        : > "$ROOT/etc/systemd/system/multi-user.target.wants/$unit"
    done ;;
mask)
    for unit in "$@"; do
        case $unit in *.*) ;; *) unit=$unit.service ;; esac
        ln -sf /dev/null "$ROOT/etc/systemd/system/$unit"
    done ;;
esac
""",
    "ldd": """#!/bin/sh
printf '\\tlinux-vdso.so.1 (0x00007ffd)\\n\\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f00)\\n'
""",
    "dpkg-query": """#!/bin/sh
for last; do :; done
if [ "$last" = "${MISSING:-}" ]; then echo 'unknown ok not-installed'; exit 0; fi
echo 'install ok installed'
""",
}


class HookTests(unittest.TestCase):
    """Each hook, rewritten to work below a made-up root and run with stand-ins for what needs a real system."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.top = Path(temporary.name)
        self.root = self.top / "root"
        self.bin = self.top / "bin"
        self.bin.mkdir()
        for name, text in STUBS.items():
            (self.bin / name).write_text(text, "utf-8")
            (self.bin / name).chmod(0o755)
        self.kernel = "6.12.0-test-amd64"
        for directory in (
            f"usr/lib/modules/{self.kernel}/updates/dkms", "var/lib/dkms", "etc/zfs/zfs-list.cache", "etc/default",
            "etc/systemd/system", "usr/share/zoneinfo/Etc", "usr/sbin",
        ):  # fmt: skip
            (self.root / directory).mkdir(parents=True)
        for file in (
            f"usr/lib/modules/{self.kernel}/updates/dkms/zfs.ko.xz", "var/lib/dkms/mok.key", "var/lib/dkms/mok.pub",
            "etc/hostid", "etc/zfs/zpool.cache", "usr/share/zoneinfo/Etc/UTC", "usr/sbin/kexec",
        ):  # fmt: skip
            (self.root / file).write_text("x", "utf-8")

    def run_hook(self, name: str, **environment: str) -> subprocess.CompletedProcess[str]:
        text = HOOKS[name].read_text("utf-8")
        text = re.sub(r'(^|[ "(=])/(usr|var|etc)/', r"\1$ROOT/\2/", text, flags=re.MULTILINE)
        text = text.replace('"/$KEXEC_LIBS"', '"$ROOT/$KEXEC_LIBS"')
        script = self.top / "hook.sh"
        script.write_text(text, "utf-8")
        return subprocess.run(
            ["bash", str(script)],
            env={"PATH": f"{self.bin}:{os.environ['PATH']}", "ROOT": str(self.root), **environment},
            capture_output=True, text=True, check=False, timeout=60, stdin=subprocess.DEVNULL,
        )  # fmt: skip

    def calls(self) -> list[str]:
        return (self.root / "calls").read_text("utf-8").splitlines()

    def test_both_remove_the_signing_key_and_the_hostid(self) -> None:
        for name in (INSTALLER, OS):
            with self.subTest(name=name):
                (self.root / "var/lib/dkms/mok.key").write_text("x", "utf-8")
                (self.root / "etc/hostid").write_text("x", "utf-8")
                done = self.run_hook(name)
                self.assertEqual(done.returncode, 0, done.stderr)
                for gone in ("var/lib/dkms/mok.key", "var/lib/dkms/mok.pub", "etc/hostid", "etc/zfs/zpool.cache", "etc/zfs/zfs-list.cache"):
                    self.assertFalse((self.root / gone).exists(), gone)

    def test_the_installer_masks_everything_that_touches_a_pool(self) -> None:
        self.assertEqual(self.run_hook(INSTALLER).returncode, 0)
        masked = {unit for line in self.calls() if line.startswith("systemctl mask") for unit in line.split()[2:]}
        self.assertTrue(
            {"zfs-import-cache", "zfs-import-scan", "zfs-mount", "zfs-share", "zfs-zed", "zfs-volume-wait"} <= masked
        )
        enabled = {unit for line in self.calls() if line.startswith("systemctl enable") for unit in line.split()[2:]}
        self.assertEqual(enabled, {"systemd-networkd", "ssh", "ssh-keygen-boot"})

    def test_the_installer_lists_kexecs_libraries(self) -> None:
        self.assertEqual(self.run_hook(INSTALLER).returncode, 0)
        listing = (self.root / "usr/lib/layer0/kexec-libs.txt").read_text("utf-8")
        self.assertIn("libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6", listing)

    def test_the_os_masks_tmp_and_enables_its_units(self) -> None:
        done = self.run_hook(OS)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.readlink(self.root / "etc/systemd/system/tmp.mount"), "/dev/null")
        self.assertEqual(os.readlink(self.root / "etc/default/locale"), "../locale.conf")
        self.assertIn("systemctl enable systemd-networkd zfs-import-bpool.service", self.calls())

    def test_the_os_requires_its_boot_packages(self) -> None:
        done = self.run_hook(OS, MISSING="grub2-common")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("grub2-common is not installed", done.stderr)

    def test_one_kernel_only(self) -> None:
        (self.root / "usr/lib/modules/6.1.0-other-amd64").mkdir()
        for name in (INSTALLER, OS):
            with self.subTest(name=name):
                done = self.run_hook(name)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("exactly one kernel", done.stderr)

    def test_a_missing_zfs_module_fails(self) -> None:
        (self.root / f"usr/lib/modules/{self.kernel}/updates/dkms/zfs.ko.xz").unlink()
        for name in (INSTALLER, OS):
            with self.subTest(name=name):
                done = self.run_hook(name)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("dkms did not build it", done.stderr)


if __name__ == "__main__":
    unittest.main()
