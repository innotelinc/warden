#!/usr/bin/env python3
"""Write down the version, build number and source commit of an uploaded build.

App Store Connect files a build under a number, and the binary names no commit
of its own, so `1.0 (50)` names a file Apple holds and stops there. This runs in
the run that made the upload, while the branch tip it archived is still HEAD, and
writes the pair in two places: the run summary, so a person reading the run sees
what went to TestFlight, and a one-file artifact whose JSON entry is copied into
`mobile/store/ios/builds.json`. Adding a build to that record is then a copy
rather than somebody's memory of which commit shipped a month earlier.

    python3 scripts/ios-build-provenance.py --version 1.0 --build 50 \\
        --ref "$GITHUB_REF" --out "$RUNNER_TEMP/build-source.json" \\
        --summary "$GITHUB_STEP_SUMMARY"

The commit is the checked-out HEAD: the tag for a tag build, the branch tip for
a manual run — not whatever `main` happens to be when the entry is written. The
entry carries the full sha and its seven-character prefix, matching the shape
`scripts/ios-build-status.py` reads back into the `build source` gate.

Exit status: 0 the record was written, 1 HEAD could not be read.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def head(repo: Path) -> dict:
    """The commit that was compiled, read from the checkout rather than a branch."""
    out = subprocess.run(
        ["git", "-C", str(repo), "show", "-s", "--format=%H%n%s%n%ci", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    commit, subject, committed = (out.splitlines() + ["", "", ""])[:3]
    return {"commit": commit, "subject": subject, "committed": committed}


def entry(version: str, build: str, source: dict) -> dict:
    """One `builds` entry, in the shape mobile/store/ios/builds.json holds."""
    return {
        "version": version,
        "build": build,
        "commit": source["commit"],
        "commitShort": source["commit"][:7],
        "subject": source["subject"],
        "committed": source["committed"],
    }


def summary(record: dict, ref: str = "") -> str:
    """What the run page shows: the pair, and the entry to copy out of it."""
    lines = [
        f"### WARDEN {record['version']} ({record['build']}) uploaded",
        "",
        f"Built from `{record['commit']}`"
        + (f" on `{ref}`." if ref else "."),
        "",
        "| field | value |",
        "| --- | --- |",
        f"| version | `{record['version']}` |",
        f"| build | `{record['build']}` |",
        f"| commit | `{record['commit']}` |",
        f"| short | `{record['commitShort']}` |",
        f"| committed | {record['committed']} |",
        "",
        f"{record['subject']}",
        "",
        "Copy this entry into the `builds` array in "
        "`mobile/store/ios/builds.json`. It is also the "
        "`warden-ios-build-source` artifact, so adding it is a copy:",
        "",
        "```json",
        json.dumps(record, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", required=True, help="the marketing version archived")
    parser.add_argument("--build", required=True, help="the build number App Store Connect files it under")
    parser.add_argument("--ref", default="", help="the ref the run built, for the summary")
    parser.add_argument("--out", type=Path, help="where to write the JSON entry")
    parser.add_argument("--summary", type=Path, help="markdown to append (the run summary)")
    parser.add_argument("--repo", type=Path, default=REPO)
    args = parser.parse_args(argv)

    try:
        source = head(args.repo)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or "git failed"
        print(f"could not read the commit at HEAD: {detail}", file=sys.stderr)
        return 1
    if not source["commit"]:
        print("could not read the commit at HEAD: git printed no sha", file=sys.stderr)
        return 1

    record = entry(args.version, args.build, source)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary(record, args.ref))

    print(f"WARDEN {record['version']} ({record['build']}) built from {record['commitShort']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
