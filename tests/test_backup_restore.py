import gzip
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
READ_ONLY = "$wgReadOnly = 'Backup in progress.';"
SETTINGS = """<?php
$wgDBserver = "localhost";
$wgDBname = "wiki";
$wgDBuser = "wiki";
$wgDBpassword = "test-only";
"""


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mediawiki-tests-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.wiki = self.root / "wiki with spaces"
        self.wiki.mkdir()
        (self.wiki / "maintenance").mkdir()
        (self.wiki / "images").mkdir()
        (self.wiki / "images" / "example.txt").write_text("image")
        self.settings = self.wiki / "LocalSettings.php"
        self.settings.write_text(SETTINGS + "?>\n")
        self.backups = self.root / "backups with spaces"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands.log"
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        CALL_LOG=str(self.log), TMPDIR=str(self.root))
        real_tar = subprocess.check_output(
            ["sh", "-c", "command -v tar"], text=True).strip()
        real_rm = subprocess.check_output(
            ["sh", "-c", "command -v rm"], text=True).strip()
        stub = """#!/bin/bash
name=${0##*/}
printf '%s %s\\n' "$name" "$*" >> "$CALL_LOG"
if [ "$name" = mysql ]; then
    cat >/dev/null
fi
if [ "$FAIL_COMMAND" = "$name" ]; then
    exit 17
fi
if [ "$SIGNAL_PARENT" = "$name" ]; then
    kill -TERM "$PPID"
    exit 17
fi
case "$name" in
    mysqldump) printf '%s\\n' '-- Dump completed on test';;
    php) printf '%s\\n' '<mediawiki></mediawiki>';;
    tar)
        if [ "$FAIL_TAR_MODE" = "$1" ] &&
            { [ -z "$FAIL_TAR_PATH" ] || [[ "$*" == *"$FAIL_TAR_PATH"* ]]; }; then
            exit 18
        fi
        exec REAL_TAR "$@";;
    gunzip) exec gzip -dc "$@";;
    rm) exec REAL_RM "$@";;
esac
""".replace("REAL_TAR", real_tar).replace("REAL_RM", real_rm)
        for command in ("mysqldump", "php", "mysql", "tar", "gunzip", "rm"):
            script = self.bin / command
            script.write_text(stub)
            script.chmod(0o700)

    def run_script(self, name, *args, **env):
        return subprocess.run(
            ["bash", str(ROOT / name), *map(str, args)],
            env=dict(self.env, **env), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def backup(self, *args, **env):
        return self.run_script("backup.sh", "-w", self.wiki,
                               "-d", self.backups, "-p", "test.prefix",
                               *args, **env)

    def restore(self, archive, destination, *args, **env):
        return self.run_script("restore.sh", "-a", archive,
                               "-w", destination, *args, **env)

    def assert_no_partial_backup(self):
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertNotIn(READ_ONLY, self.settings.read_text())
        self.assertTrue(self.settings.read_text().endswith("?>\n"))

    def make_archive(self, *, corrupt_sql=False, images_only=False,
                     missing_settings=False, missing_sql=False):
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as archive:
            content = (b"image" if images_only else
                       (SETTINGS + READ_ONLY + "\n").encode())
            member = tarfile.TarInfo(
                "images/example.txt" if images_only or missing_settings
                else "./LocalSettings.php")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        path = self.root / "test.prefix-mediawiki_backup.tar.gz"
        files = {
            "test.prefix-database_binary.sql.gz":
                b"not gzip" if corrupt_sql else gzip.compress(b"SELECT 1;\n"),
            "test.prefix-images.tar.gz" if images_only else
                "test.prefix-filesystem.tar.gz": inner.getvalue(),
        }
        if missing_sql:
            del files["test.prefix-database_binary.sql.gz"]
        with tarfile.open(path, "w:gz") as archive:
            for name, content in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        return path

    def assert_restore_failed(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(list(self.root.glob("mediawiki-restore.*")))

    def test_database_and_xml_pipeline_failures(self):
        for command in ("mysqldump", "php"):
            with self.subTest(command=command):
                result = self.backup(FAIL_COMMAND=command)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_partial_backup()

    def test_tar_export_and_combination_failures(self):
        for mode, args in (("--create", ()), ("--exclude-vcs", ("-c",)),
                           ("-zcf", ("-s",))):
            with self.subTest(mode=mode):
                result = self.backup(*args, FAIL_TAR_MODE=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_partial_backup()

    def test_interrupted_backup_restores_write_mode_and_cleans_up(self):
        result = self.backup(SIGNAL_PARENT="mysqldump")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assert_no_partial_backup()

    def test_cleanup_failure_is_reported_for_backup_and_restore(self):
        result = self.backup(FAIL_COMMAND="rm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Removing temporary backup files failed", result.stderr)
        archive = self.make_archive()
        result = self.restore(archive, self.root / "restored", FAIL_COMMAND="rm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Removing temporary restore files failed", result.stderr)

    def test_existing_backup_is_not_overwritten_on_export_failure(self):
        self.backups.mkdir()
        existing = self.backups / "test.prefix-database_binary.sql.gz"
        existing.write_bytes(b"previous backup")
        result = self.backup(FAIL_COMMAND="php")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(existing.read_bytes(), b"previous backup")
        self.assertEqual(list(self.backups.iterdir()), [existing])

    def test_existing_read_only_mode_is_preserved(self):
        for failure in ("", "mysqldump"):
            with self.subTest(failure=failure):
                self.settings.write_text(SETTINGS + READ_ONLY + "\n?>\n")
                result = self.backup(FAIL_COMMAND=failure)
                self.assertEqual(result.returncode == 0, not failure)
                self.assertIn(READ_ONLY, self.settings.read_text())

    def test_separate_archives_are_published_only_on_success(self):
        result = self.backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), [
            "test.prefix-database_binary.sql.gz",
            "test.prefix-images.tar.gz",
            "test.prefix-pages.xml.gz",
        ])
        self.assertNotIn(READ_ONLY, self.settings.read_text())

    def test_complete_combined_backup_restores_successfully(self):
        result = self.backup("-s", "-c")
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.backups / "test.prefix-mediawiki_backup.tar.gz"
        self.assertEqual(list(self.backups.iterdir()), [archive])
        destination = self.root / "restored wiki"
        result = self.restore(archive, destination, "-d", "-u")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(READ_ONLY, (destination / "LocalSettings.php").read_text())
        self.assertEqual((destination / "images" / "example.txt").read_text(), "image")
        self.assertFalse(list(self.root.glob("mediawiki-restore.*")))

    def test_corrupt_sql_is_rejected_before_filesystem_changes(self):
        archive = self.make_archive(corrupt_sql=True)
        destination = self.root / "restored"
        result = self.restore(archive, destination)
        self.assert_restore_failed(result)
        self.assertFalse((destination / "LocalSettings.php").exists())
        self.assertNotIn("mysql ", self.log.read_text())

    def test_missing_required_contents_are_rejected_before_restore(self):
        for missing in ("missing_settings", "missing_sql"):
            with self.subTest(missing=missing):
                archive = self.make_archive(**{missing: True})
                destination = self.root / "restored"
                result = self.restore(archive, destination)
                self.assert_restore_failed(result)
                self.assertFalse((destination / "LocalSettings.php").exists())
                self.assertNotIn("mysql ", self.log.read_text())

    def test_failed_import_does_not_enable_write_mode(self):
        for command in ("mysql", "gunzip"):
            with self.subTest(command=command):
                archive = self.make_archive()
                destination = self.root / f"restored-{command}"
                result = self.restore(archive, destination, FAIL_COMMAND=command)
                self.assert_restore_failed(result)
                self.assertIn(READ_ONLY, (destination / "LocalSettings.php").read_text())

    def test_interrupted_restore_keeps_read_only_mode_and_cleans_up(self):
        archive = self.make_archive()
        destination = self.root / "restored"
        result = self.restore(archive, destination, SIGNAL_PARENT="mysql")
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assert_restore_failed(result)
        self.assertIn(READ_ONLY, (destination / "LocalSettings.php").read_text())

    def test_failed_database_creation_and_first_grant_stop_restore(self):
        for option in ("-d", "-u"):
            with self.subTest(option=option):
                self.log.write_text("")
                archive = self.make_archive()
                result = self.restore(archive, self.root / "restored",
                                      option, FAIL_COMMAND="mysql")
                self.assert_restore_failed(result)
                calls = [line for line in self.log.read_text().splitlines()
                         if line.startswith("mysql ")]
                self.assertEqual(len(calls), 1)

    def test_archive_expansion_failure_stops_and_cleans_up(self):
        archive = self.make_archive()
        destination = self.root / "restored"
        result = self.restore(archive, destination, FAIL_TAR_MODE="-xzf")
        self.assert_restore_failed(result)
        self.assertFalse((destination / "LocalSettings.php").exists())
        self.assertNotIn("mysql ", self.log.read_text())

    def test_filesystem_extraction_failure_stops_before_import(self):
        archive = self.make_archive()
        result = self.restore(archive, self.root / "restored",
                              FAIL_TAR_MODE="-xzf",
                              FAIL_TAR_PATH="-filesystem.tar.gz")
        self.assert_restore_failed(result)
        self.assertNotIn("mysql ", self.log.read_text())

    def test_images_only_restore_requires_settings(self):
        archive = self.make_archive(images_only=True)
        destination = self.root / "restored"
        result = self.restore(archive, destination)
        self.assert_restore_failed(result)
        self.assertFalse((destination / "images").exists())
        (destination / "LocalSettings.php").write_text(SETTINGS)
        result = self.restore(archive, destination)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((destination / "images" / "example.txt").read_text(), "image")


if __name__ == "__main__":
    unittest.main()
