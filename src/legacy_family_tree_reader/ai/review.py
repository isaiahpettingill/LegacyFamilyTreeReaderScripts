"""Find and review Legacy duplicates with local llama.cpp /v1/systemone."""
import argparse
import csv
import hashlib
import itertools
import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from .settings import ANCHORS, AS_OF, ENDPOINT, MODEL, OUT
from urllib.request import Request
from .runtime import LOCAL

import numpy as np
from rapidfuzz import fuzz, process

IDENTITY = {
    "type": "choice",
    "instructions": "Do these two Legacy genealogy profiles describe the same historical person? Use the recorded dates, named relatives, places and identifiers. Allow spelling variations, aliases, approximate dates and missing values. Beware of namesakes, siblings named for a deceased child, and contradictory timelines. A name alone is insufficient.",
    "criteria": {
        "same_person": "Likely the same individual, with corroborating genealogical details.",
        "different_people": "Likely distinct individuals, with evidence of a conflicting identity.",
        "insufficient_evidence": "Too little information or ambiguous evidence, including a name match alone.",
    },
}
PERSON_CITATION_TYPES = (0, 1, 2, 3, 4, 5, 15, 16, 26, 27)


def normalize(value):
    decomposed = unicodedata.normalize("NFKD", value or "").casefold()
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in decomposed if not unicodedata.combining(c))))


def date(value):
    if not value or value <= 0:
        return None
    year, remainder = divmod(value, 10000)
    month, day = divmod(remainder, 100)
    if not 1 <= year <= AS_OF.year or month > 12 or day > 31:
        return None
    return f"{year:04d}" + (f"-{month:02d}" if month else "") + (f"-{day:02d}" if month and day else "")


def distinct(values):
    return list({json.dumps(value, sort_keys=True, default=encode): value for value in values}.values())


def encode(value):
    if isinstance(value, bytes):
        return {"hex": value.hex()}
    raise TypeError(type(value))


def dump(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w") as handle:
        json.dump(value, handle, ensure_ascii=False, default=encode, indent=2)
        handle.write("\n")
    temp.replace(path)


class Tree:
    def __init__(self, source):
        self.db = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        self.db.row_factory = sqlite3.Row
        self.people = {p["individual_id"]: p for p in self.rows("individuals") if p["individual_id"]}
        self.marriages = {m["marriage_id"]: m for m in self.rows("marriages")}
        self.locations = {r["location_id"]: r["location"] for r in self.rows("locations")}
        self.aliases = self.index("alternate_names", "individual_id")
        self.fs = self.index("familysearch_data", "individual_id")
        self.children = self.index("children", "individual_id")
        self.by_marriage = self.index("children", "marriage_id")
        self.unions = defaultdict(list)
        for m in self.marriages.values():
            for parent in self.partners(m):
                self.unions[parent].append(m)

    def rows(self, table):
        return [dict(row) for row in self.db.execute(f"select * from {table}")]

    def index(self, table, *columns):
        index = defaultdict(list)
        for r in self.rows(table):
            key = tuple(r[column] for column in columns)
            index[key[0] if len(key) == 1 else key].append(r)
        return index

    def partners(self, marriage):
        return {marriage[k] for k in ("husband_individual_id", "wife_individual_id")} & self.people.keys()

    @lru_cache(maxsize=None)
    def relationships(self, pid):
        parents, siblings, spouses, offspring = set(), set(), set(), set()
        for child in self.children[pid]:
            mid = child["marriage_id"]
            marriage = self.marriages.get(mid, {})
            for role in ("father", "mother"):
                field = "husband" if role == "father" else "wife"
                parent = marriage.get(f"{field}_individual_id")
                if parent in self.people and child[f"{role}_relationship_type_id"] not in (4, 5):
                    parents.add(parent)
            siblings.update(r["individual_id"] for r in self.by_marriage[mid] if mid in self.marriages)
        for marriage in self.unions[pid]:
            spouses.update(self.partners(marriage))
            for r in self.by_marriage[marriage["marriage_id"]]:
                role = "father" if marriage["husband_individual_id"] == pid else "mother"
                if r[f"{role}_relationship_type_id"] not in (4, 5):
                    offspring.add(r["individual_id"])
        return {k: (ids & self.people.keys()) - {pid}
                for k, ids in (("parents", parents), ("siblings", siblings),
                               ("spouses", spouses), ("children", offspring))}

    def name(self, pid):
        p = self.people[pid]
        return " ".join(filter(None, (p["given_name"], p["surname"])))

    @lru_cache(maxsize=None)
    def names(self, pid):
        return {(normalize(r["given_name"]), normalize(r["surname"]))
                for r in [self.people[pid], *self.aliases[pid]] if r["given_name"] or r["surname"]}

    @lru_cache(maxsize=None)
    def fsids(self, pid):
        return {r["familysearch_id"].strip().upper() for r in self.fs[pid]
                if r["familysearch_id"] and re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{3}", r["familysearch_id"].strip().upper())}

    @lru_cache(maxsize=None)
    def dated_unions(self, pid):
        return {(other, when) for m in self.unions[pid] for other in self.partners(m) - {pid}
                if (when := date(m["marriage_sort_date"])) and len(when) == 10}

    def model_record(self, pid):
        row = self.people[pid]
        lines = [f"{self.name(pid)} [Legacy {pid}, gender {row['gender']}]"]
        for event in ("birth", "death", "christening", "burial"):
            when = date(row[f"{event}_sort_date"])
            place = self.locations.get(row[f"{event}_location_id"])
            if when or place:
                lines.append(f"{event}: {when or 'date unknown'} {place or ''}")
        for role in ("parents", "spouses", "children"):
            people = self.relationships(pid)[role]
            if people:
                lines.append(role + ": " + ", ".join(f"{self.name(p)} [{p}]" for p in sorted(people)[:4]))
        for spouse, when in sorted(self.dated_unions(pid))[:4]:
            lines.append(f"married {self.name(spouse)} {when}")
        aliases = sorted(" ".join(n) for n in self.names(pid) if " ".join(n) != normalize(self.name(pid)))
        if aliases:
            lines.append("aliases: " + ", ".join(aliases[:4]))
        if fs := self.fsids(pid):
            lines.append("Legacy FamilySearch ID: " + ", ".join(sorted(fs)))
        notes = " ".join(str(row[k]).strip() for k in ("name_note", "birth_note", "death_note", "notes") if row[k])
        if notes:
            lines.append("Note excerpt: " + " ".join(notes.split())[:220])
        return "\n".join(lines)


def candidate_pairs(tree):
    pairs = defaultdict(set)

    def add(ids, reason):
        for a, b in itertools.combinations(sorted(set(ids) & tree.people.keys()), 2):
            pairs[a, b].add(reason)

    for row in tree.rows("duplicate_individuals"):
        add((row["left_individual_id"], row["right_individual_id"]), "Legacy candidate")
    blocks = defaultdict(list)
    full_names = defaultdict(set)
    for pid, person in tree.people.items():
        for fsid in tree.fsids(pid):
            blocks["shared FamilySearch ID", fsid].append(pid)
        for given, surname in tree.names(pid):
            if given and surname and given not in {"unknown", "nn", "infant", "baby", "child", "unnamed", "mr", "mrs"}:
                full_names[f"{given} {surname}"].add(pid)
                blocks["first name and surname", (given.split()[0], surname)].append(pid)
        for role in ("parents", "spouses", "children"):
            for other in tree.relationships(pid)[role]:
                blocks["shared " + role, other].append(pid)
        for event in ("birth", "death", "christening", "burial"):
            value = date(person[f"{event}_sort_date"])
            if value and len(value) == 10:
                blocks["exact event date", event + value].append(pid)
    for (reason, _), members in blocks.items():
        add(members, reason)
    names = sorted(full_names)
    for i in range(0, len(names), 256):
        scores = process.cdist(names[i:i + 256], names, scorer=fuzz.ratio,
                               score_cutoff=86, dtype=np.uint8, workers=6)
        for offset, row in enumerate(scores):
            start = i + offset
            for column in np.flatnonzero(row[start:]) + start:
                if column == start:
                    add(full_names[names[start]], "exact full name or alias")
                else:
                    for a, b in itertools.product(full_names[names[start]], full_names[names[column]]):
                        if a != b:
                            pairs[min(a, b), max(a, b)].add("fuzzy full name or alias")
    return pairs


def evidence(tree, a, b, reasons):
    pa, pb = tree.people[a], tree.people[b]
    ra, rb = tree.relationships(a), tree.relationships(b)
    shared = {k: sorted(ra[k] & rb[k]) for k in ("parents", "spouses", "children")}
    relationship = [k for k in ra if b in ra[k] or a in rb[k]]
    named_relatives = {}
    for k in shared:
        # A common name by itself is weak. Require a date or a substantive full name.
        labels = {normalize(tree.name(pid)): date(tree.people[pid]["birth_sort_date"]) for pid in ra[k]}
        named_relatives[k] = sorted({tree.name(pid) for pid in rb[k]
            if (label := normalize(tree.name(pid))) in labels and len(label.split()) >= 2
            and (len(label.split()) >= 3 or (labels[label] and labels[label] == date(tree.people[pid]["birth_sort_date"])))})
    same_dates, near_dates, conflicts, places = [], [], [], []
    for event in ("birth", "death", "christening", "burial"):
        da, db = (date(p[f"{event}_sort_date"]) for p in (pa, pb))
        if da and db:
            gap = abs(int(da[:4]) - int(db[:4]))
            if da == db and len(da) == 10:
                same_dates.append(event)
            elif gap <= 2:
                near_dates.append(event)
            elif gap > 8 and event in ("birth", "death"):
                conflicts.append(f"{event} years differ by {gap}")
        la, lb = (normalize(tree.locations.get(p[f"{event}_location_id"])) for p in (pa, pb))
        if la and la == lb:
            places.append(event)
    name_scores = [
        max(fuzz.ratio(f"{ga} {sa}", f"{gb} {sb}"),
            95 if sa == sb and ga.split()[0] == gb.split()[0] and
            (ga == gb or " " not in ga or " " not in gb) else 0)
        for (ga, sa), (gb, sb) in itertools.product(tree.names(a), tree.names(b))
        if ga and gb and sa and sb
    ]
    name_score = round(max(name_scores, default=0), 1)
    if "exact full name or alias" in reasons:
        name_score = 100
    if (da := date(pa["birth_sort_date"])) and (db := date(pb["death_sort_date"])) and da[:4] > db[:4]:
        conflicts.append("first birth follows second death")
    if (da := date(pb["birth_sort_date"])) and (db := date(pa["death_sort_date"])) and da[:4] > db[:4]:
        conflicts.append("second birth follows first death")
    if pa["gender"] in (0, 1) and pb["gender"] in (0, 1) and pa["gender"] != pb["gender"]:
        conflicts.append("recorded genders differ")
    same_marriage = sorted(tree.dated_unions(a) & tree.dated_unions(b))
    death_a, death_b = (date(person["death_sort_date"]) for person in (pa, pb))
    linked_siblings_same_death_year = bool(
        "siblings" in relationship and len(shared["parents"]) >= 2 and
        name_score == 100 and normalize(tree.name(a)) == normalize(tree.name(b)) and
        death_a and death_b and death_a[:4] == death_b[:4] and
        (len(death_a) < 10 or len(death_b) < 10)
    )
    explicit = bool({"Legacy candidate", "shared FamilySearch ID"} & reasons)
    kin = any(shared.values()) or any(named_relatives.values())
    if not (explicit or (name_score >= 68 and (same_dates or kin))
            or (name_score >= 81 and near_dates and not conflicts)
            or (name_score >= 86 and places and not conflicts)
            or (name_score >= 97 and not conflicts)):
        return None
    strong = bool(
        (name_score >= 86 and same_marriage) or linked_siblings_same_death_year
        or ("shared FamilySearch ID" in reasons and (name_score >= 75 or same_dates or kin))
        or (name_score >= 73 and (same_dates or any(shared.values())))
        or (name_score >= 78 and near_dates and any(named_relatives.values()))
        or (name_score >= 88 and near_dates and places)
        or (name_score >= 92 and len(near_dates) >= 2)
        or (name_score >= 68 and len(same_dates) >= 2)
    )
    if not (explicit or (strong and not conflicts and not (set(relationship) - {"siblings"}))):
        return None
    if "siblings" in relationship and not explicit and not (
        linked_siblings_same_death_year or (name_score >= 90 and ("death" in same_dates or (
            "birth" in same_dates and bool(shared["spouses"] or shared["children"]))))
    ):
        return None
    return dict(reasons=sorted(reasons), name_similarity=name_score, exact_dates=same_dates,
                near_dates=near_dates, same_places=places, shared_relative_ids=shared,
                similar_named_relatives=named_relatives, linked_as=relationship,
                chronology_or_gender_conflicts=conflicts, corroborated=strong,
                identical_spouse_and_marriage_dates=same_marriage,
                same_named_siblings_with_matching_partial_death_date=linked_siblings_same_death_year)


def ask(endpoint, tree, pair, context):
    a, b = pair
    state = f"Profile A\n{tree.model_record(a)}\n\nProfile B\n{tree.model_record(b)}"
    if context["linked_as"]:
        state += "\n\nLegacy cross-links between profiles: " + ", ".join(context["linked_as"])
    if context["chronology_or_gender_conflicts"]:
        state += "\nRecorded discrepancies: " + ", ".join(context["chronology_or_gender_conflicts"])
    payload = {"state": state, "questions": {"identity": IDENTITY}}
    request = Request(endpoint + "/v1/systemone", json.dumps(payload).encode(),
                      {"Content-Type": "application/json"})
    with LOCAL.open(request, timeout=180) as response:
        answer = json.load(response)
    if answer["model"] != MODEL:
        raise ValueError(f"Expected model alias {MODEL}, got {answer['model']}")
    return answer["answers"]["identity"]


def classify(tree, endpoint, source_hash, workers, mode):
    candidates = OUT / "candidate-evidence.json"
    if not candidates.exists():
        pairs = candidate_pairs(tree)
        review = []
        for pair, reasons in sorted(pairs.items()):
            context = evidence(tree, *pair, reasons)
            if context is not None:
                review.append([list(pair), context])
        dump(candidates, {"source_sha256": source_hash, "generated_pairs": len(pairs), "review": review})
    content = json.loads(candidates.read_text())
    if content["source_sha256"] != source_hash:
        raise ValueError("Candidate file belongs to a different source snapshot")
    print(f'{content["generated_pairs"]} blocked pairs, {len(content["review"])} retained for model', flush=True)
    if mode == "candidates":
        return
    audit = OUT / "model-decisions.sqlite"
    with sqlite3.connect(audit) as db:
        db.execute("create table if not exists results (a integer, b integer, answer text, primary key(a,b))")
        db.execute("create table if not exists manifest (signature text primary key)")
        signature = hashlib.sha256(json.dumps([source_hash, MODEL, "compact-profile-v1", IDENTITY, content], sort_keys=True).encode()).hexdigest()
        manifest = db.execute("select signature from manifest").fetchone()
        if manifest and manifest[0] != signature:
            raise ValueError("Existing decisions belong to a different model, rubric or set of candidates")
        if not manifest:
            db.execute("insert into manifest values (?)", (signature,))
            db.commit()
        completed = set(db.execute("select a,b from results"))
        pending = [(p, e) for p, e in content["review"] if tuple(p) not in completed] if mode != "export" else []
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for offset in range(0, len(pending), 32):
                batch = pending[offset:offset + 32]
                for (p, _), answer in zip(batch, pool.map(lambda row: ask(endpoint, tree, *row), batch)):
                    db.execute("insert into results values (?,?,?)", (*p, json.dumps(answer)))
                db.commit()
                if offset % 256 == 0 or offset + 32 >= len(pending):
                    print(f"Model decisions: {len(completed) + min(offset + 32, len(pending))}/{len(content['review'])}", flush=True)
        answers = {(a, b): json.loads(answer) for a, b, answer in db.execute("select * from results")}
    return content["review"], answers


def write_csv(filename, fields, rows):
    target = OUT / filename
    temp = target.with_suffix(".tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                key: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value
                for key, value in row.items()
            })
    temp.replace(target)


def close_set(seeds, edges):
    seen = set(seeds)
    queue = deque(sorted(seen))
    while queue:
        for related in sorted(edges[queue.popleft()] - seen):
            seen.add(related)
            queue.append(related)
    return seen


def eligible(tree, pair, context, answer):
    if not answer or answer["choice"] != "same_person":
        return False
    if not context["corroborated"] or context["chronology_or_gender_conflicts"]:
        return False
    if set(context["linked_as"]) - {"siblings"}:
        return False
    if "siblings" in context["linked_as"] and not (
        context["same_named_siblings_with_matching_partial_death_date"] or "death" in context["exact_dates"] or
        ("birth" in context["exact_dates"] and any(context["shared_relative_ids"][k]
                                                  for k in ("spouses", "children")))
    ):
        return False
    a, b = pair
    given_a, given_b = ({given for given, _ in tree.names(p) if len(given) >= 3} for p in pair)
    similar_given = any(
        fuzz.ratio(x.split()[0], y.split()[0]) >= 80 or
        fuzz.token_sort_ratio(x, y) >= 85
        for x, y in itertools.product(given_a, given_b)
    )
    if not similar_given and "shared FamilySearch ID" not in context["reasons"]:
        return False
    shared = context["shared_relative_ids"]
    strongest = (
        "shared FamilySearch ID" in context["reasons"]
        or bool(context["exact_dates"] and context["name_similarity"] >= 90)
        or bool(shared["children"] and context["name_similarity"] >= 95)
        or bool(context["identical_spouse_and_marriage_dates"] and context["name_similarity"] >= 90)
        or context["same_named_siblings_with_matching_partial_death_date"]
    )
    corroboration = (
        strongest or bool(context["exact_dates"])
        or bool(shared["spouses"] and (shared["parents"] or context["near_dates"]))
        or bool(any(context["similar_named_relatives"].values()) and context["near_dates"])
        or (bool(context["same_places"]) and bool(context["near_dates"]) and context["name_similarity"] >= 88)
        or (len(context["near_dates"]) >= 2 and context["name_similarity"] >= 94)
    )
    if not corroboration:
        return False
    # Full dates on different days can describe different nearby births or repeat names.
    for event in ("birth", "death"):
        x, y = (date(tree.people[p][f"{event}_sort_date"]) for p in (a, b))
        if x and y and len(x) == len(y) == 10 and x != y and not (
            "shared FamilySearch ID" in context["reasons"] or context["exact_dates"] or
            (shared["spouses"] and (shared["children"] or context["same_places"]))
        ):
            return False
    return answer["probabilities"]["same_person"] >= (0.36 if strongest else 0.50)


def export(tree, review, answers, source_hash):
    if len(review) != len(answers):
        raise ValueError(f"Export requires all model decisions ({len(answers)}/{len(review)} recorded)")
    accepted = {}
    outlook = []
    for ids, context in review:
        a, b = ids
        answer = answers[a, b]
        if eligible(tree, (a, b), context, answer):
            accepted[a, b] = (context, answer)
        elif answer["choice"] == "different_people" and answer["probabilities"]["different_people"] >= 0.65:
            outlook.append(dict(left_id=a, left_name=tree.name(a), right_id=b, right_name=tree.name(b),
                                model_score=round(answer["probabilities"]["different_people"], 4),
                                evidence="; ".join(context["chronology_or_gender_conflicts"] + context["reasons"])))
    groups = {p: {p} for p in tree.people}
    # Require support for all pairs before joining a larger group.
    for a, b in sorted(accepted, key=lambda pair: (-accepted[pair][1]["probabilities"]["same_person"], pair)):
        left, right = groups[a], groups[b]
        if left is right:
            continue
        if all(tuple(sorted((x, y))) in accepted for x, y in itertools.product(left, right)):
            joined = left | right
            for p in joined:
                groups[p] = joined
    canonical = {p: min(group) for p, group in groups.items()}
    members = {p: sorted(group) for p, group in groups.items() if canonical[p] == p}

    citations = tree.index("citations", "type", "cited_record_id")
    events = tree.index("events", "record_type", "owner_record_id")
    media = tree.index("media", "record_type", "owner_record_id")
    participant_rows = tree.rows("event_participants")
    participants = tree.index("event_participants", "event_record_type", "event_id")

    def linked_records(ids):
        original_ids = set(ids)
        marriage_ids = {m["marriage_id"] for p in ids for m in tree.unions[p]}
        marriage_ids.update(row["marriage_id"] for p in ids for row in tree.children[p])
        event_rows = [row for kind, keys in ((0, original_ids), (20, marriage_ids))
                      for key in sorted(keys) for row in events[kind, key]]
        targets = [(kind, p) for kind in PERSON_CITATION_TYPES for p in ids]
        targets += [(10, row["alternate_name_id"]) for p in ids for row in tree.aliases[p]]
        targets += [(17, row["child_id"]) for p in ids for row in tree.children[p]]
        targets += [(kind, mid) for kind in (18, 20) for mid in sorted(marriage_ids)]
        targets += [(30 if row["record_type"] == 0 else 31, row["event_id"]) for row in event_rows]
        citation_rows = [row for kind, key in targets for row in citations[kind, key]]
        return {
            "marriage_ids": sorted(mid for mid in marriage_ids if mid in tree.marriages),
            "child_link_ids": sorted({r["child_id"] for mid in marriage_ids for r in tree.by_marriage[mid]} |
                                     {r["child_id"] for p in ids for r in tree.children[p]}),
            "event_keys": [{"record_type": r["record_type"], "event_id": r["event_id"]} for r in event_rows],
            "event_participant_ids": sorted({p["event_participant_id"] for r in event_rows
                for p in participants[r["record_type"], r["event_id"]]} |
                {p["event_participant_id"] for p in participant_rows if p["individual_id"] in original_ids}),
            "media_ids": sorted({r["media_id"] for kind, keys in ((0, original_ids), (20, marriage_ids))
                                 for key in keys for r in media[kind, key]}),
            "citation_ids": sorted({r["citation_id"] for r in citation_rows}),
            "source_ids": sorted({r["source_id"] for r in citation_rows}),
        }

    def merge_profiles(ids):
        records = [tree.people[p] for p in ids]
        return {
            "source_ids": ids,
            "original_profiles": records,
            "linked_record_ids": linked_records(ids),
            "merged_fields": {
                col: [{"value": value, "source_ids": [p for p in ids if tree.people[p][col] == value]}
                      for value in distinct([r[col] for r in records])]
                for col in records[0]
            },
            "alternate_names": [r for p in ids for r in tree.aliases[p]],
            "familysearch_data": [r for p in ids for r in tree.fs[p]],
            "relationships": {role: sorted(set().union(*(tree.relationships(p)[role] for p in ids)) - set(ids))
                              for role in ("parents", "siblings", "spouses", "children")},
        }

    def decision(pair):
        context, answer = accepted[pair]
        return {"source_ids": pair, "comparison": context, "model_answer": answer}

    duplicate_results = {
        "model": MODEL,
        "status": "proposed_for_review",
        "source_sqlite": "legacy-review.sqlite",
        "source_sha256": source_hash,
        "groups": [{**merge_profiles(ids), "proposed_id": p,
                    "pair_decisions": [decision(pair) for pair in itertools.combinations(ids, 2)]}
                   for p, ids in members.items() if len(ids) > 1],
        "overlapping_pair_proposals": [
            {**merge_profiles([a, b]), **decision((a, b))}
            for a, b in accepted if canonical[a] != canonical[b]],
    }
    dump(OUT / "duplicate-review.json", duplicate_results)
    write_csv("likely-distinct.csv", ("left_id", "left_name", "right_id", "right_name", "model_score", "evidence"), outlook)
    write_csv("likely-duplicates.csv", ("left_id", "left_name", "right_id", "right_name", "model_score",
                                      "in_same_group", "evidence"), [
        dict(left_id=a, left_name=tree.name(a), right_id=b, right_name=tree.name(b),
             model_score=round(ans["probabilities"]["same_person"], 4), in_same_group=canonical[a] == canonical[b],
             evidence="; ".join(ctx["reasons"] + ["matching " + event + " date" for event in ctx["exact_dates"]]))
        for (a, b), (ctx, ans) in accepted.items()])

    relatives = defaultdict(lambda: defaultdict(set))
    parents, descendants = defaultdict(set), defaultdict(set)
    for p, person in tree.people.items():
        c = canonical[p]
        for role, ids in tree.relationships(p).items():
            relatives[c][role].update(canonical[x] for x in ids if canonical[x] != c)
        for child in tree.children[p]:
            marriage = tree.marriages.get(child["marriage_id"], {})
            for gender, party in (("father", "husband"), ("mother", "wife")):
                parent = marriage.get(f"{party}_individual_id")
                relation_type = child[f"{gender}_relationship_type_id"]
                if parent in canonical and relation_type in (None, 0, 1, 2, 3) and canonical[parent] != c:
                    parents[c].add(canonical[parent])
                    descendants[canonical[parent]].add(c)
    for p in members:
        relatives[p]["siblings"].update(
            set().union(*(descendants[parent] for parent in parents[p])) - {p}
        )
    ancestry = close_set((canonical[p] for p in ANCHORS), parents)
    kin = close_set(ancestry, descendants) if ANCHORS else set(members)
    spouses = set().union(*(relatives[p]["spouses"] for p in kin)) - kin
    other = members.keys() - kin - spouses

    @lru_cache(maxsize=None)
    def details(p):
        ids = members[p]
        return {
            "person_id": p,
            "name": tree.name(p) or next((tree.name(x) for x in ids if tree.name(x)), ""),
            "legacy_ids": ids,
            "birth_dates": sorted(set(filter(None, (date(tree.people[i]["birth_sort_date"]) for i in ids)))),
            "death_dates": sorted(set(filter(None, (date(tree.people[i]["death_sort_date"]) for i in ids))), reverse=True),
            "legacy_familysearch_ids": sorted(set().union(*(tree.fsids(i) for i in ids))),
            "scope": "family" if p in kin else "spouse_of_family" if p in spouses else "no_documented_family_link",
        }

    def death_key(p):
        raw = details(p)["death_dates"]
        # Sort partial dates by their lowest possible date.
        return int(raw[0].replace("-", "").ljust(8, "0")) if raw else 0

    seen = set()
    queue = []

    def enqueue(p, role, anchor):
        if p not in seen:
            item = details(p)
            queue.append({"position": len(queue) + 1, **item, "queue_reason": role,
                          "anchor_person_id": anchor, "anchor_name": tree.name(anchor),
                          "status": "awaiting_verified_familysearch_data"})
            seen.add(p)

    for p in sorted(kin | spouses, key=lambda p: (-death_key(p), p)):
        if not death_key(p):
            break
        enqueue(p, "recorded death", p)
        for role in ("siblings", "parents"):
            for related in sorted(relatives[p][role], key=lambda i: (-death_key(i), i)):
                if related in kin or related in spouses:
                    enqueue(related, role.removesuffix("s"), p)

    non_relatives = [details(p) for p in sorted(other)]
    dump(OUT / "familysearch-person-queue.json", {"source_sha256": source_hash, "items": queue})
    dump(OUT / "non-relative-bucket.json", {"source_sha256": source_hash, "people": non_relatives})

    def csv_people(items):
        return [{key: " | ".join(map(str, value)) if isinstance(value, list) else value
                 for key, value in item.items()} for item in items]

    if queue:
        write_csv("familysearch-person-queue.csv", list(queue[0]), csv_people(queue))
    if non_relatives:
        write_csv("non-relative-bucket.csv", list(non_relatives[0]), csv_people(non_relatives))

    # Copy every source table and retain Legacy IDs as the authoritative join keys.
    # Proposed IDs live in overlay tables so no notes, links or citations are rewritten.
    temp = OUT / "legacy-review.tmp"
    with sqlite3.connect(temp) as archive:
        tree.db.backup(archive)
        archive.executescript("""
            CREATE TABLE review_person_map (legacy_individual_id INTEGER PRIMARY KEY, proposed_person_id INTEGER,
                                            scope TEXT);
            CREATE TABLE review_queue (position INTEGER PRIMARY KEY, proposed_person_id INTEGER,
                                       reason TEXT, anchor_person_id INTEGER, status TEXT);
            CREATE TABLE review_likely_duplicate (left_id INTEGER, right_id INTEGER, evidence_json TEXT,
                                                  model_answer_json TEXT, PRIMARY KEY(left_id, right_id));
            CREATE VIEW review_profile_versions AS
                SELECT m.proposed_person_id, m.scope AS review_scope, i.*
                FROM review_person_map m JOIN individuals i ON i.individual_id = m.legacy_individual_id;
            CREATE VIEW review_non_relative_profiles AS
                SELECT * FROM review_profile_versions WHERE review_scope = 'no_documented_family_link';
        """)
        archive.executemany("insert into review_person_map values (?,?,?)", [
            (original, p, "family" if p in kin else "spouse_of_family" if p in spouses else "no_documented_family_link")
            for original, p in sorted(canonical.items())])
        archive.executemany("insert into review_queue values (?,?,?,?,?)",
                            [(r["position"], r["person_id"], r["queue_reason"], r["anchor_person_id"], r["status"]) for r in queue])
        archive.executemany("insert into review_likely_duplicate values (?,?,?,?)",
            [(a, b, json.dumps(ctx), json.dumps(ans)) for (a, b), (ctx, ans) in accepted.items()])
    temp.replace(OUT / "legacy-review.sqlite")
    stats = {
        "legacy_people": len(tree.people),
        "source_placeholder_rows": len(tree.rows("individuals")) - len(tree.people),
        "model_decisions": dict(Counter(a["choice"] for a in answers.values())),
        "likely_duplicate_pairs": len(accepted),
        "proposed_groups": len(duplicate_results["groups"]),
        "overlapping_pair_proposals": len(duplicate_results["overlapping_pair_proposals"]),
        "likely_distinct_pairs": len(outlook),
        "family_people": len(kin),
        "spouses_of_family": len(spouses),
        "non_relative_bucket": len(other),
        "familysearch_queue": len(queue),
        "queue_first": queue[0] if queue else None,
    }
    dump(OUT / "summary.json", stats)
    print(json.dumps(stats, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--endpoint", default=ENDPOINT)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--mode", choices=("all", "candidates", "export"), default="all")
    args = parser.parse_args()
    if not args.endpoint.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        parser.error("--endpoint must be local")
    with args.source.open("rb") as handle:
        source_hash = hashlib.file_digest(handle, "sha256").hexdigest()
    tree = Tree(args.source)
    result = classify(tree, args.endpoint, source_hash, args.workers, args.mode)
    if result is not None:
        export(tree, *result, source_hash)


if __name__ == "__main__":
    main()
