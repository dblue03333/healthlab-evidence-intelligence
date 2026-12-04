"""Create a code-only offline build context; never build, pull, push or deploy."""

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path


def create_context(root: Path, worker: Path, output: Path, images: dict[str, str]) -> dict:
    if output.exists():
        raise ValueError("stage3_context_already_exists")
    for value in images.values():
        if not re.fullmatch(r"[a-z0-9./:_-]+@sha256:[a-f0-9]{64}", value):
            raise ValueError("stage3_digest_pinned_image_required")
    sources = {}
    for path in sorted((root / "src/healthlab").rglob("*")):
        if path.is_file() and path.suffix in {".py", ".sql"}:
            sources["python/healthlab/" + str(path.relative_to(root / "src/healthlab"))] = path
    for rel in (
        "pyproject.toml",
        "uv.lock",
        "config/signal_sources.json",
        "config/signal_sources_cloud.json",
    ):
        sources["pipeline/" + rel] = root / rel
    for path in sorted((worker / "worker").rglob("*.ts")):
        sources["worker/" + str(path.relative_to(worker))] = path
    for rel in (
        "cloud/prepare_review.py",
        "scripts/weekly-admin.mjs",
        "package.json",
        "package-lock.json",
    ):
        sources["worker/" + rel] = worker / rel
    sources["Dockerfile"] = root / "cloud/Stage3.Dockerfile"
    output.mkdir(parents=True, mode=0o700)
    hashes = {}
    for rel, source in sources.items():
        target = output / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        hashes[rel] = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "healthlab-stage3-build-context-1",
        "files": hashes,
        "images": images,
        "status": "context_only_no_image_built",
        "unresolved": []
        if len(images) == 2
        else ["reviewed_node_image_digest", "reviewed_python_runtime_digest"],
    }
    (output / "context-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--node-image")
    parser.add_argument("--python-image")
    args = parser.parse_args()
    if bool(args.node_image) != bool(args.python_image):
        parser.error("Supply both immutable image digests or neither")
    images = {"node": args.node_image, "python": args.python_image} if args.node_image else {}
    result = create_context(Path(__file__).resolve().parents[1], args.worker_root, args.out, images)
    print(
        json.dumps(
            {
                "status": result["status"],
                "files": len(result["files"]),
                "unresolved": result["unresolved"],
            }
        )
    )


if __name__ == "__main__":
    main()
