"""Install complete, sensitivity-labeled private-group views and refresh their CSVs."""
import csv
import json
import os
import sqlite3

from .review import OUT

DIR = OUT / "genealogy"
SCHEMA = """
DROP VIEW IF EXISTS private_group_events;
DROP VIEW IF EXISTS private_group_fields;
DROP VIEW IF EXISTS private_group_documents;
DROP VIEW IF EXISTS private_group_people;

CREATE VIEW private_group_people AS
 SELECT p.*, CASE WHEN death_status='legacy_recorded_death' THEN 'recorded_deceased'
                  ELSE 'private_death_unverified' END AS person_privacy_label
 FROM genealogy_person p;

CREATE VIEW private_group_documents AS
 SELECT d.*, COALESCE(p.person_privacy_label,'private_owner_unresolved') AS owner_privacy_label,
        CASE WHEN d.medical_signal=1 THEN 'contains_medical_signal'
             ELSE 'no_medical_signal_detected' END AS document_privacy_label
 FROM genealogy_document d LEFT JOIN private_group_people p ON p.person_id=d.owner_person_id;

CREATE VIEW private_group_events AS
 SELECT e.*, p.name, p.scope, q.position AS prior_queue_position,
        COALESCE(p.person_privacy_label,'private_subject_unresolved') AS person_privacy_label,
        CASE WHEN e.medical=1 THEN COALESCE(p.medical_export_status,'private_unidentified_subject')
             ELSE 'no_medical_signal_detected' END AS medical_privacy_label,
        d.document_privacy_label, review.sharing_status AS public_review_status
 FROM genealogy_life_event e LEFT JOIN private_group_people p USING(person_id)
 LEFT JOIN review_queue q ON q.proposed_person_id=e.person_id
 LEFT JOIN private_group_documents d USING(document_id)
 JOIN genealogy_event_review review USING(event_id);

CREATE VIEW private_group_fields AS
 SELECT e.*, p.name, d.source, d.locator, d.field, d.owner_person_id, d.owner_privacy_label,
        d.document_privacy_label,
        COALESCE(p.person_privacy_label,'private_subject_unresolved') AS person_privacy_label,
        CASE WHEN e.medical=1 THEN COALESCE(p.medical_export_status,'private_unidentified_subject')
             ELSE 'no_medical_signal_detected' END AS medical_privacy_label
 FROM genealogy_entity e LEFT JOIN private_group_people p USING(person_id)
 LEFT JOIN private_group_documents d USING(document_id);
"""
POLICY = (
    "Private-group review includes every event, extracted field, person and source document, with "
    "privacy labels. Public FamilySearch review uses the separate filtered view and CSV. "
    "Medical labels use the recorded death and 50-year cutoff for this snapshot."
)


def install(db):
    with db:
        db.executescript("BEGIN;\n" + SCHEMA)
        db.execute("INSERT OR REPLACE INTO genealogy_metadata VALUES ('private_group_policy', ?)", (POLICY,))


def exports(db, directory=DIR):
    for view, filename, order in (
        ("private_group_events", "private-group-event-review.csv",
         "prior_queue_position IS NULL, prior_queue_position, person_id, event_type, event_date, event_id"),
        ("private_group_fields", "private-group-field-review.csv", "document_id, start_offset, entity_id"),
    ):
        rows = db.execute(f"SELECT * FROM {view} ORDER BY {order}")
        target = directory / filename
        temp = target.with_suffix(".tmp")
        with temp.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow([column[0] for column in rows.description])
            writer.writerows(
                ["'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\r", "\t"))
                 else value for value in row]
                for row in rows
            )
        temp.replace(target)
    return {
        f"{view}_rows": db.execute(f"SELECT count(*) FROM {view}").fetchone()[0]
        for view in ("private_group_people", "private_group_documents", "private_group_events", "private_group_fields")
    }


if __name__ == "__main__":
    os.umask(0o077)
    with sqlite3.connect((DIR / "transformed-tree.sqlite").as_uri() + "?mode=rw", uri=True) as db:
        install(db)
        counts = exports(db)
    summary_path = DIR / "summary.json"
    summary = json.loads(summary_path.read_text())
    summary.update(counts)
    temp = summary_path.with_suffix(".tmp")
    temp.write_text(json.dumps(summary, indent=2) + "\n")
    temp.replace(summary_path)
    print(json.dumps(counts, indent=2))
