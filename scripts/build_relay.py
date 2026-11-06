"""Compile a Windows relay pinned to an existing verified EPLAN installation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from stable_launcher import verify

SOURCES = ("Binding.cs", "Discovery.cs", "IdleXmlRelay.cs", "Relay.cs", "SharedMetadataLease.cs")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(installation, profile, output, compiler, *, idle=False):
    installation, profile, output = (p.resolve() for p in (installation, profile, output))
    if output.exists() or output.is_relative_to(installation):
        raise ValueError("Use a new output directory outside the backend installation")
    selector = installation / "launcher/current.json"
    selector_hash = sha(selector)
    _, _, snapshot = verify(installation)
    if sha(selector) != selector_hash:
        raise ValueError("The selector changed during review")
    config = json.loads((snapshot / "config.json").read_bytes())
    if idle and config.get("profile") != "direct-standalone-local-readers":
        raise ValueError("Idle retirement requires the standalone local-reader profile")

    profile_bytes = profile.read_bytes()
    profile_hash = hashlib.sha256(profile_bytes).hexdigest()
    native = Path(__file__).resolve().parents[1] / "native/EplanRelay"
    root_literal = str(installation).replace('"', '""')
    pins = (
        "namespace EplanRelay { internal static class Pins {"
        f' internal const string InstallRoot = @"{root_literal}";'
        f' internal const string Selection = "{selector_hash}", Profile = "{profile_hash}";'
        f" internal const bool EnableIdle = {str(idle).lower()};"
        " } }\n"
    )
    with TemporaryDirectory(prefix="eplan-relay-") as temp:
        stage = Path(temp)
        source = stage / "Pins.cs"
        source.write_text(pins, encoding="utf-8")
        binary = stage / "EplanRelay.exe"
        subprocess.run(
            [
                str(compiler),
                "/nologo",
                "/optimize+",
                "/platform:x64",
                "/target:winexe",
                "/r:System.Runtime.Serialization.dll",
                "/out:" + str(binary),
                *(str(native / name) for name in SOURCES),
                str(source),
            ],
            check=True,
        )
        if sha(selector) != selector_hash:
            raise ValueError("The selector changed during compilation")
        output.mkdir(parents=True)
        (output / binary.name).write_bytes(binary.read_bytes())
        (output / "profile.json").write_bytes(profile_bytes)
        settings = "EplanRelay.exe.config"
        (output / settings).write_bytes((native / settings).read_bytes())
    return {p.name: sha(p) for p in sorted(output.iterdir())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("profile", type=Path, help="Captured exact SDK discovery profiles")
    parser.add_argument("output", type=Path)
    parser.add_argument("--idle-xml", action="store_true")
    parser.add_argument(
        "--compiler",
        type=Path,
        default=Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "Microsoft.NET/Framework64/v4.0.30319/csc.exe",
    )
    args = parser.parse_args()
    print(json.dumps(build(args.installation, args.profile, args.output, args.compiler, idle=args.idle_xml)))


if __name__ == "__main__":
    main()
