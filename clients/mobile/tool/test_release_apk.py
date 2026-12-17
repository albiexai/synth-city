"""Exercise release checks without a signing key or network calls."""

import base64
import contextlib
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import release_apk as release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.root = Path(cache.name)
        self.apk = self.root / "unsigned.apk"
        self.apk.write_bytes(b"fixture")
        self.app = self.root / "mobile"
        (self.app / "lib").mkdir(parents=True)
        self.enterContext(patch.multiple(release, ROOT=self.root, APP=self.app, APK=self.apk))
        self.enterContext(patch.dict(os.environ, {"ANDROID_HOME": str(self.root)}, clear=False))

    def write_sources(self, version="4.6.0", pubspec="4.6.0+40601", dart="4.6.0+40601"):
        (self.root / "VERSION").write_text(f"{version}\n")
        (self.app / "pubspec.yaml").write_text(f"version: {pubspec}\n")
        (self.app / "lib/app_version.g.dart").write_text(f"const appVersion = '{dart}';\n")

    def test_code_comes_from_the_checked_manifest(self):
        for code in (1, 40601, 2_100_000_000):
            with self.subTest(code=code):
                label = f"4.6.0+{code}"
                self.write_sources(pubspec=label, dart=label)
                self.assertEqual(release.check_sources(), ("4.6.0", code))

    def test_source_drift_and_invalid_codes_fail(self):
        for changed in (
            {"version": "4.5.0"},
            {"version": "4.6.0-rc"},
            {"pubspec": "4.5.0+40601"},
            {"dart": "4.6.0+40600"},
            {"pubspec": "4.6.0+0"},
            {"pubspec": "4.6.0+-1"},
            {"pubspec": "4.6.0+040601"},
            {"pubspec": "4.6.0+2100000001", "dart": "4.6.0+2100000001"},
            {"pubspec": "4.6.0+40601\nversion: 4.6.0+40602"},
        ):
            with self.subTest(changed=changed):
                self.write_sources(**changed)
                with self.assertRaises(release.ReleaseError):
                    release.check_sources()

    def test_wrong_name_code_or_debug_build_fails(self):
        line = "package: name='ai.albiex.synth_mobile' versionCode='40601' versionName='4.6.0' "
        with patch("subprocess.run") as run:
            run.return_value.stdout = line
            release.check_package(self.apk, "4.6.0", 40601)
            for bad in [line.replace("40601", "40600"), line.replace("4.6.0", "4.5.0"),
                        line + "\napplication-debuggable\n"]:
                run.return_value.stdout = bad
                with self.assertRaises(release.ReleaseError):
                    release.check_package(self.apk, "4.6.0", 40601)

    def test_partial_or_missing_signing_inputs_refuse_publication(self):
        with patch("subprocess.run") as run:
            for missing in release.SIGNING:
                inputs = {k: "fixture" for k in release.SIGNING if k != missing}
                with self.assertRaisesRegex(release.ReleaseError, "Refusing unsigned"):
                    release.sign(self.apk, self.root / "output", inputs)
            run.assert_not_called()

    def test_signing_failure_does_not_log_inputs_or_leave_files(self):
        markers = [base64.b64encode(b"dummy-data").decode(), "alias-marker",
                   "store-marker", "key-marker"]
        inputs = dict(zip(release.SIGNING, markers))
        log = io.StringIO()
        with patch("subprocess.run") as run, contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            run.return_value = subprocess.CompletedProcess([], 1, markers[0], str(markers))
            with self.assertRaises(release.ReleaseError) as error:
                release.sign(self.apk, self.root / "output", inputs)
            argv = run.call_args.args[0]
            self.assertFalse(Path(argv[1][1:]).parent.exists())
        for marker in markers:
            self.assertNotIn(marker, log.getvalue() + str(error.exception) + str(argv))

    def test_missing_or_malformed_pin_stops_before_signing(self):
        with patch.object(release, "sign") as sign:
            for value in (None, "", "ab" * 31, "ab" * 33, "zz" * 32, "ab" * 32 + "\n"):
                with self.subTest(value=value), patch.dict(os.environ):
                    if value is None:
                        os.environ.pop("ANDROID_SIGNING_CERT_SHA256", None)
                    else:
                        os.environ["ANDROID_SIGNING_CERT_SHA256"] = value
                    with self.assertRaisesRegex(release.ReleaseError, "64 hexadecimal"):
                        release.publish_files("4.6.0", 40601, {})
            sign.assert_not_called()

    @patch.dict(os.environ, {"ANDROID_SIGNING_CERT_SHA256": "AB" * 32})
    def test_signed_digest_and_fingerprint_require_verified_output(self):
        cert = "ab" * 32
        with patch.object(release, "check_package"), patch.object(release, "sign") as sign, \
                patch("subprocess.run") as verify:
            sign.side_effect = lambda src, dst, inputs: dst.write_bytes(b"test-package")
            message = f"Signer #1 certificate SHA-256 digest: {cert}\n"
            wrong_signer = message.replace(cert, "cd" * 32)
            for status, output in [(1, message), (0, ""), (0, message * 2), (0, wrong_signer)]:
                verify.return_value = subprocess.CompletedProcess([], status, output)
                with self.assertRaises(release.ReleaseError):
                    release.publish_files("4.6.0", 40601, {})
                self.assertEqual(list(self.root.glob("albiex*")), [])
            verify.return_value = subprocess.CompletedProcess([], 0, message)
            release.publish_files("4.6.0", 40601, {})
        name = "albiex-synth-city-v4.6.0.apk"
        self.assertEqual((self.root / (name + ".cert.sha256")).read_text(), cert + "\n")
        digest = hashlib.sha256(b"test-package").hexdigest()
        self.assertEqual((self.root / (name + ".sha256")).read_text(), f"{digest}  {name}\n")
