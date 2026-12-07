"""Parse Harbor tasks and freeze an evaluation cohort before any model runs."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import tomllib
from typing import Iterable, Mapping

IMAGE_REPOSITORY = "ghcr.io/scaleapi/swe-bench_pro-v2"
OPUS_MODEL_ID = "claude-opus-4-8"
DEFAULT_MANIFEST = Path(__file__).with_name("subset_manifest.json")
VERIFIER_FILES = ("test.sh", "run_script.sh", "parser.py", "config.json", "test_patch.patch")
TASK_FILES = tuple(f"tests/{name}" for name in VERIFIER_FILES) + (
    "instruction.md", "task.toml", "environment/Dockerfile",
    "solution/gold_patch.diff", "solution/solve.sh",
)
REPOSITORY_LANGUAGES = {
    "nodebb/nodebb": "JavaScript",
    "ansible/ansible": "Python",
    "element-hq/element-web": "TypeScript",
    "flipt-io/flipt": "Go",
    "future-architect/vuls": "Go",
    "gravitational/teleport": "Go",
    "internetarchive/openlibrary": "Python",
    "navidrome/navidrome": "Go",
    "protonmail/webclients": "TypeScript",
    "qutebrowser/qutebrowser": "Python",
    "tutao/tutanota": "TypeScript",
}
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")


def require_opus_model_id(model_id: str = OPUS_MODEL_ID) -> str:
    if model_id != OPUS_MODEL_ID:
        raise ValueError(f"expected {OPUS_MODEL_ID!r}, received {model_id!r}")
    return model_id


def task_image(instance_id: str) -> str:
    if not TAG.fullmatch(instance_id):
        raise ValueError(f"invalid Docker tag: {instance_id!r}")
    return f"{IMAGE_REPOSITORY}:{instance_id}"


def repository_for(instance_id: str) -> str:
    match = re.fullmatch(r"instance_(.+?)-[a-f0-9]{40}(?:-v[a-z0-9]+)?", instance_id)
    if match is None or "__" not in match[1]:
        raise ValueError(f"cannot derive repository from {instance_id!r}")
    return match[1].replace("__", "/", 1).lower()


def _test_names(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = ast.literal_eval(value)
    if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
        raise ValueError("expected an array of test names")
    return tuple(value)


@dataclass(frozen=True)
class HarborTask:
    instance_id: str
    path: Path
    repository: str
    language: str
    file_sha256: tuple[tuple[str, str], ...]
    fail_to_pass: tuple[str, ...] = ()
    pass_to_pass: tuple[str, ...] = ()
    selected_test_files: tuple[str, ...] = ()
    verifier_timeout_s: float = 3000
    cpus: float = 1
    memory_mb: int = 4096

    @property
    def image(self) -> str:
        return task_image(self.instance_id)

    def read_file(self, name: str) -> bytes:
        expected = dict(self.file_sha256).get(name)
        if expected is None:
            raise ValueError(f"{self.instance_id}: missing {name}")
        data = (self.path / name).read_bytes()
        if sha256(data).hexdigest() != expected:
            raise ValueError(f"{self.instance_id}: SHA-256 mismatch for {name}")
        return data


def parse_harbor_task(path: Path) -> HarborTask:
    path = Path(path)
    image = task_image(path.name)
    files = {name: (path / name).read_bytes() for name in TASK_FILES if (path / name).is_file()}
    missing = sorted({f"tests/{name}" for name in VERIFIER_FILES} - files.keys())
    if missing:
        raise ValueError(f"{path}: missing {', '.join(missing)}")
    config = json.loads(files["tests/config.json"])
    metadata = tomllib.loads(files.get("task.toml", b"").decode())
    environment = metadata.get("environment", {})
    if environment.get("docker_image", image) != image:
        raise ValueError(f"{path}: task.toml does not name the official image")
    network = metadata.get("agent", {}).get("network_mode", "no-network")
    if network != "no-network":
        raise ValueError(f"{path}: agent network_mode must be no-network")
    repo = config.get("repository") or config.get("repo") or repository_for(path.name)
    repo = repo.lower()
    language = config.get("language") or REPOSITORY_LANGUAGES.get(repo)
    if not isinstance(language, str) or not language.strip():
        raise ValueError(f"{path}: missing repository language")
    timeout = metadata.get("verifier", {}).get("timeout_sec", 3000)
    cpus, memory_mb = environment.get("cpus", 1), environment.get("memory_mb", 4096)
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
            or type(cpus) not in (int, float) or not math.isfinite(cpus) or cpus <= 0
            or type(memory_mb) is not int or memory_mb <= 0):
        raise ValueError(f"{path}: invalid Harbor timeout or Docker resources")
    return HarborTask(
        path.name, path, repo, language,
        tuple(sorted((name, sha256(data).hexdigest()) for name, data in files.items())),
        _test_names(config.get("fail_to_pass", [])),
        _test_names(config.get("pass_to_pass", [])),
        _test_names(config.get("selected_test_files_to_run", [])),
        timeout, cpus, memory_mb,
    )


def read_hard51_ids(path: Path) -> frozenset[str]:
    return frozenset(line.strip() for line in path.read_text().splitlines() if line.strip())


def _digest_json(data: object) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def select_predetermined_subset(
    tasks: Iterable[HarborTask], hard51_ids: Iterable[str], target_size: int = 12, seed: int = 20261206,
) -> tuple[HarborTask, ...]:
    """Split evenly by HARD-51 status when possible, then spread languages and repositories."""
    tasks = tuple(tasks)
    if len({task.instance_id for task in tasks}) != len(tasks):
        raise ValueError("duplicate task IDs")
    if not 0 < target_size <= len(tasks):
        raise ValueError("target_size must be positive and fit the task population")
    hard = frozenset(hard51_ids)
    pools = {True: [], False: []}
    for task in tasks:
        pools[task.instance_id in hard].append(task)
    # Hash-based tie breaking is independent of input order and Python's random implementation.
    rank = {task.instance_id: _digest_json([seed, task.instance_id]) for task in tasks}
    repo_counts: Counter[str] = Counter()
    language_counts: Counter[str] = Counter()
    selected = []
    for index in range(target_size):
        pool = pools[index % 2 == 0] or pools[index % 2 != 0]
        task = min(pool, key=lambda row: (
            repo_counts[row.repository] != 0, language_counts[row.language],
            repo_counts[row.repository], rank[row.instance_id],
        ))
        pool.remove(task)
        selected.append(task)
        language_counts[task.language] += 1
        repo_counts[task.repository] += 1
    return tuple(selected)


def subset_manifest(
    tasks: Iterable[HarborTask], hard51_ids: Iterable[str], target_size: int = 12, seed: int = 20261206,
    *, source: Mapping[str, str] | None = None,
) -> dict:
    hard = frozenset(hard51_ids)
    selected = select_predetermined_subset(tasks, hard, target_size, seed)
    manifest = {
        "schema_version": 1,
        "source": dict(source or {}),
        "seed": seed,
        "target_size": target_size,
        "tasks": [{
            "instance_id": task.instance_id,
            "repository": task.repository,
            "language": task.language,
            "hard51": task.instance_id in hard,
            "image": task.image,
            "file_sha256": dict(task.file_sha256),
        } for task in selected],
    }
    return {**manifest, "manifest_sha256": _digest_json(manifest)}


def write_subset_manifest(path: Path, manifest: dict) -> None:
    with Path(path).open("x", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.write("\n")


def load_frozen_subset(tasks_dir: Path, path: Path = DEFAULT_MANIFEST) -> tuple[HarborTask, ...]:
    manifest = json.loads(Path(path).read_text())
    digest = manifest.pop("manifest_sha256", None)
    if digest != _digest_json(manifest) or manifest["schema_version"] != 1:
        raise ValueError("invalid subset manifest digest or schema")
    rows = manifest["tasks"]
    ids = [row["instance_id"] for row in rows]
    if not ids or len(ids) != manifest["target_size"] or len(set(ids)) != len(ids):
        raise ValueError("invalid frozen cohort size or duplicate IDs")
    tasks = []
    for row in rows:
        instance_id = row["instance_id"]
        task_image(instance_id)
        task = parse_harbor_task(Path(tasks_dir) / instance_id)
        if (dict(task.file_sha256), task.repository, task.language, task.image) != (
            row["file_sha256"], row["repository"], row["language"], row["image"],
        ):
            raise ValueError(f"{instance_id}: task differs from the frozen manifest")
        tasks.append(task)
    return tuple(tasks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks_dir", type=Path)
    parser.add_argument("hard51_file", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--target-size", type=int, default=12)
    parser.add_argument("--seed", type=int, default=20261206)
    args = parser.parse_args()
    tasks = [parse_harbor_task(path) for path in args.tasks_dir.iterdir() if path.is_dir()]
    write_subset_manifest(
        args.output, subset_manifest(tasks, read_hard51_ids(args.hard51_file), args.target_size, args.seed),
    )


if __name__ == "__main__":
    main()
