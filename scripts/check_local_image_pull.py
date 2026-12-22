#!/usr/bin/env python3
"""Images named wrfcoin/... are built locally, so nothing may fetch one from a registry.

* A compose service or Kubernetes container with such an image sets
  `pull_policy: never` / `imagePullPolicy: Never`. Compose still builds a missing
  image when the service has a `build` section.
* `docker run` and `docker create` with such an image pass `--pull never`.
* Nothing runs `docker pull` on one.
* A Python argument list that runs `docker run` or `docker create` always passes it.
* Code and Terraform name no such image as a default.

    python3 scripts/check_local_image_pull.py [folder]
"""
import re
import subprocess
import sys
from pathlib import Path

NAME = r"(?:docker\.io/)?wrfcoin/[\w.-]+"
IMAGE = re.compile(r"^(\s*)(?:- )?image:\s*[\"']?(?:\$\{\w+:?-)?(" + NAME + r")")
NEVER = re.compile(r"^(?:- )?(?:pull_policy:\s*[\"']?never|imagePullPolicy:\s*[\"']?Never)\b")
START = re.compile(r"\bdocker\s+(?:container\s+)?(run|create|pull)\b")
OURS = re.compile(r"(?<![\w./-])" + NAME)
TAGGED = NAME + r":[\w.-]+"
VARIABLE = re.compile(r"\b(\w+)\s*(?::=|=|:)\s*[\"']?(?:\$\{\w+:?-)?" + TAGGED)
DEFAULT = re.compile(r"(?:\|\||\?\?|\bor\b|\bget\w*\([^)]*,|\bdefault\s*=)\s*[\"'](" + TAGGED + ")")
LISTED = re.compile(r"[\"']docker[\"'],\s*[\"'](?:run|create)[\"']([^)\]]*)")
YAML = {".yml", ".yaml"}
SKIP = {"scripts/tests/test_local_image_pull.py", "scripts/check-package-commands.test.mjs"}  # examples
CODE = YAML | {".sh", ".py", ".js", ".cjs", ".mjs", ".ts", ".tf", ".json", ".service"}


def yaml_problems(lines):
    for index, line in enumerate(lines):
        match = IMAGE.match(line)
        if not match:
            continue
        indent = len(line) - len(line.lstrip()) + (2 if line.lstrip().startswith("- ") else 0)
        block = []
        for step, start in ((-1, index - 1), (1, index + 1)):
            at = start
            while 0 <= at < len(lines):
                text = lines[at]
                if text.strip() and not text.lstrip().startswith("#"):
                    depth = len(text) - len(text.lstrip())
                    item = text.lstrip().startswith("- ") and depth == indent - 2
                    if depth < indent and not item:
                        break
                    if item and step == 1:
                        break
                    if depth == indent or item:
                        block.append(text.strip())
                    if item:
                        break
                at += step
        if not any(NEVER.match(text) for text in block):
            yield index + 1, match.group(2)


def command_problems(lines, variables=()):
    uses = re.compile(r"\$\{?(" + "|".join(map(re.escape, variables)) + r")\b") if variables else None
    index = 0
    while index < len(lines):
        first, command = index, lines[index]
        while command.rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            command = command.rstrip()[:-1] + " " + lines[index]
        index += 1
        start = START.search(command)
        if not start or command.lstrip().startswith("#"):
            continue
        name = OURS.search(command, start.end()) or (uses and uses.search(command, start.end()))
        if name and (start.group(1) == "pull" or not re.search(r"--pull[= ]never\b", command)):
            yield first + 1, name.group(0)


def check_text(path, text):
    lines = text.splitlines()
    found = list(command_problems(lines, [match[1] for match in VARIABLE.finditer(text)]))
    starts = lambda match: text.count("\n", 0, match.start()) + 1
    found += [(starts(match), match[1]) for match in DEFAULT.finditer(text)]
    if Path(path).suffix == ".py":
        found += [(starts(m), "docker run") for m in LISTED.finditer(text) if not re.search(r"--pull(?:=|[\"'],\s*[\"'])never", m[1])]
    # In a rule test (*.test.yml) `image` is a metric label, not a container.
    if Path(path).suffix in YAML and not str(path).endswith(".test.yml"):
        found += yaml_problems(lines)
    return sorted(set(found))


def check_tree(root):
    checked = 0
    files = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z"], text=True).split("\0")
    for name in files:
        path = Path(root, name)
        if name not in SKIP and path.suffix in CODE and path.is_file():
            checked += 1
            for line, image in check_text(name, path.read_text(errors="replace")):
                yield f"{name}:{line}: {image}"
    if not checked:
        raise SystemExit(f"No files to check in {root}: this is not a pass.")


if __name__ == "__main__":
    problems = list(check_tree(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]))
    if problems:
        print(f"{len(problems)} use(s) of a locally built image that could be fetched from a registry:", *problems, sep="\n")
        sys.exit(1)
    print("Local images OK: every wrfcoin/ image is built here and never fetched.")
