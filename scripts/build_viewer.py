"""Build the portable Windows viewer with generated files outside the checkout."""

import argparse
import importlib.metadata
import os
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.work = args.work.resolve()
    args.output = args.output.resolve()
    if args.work.exists() and any(args.work.iterdir()):
        parser.error("Use a fresh, empty work directory so cached modules cannot enter a new release")
    args.work.mkdir(parents=True, exist_ok=True)
    temporary = args.work / "temp"
    temporary.mkdir(exist_ok=True)
    repo = Path(__file__).resolve().parents[1]
    notices = [
        ("EPLAN MCP Server", repo / "LICENSE"),
        ("Project attribution", repo / "NOTICE.md"),
        ("Python", Path(sys.base_prefix) / "LICENSE.txt"),
        ("Tk", Path(sys.base_prefix) / "tcl/tk8.6/license.terms"),
    ]
    for distribution in ("pillow", "pyinstaller"):
        package = importlib.metadata.distribution(distribution)
        for member in package.files:
            if "/licenses/" in str(member).replace("\\", "/"):
                notices.append((str(member), Path(package.locate_file(member))))
    notice_file = args.work / "THIRD_PARTY_NOTICES.txt"
    notice_file.write_text(
        "\n\n".join(title + "\n" + path.read_text(encoding="utf-8") for title, path in notices),
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onefile",
            "--windowed",
            "--add-data",
            str(notice_file) + ";.",
            "--exclude-module",
            "numpy",
            "--exclude-module",
            "matplotlib",
            "--exclude-module",
            "pytest",
            "--exclude-module",
            "IPython",
            "--exclude-module",
            "cv2",
            "--name",
            "EPLAN-Export-Viewer",
            "--paths",
            str(repo / "src"),
            "--workpath",
            str(args.work / "build"),
            "--specpath",
            str(args.work / "spec"),
            "--distpath",
            str(args.output),
            "--icon",
            str(repo / "docs/assets/logo.ico"),
            str(repo / "scripts/viewer_entry.py"),
        ],
        check=True,
        cwd=repo,
        env={
            **os.environ,
            "PYINSTALLER_CONFIG_DIR": str(args.work / "cache"),
            "TEMP": str(temporary),
            "TMP": str(temporary),
        },
    )


if __name__ == "__main__":
    main()
