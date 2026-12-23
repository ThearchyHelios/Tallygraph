#!/usr/bin/env python3
"""Check the Git index, commit messages and text in delivery archives. Standard library only."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
import zipfile

# ASCII boundaries also match identifiers next to Chinese prose. A leading zero,
# a dotted number or a compact suffix distinguishes planning codes from cell IDs.
NUMBER = r"[0-9一二三四五六七八九十]+"
LABEL = re.compile(
    r"(?<![a-z0-9])(?:(?<!sku-)m(?:0\d+|\d+(?:\.\d+)+|10\d|10)[a-z]?(?![a-z0-9])"
    r"|(?:milestone|phase|wave|batch)[ _-]*\d+(?![a-z0-9])"
    r"|(?:wave|phase)[-_ ](?:[a-z]\d*|one|two|three|four|five)(?![a-z0-9])"
    r"|p\d+[-_]spec|wp[-_]\w+|w\d+-[a-z](?![a-z0-9]))"
    rf"|第\s*{NUMBER}\s*(?:波|阶段)|(?:开发阶段|里程碑|工作包)\s*{NUMBER}"
    r"|(?:^|[\s（(：:])期\s+[1-9](?:[，。）：: ]|$)"
    r"|(?:可点击证据|开发|迭代)第?[一二三四五六七八九十]+期|(?<![a-z0-9])\((?-i:[MP])\d+\)"
    rf"|评审{NUMBER}-[a-z]\d+|验收第{NUMBER}轮|阶段\s*\d+(?![\d/])"
    r"|(?:本|上一|下一|当前)阶段(?:验收|交付|完成|遗留|目标|计划|总结)"
    r"|阶段性(?:成果|总结|验收|交付)|docs/design/(?:next|analysis|orchestration)-round",
    re.I,
)
SHORT = re.compile(r"(?<![a-z0-9])m\d{1,2}(?![a-z0-9])", re.I)
TEMPORARY = re.compile(r"^(?:update|changes?|test|临时提交|更新|修复)$", re.I)
# Ignore only actual coordinate pairs in path commands, not an entire SVG line.
COORDS = re.compile(r"(?<![a-zA-Z])M-?\d+(?:\.\d+)?[ ,]+-?\d+(?:\.\d+)?(?=\s*(?:[A-Za-z]|-?\d))")
CELL_RANGE = re.compile(r"(?<![a-zA-Z0-9])\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+(?![a-zA-Z0-9.])")


def git(*args):
    return subprocess.check_output(["git", *args])


def marker(text, *, strict=False):
    text = unicodedata.normalize("NFKC", text)
    text = CELL_RANGE.sub("", text)
    # Model identifiers and edges in workflow diagrams are business data.
    text = re.sub(r"(?i)\bbge-m\d+\b|\bm\d+(?=→[a-z])", "", text)
    if not strict:
        text = COORDS.sub("", text)
        if re.search(r"(?:^|[#*/]\s*|[\u4e00-\u9fff]\s*)M[1-9](?=\s|[:：]|$)", text):
            return SHORT.search(text)
    return LABEL.search(text) or (SHORT.search(text) if strict else None)


def check_message(text, source):
    lines = text.splitlines()
    title = lines[0] if lines else ""
    if (len(title.strip()) < 5 or len(title) > 120 or title != title.strip()
            or TEMPORARY.fullmatch(title) or re.match(r"^(?:wip\b|fixup!|squash!|amend!)", title, re.I)):
        yield f"{source}: use a concise, specific subject (5–120 characters)"
    if len(lines) > 1 and lines[1].strip():
        yield f"{source}: separate the subject and body with a blank line"
    for number, line in enumerate(lines, 1):
        if marker(line, strict=True):
            yield f"{source}:{number}: describe the change without internal planning labels"


def check_file(name, data):
    if marker(name, strict=True) or re.search(r"(?i)(?:^|[_/-])p\d+(?:[-_.]|$)", name):
        yield f"{name}: use a functional filename"
    if b"\0" in data:
        return
    for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
        if marker(line):
            yield f"{name}:{number}: replace the internal label with a functional description"


def index_files(staged=False):
    # Read the blobs in the index. Unstaged fixes must never mask staged violations.
    changed = set(git("diff", "--cached", "--name-only", "-z").split(b"\0")) if staged else None
    records = git("ls-files", "--stage", "-z").split(b"\0")
    with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as reader:
        for entry in filter(None, records):
            meta, name = entry.split(b"\t", 1)
            mode, oid, stage = meta.split()
            if stage != b"0":
                raise ValueError("resolve merge conflicts before checking the index")
            if mode == b"160000" or (changed is not None and name not in changed):
                continue
            reader.stdin.write(oid + b"\n")
            reader.stdin.flush()
            header = reader.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise ValueError(f"missing blob for {os.fsdecode(name)}")
            data = reader.stdout.read(int(header[2]))
            if reader.stdout.read(1) != b"\n":
                raise ValueError("incomplete Git object")
            yield os.fsdecode(name), data
        reader.stdin.close()
        if reader.wait():
            raise ValueError("could not read Git index")


def messages(revisions):
    raw = git("log", "-z", "--format=%h%x00%B", "--end-of-options", revisions, "--")
    items = raw.decode("utf-8", errors="replace").split("\0")
    for rev, msg in zip(items[::2], items[1::2]):
        yield from check_message(msg, rev)


def ci_range(event):
    if "pull_request" in event:
        request = event["pull_request"]
        return request["base"]["sha"] + ".." + request["head"]["sha"]
    head, before = event["after"], event["before"]
    if event.get("deleted"):
        return None
    if before.strip("0") and not event.get("forced"):
        return before + ".." + head
    default = event["repository"]["default_branch"]
    if event["ref"] == "refs/heads/" + default:
        return head
    # A new or rewritten branch can have an unreachable previous tip.
    return f"refs/remotes/origin/{default}..{head}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--message", type=Path)
    mode.add_argument("--version-name")
    mode.add_argument("--range", dest="revisions")
    mode.add_argument("--ci", action="store_true")
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--archive", type=Path, action="append")
    args = parser.parse_args()
    errors = []
    if args.message:
        errors.extend(check_message(args.message.read_text(encoding="utf-8"), args.message))
    elif args.version_name is not None:
        errors.extend(check_file(args.version_name, b""))
    elif args.archive:
        for path in args.archive:
            with zipfile.ZipFile(path) as archive:
                errors.extend(check_file(path.name, b""))
                for entry in archive.infolist():
                    errors.extend(check_file(entry.filename, archive.read(entry)))
    else:
        for name, data in index_files(args.staged):
            errors.extend(check_file(name, data))
        revisions = args.revisions
        if args.ci:
            revisions = ci_range(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
        if revisions:
            errors.extend(messages(revisions))
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
