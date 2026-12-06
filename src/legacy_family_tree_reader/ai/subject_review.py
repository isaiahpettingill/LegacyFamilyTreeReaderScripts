"""Attribute note passages to their subjects using GLiNER candidates and regular Liquid d1."""
import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.error import URLError
from urllib.request import Request
from .runtime import LOCAL

from rapidfuzz import fuzz

from .network_review import names_index
from .review import OUT, Tree, date, normalize

DIR = OUT / "genealogy"
DB = DIR / "transformed-tree.sqlite"
from .settings import MODEL, ENDPOINT
CLAIM = re.compile(r"\b(?:born|died|was|were|had|lived|moved|served|worked|married|resided|attended|immigrat\w+|baptiz\w+|christen\w+|buried|boarder|lodger|daughter|father|mother|sister|brother|obituary|diagnos\w+)\b", re.I)
KIN = re.compile(r"\b(?:father|mother|wife|husband|son|daughter|brother|sister|spouse|parents?)\b", re.I)
ROLE_SUBJECT = re.compile(r"\b(?:his|her) (father|mother|wife|husband|son|daughter|brother|sister) (?:was|died|had|married|lived|served|worked|moved|attended|immigrated|resided)\b",re.I)
TRANSCRIPT_NAME = re.compile(r"^\s*Name:[ \t]*([^\n]+)",re.I|re.M)
CEREMONY_NAME = re.compile(
    r"\b(?:christen(?:ing|ed)|baptis(?:m|ed)|baptiz(?:ing|ed)) of ([^\[\](),;:\n]{4,75})(?:\[([^\]\n]{4,75})\])?",re.I)
VITAL = {"birth", "death", "christening", "burial", "immigration", "military", "medical diagnosis", "hospitalization", "medical treatment"}
VIEWS = """
DROP VIEW IF EXISTS private_group_events_with_subject_review;
DROP VIEW IF EXISTS genealogy_note_subject_review;
CREATE VIEW genealogy_note_subject_review AS
 SELECT s.*, d.field, d.owner_person_id, d.legacy_owner_id AS owner_legacy_id, owner.name AS owner_name,
        CASE WHEN i.person_id IS NULL AND json_extract(i.evidence_json,'$.method')='explicit_subject' THEN NULL
             ELSE COALESCE(i.person_id,s.subject_person_id) END AS resolved_person_id,
        CASE WHEN i.person_id=d.owner_person_id AND json_extract(i.evidence_json,'$.method')='explicit_subject'
             THEN 'profile_owner_supported'
             WHEN i.person_id=d.owner_person_id THEN 'profile_owner_alias_supported'
             WHEN i.person_id IS NOT NULL THEN 'different_profile_proposed'
             WHEN json_extract(i.evidence_json,'$.method')='explicit_subject' THEN 'conflicting_subject_review'
             ELSE s.subject_status END AS resolved_subject_status,
        i.probability AS identity_probability,
        owner.person_privacy_label AS owner_privacy_label, d.document_privacy_label,
        subject.name AS identified_person,
        COALESCE(subject.person_privacy_label,'private_subject_unresolved') AS identified_person_privacy,
        COALESCE(subject.medical_export_status,'private_unidentified_subject') AS identified_person_medical_privacy,
        CASE WHEN i.person_id IS NOT NULL THEN subject.name
             ELSE COALESCE(s.identified_name,subject.name) END AS identified_label,
        substr(d.text,s.start_offset+1,s.end_offset-s.start_offset) AS original_passage
 FROM genealogy_note_subject s JOIN private_group_documents d USING(document_id)
 LEFT JOIN private_group_people owner ON owner.person_id=d.owner_person_id
 LEFT JOIN genealogy_note_subject_identity i USING(passage_id)
 LEFT JOIN private_group_people subject ON subject.person_id=CASE
     WHEN i.person_id IS NULL AND json_extract(i.evidence_json,'$.method')='explicit_subject' THEN NULL
     ELSE COALESCE(i.person_id,s.subject_person_id) END;
CREATE VIEW private_group_events_with_subject_review AS
 SELECT e.*, s.resolved_subject_status AS subject_status, s.resolved_person_id AS proposed_subject_id,
        s.identified_label AS proposed_subject_name, s.identified_person_privacy AS proposed_subject_privacy,
        CASE WHEN e.medical=1 THEN s.identified_person_medical_privacy END AS proposed_subject_medical_privacy,
        s.model_probability AS subject_model_probability, s.identity_probability
 FROM private_group_events e LEFT JOIN genealogy_note_event_subject link USING(event_id)
 LEFT JOIN genealogy_note_subject_review s USING(passage_id);
"""


def explicit_profiles(passage,kind,index,tree):
    clean=passage.replace("«tab»","     ")
    labels=[]
    if kind=="christening":
        match=CEREMONY_NAME.search(clean)
        if match:
            labels.extend(v.strip() for v in reversed(match.groups()) if v)
    # A transcribed record's Name and Event Type key-value fields identify its subject.
    if re.search(r"Event Type:\s*(?:birth|birth registration|death|death registration|burial|marriage|baptism|christening|immigration)\b",clean,re.I):
        match=TRANSCRIPT_NAME.search(clean)
        if match:
            labels.append(re.split(r"\s{2,}|Event Type:",match.group(1),maxsplit=1,flags=re.I)[0].strip())
    result={}
    for label in labels:
        ids=index.get(normalize(label),())
        year=re.search(r"\b(?:1[5-9]|20)\d{2}\b",clean)
        if len(ids)>1 and year and kind=="christening":
            recorded=int(year.group())
            ids={p for p in ids if (born:=date(tree.people[p]["birth_sort_date"]))
                 and 0<=recorded-int(born[:4])<=15}
        if len(ids)==1:
            result[next(iter(ids))]=label
    return result


def candidates(db, tree):
    mapped = dict(db.execute("select legacy_individual_id,proposed_person_id from review_person_map"))
    versions = defaultdict(list)
    for p, canonical in mapped.items():
        versions[canonical].append(p)
    index = names_index(tree, mapped)
    surname_index = defaultdict(list)
    for label, ids in index.items():
        if " " in label:
            surname_index[label.split()[-1]].append((label, ids))
    docs = db.execute("""select document_id,owner_person_id,text from genealogy_document
        where source='individuals' and owner_person_id is not null""").fetchall()
    mentions = defaultdict(list)
    for d,a,b,text in db.execute("""select e.document_id,start_offset,end_offset,value from genealogy_entity e
        join genealogy_document d using(document_id) where d.source='individuals' and e.label='person'
        and e.confidence >= .70 order by e.document_id,e.start_offset"""):
        clean = normalize(text)
        if len(clean.split()) >= 2 and len(clean) >= 6:
            mentions[d].append((a,b,text))
    events = defaultdict(list)
    for d,e,a,b,kind,old,when in db.execute("""select document_id,event_id,start_offset,end_offset,event_type,person_id,event_date
        from genealogy_life_event where source_table='individuals' and document_id is not null"""):
        events[d].append((a,b,kind,e,old,when))

    def profile(p):
        r = tree.people[p]
        dates = ", ".join(f"{kind} {when}" for kind in ("birth","death") if (when := date(r[f"{kind}_sort_date"])))
        return f"{tree.name(p)}" + (f" ({dates})" if dates else "")

    for doc, owner, text in docs:
        working = text.replace("«tab»","     ")
        all_mentions = mentions[doc]
        relatives = defaultdict(set)
        for original in versions[owner]:
            for role, ids in tree.relationships(original).items():
                for i in ids:
                    if mapped[i] != owner:
                        relatives[mapped[i]].add(role)
        units = list(events[doc])
        used = [(a,b) for a,b,*_ in units]
        for m in re.finditer(r"[^\n]+?(?:[.!?](?=\s+[A-Z]|$)|$)",working,re.M):
            if not 20 <= m.end()-m.start() <= 440 or not CLAIM.search(m.group()):
                continue
            if any(a is not None and a < m.end() and b > m.start() for a,b in used):
                continue
            if ROLE_SUBJECT.search(m.group()) or any(
                m.start() <= a < m.end() and set(index.get(normalize(value),())) != {owner}
                for a,_,value in all_mentions
            ):
                units.append((m.start(),m.end(),"statement",None,None,None))
        packed = {}
        for a,b,kind,event_id,old,when in units:
            if a is None or b is None or b <= a:
                continue
            passage = working[a:b].strip()
            if not passage:
                continue
            ranked = {p:(135,100,True) for p in explicit_profiles(passage,kind,index,tree)}
            unmatched = {}
            near = [(start,end,value) for start,end,value in all_mentions if a-100 <= start < min(b+35,a+530)]
            for start,end,value in near:
                label = normalize(value)
                within = a <= start < b
                exact = set(index.get(label,()))
                options = {p: 100 if len(exact)==1 else 92 for p in exact}
                if not exact:
                    for spelling, ids in surname_index.get(label.split()[-1],()):
                        score = fuzz.ratio(label,spelling)
                        if score >= 89:
                            for p in ids:
                                options[p] = max(score,options.get(p,0))
                if not options and within:
                    unmatched[label] = value
                for p, score in options.items():
                    age_penalty = 0
                    if when and kind in VITAL and kind not in ("birth","christening","burial"):
                        r=tree.people[p]
                        born, died=(date(r[f"{k}_sort_date"]) for k in ("birth","death"))
                        if born and when[:4] < born[:4] or died and when[:4] > died[:4]:
                            age_penalty=22
                    rank = score+(12 if within else 0)+(5 if p in relatives else 0)-age_penalty
                    item = (rank,score,within)
                    if p not in ranked or item>ranked[p]:
                        ranked[p]=item
            role_words = {m.group().lower() for m in KIN.finditer(passage)}
            direct_roles = {"father":"parents","mother":"parents","parents":"parents","wife":"spouses",
                            "husband":"spouses","spouse":"spouses","daughter":"children","son":"children",
                            "brother":"siblings","sister":"siblings"}
            role_types = {direct_roles[k] for k in role_words}
            inferred = [p for p, roles in relatives.items() if roles & role_types]
            if len(inferred) <= 4 and re.search(r"\b(?:his|her|my|their)\b",passage,re.I):
                for p in inferred:
                    ranked.setdefault(p,(55,0,False))
            if old and old != owner:
                ranked.setdefault(old,(50,0,False))
            reference = ROLE_SUBJECT.search(passage)
            if reference and not unmatched and not any(p!=owner and r[0]>=65 for p,r in ranked.items()):
                role=reference.group(1).lower()
                gender=int(role in {"mother","wife","daughter","sister"})
                same_role=[p for p in inferred if direct_roles[role] in relatives[p] and tree.people[p]["gender"] == gender]
                if len(same_role)==1:
                    ranked[same_role[0]]=(66,0,False)
            if not unmatched and not any(p!=owner for p in ranked):
                continue
            if not any(rank>=65 for p,(rank,*_) in ranked.items() if p!=owner) and not unmatched and old in (None,owner):
                continue
            people = sorted((p for p in ranked if p!=owner),key=lambda p:(-ranked[p][0],p))[:4]
            options = [{"id":p,"name":tree.name(p),"display":profile(p),
                        "match_score":ranked.get(p,(0,0,False))[1],
                        "in_passage":ranked.get(p,(0,0,False))[2]} for p in [owner,*people]]
            unknown = sorted(unmatched.values())[:2]
            key = a,b,kind
            if key in packed:
                if event_id is not None:
                    packed[key]["events"].append(event_id)
                continue
            packed[key] = dict(document=doc,owner=owner,start=a,end=b,kind=kind,when=when,passage=passage[:520],
                context=" ".join(working[max(0,a-110):a].split())[-110:],
                people=options,unmatched=unknown,events=[event_id] if event_id is not None else [])
        if packed:
            yield list(packed.values())


def ask_batch(batch):
    blocks = ["Identify the subject of each target passage. Use preceding context only to resolve references. "
              "A witness, relative or person mentioned in passing need not be the subject. Select unclear if unsupported."]
    questions = {}
    for i, unit in enumerate(batch):
        key=f"P{i+1}"
        blocks.append(f"{key} earlier context: {unit['context']}\n{key} target: {' '.join(unit['passage'].split())}")
        opts = {f"person_{j+1}": entry["display"] for j,entry in enumerate(unit["people"])}
        opts.update({f"unlinked_{j+1}": name for j,name in enumerate(unit["unmatched"])})
        opts.update(multiple="Several people jointly described",unclear="Unclear, unnamed, or another person")
        prompt = (f"Who is the primary subject of the {unit['kind']} claim in passage {key}" +
                  (f" around {unit['when']}" if unit["when"] else "") + "?")
        questions[key] = {"type":"choice","instructions":prompt,"criteria":opts}
    answers=run_model("\n\n".join(blocks),questions)
    return [answers[key] for key in questions]


def run_model(state,questions):
    request=Request(ENDPOINT+"/v1/systemone",json.dumps({"state":state,"questions":questions}).encode(),
                    {"Content-Type":"application/json"})
    for attempt in range(3):
        try:
            with LOCAL.open(request,timeout=45) as response:
                result=json.load(response)
            break
        except (TimeoutError, URLError):
            if attempt==2:
                raise
    if result["model"]!=MODEL:
        raise RuntimeError(f"Expected {MODEL}, received {result['model']}")
    return result["answers"]


def classify(unit, answer):
    choice=answer["choice"]
    score=answer["probabilities"][choice]
    runner=max((v for k,v in answer["probabilities"].items() if k!=choice),default=0)
    if choice.startswith("person_"):
        p=unit["people"][int(choice.split("_")[1])-1]
        if score < .55 or score-runner < .15:
            return "ambiguous",None,None,score
        if p["id"]==unit["owner"]:
            return "profile_owner_supported",p["id"],p["name"],score
        if p["match_score"] >= 89 and p["in_passage"] and (p["match_score"]==100 or score>=.72):
            return "different_profile_proposed",p["id"],p["name"],score
        return "possible_different_profile",p["id"],p["name"],score
    if choice.startswith("unlinked_") and score>=.55 and score-runner>=.15:
        name=unit["unmatched"][int(choice.split("_")[1])-1]
        return "named_person_unlinked",None,name,score
    return ("multiple_people" if choice=="multiple" and score>=.55 else "unresolved"),None,None,score


def resolve_explicit_subjects(db,tree):
    """Recheck clear named record roles against a stored competing attribution."""
    index=names_index(tree,dict(db.execute("select legacy_individual_id,proposed_person_id from review_person_map")))
    pending=[]
    for passage,owner,old,kind,source in db.execute("""SELECT passage_id,owner_person_id,subject_person_id,claim_type,original_passage
        FROM genealogy_note_subject_review WHERE claim_type IN ('christening','birth','death','burial','marriage','immigration')
        AND passage_id NOT IN (SELECT passage_id FROM genealogy_note_subject_identity)"""):
        exact=explicit_profiles(source,kind,index,tree)
        if len(exact)!=1:
            continue
        p,label=next(iter(exact.items()))
        if p==old:
            continue
        people=[{"id":p,"name":tree.name(p),"display":f"{tree.name(p)} (named in the event as {label})"}]
        people.extend({"id":q,"name":tree.name(q),"display":tree.name(q)} for q in dict.fromkeys([owner,old]) if q and q!=p)
        pending.append(dict(passage_id=passage,target=p,kind=kind,when=None,context="",passage=source[:500],
                            people=people,unmatched=[]))
    print(f"{len(pending)} explicit record-subject rechecks",flush=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        batches=[pending[i:i+5] for i in range(0,len(pending),5)]
        for batch,answers in zip(batches,pool.map(ask_batch,batches)):
            for unit,answer in zip(batch,answers):
                score=answer["probabilities"]["person_1"]
                runners=[v for k,v in answer["probabilities"].items() if k!="person_1"]
                selected = unit["target"] if (answer["choice"]=="person_1" and score>=.50
                                                   and score-max(runners)>=.12) else None
                with db:
                    db.execute("INSERT INTO genealogy_note_subject_identity VALUES(?,?,?,?,?)",(
                        unit["passage_id"],selected,score,json.dumps(
                            {"method":"explicit_subject","people":unit["people"]},ensure_ascii=False),json.dumps(answer)))


def resolve_aliases(db):
    """Review likely married names or aliases with an independently matching vital date."""
    by_date=defaultdict(list)
    for kind,when,p,name in db.execute("""SELECT DISTINCT e.event_type,e.event_date,e.person_id,p.name
        FROM genealogy_life_event e JOIN genealogy_person p USING(person_id)
        WHERE e.event_type IN ('birth','death') AND e.inference_status='structured_legacy'
             AND length(e.event_date)=10 AND p.name<>''"""):
        by_date[kind,when].append((p,name))
    pending=[]
    for passage,kind,when,label,owner,text in db.execute("""SELECT DISTINCT s.passage_id,e.event_type,e.event_date,
          s.identified_label,s.owner_person_id,s.original_passage
        FROM genealogy_note_subject_review s JOIN genealogy_note_event_subject l USING(passage_id)
        JOIN genealogy_life_event e USING(event_id)
        WHERE s.subject_status IN ('named_person_unlinked','possible_different_profile','different_profile_proposed')
          AND e.event_type IN ('birth','death') AND length(e.event_date)=10
          AND s.passage_id NOT IN (SELECT passage_id FROM genealogy_note_subject_identity)"""):
        tokens=set(normalize(label).split())
        if not tokens:
            continue
        matches=[(p,name) for p,name in by_date[kind,when]
                 if len(tokens & set(normalize(name).split()))>=2
                 or (p==owner and tokens & {w for w in normalize(name).split()[:1] if len(w)>=4})]
        if not matches or len(matches)>4:
            continue
        # The dated claim itself has to identify the named subject.
        pending.append(dict(passage_id=passage, owner=owner, kind=kind, when=when, context="",
                       passage=f"Transcribed name: {label}. Quotation: {text[:420]}",
                       people=[dict(id=p,name=name,display=f"{name} (same recorded {kind} date {when})") for p,name in matches],
                       unmatched=[label]))
    unique={unit["passage_id"]:unit for unit in pending}
    pending=list(unique.values())
    print(f"{len(pending)} date-supported alias or identity checks",flush=True)
    def compare(unit):
        blocks=[]
        questions={}
        for j,p in enumerate(unit["people"],1):
            key=f"candidate_{j}"
            overlap = sorted(set(normalize(p["name"]).split()) & set(normalize(unit["unmatched"][0]).split()))
            blocks.append(f"{key}: Legacy profile {p['display']}. Name words in common: {', '.join(overlap)}.")
            questions[key] = {
                "type":"choice",
                "instructions":f"Does {key} likely refer to the same person as the name in the quotation? "
                               "A married surname or omitted given name can differ.",
                "criteria":{"same_person":"Probably the same person; shared names and dates corroborate the link.",
                            "different_people":"Probably different people, such as relatives or namesakes.",
                            "unclear":"There is too little evidence to link either way."},
            }
        answers=run_model(unit["passage"]+"\n"+"\n".join(blocks),questions)
        ranked=sorted(((ans["probabilities"]["same_person"], unit["people"][j]["id"], ans)
                       for j,ans in enumerate(answers[key] for key in questions)),reverse=True,key=lambda x:x[0])
        score,p,answer=ranked[0]
        runner=max((v for k,v in answer["probabilities"].items() if k!="same_person"),default=0)
        selected=p if answer["choice"]=="same_person" and score>=.70 and score-runner>=.20 and (
            len(ranked)==1 or score-ranked[1][0]>=.20) else None
        return selected,score,answers

    with ThreadPoolExecutor(max_workers=2) as pool:
        for unit,(selected,score,answers) in zip(pending,pool.map(compare,pending)):
            with db:
                db.execute("INSERT INTO genealogy_note_subject_identity VALUES(?,?,?,?,?)",
                    (unit["passage_id"],selected,score,json.dumps({k:v for k,v in unit.items() if k!="passage"},
                    ensure_ascii=False),json.dumps(answers)))


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare",action="store_true")
    args=parser.parse_args()
    with sqlite3.connect(DB) as db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS genealogy_note_subject(passage_id TEXT PRIMARY KEY, document_id INTEGER,
            start_offset INTEGER,end_offset INTEGER,claim_type TEXT,model TEXT,subject_status TEXT,
            subject_person_id INTEGER,identified_name TEXT,model_probability REAL,candidates_json TEXT,response_json TEXT);
          CREATE TABLE IF NOT EXISTS genealogy_note_event_subject(event_id INTEGER PRIMARY KEY,passage_id TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS genealogy_note_subject_identity(passage_id TEXT PRIMARY KEY, person_id INTEGER,
            probability REAL, evidence_json TEXT,response_json TEXT);
        """+VIEWS)
        tree=Tree(DB)
        pending=[]
        done=set(db.execute("""select document_id,start_offset,end_offset,claim_type
                                from genealogy_note_subject where model=?""",(MODEL,)))
        for document_units in candidates(db,tree):
            for unit in document_units:
                signature=json.dumps([MODEL,"subject-v1",unit],sort_keys=True)
                unit["id"]=hashlib.sha256(signature.encode()).hexdigest()
                if (unit["document"],unit["start"],unit["end"],unit["kind"]) not in done:
                    pending.append(unit)
        batches=[pending[i:i+5] for i in range(0,len(pending),5)]
        print(f"{sum(map(len,batches))} pending passages in {len(batches)} model requests",flush=True)
        if args.prepare:
            return
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures={pool.submit(ask_batch,batch):batch for batch in batches}
            for i,future in enumerate(as_completed(futures),1):
                batch,answers=futures[future],future.result()
                with db:
                    for unit, answer in zip(batch,answers):
                        status,person,name,probability=classify(unit,answer)
                        db.execute("insert into genealogy_note_subject values(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (unit["id"],unit["document"],unit["start"],unit["end"],unit["kind"],MODEL,status,
                             person,name,probability,json.dumps({"people":unit["people"],"unmatched":unit["unmatched"]},ensure_ascii=False),json.dumps(answer)))
                        db.executemany("insert or replace into genealogy_note_event_subject values(?,?)",
                            [(event,unit["id"]) for event in unit["events"]])
                if i % 50 == 0 or i == len(batches):
                    print(f"{i}/{len(batches)} model requests complete",flush=True)
        resolve_explicit_subjects(db,tree)
        resolve_aliases(db)
        query=db.execute("""select document_id,field,start_offset,end_offset,owner_person_id,owner_legacy_id,owner_name,claim_type,
                  resolved_subject_status AS subject_status,resolved_person_id AS subject_person_id,
                  identified_label,identified_person,owner_privacy_label,identified_person_privacy,
                  document_privacy_label,model_probability,identity_probability,original_passage
           from genealogy_note_subject_review
           where resolved_subject_status in ('different_profile_proposed','possible_different_profile','named_person_unlinked',
                                             'profile_owner_alias_supported','conflicting_subject_review')
           order by resolved_subject_status,model_probability desc,document_id,start_offset""")
        target=DIR/"note-subject-review.csv"
        temp=target.with_suffix(".tmp")
        with temp.open("w",newline="",encoding="utf-8-sig") as output:
            writer=csv.writer(output)
            writer.writerow([x[0] for x in query.description])
            writer.writerows(["'"+v if isinstance(v,str) and v.startswith(("=","+","-","@","\t","\r")) else v
                              for v in row] for row in query)
        temp.replace(target)
        print(db.execute("select resolved_subject_status,count(*) from genealogy_note_subject_review group by 1").fetchall(),flush=True)


if __name__=="__main__":
    main()
