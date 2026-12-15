"""Build the unsigned Android package or sign a checked package in release CI."""

import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

APP = Path(__file__).resolve().parents[1]
ROOT = APP.parents[1]
APK = APP / "build/app/outputs/flutter-apk/app-release.apk"
SIGNING = ("ANDROID_KEYSTORE_BASE64", "ANDROID_KEY_ALIAS",
           "ANDROID_STORE_PASSWORD", "ANDROID_KEY_PASSWORD")


class ReleaseError(Exception):
    """Only fixed, public diagnostics may reach the release log."""


def version_code(version):
    if not re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d?)\.(0|[1-9]\d?)", version, re.ASCII):
        raise ReleaseError("Use a numeric release with minor and patch in 0..99.")
    major, minor, patch = map(int, version.split("."))
    code = major * 10000 + minor * 100 + patch
    if not 0 < code <= 2_100_000_000:
        raise ReleaseError("Android version code out of range.")
    return code


def check_sources():
    version = (ROOT / "VERSION").read_text().strip()
    label = f"{version}+{version_code(version)}"
    pubspec = (APP / "pubspec.yaml").read_text().splitlines()
    dart = (APP / "lib/app_version.g.dart").read_text().splitlines()
    if f"version: {label}" not in pubspec or f"const appVersion = '{label}';" not in dart:
        raise ReleaseError("Android version differs from VERSION. Update pubspec.yaml and regenerate the brand.")
    return version


def tools():
    return Path(os.environ["ANDROID_HOME"]) / "build-tools/36.0.0"


def check_package(apk, version):
    result = subprocess.run([tools() / "aapt", "dump", "badging", apk],
                            capture_output=True, check=True, text=True)
    expected = (f"package: name='ai.albiex.synth_mobile' versionCode='{version_code(version)}' "
                f"versionName='{version}' ")
    if not result.stdout.startswith(expected) or "application-debuggable" in result.stdout.splitlines():
        raise ReleaseError("Wrong Android package, version or release mode.")


def build(version):
    print("Building an unsigned APK. Do not publish this file.", flush=True)
    APK.unlink(missing_ok=True)
    # Flutter must regenerate the release plugin list without integration_test.
    subprocess.run(["flutter", "build", "apk", "--release"], cwd=APP, check=True)
    check_sources()
    check_package(APK, version)
    subprocess.run([tools() / "zipalign", "-c", "-P", "16", "4", APK], check=True)
    result = subprocess.run([tools() / "apksigner", "verify", APK], capture_output=True)
    if result.returncode != 1 or b"Missing META-INF/MANIFEST.MF" not in result.stderr:
        raise ReleaseError("Expected an unsigned release APK.")
    print(f"Checked unsigned APK {version}+{version_code(version)}.")


def sign(apk, output, inputs):
    # Only the signing step receives these inputs. Never forward them to Flutter.
    if not all(inputs.get(name) for name in SIGNING):
        raise ReleaseError("Missing signing inputs. Refusing unsigned publication.")
    alias = inputs["ANDROID_KEY_ALIAS"]
    if any(c in alias for c in "\r\n\0"):
        raise ReleaseError("Invalid signing alias.")
    with tempfile.TemporaryDirectory() as directory:
        store = Path(directory) / "upload.jks"
        store.write_bytes(base64.b64decode(inputs["ANDROID_KEYSTORE_BASE64"], validate=True))
        # Java expands the private argument file. Keep the alias out of process arguments.
        args = Path(directory) / "sign.args"
        options = ["-jar", tools() / "lib/apksigner.jar", "sign", "--ks", store,
                   "--ks-key-alias", alias, "--ks-pass", "env:ANDROID_STORE_PASSWORD",
                   "--key-pass", "env:ANDROID_KEY_PASSWORD", "--out", output, apk]
        args.write_text("".join('"' + str(arg).replace("\\", "\\\\").replace('"', '\\"') + '"\n'
                                for arg in options))
        env = {"PATH": os.environ["PATH"], **{k: inputs[k] for k in SIGNING[2:]}}
        result = subprocess.run(["java", f"@{args}"], capture_output=True, env=env)
        if result.returncode:
            raise ReleaseError("APK signing failed. Signing diagnostics suppressed.")


def fingerprint(apk):
    result = subprocess.run([tools() / "apksigner", "verify", "--print-certs", apk],
                            capture_output=True, text=True)
    matches = re.findall(r"^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]{64})$",
                         result.stdout, re.MULTILINE)
    if result.returncode or len(matches) != 1:
        raise ReleaseError("APK signature or certificate check failed.")
    return matches[0].lower()


def publish_files(version, inputs):
    expected = os.environ.get("ANDROID_SIGNING_CERT_SHA256", "")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise ReleaseError("Set ANDROID_SIGNING_CERT_SHA256 to 64 hexadecimal digits.")
    check_package(APK, version)
    target = ROOT / f"albiex-synth-city-v{version}.apk"
    with tempfile.TemporaryDirectory(dir=ROOT) as directory:
        signed = Path(directory) / "signed.apk"
        sign(APK, signed, inputs)
        check_package(signed, version)
        cert = fingerprint(signed)
        if cert != expected.lower():
            raise ReleaseError("The Android signing certificate differs from the trusted fingerprint.")
        digest = hashlib.sha256(signed.read_bytes()).hexdigest()
        signed.replace(target)
    target.with_suffix(".apk.sha256").write_text(f"{digest}  {target.name}\n")
    target.with_suffix(".apk.cert.sha256").write_text(cert + "\n")


def main():
    try:
        inputs = {k: os.environ.pop(k, "") for k in SIGNING}
        version = check_sources()
        if sys.argv[1:] == ["build"]:
            build(version)
        elif sys.argv[1:] == ["sign"] and os.environ.get("DRY_RUN") == "false":
            publish_files(version, inputs)
        else:
            raise ReleaseError("Use build for an unsigned dry run. Signing requires an explicit release.")
    except ReleaseError as exc:
        sys.exit(str(exc))
    except Exception:
        # Tool diagnostics and exception arguments may contain signing data.
        sys.exit("Android release failed. No APK may be published.")


if __name__ == "__main__":
    main()
