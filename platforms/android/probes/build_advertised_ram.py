"""Build the one-shot DEX with a JDK and Android SDK on Windows."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile


def build(jdk, sdk, build_tools, platform):
    here = Path(__file__).resolve().parent
    source = here / "PerfCollectAdvertisedRam.java"
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        android_jar = sdk / "platforms" / platform / "android.jar"
        subprocess.run([
            str(jdk / "bin" / "javac.exe"), "--release", "8", "-classpath",
            str(android_jar), "-d", str(folder), str(source),
        ], check=True)
        subprocess.run([
            str(jdk / "bin" / "java.exe"), "-cp",
            str(sdk / "build-tools" / build_tools / "lib" / "d8.jar"),
            "com.android.tools.r8.D8", "--min-api", "26", "--lib", str(android_jar),
            "--output", str(folder), str(folder / "PerfCollectAdvertisedRam.class"),
        ], check=True)
        data = (folder / "classes.dex").read_bytes()
        dex = here / "advertised_ram.dex"
        dex.write_bytes(data)
        manifest = {
            "source": source.name,
            "source_sha256": hashlib.sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
            "platform": platform,
            "build_tools": build_tools,
            "min_api": 26,
            "artifacts": {dex.name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}},
        }
        (here / "build-manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--jdk", type=Path, required=True)
    cli.add_argument("--sdk", type=Path, required=True)
    cli.add_argument("--build-tools", required=True)
    cli.add_argument("--platform", required=True)
    build(**vars(cli.parse_args()))
