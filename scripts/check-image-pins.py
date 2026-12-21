#!/usr/bin/env python3
"""Check the container image pins in this repo (homelab#84, homelab#273).

Every image reference in the scanned YAML files must have a tag and a digest:
`repo:tag@sha256:<64 hex>`. Covered are `image: <ref>` (manifests and the
definitions embedded in playbooks) and `image: {repository, tag}` (Helm values).
conftest cannot do this alone: the playbook images and the cloudflared Helm
values are never rendered in CI, and it does not see comments.

If the comment block directly above the reference (or the comment behind it)
says "Pinned <version>" or names a sha256 digest, it must match the reference.
A comment without a version is fine, and better for images that Dependabot
bumps: it changes the reference, never the comment.

Not checked: Flux ImageRepository objects (no tag by design), the generated
bundle in flux-system/, files with a second suffix (`name.<x>.yaml`: encrypted
files, promtool tests), images that a Helm chart sets by default, and the
`images:` list of a kustomization (`newTag`; not used in this repo).

Usage: scripts/check-image-pins.py [directory ...]
       (default: cluster infra/playbooks infra/roles)
Exit:  0 = all pinned, 1 = a violation, a file that does not parse, or no image
       reference found at all, 2 = no such directory.
Needs PyYAML (CI installs a pinned version).
"""

import pathlib
import re
import sys

import yaml

DEFAULT_DIRECTORIES = ("cluster", "infra/playbooks", "infra/roles")
# The tag is in the last path segment; a registry port (host:5000/...) is not a tag.
REFERENCE = re.compile(r"(?:[^\s@]*/)?[^\s@/:]*:(?P<tag>\w[\w.-]*)@(?P<digest>sha256:[0-9a-f]{64})")
PINNED = re.compile(r"\bpinned(?:\s+version:?)?\s+(v?\d[\w.-]*)", re.IGNORECASE)
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def mapping(node):
    """Return {key: value node} of a mapping node, {} for any other node."""
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, yaml.ScalarNode)}


def find_images(node):
    """Yield (0-based line, reference) for every image reference below node."""
    if isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from find_images(item)
    for key, value in mapping(node).items():
        if key == "image" and isinstance(value, yaml.ScalarNode):
            yield value.start_mark.line, value.value
        elif key == "image" and {"repository", "tag"} & mapping(value).keys():
            parts = {k: v for k, v in mapping(value).items() if isinstance(v, yaml.ScalarNode)}
            line = (parts.get("tag") or value).start_mark.line
            repository = parts["repository"].value if "repository" in parts else ""
            yield line, f"{repository}:{parts['tag'].value if 'tag' in parts else ''}"
        else:
            yield from find_images(value)


def comment_of(lines, line):
    """Return the comment block directly above a line plus the comment behind it."""
    first = line
    while first > 0 and lines[first - 1].lstrip().startswith("#"):
        first -= 1
    _, _, trailing = lines[line].partition(" #")
    return "\n".join([*lines[first:line], trailing])


def check_reference(reference, comment):
    """Yield one message per problem of a reference and its comment."""
    match = REFERENCE.fullmatch(reference)
    if not match:
        yield f"{reference!r} is not of the form repo:tag@sha256:<64 hex>"
        return
    for version in PINNED.findall(comment):
        version = version.rstrip(".-")
        if version.removeprefix("v") != match["tag"].removeprefix("v"):
            yield f'the comment says "Pinned {version}", the image tag is {match["tag"]}'
    for digest in DIGEST.findall(comment):
        if digest != match["digest"]:
            yield f"the comment names digest {digest[:19]}…, the image has {match['digest'][:19]}…"


def check_text(text):
    """Return (number of image references, [(1-based line, message), ...])."""
    lines = text.splitlines()
    count, problems = 0, []
    for document in yaml.compose_all(text, Loader=yaml.SafeLoader):
        kind = mapping(document).get("kind")
        if kind is not None and kind.value == "ImageRepository":
            continue
        for line, reference in find_images(document):
            count += 1
            problems += [(line + 1, message) for message in check_reference(reference, comment_of(lines, line))]
    return count, problems


def is_scanned(path):
    return len(path.suffixes) == 1 and path.suffix in (".yml", ".yaml") and "flux-system" not in path.parts


def main(arguments):
    directories = [pathlib.Path(a) for a in arguments or DEFAULT_DIRECTORIES]
    total, bad = 0, []
    for directory in directories:
        if not directory.is_dir():
            print(f"No such directory: {directory}", file=sys.stderr)
            return 2
        for file in sorted(directory.rglob("*")):
            if not is_scanned(file) or not file.is_file():
                continue
            try:
                count, problems = check_text(file.read_text(encoding="utf-8"))
            except yaml.YAMLError as exc:
                bad.append(f"{file}: does not parse as YAML ({exc.__class__.__name__})")
                continue
            total += count
            bad += [f"{file}:{line}: {message}" for line, message in problems]

    if total == 0:
        bad.append("No image reference found: wrong directory, or the check no longer recognises them.")
    if bad:
        print("\n".join(bad))
        return 1
    print(f"All {total} image references are pinned by tag and digest, and their comments match.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
