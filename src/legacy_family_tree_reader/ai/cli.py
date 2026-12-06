"""Run the Legacy import, local AI review, and optional analytics snapshot."""
import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ..importer import import_database
from .runtime import DEFAULT_MODEL, GLINER_REVISION, MODELS, LocalDecisionServers, ensure_gliner

STAGES = ("import", "duplicates", "network", "entities", "tree", "subjects")
MODULE = __package__


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_normalized(source):
    with source.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            return False
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db:
        names = {n for n, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {"datasets", "individuals", "schema_metadata"} <= names


def run(args):
    source, out = args.source.resolve(strict=True), args.output.resolve()
    docs = args.documents.resolve(strict=True) if args.documents else None
    models = args.gliner.resolve()
    if any(alias not in MODELS for alias in (args.model,args.subject_model or args.model)):
        raise ValueError("Use one of the pinned decision model aliases")
    curated = args.curated_relationships.resolve(strict=True) if args.curated_relationships else None
    for server in (args.endpoint, args.subject_endpoint or args.endpoint):
        endpoint = urlsplit(server)
        if endpoint.scheme != "http" or endpoint.hostname not in ("localhost", "127.0.0.1", "::1") or endpoint.path or endpoint.username or endpoint.query or endpoint.fragment:
            raise ValueError("Use a loopback llama.cpp endpoint, for example http://127.0.0.1:19346")
    if docs and not docs.is_dir():
        raise ValueError("--documents must be a directory")
    recipe = {"source": str(source), "source_sha256": digest(source), "documents": str(docs) if docs else None,
              "anchors": args.anchor, "as_of": args.as_of.isoformat(), "decision_model": args.model,
              "subject_model": args.subject_model or args.model}
    if curated:
        recipe["curated_relationships"] = str(curated)
        recipe["curated_relationships_sha256"] = digest(curated)
    manifest = out / "run.json"
    completed = []
    saved = {}
    if manifest.exists():
        saved = json.loads(manifest.read_text())
        if saved["recipe"] != recipe:
            raise ValueError("This output belongs to a different input or configuration. Use a new output folder.")
        completed = saved["completed"]
    elif out.exists() and any(out.iterdir()):
        raise ValueError("Choose an empty output folder for a new run")
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    for folder in ("network", "genealogy"):
        (out / folder).mkdir(exist_ok=True)

    def save():
        temp = manifest.with_suffix(".tmp")
        pins = {alias: {"repository": MODELS[alias].repository, "revision": MODELS[alias].revision,
                        "sha256": MODELS[alias].sha256} for alias in (recipe["decision_model"],recipe["subject_model"])}
        temp.write_text(json.dumps(saved | {"recipe": recipe, "completed": completed,
                                           "decision_model_pins": pins, "gliner_revision": GLINER_REVISION},
                                   indent=2) + "\n")
        temp.replace(manifest)

    save()
    env = os.environ | {
        "LEGACY_AI_CURATED": str(curated) if curated else "",
        "LEGACY_AI_OUTPUT": str(out), "LEGACY_AI_DOCUMENTS": str(docs) if docs else "",
        "LEGACY_AI_ANCHORS": ",".join(map(str, args.anchor)), "LEGACY_AI_ENDPOINT": args.endpoint,
        "LEGACY_AI_GLINER": str(models), "LEGACY_AI_AS_OF": args.as_of.isoformat(),
        "LEGACY_AI_MODEL": args.model,
    }

    def stage(module, *flags, subject=False):
        subprocess.run([sys.executable, "-m", f"{MODULE}.{module}", *map(str, flags)],
                       env=env | ({"LEGACY_AI_MODEL": recipe["subject_model"],
                                   "LEGACY_AI_ENDPOINT": args.subject_endpoint or args.endpoint} if subject else {}),
                       check=True)

    normalized = out / "source.sqlite"
    with LocalDecisionServers(args,out) as servers:
        for step in STAGES[:STAGES.index(args.through) + 1]:
            if step in completed:
                continue
            print(f"Running {step}", flush=True)
            if step == "import":
                temp = out / "source.incomplete"
                temp.unlink(missing_ok=True)
                if is_normalized(source):
                    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original, sqlite3.connect(temp) as target:
                        original.backup(target)
                else:
                    import_database(source, temp)
                with sqlite3.connect(temp) as db:
                    if db.execute("SELECT count(*) FROM datasets").fetchone()[0] != 1:
                        raise ValueError("AI runs require one imported Legacy dataset per output folder")
                    people = {p for p, in db.execute("SELECT individual_id FROM individuals WHERE individual_id>0")}
                    if not people or not set(args.anchor) <= people:
                        raise ValueError("Input has no individuals or an anchor ID is missing")
                temp.replace(normalized)
            elif step == "duplicates":
                servers.ensure(args.endpoint,args.model)
                stage("review", "--source", normalized)
            elif step == "network":
                servers.ensure(args.endpoint,args.model)
                stage("network_documents")
                stage("network_review")
            elif step == "entities":
                ensure_gliner(models)
                stage("genealogy_text")
            elif step == "tree":
                stage("genealogy_build")
            else:
                servers.ensure(args.subject_endpoint or args.endpoint,args.subject_model or args.model)
                stage("subject_review", subject=True)
            completed.append(step)
            save()


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    work = commands.add_parser("run", help="import one FDB or SQLite source and run the review stages")
    work.add_argument("source", type=Path)
    work.add_argument("output", type=Path)
    work.add_argument("--documents", type=Path)
    work.add_argument("--curated-relationships", type=Path, help="private checked relationship assertions JSON")
    work.add_argument("--anchor", type=int, action="append", default=[])
    work.add_argument("--as-of", type=datetime.date.fromisoformat, default=datetime.date.today())
    work.add_argument("--endpoint", default="http://127.0.0.1:19346")
    work.add_argument("--model", default=DEFAULT_MODEL, choices=MODELS)
    work.add_argument("--subject-endpoint", help="optional second loopback llama.cpp endpoint")
    work.add_argument("--subject-model", choices=MODELS, help="alternative model alias for the final stage")
    work.add_argument("--gliner", type=Path, default=Path.home()/".cache/legacy-family-tree-reader/gliner")
    work.add_argument("--llama-server", type=Path, help="override the system llama-server executable")
    work.add_argument("--runtime-cache", type=Path, default=Path.home()/".cache/legacy-family-tree-reader")
    work.add_argument("--no-llama-install", action="store_true", help="reuse a server or system install only")
    work.add_argument("--through", choices=STAGES, default=STAGES[-1])
    warehouse = commands.add_parser("warehouse", help="materialize the SQLite review tables in DuckDB")
    warehouse.add_argument("source", type=Path)
    warehouse.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    if args.command == "run":
        run(args)
    else:
        from .warehouse import snapshot
        snapshot(args.source, args.output)


if __name__ == "__main__":
    main()
