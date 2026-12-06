"""Stage source text and run resumable offline GLiNER inference."""
import argparse
import hashlib
import os
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque

from .gliner_local import Gliner, LABELS, MODEL, WORD
from .network_documents import TYPES, process
from .network_review import BASE, TEXT_TABLES
from .settings import document_paths, OUT, DOCUMENTS

DIR = OUT / "genealogy"
CACHE = DIR / "extraction-cache.sqlite"
EXTRA = {
    "individuals": "baptism_note confirmation_note initiatory_note endowment_note legacy_temporary_text_1",
    "addresses": "address_name address1 address2 city state zip_code country phone1 phone2 email",
    "sources": "p_source_text f_source_text t_source_text bibliography",
    "stories": "story_title story",
    "todos": "description results",
}
OWNERS = {
    "individuals": "individual_id",
    "alternate_names": "individual_id",
    "event_participants": "individual_id",
    "children": "individual_id",
    "todos": "individual_id",
}


def source_fields():
    source = sqlite3.connect(BASE.as_uri() + "?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    for table, (key, fields) in (TEXT_TABLES | {"stories": ("story_id", ""), "todos": ("todo_id","")}).items():
        for row in source.execute(f'select * from "{table}"'):
            for col in (fields + " " + EXTRA.get(table, "")).split():
                value = row[col]
                if isinstance(value, str) and value.strip():
                    owner = row[OWNERS[table]] if table in OWNERS else None
                    if table in ("events", "media") and row["record_type"] == 0:
                        owner = row["owner_record_id"]
                    yield "legacy", table, str(row[key]), col, owner or None, value
    source.close()


def storage():
    conn = sqlite3.connect(CACHE)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS document(id INTEGER PRIMARY KEY, kind TEXT, source TEXT, locator TEXT,
            field TEXT, owner_legacy_id INTEGER, text TEXT, UNIQUE(kind, source, locator, field));
        CREATE TABLE IF NOT EXISTS document_file(path TEXT PRIMARY KEY, status TEXT, sha256 TEXT, characters INTEGER);
        CREATE TABLE IF NOT EXISTS chunk(hash BLOB PRIMARY KEY, text TEXT, words INTEGER);
        CREATE TABLE IF NOT EXISTS document_chunk(document_id INTEGER, start INTEGER, chunk_hash BLOB,
            PRIMARY KEY(document_id, start));
        CREATE TABLE IF NOT EXISTS ner_span(chunk_hash BLOB, start INTEGER, end INTEGER, label TEXT, score REAL,
            PRIMARY KEY(chunk_hash, start, end, label));
        CREATE TABLE IF NOT EXISTS ner_done(chunk_hash BLOB PRIMARY KEY, model TEXT);
    """)
    return conn


def ingest(conn):
    def stage(record):
        cur = conn.execute("insert or ignore into document(kind,source,locator,field,owner_legacy_id,text) values(?,?,?,?,?,?)",record)
        if not cur.rowcount:
            return
        docid = cur.lastrowid
        original = record[-1]
        text = original.replace("«tab»", "     ")
        tokens = list(WORD.finditer(text))
        for i in range(0,len(tokens),116):
            batch = tokens[max(0,i-16):i+132]
            start, end = batch[0].start(), batch[-1].end()
            piece = text[start:end]
            h = hashlib.sha256(piece.encode()).digest()
            conn.execute("insert or ignore into chunk values(?,?,?)",(h,piece,len(batch)))
            conn.execute("insert into document_chunk values(?,?,?)",(docid,start,h))
    for row in source_fields():
        stage(row)
    paths = document_paths(TYPES)
    with ThreadPoolExecutor(max_workers=6) as pool:
        for p,status,checksum,text in pool.map(process,paths):
            relative = str(p.relative_to(DOCUMENTS))
            conn.execute("insert or replace into document_file values(?,?,?,?)",(relative,status,checksum,len(text)))
            for page,value in enumerate(text.split("\f"),1):
                if value.strip():
                    stage(("document",relative,f"page {page}","text",None,value))
    conn.commit()


def run(resume=False):
    os.umask(0o077)
    DIR.mkdir(mode=0o700, exist_ok=True)
    with storage() as conn:
        if not resume:
            ingest(conn)
        identifier = MODEL + "|" + "|".join(LABELS)
        pending = list(conn.execute("""SELECT hash,text FROM chunk
            WHERE hash NOT IN (SELECT chunk_hash FROM ner_done WHERE model=?)
            ORDER BY words DESC""", (identifier,)))
        print(f"{conn.execute('select count(*) from document').fetchone()[0]} source text records; {len(pending)} unique chunks pending",flush=True)
        if not pending:
            return
        devices = os.environ.get("LEGACY_AI_NER_DEVICES","cpu").split(",")
        models = [Gliner(device) for device in devices]
        remaining = deque(pending)
        completed = 0

        def schedule(pool, futures, worker):
            size = 16
            take = remaining.popleft if worker.device == "gpu" else remaining.pop
            batch = [take() for _ in range(min(size,len(remaining)))]
            if batch:
                futures[pool.submit(worker.extract, [text for _,text in batch])] = (worker,batch)

        with ThreadPoolExecutor(max_workers=len(models)) as pool:
            futures = {}
            for model in models:
                schedule(pool,futures,model)
            next_report = 256
            while futures:
                for task in wait(futures,return_when=FIRST_COMPLETED).done:
                    worker,batch = futures.pop(task)
                    predictions = task.result()
                    for (h,_),spans in zip(batch,predictions):
                        conn.execute("delete from ner_span where chunk_hash=?",(h,))
                        conn.executemany("insert into ner_span values(?,?,?,?,?)",((h,*span) for span in spans))
                        conn.execute("insert or replace into ner_done values(?,?)",(h,identifier))
                    completed += len(batch)
                    if completed >= next_report or completed == len(pending):
                        conn.commit()
                        print(f"GLiNER {completed}/{len(pending)} pending chunks completed",flush=True)
                        next_report += 256
                    schedule(pool,futures,worker)



if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume-inference", action="store_true")
    run(parser.parse_args().resume_inference)
