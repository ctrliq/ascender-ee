#!/usr/bin/env python3
"""Flatten a Docker image into a single layer, in place.

ansible-builder copies the Python wheels into one layer and deletes them in a
later one, and `dnf update` rewrites files that earlier layers already hold, so
those bytes stay in the image. Podman can drop them with `--squash all`, but
ansible-builder only supports that for podman; this does the same for Docker.

Every tag that points at IMAGE is moved to the flattened image, so tags passed
to ansible-builder through tox's posargs are flattened too.

Usage: flatten_image.py IMAGE
"""

import json
import subprocess
import sys
import tempfile

# Config keys we know how to carry over. Anything else that is set is an error,
# so a new setting in the build is never dropped without notice.
SUPPORTED = {
    "User", "Env", "Entrypoint", "Cmd", "WorkingDir", "Labels", "ExposedPorts",
    "Volumes", "StopSignal", "Shell", "ArgsEscaped",
    # Runtime-only fields that docker inspect reports and an image never sets.
    "Hostname", "Domainname", "AttachStdin", "AttachStdout", "AttachStderr",
    "Tty", "OpenStdin", "StdinOnce", "Image", "OnBuild",
}


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True, **kwargs)


def inspect(ref):
    out = docker("image", "inspect", ref, capture_output=True).stdout
    return json.loads(out)[0]


def quote(value):
    # A double-quoted Dockerfile word: only \, " and $ are special inside it.
    # Anything else, non-ASCII included, is kept as is (JSON escaping would turn
    # "café" into a literal "café").
    if "\n" in value or "\r" in value:
        sys.exit(f"flatten_image: cannot carry over a value with a line break: {value!r}")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


def dockerfile(source_ref, config):
    unsupported = sorted(k for k, v in config.items() if v and k not in SUPPORTED)
    if unsupported or config.get("OnBuild"):
        sys.exit(f"flatten_image: cannot carry over config keys: {unsupported or ['OnBuild']}")

    # Config values are already resolved, but Docker expands $VARS in these
    # directives again, so every value goes through quote().
    lines = [f"FROM {source_ref} AS src", "FROM scratch", "COPY --from=src / /"]
    for entry in config.get("Env") or []:
        key, _, value = entry.partition("=")
        lines.append(f"ENV {key}={quote(value)}")
    for key, value in sorted((config.get("Labels") or {}).items()):
        lines.append(f"LABEL {quote(key)}={quote(value)}")
    for port in sorted(config.get("ExposedPorts") or {}):
        lines.append(f"EXPOSE {port}")
    if config.get("Volumes"):
        lines.append(f"VOLUME {json.dumps(sorted(config['Volumes']))}")
    if config.get("StopSignal"):
        lines.append(f"STOPSIGNAL {quote(config['StopSignal'])}")
    if config.get("Shell"):
        lines.append(f"SHELL {json.dumps(config['Shell'])}")
    if config.get("WorkingDir"):
        lines.append(f"WORKDIR {quote(config['WorkingDir'])}")
    if config.get("User"):
        lines.append(f"USER {quote(config['User'])}")
    # ENTRYPOINT resets CMD, so CMD has to come after it.
    if config.get("Entrypoint"):
        lines.append(f"ENTRYPOINT {json.dumps(config['Entrypoint'])}")
    if config.get("Cmd"):
        lines.append(f"CMD {json.dumps(config['Cmd'])}")
    return "\n".join(lines) + "\n"


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    source = inspect(sys.argv[1])
    image_id, tags = source["Id"], source.get("RepoTags") or []
    if not tags:
        sys.exit(f"flatten_image: {sys.argv[1]} has no tags to move")
    # Build for the source image's platform, not the host's: otherwise BuildKit
    # cannot find a foreign-architecture image locally and the result would be
    # labelled with the wrong architecture.
    platform = "/".join(filter(None, (source["Os"], source["Architecture"],
                                      source.get("Variant"))))

    # BuildKit cannot use a bare image ID in FROM, so pin a temporary tag to it.
    source_ref = f"localhost/flatten-source:{image_id.split(':')[-1][:12]}"
    docker("tag", image_id, source_ref)
    try:
        with tempfile.TemporaryDirectory() as empty_context:
            tag_args = [arg for tag in tags for arg in ("-t", tag)]
            docker("build", "--pull=false", f"--platform={platform}", *tag_args,
                   "-f", "-", empty_context,
                   input=dockerfile(source_ref, source["Config"]))
    finally:
        # The build moved every other tag, so this was the layered image's last
        # one; removing it lets Docker delete that image.
        docker("image", "rm", source_ref, capture_output=True)

    flat = inspect(tags[0])
    print(f"flatten_image: {len(source['RootFS']['Layers'])} layers -> "
          f"{len(flat['RootFS']['Layers'])}, {source['Size'] / 1e9:.2f}GB -> "
          f"{flat['Size'] / 1e9:.2f}GB, tagged {', '.join(tags)}")


if __name__ == "__main__":
    main()
