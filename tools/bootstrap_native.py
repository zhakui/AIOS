"""Portable Windows GNU Rust + Zig build tools in an explicitly selected cache directory."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("this bootstrap is for the Windows development environment")
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    metadata = tomllib.loads(urllib.request.urlopen("https://static.rust-lang.org/dist/channel-rust-stable.toml", timeout=60).read().decode())
    package = metadata["pkg"]["rust"]["target"]["x86_64-pc-windows-gnu"]
    url, expected = package["xz_url"], package["xz_hash"]
    archive = cache / url.rsplit("/", 1)[1]
    if not archive.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != expected:
        temporary = archive.with_suffix(".download")
        hasher = hashlib.sha256()
        with urllib.request.urlopen(url, timeout=120) as response, temporary.open("wb") as output:
            while True:
                data = response.read(1048576)
                if not data:
                    break
                hasher.update(data)
                output.write(data)
        if hasher.hexdigest() != expected:
            raise RuntimeError("Rust archive checksum mismatch")
        temporary.replace(archive)
    toolchain = cache / "rust"
    if not (toolchain / ".complete").exists():
        toolchain.mkdir(exist_ok=True)
        components = {"rustc", "cargo", "rust-std-x86_64-pc-windows-gnu", "rust-mingw"}
        with tarfile.open(archive, "r:xz") as source:
            for member in source:
                parts = Path(member.name).parts
                if len(parts) < 3 or parts[1] not in components or parts[2] not in ("bin", "lib", "libexec"):
                    continue
                destination = toolchain.joinpath(*parts[2:])
                if not destination.resolve().is_relative_to(toolchain.resolve()):
                    raise RuntimeError("unsafe toolchain archive path")
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with source.extractfile(member) as content, destination.open("wb") as output:
                        while True:
                            data = content.read(1048576)
                            if not data:
                                break
                            output.write(data)
        (toolchain / ".complete").write_text(expected)
    zig_root = cache / "zig"
    if not (zig_root / "ziglang/zig.exe").exists():
        subprocess.run([sys.executable, "-m", "pip", "install", "--target", str(zig_root), "ziglang==0.14.1"], check=True)
    zig = zig_root / "ziglang/zig.exe"
    wrappers = cache / "bin"
    wrappers.mkdir(exist_ok=True)
    for name, mode in (("cc", "cc"), ("cxx", "c++"), ("ar", "ar")):
        target = " -target x86_64-windows-gnu" if mode != "ar" else ""
        (wrappers / (name + ".cmd")).write_text(f'@"{zig}" {mode}{target} %*\n', encoding="utf-8")
    config = {"bin": str(toolchain / "bin"), "cargo_home": str(cache / "cargo-home"),
              "cc": str(wrappers / "cc.cmd"), "cxx": str(wrappers / "cxx.cmd"), "ar": str(wrappers / "ar.cmd"),
              "rust_version": metadata["pkg"]["rust"]["version"]}
    (cache / "environment.json").write_text(json.dumps(config, indent=2))
    subprocess.run([str(toolchain / "bin/rustc.exe"), "--version"], check=True)
    print(json.dumps(config, indent=2))


if __name__ == "__main__":
    main()
