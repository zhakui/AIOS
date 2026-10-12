"""Build the dependency-free demo using verified official SDK archives and JDK 17.

No Gradle/Android Studio installation or global environment mutation is required.
Downloaded archives retain their upstream licenses in the selected build cache.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "https://dl.google.com/android/repository/"


def sdk_archive(tree, package, host):
    node = next(n for n in tree.findall("remotePackage") if n.attrib.get("path") == package)
    for archive in node.findall("archives/archive"):
        if archive.findtext("host-os") in (None, host):
            complete = archive.find("complete")
            checksum = complete.find("checksum")
            return complete.findtext("url"), checksum.attrib.get("type", "sha1"), checksum.text.strip()
    raise RuntimeError("no matching SDK archive: " + package)


def install_archive(cache, description):
    filename, algorithm, expected = description
    archive = cache / filename
    if not archive.exists() or hashlib.new(algorithm, archive.read_bytes()).hexdigest() != expected:
        temporary = archive.with_suffix(".download")
        digest = hashlib.new(algorithm)
        with urllib.request.urlopen(REPOSITORY + filename, timeout=120) as response, temporary.open("wb") as output:
            while True:
                chunk = response.read(1048576)
                if not chunk:
                    break
                output.write(chunk)
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise RuntimeError("SDK archive checksum mismatch: " + filename)
        temporary.replace(archive)
    target = cache / archive.stem
    if not (target / ".complete").exists():
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zipped:
            for info in zipped.infolist():
                destination = (target / info.filename).resolve()
                if not destination.is_relative_to(target.resolve()):
                    raise RuntimeError("unsafe SDK archive path")
            zipped.extractall(target)
        (target / ".complete").write_text(expected)
    return target


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "build/android-demo")
    args = parser.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    raw = urllib.request.urlopen(REPOSITORY + "repository2-1.xml", timeout=60).read()
    tree = ET.fromstring(raw)
    for element in tree.iter():
        element.tag = element.tag.split("}")[-1]
    host = "windows" if os.name == "nt" else "linux"
    platform = install_archive(args.cache, sdk_archive(tree, "platforms;android-34", host))
    tools = install_archive(args.cache, sdk_archive(tree, "build-tools;34.0.0", host))
    android_jar = next(platform.rglob("android.jar"))
    aapt = next(tools.rglob("aapt2.exe" if os.name == "nt" else "aapt2"))
    zipalign = next(tools.rglob("zipalign.exe" if os.name == "nt" else "zipalign"))
    if os.name != "nt":
        aapt.chmod(0o755)
        zipalign.chmod(0o755)
    java_info = subprocess.run(["java", "-XshowSettings:properties", "-version"], capture_output=True, text=True, check=True)
    java_home = Path(re.search(r"java.home = (.+)", java_info.stderr).group(1).strip())
    suffix = ".exe" if os.name == "nt" else ""
    java = str(java_home / "bin" / ("java" + suffix))
    javac = str(java_home / "bin" / ("javac" + suffix))
    jar = str(java_home / "bin" / ("jar" + suffix))
    keytool = str(java_home / "bin" / ("keytool" + suffix))
    classes = args.output / "classes"
    dex = args.output / "dex"
    classes.mkdir(exist_ok=True)
    dex.mkdir(exist_ok=True)

    def run(*command):
        subprocess.run(list(map(str, command)), check=True)

    run(javac, "--release", "8", "-encoding", "UTF-8", "-cp", android_jar, "-d", classes,
        ROOT / "sdk/android/library/src/main/java/io/aios/sdk/AiosClient.java",
        ROOT / "sdk/android/library/src/main/java/io/aios/sdk/PlatformServices.java", ROOT / "examples/android-demo/MainActivity.java")
    run(jar, "cf", args.output / "classes.jar", "-C", classes, ".")
    run(java, "-cp", next(tools.rglob("d8.jar")), "com.android.tools.r8.D8", "--lib", android_jar,
        "--min-api", "26", "--output", dex, args.output / "classes.jar")
    unsigned = args.output / "unsigned.apk"
    manifest = json.loads((ROOT / "examples/android-demo/manifest.json").read_text(encoding="utf-8"))
    run(aapt, "link", "-o", unsigned, "-I", android_jar, "--manifest", ROOT / "examples/android-demo/AndroidManifest.xml",
        "--version-code", str(manifest["runtime"]["android"]["version_code"]), "--version-name", manifest["app"]["version"])
    with zipfile.ZipFile(unsigned, "a", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(dex.glob("*.dex")):
            archive.write(path, path.name)
    aligned = args.output / "aligned.apk"
    run(zipalign, "-f", "4", unsigned, aligned)
    key = args.cache / "aios-demo.p12"
    password = "aios-development-demo-only"
    if not key.exists():
        run(keytool, "-genkeypair", "-keystore", key, "-storetype", "PKCS12", "-alias", "aios-demo",
            "-storepass", password, "-keypass", password, "-keyalg", "RSA", "-keysize", "2048",
            "-validity", "3650", "-dname", "CN=AIOS Development Demo")
    package = args.output / "package"
    package.mkdir(exist_ok=True)
    apk = package / "demo.apk"
    signer = next(tools.rglob("apksigner.jar"))
    run(java, "-jar", signer, "sign", "--ks", key, "--ks-pass", "pass:" + password,
        "--ks-key-alias", "aios-demo", "--out", apk, aligned)
    run(java, "-jar", signer, "verify", "--verbose", apk)
    shutil.copyfile(ROOT / "examples/android-demo/manifest.json", package / "manifest.json")
    print(json.dumps({"apk": str(apk), "package_source": str(package), "sha256": hashlib.sha256(apk.read_bytes()).hexdigest()}, indent=2))


if __name__ == "__main__":
    main()
