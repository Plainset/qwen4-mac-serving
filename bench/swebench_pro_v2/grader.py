"""Replay a diff in a pristine SWE-bench Pro V2 image with networking disabled."""

from __future__ import annotations

from dataclasses import dataclass
import io
import math
import os
from pathlib import PurePosixPath
import shlex
import shutil
import subprocess
import tarfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from .protocol import HarborTask, VERIFIER_FILES


class HarnessError(RuntimeError):
    """An infrastructure or verifier error prevented an authoritative verdict."""

    def __init__(self, message: str, *, container_grade_wall_s: float | None = None):
        super().__init__(message)
        self.container_grade_wall_s = container_grade_wall_s


@dataclass(frozen=True)
class Grade:
    resolved: bool
    container_grade_wall_s: float
    detail: str = ""
    patch_applied: bool = True


# Docker stdin carries bytes to the daemon, including for ssh:// endpoints.
# Exit codes 10 and 11 are reserved for a completed negative verdict.
REPLAY = r"""
set -euo pipefail
mkdir -p /tests /logs/verifier
rm -f /logs/verifier/reward.txt /logs/verifier/output.json
tar -xf - -C /
cd /app 2>/dev/null || cd /testbed
git rev-parse --verify HEAD >/dev/null
if [ -s /tmp/sbp-model.patch ]; then
    git apply --verbose /tmp/sbp-model.patch ||
        git apply --3way /tmp/sbp-model.patch ||
        patch --fuzz=3 -p1 -i /tmp/sbp-model.patch || exit 11
fi
# Send EOF to any tests that expect stdin.
status=0
bash /tests/test.sh </dev/null || status=$?
case "$(cat /logs/verifier/reward.txt):$status" in
    1:0) test -s /logs/verifier/output.json; exit 0 ;;
    0:1) test -s /logs/verifier/output.json; exit 10 ;;
    *) exit 12 ;;
esac
"""


def docker_prefix(docker_host: str | None = None) -> list[str]:
    """Pin every operation to the same daemon, superseding ambient Docker contexts."""
    host = docker_host or (None if os.environ.get("DOCKER_CONTEXT") else os.environ.get("DOCKER_HOST"))
    if host is None:
        result = run_command(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], timeout=30,
        )
        if result.returncode:
            raise HarnessError("cannot determine the active Docker endpoint")
        host = result.stdout.decode().strip()
    parts = urlsplit(host)
    if parts.scheme == "unix" and not parts.netloc and parts.path.startswith("/"):
        return ["docker", "--host", host]
    if (parts.scheme == "ssh" and parts.hostname and not parts.password
            and parts.path in {"", "/"} and not parts.query and not parts.fragment):
        return ["docker", "--host", host]
    raise HarnessError(f"cannot measure the daemon disk for Docker endpoint {host!r}")


def run_command(command: list[str], *, timeout: float, data: bytes | None = None):
    try:
        kwargs = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(command, capture_output=True, timeout=timeout, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HarnessError(f"{command[0]} command failed: {exc.__class__.__name__}") from exc


def _details(result: subprocess.CompletedProcess) -> str:
    return b"\n".join((result.stdout, result.stderr))[-3000:].decode(errors="replace").strip()


def _df_available(result: subprocess.CompletedProcess, mount: str | None = None) -> int:
    rows = result.stdout.decode().strip().splitlines()
    fields = rows[-1].split(maxsplit=5) if len(rows) == 2 else []
    if result.returncode or len(fields) != 6 or not fields[4].endswith("%"):
        raise ValueError("invalid df response")
    if mount is not None and fields[5] != mount:
        raise ValueError("df reported an unexpected mount")
    return int(fields[3]) * 1024


def check_disk_free(
    docker: list[str], min_free_gib: float = 6.0, *, staged_image: str | None = None,
) -> float:
    if not math.isfinite(min_free_gib) or min_free_gib <= 0:
        raise ValueError("min_free_gib must be finite and positive")
    result = run_command(docker + ["info", "--format", "{{.DockerRootDir}}"], timeout=30)
    root = result.stdout.decode().strip()
    if result.returncode or not PurePosixPath(root).is_absolute() or "\n" in root:
        raise HarnessError("cannot determine the Docker daemon data root")
    endpoint = urlsplit(docker[-1])
    try:
        if endpoint.scheme == "ssh":
            destination = f"{endpoint.username}@{endpoint.hostname}" if endpoint.username else endpoint.hostname
            ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
            if endpoint.port is not None:
                ssh.extend(["-p", str(endpoint.port)])
            probe = run_command(
                ssh + ["--", destination, f"LC_ALL=C df -Pk {shlex.quote(root)}"], timeout=30,
            )
            available = _df_available(probe)
        elif os.uname().sysname == "Linux" and os.path.isdir(root):
            available = shutil.disk_usage(root).free
        elif staged_image:
            # Docker Desktop's data root is inside its Linux VM. Measure
            # the capacity seen at the staged image's root, with no pull.
            probe = run_command(docker + [
                "run", "--rm", "--network=none", "--pull=never", "--platform=linux/amd64",
                "--read-only", "--entrypoint=/bin/df", staged_image, "-Pk", "/",
            ], timeout=30)
            available = _df_available(probe, "/")
        else:
            raise ValueError("daemon path unavailable and no staged image for a disk probe")
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot measure free space at Docker data root {root}: {exc}") from exc
    free_gib = available / 1024**3
    if free_gib < min_free_gib:
        raise HarnessError(f"Docker has {free_gib:.2f} GiB free, requires {min_free_gib:.2f} GiB")
    return free_gib


def isolated_run_options(task: HarborTask) -> list[str]:
    options = ["run", "--rm", "--network=none", "--pull=never", "--platform=linux/amd64",
               "--init", "--security-opt=no-new-privileges", "--entrypoint=/bin/bash",
               "--cpus", str(task.cpus), "--memory", f"{task.memory_mb}m"]
    # Docker may inject its client proxy configuration even on a disconnected network.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        options.extend(["--env", f"{key}=", "--env", f"{key.lower()}="])
    return options


def build_grade_command(
    task: HarborTask, *, docker_host: str | None = None, container_name: str | None = None,
) -> list[str]:
    docker = docker_prefix(docker_host) if docker_host is not None else ["docker"]
    command = docker + isolated_run_options(task) + ["-i"]
    if container_name:
        command.extend(["--name", container_name])
    return command + [task.image, "-c", REPLAY]


def _grade_input(task: HarborTask, patch: bytes) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as archive:
        files = [(f"tests/{name}", task.read_file(f"tests/{name}")) for name in VERIFIER_FILES]
        files.append(("tmp/sbp-model.patch", patch))
        for path, data in files:
            entry = tarfile.TarInfo(path)
            entry.mode = 0o644
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return payload.getvalue()


def remove_image(docker: list[str], task: HarborTask) -> None:
    result = run_command(docker + ["rmi", task.image], timeout=120)
    if result.returncode:
        raise HarnessError(f"cannot remove {task.image}: {_details(result)}")


def grade_patch_in_container(
    task: HarborTask, patch: bytes | str, *, docker_host: str | None = None,
    min_free_gib: float = 6.0, prune_image_after_grade: bool = False,
) -> Grade:
    if not math.isfinite(task.verifier_timeout_s) or task.verifier_timeout_s <= 0:
        raise ValueError("verifier timeout must be finite and positive")
    try:
        data = _grade_input(task, patch.encode() if isinstance(patch, str) else patch)
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot prepare verifier inputs: {exc}") from exc
    name = f"sbp-grade-{uuid4().hex}"
    docker = docker_prefix(docker_host)
    command = build_grade_command(task, docker_host=docker[-1], container_name=name)
    check_disk_free(docker, min_free_gib, staged_image=task.image)
    start = time.monotonic()
    try:
        try:
            result = run_command(command, timeout=task.verifier_timeout_s, data=data)
        except HarnessError as error:
            error.container_grade_wall_s = time.monotonic() - start
            # A timed-out CLI can leave the remote container running.
            try:
                run_command(docker + ["rm", "-f", name], timeout=30)
            except HarnessError:
                pass
            raise
        elapsed = time.monotonic() - start
        if result.returncode not in (0, 10, 11):
            raise HarnessError(
                f"verifier container exited {result.returncode}: {_details(result)}",
                container_grade_wall_s=elapsed,
            )
    except HarnessError as error:
        if prune_image_after_grade:
            try:
                remove_image(docker, task)
            except HarnessError as cleanup:
                error.add_note(str(cleanup))
        raise
    if prune_image_after_grade:
        try:
            remove_image(docker, task)
        except HarnessError as error:
            error.container_grade_wall_s = elapsed
            raise
    return Grade(result.returncode == 0, elapsed, _details(result), result.returncode != 11)


def validate_two_sided(
    task: HarborTask, *, docker_host: str | None = None, min_free_gib: float = 6.0,
    prune_image_after_grade: bool = False,
) -> tuple[Grade, Grade]:
    """Require a legitimate negative baseline and a resolving reference diff."""
    reference_patch = task.read_file("solution/gold_patch.diff")
    if not reference_patch.strip():
        raise HarnessError(f"{task.instance_id}: reference patch is empty")
    options = {"docker_host": docker_host, "min_free_gib": min_free_gib}
    empty = grade_patch_in_container(task, b"", **options)
    reference = grade_patch_in_container(
        task, reference_patch, prune_image_after_grade=prune_image_after_grade, **options,
    )
    if empty.resolved or not empty.patch_applied or not reference.resolved or not reference.patch_applied:
        unexpected = empty if empty.resolved or not empty.patch_applied else reference
        raise HarnessError(
            f"{task.instance_id}: two-sided validation failed "
            f"(empty resolved={empty.resolved}, reference resolved={reference.resolved})"
            f"\n{unexpected.detail}",
        )
    return empty, reference
