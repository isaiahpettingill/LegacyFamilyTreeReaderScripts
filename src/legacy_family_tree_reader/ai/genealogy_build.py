"""Build the private, searchable genealogy database and its FamilySearch review views."""
import argparse
import calendar
import collections
import csv
import datetime as dt
import json
import re
import sqlite3
from rapidfuzz import fuzz

from .genealogy_text import CACHE, DIR
from . import private_group_review
from .gliner_local import MEDICAL, MODEL
from .network_review import BASE, DEST, confirmed_parent_links, names_index
from .review import Tree, date, normalize

from .settings import AS_OF
MEDICAL_FIELDS = {"medical", "death_cause"}
MEDICAL_TERMS = re.compile(
    r"\b(?:cause of death|died (?:of|from)|terminal(?:ly)?|diagnos\w+|autopsy|medical (?:history|record|condition)|"
    r"mental (?:health|illness)|hospital(?:ized|ised|ization|isation)?|infirmary|asylum|dementia|alzheimer\w*|"
    r"cancer|tumou?r|malignan\w+|diabet\w+|stroke|heart (?:attack|failure|disease)|cardiac arrest|"
    r"tuberculosis|consumption|pneumonia|influenza|covid(?:-19)?|smallpox|cholera|typhoid|measles|"
    r"diphtheria|scarlet fever|polio|epilep\w+|multiple sclerosis|parkinson\w*|schizophren\w+|"
    r"crippl\w+|disabilit\w+|amputat\w+|paraly\w+|suicid\w+|overdose|miscarriage|stillbirth|"
    r"chemotherapy|radiotherapy|vaccin\w+|surgery|operation for|insulin|medication|prescription|"
    r"genetic (?:condition|diagnosis|disease|disorder)|(?:kidney|liver|renal|respiratory) failure|"
    r"sepsis|infection|degeneration|fractur\w+|blood pressure|anemia|anaemia|immunodeficien\w+)\b", re.I)
MONTHS = ("January February March April May June July August September October November December").split()
MONTH_RX = "|".join(m if len(m) <= 3 else f"{m[:3]}(?:{m[3:]})?" for m in MONTHS)
YEAR_RX = r"(?:1[0-9]{3}|20[0-9]{2})"
DATE_RX = re.compile(rf"(?<!\d)(?:\d{{1,2}}[ /.-](?:{MONTH_RX})\.?[ ,./-]+{YEAR_RX}|"
                     rf"(?:{MONTH_RX})\.?[ ]+\d{{1,2}}(?:st|nd|rd|th)?[,]? +{YEAR_RX}|"
                     rf"{YEAR_RX}-\d{{2}}-\d{{2}}|(?:{MONTH_RX})\.?[ ,]+{YEAR_RX}|{YEAR_RX})(?!\d)", re.I)
KEY_VALUE = re.compile(
    r"^[ \t]*(Name|Event Type|Event Date|Event Place)[ \t]*:[ \t]*([^\n]*)",re.I|re.M)
EXPLICIT_TYPE = {kind:kind for kind in (
    "birth","death","marriage","divorce","burial","census","immigration","naturalization","residence","probate",
)}
EXPLICIT_TYPE.update({"birth registration":"birth","death registration":"death","baptism":"christening",
                      "christening":"christening","enlistment":"military","military service":"military",
                      "marriage registration":"marriage","passenger arrival":"immigration"})
MEDICAL_SUBJECT_VERB = re.compile(
    r"^\s*(?:was diagnosed with|died of|died from|suffered from|had|underwent|was treated for|received|took)\b", re.I)
EVENT_CUES = {
    "birth": r"\b(?:was born|born(?: on| in| at)?|birth (?:date|record)|date of birth)\b",
    "christening": r"\b(?:christen\w+|baptiz\w+|baptis\w+)\b",
    "death": r"\b(?:died|passed away|death date|death record|date of death|deceased on)\b",
    "burial": r"\b(?:buried|interred|funeral|burial)\b",
    "marriage": r"\b(?:married|wedding|marriage license|marriage date)\b",
    "divorce": r"\b(?:divorced|dissolution of marriage)\b",
    "immigration": r"\b(?:immigrat\w+|emigrat\w+|passenger arrival|arrived (?:in|at))\b",
    "naturalization": r"\b(?:naturali[sz]\w+|admitted to citizenship)\b",
    "census": r"\b(?:census|enumerated)\b",
    "residence": r"\b(?:resided|residence|lived (?:in|at|with)|moved to)\b",
    "education": r"\b(?:attended school|graduated|enrolled)\b",
    "military": r"\b(?:enlisted|military service|draft registration|discharged from|served in (?:the )?(?:army|navy|marines))\b",
    "employment": r"\b(?:employed|worked (?:at|for|as)|occupation|hired|retired)\b",
    "probate": r"\b(?:probated|probate (?:date|court)|estate of|will dated)\b",
    "obituary": r"\bobituar(?:y|ies)\b",
    "medical diagnosis": r"\b(?:diagnosed with|suffered from)\b",
    "hospitalization": r"\b(?:hospitali[sz]ed|admitted to (?:the )?hospital|hospital stay)\b",
    "medical treatment": r"\b(?:was treated for|underwent surgery|received chemotherapy)\b",
}
EVENT_CUES = {event: re.compile(pattern,re.I) for event,pattern in EVENT_CUES.items()}
STRUCTURED_KINDS = ("birth", "christening", "death", "burial")
MEDICAL_EVENT_TYPES = {"medical diagnosis","hospitalization","medical treatment"}
OWNER_FIELDS = {"birth_note":"birth", "death_note":"death", "burial_note":"burial", "christening_note":"christening"}
SCHEMA = """
CREATE TABLE genealogy_metadata(key TEXT PRIMARY KEY,value TEXT);
CREATE TABLE genealogy_person(person_id INTEGER PRIMARY KEY, name TEXT, scope TEXT, recorded_birth TEXT,
 recorded_death TEXT, death_latest_possible TEXT, death_status TEXT, medical_export_status TEXT);
CREATE TABLE genealogy_document(document_id INTEGER PRIMARY KEY, source_kind TEXT, source TEXT, locator TEXT,
 field TEXT, owner_person_id INTEGER, legacy_owner_id INTEGER, text TEXT, medical_signal INTEGER DEFAULT 0);
CREATE TABLE genealogy_document_file(path TEXT PRIMARY KEY, status TEXT, sha256 TEXT, characters INTEGER);
CREATE TABLE genealogy_entity(entity_id INTEGER PRIMARY KEY, document_id INTEGER, start_offset INTEGER,end_offset INTEGER,
 label TEXT,value TEXT,person_id INTEGER,confidence REAL,medical INTEGER,method TEXT,
 UNIQUE(document_id,start_offset,end_offset,label));
CREATE TABLE genealogy_life_event(event_id INTEGER PRIMARY KEY, person_id INTEGER, event_type TEXT, event_date TEXT,
 event_place TEXT, document_id INTEGER, start_offset INTEGER, end_offset INTEGER, source_table TEXT,
 source_record_id TEXT, evidence TEXT, inference_status TEXT, medical INTEGER);
CREATE TABLE genealogy_relationship(relationship_id INTEGER PRIMARY KEY, from_person_id INTEGER, to_person_id INTEGER,
 from_name TEXT, to_name TEXT, kind TEXT, source TEXT, source_record_id TEXT, evidence TEXT, status TEXT);
CREATE TABLE genealogy_family_component(component_id INTEGER, person_id INTEGER PRIMARY KEY);
CREATE TABLE genealogy_family_household(marriage_id INTEGER PRIMARY KEY, members_json TEXT);
CREATE TABLE genealogy_tree_bridge(bridge_id INTEGER PRIMARY KEY, component_id INTEGER, outside_id INTEGER,
 tree_id INTEGER, relationship TEXT, marriage_id INTEGER, child_link_id INTEGER);
CREATE TABLE genealogy_identity_proposal(proposal_id INTEGER PRIMARY KEY, outside_legacy_id INTEGER,
 tree_legacy_id INTEGER, proposed_person_id INTEGER, status TEXT, provenance_json TEXT);
CREATE TABLE obituary_hint(hint_id INTEGER PRIMARY KEY, person_id INTEGER UNIQUE, name TEXT, estimated_minimum_age INTEGER,
 basis TEXT, source_record_ids TEXT, instruction TEXT, priority INTEGER, status TEXT DEFAULT 'needs_research');
CREATE INDEX event_person_type ON genealogy_life_event(person_id,event_type,event_date);
CREATE INDEX entity_label ON genealogy_entity(label,value);
CREATE INDEX entity_person ON genealogy_entity(person_id,label);
CREATE INDEX relationship_person ON genealogy_relationship(from_person_id,to_person_id);
CREATE INDEX family_component_members ON genealogy_family_component(component_id);
CREATE INDEX bridge_tree_person ON genealogy_tree_bridge(tree_id,outside_id);
CREATE VIEW genealogy_field_review AS
 SELECT e.entity_id,e.label,e.value,e.person_id AS named_person_id,
        d.owner_person_id AS document_owner_id,e.confidence,e.medical,d.source,d.locator,d.field,
        e.start_offset,e.end_offset
 FROM genealogy_entity e JOIN genealogy_document d USING(document_id);
CREATE VIRTUAL TABLE genealogy_person_search USING fts5(person_id UNINDEXED, name, aliases);
CREATE VIRTUAL TABLE genealogy_text_search USING fts5(text, content='genealogy_document', content_rowid='document_id');
CREATE VIRTUAL TABLE genealogy_entity_search USING fts5(value, label, content='genealogy_entity', content_rowid='entity_id');
CREATE VIRTUAL TABLE genealogy_event_search USING fts5(event_type, event_place, evidence, content='genealogy_life_event', content_rowid='event_id');
CREATE VIEW genealogy_medical_review AS
 SELECT e.*,p.name,
  CASE WHEN p.medical_export_status='historical_medical_review' THEN 'historical_medical_review'
       WHEN p.person_id IS NULL THEN 'private_unidentified_subject'
       ELSE p.medical_export_status END AS sharing_status
 FROM genealogy_entity e LEFT JOIN genealogy_person p USING(person_id) WHERE e.medical=1;
CREATE VIEW genealogy_event_review AS
 SELECT e.*,p.name,CASE
   WHEN p.person_id IS NULL THEN 'hold_unresolved_subject'
   WHEN p.death_status <> 'legacy_recorded_death' THEN 'hold_death_unverified'
   WHEN e.medical=1 AND p.medical_export_status <> 'historical_medical_review' THEN p.medical_export_status
   WHEN p.scope = 'no_documented_family_link' THEN 'hold_outside_main_tree'
   WHEN e.inference_status <> 'structured_legacy' THEN 'hold_source_and_attribution_review'
   ELSE 'candidate_for_familysearch_review' END AS sharing_status
 FROM genealogy_life_event e LEFT JOIN genealogy_person p USING(person_id);
CREATE VIEW familysearch_review_events AS
 WITH eligible AS (
   SELECT e.event_id,e.person_id,p.name,q.position AS prior_queue_position,e.event_type,e.event_date,e.event_place,
          e.source_table,e.source_record_id,
          ROW_NUMBER() OVER (PARTITION BY e.person_id,e.event_type,e.event_date,COALESCE(e.event_place,'')
                             ORDER BY e.event_id) AS copy_number
   FROM genealogy_event_review e JOIN genealogy_person p ON p.person_id=e.person_id
   LEFT JOIN review_queue q ON q.proposed_person_id=e.person_id
   WHERE e.sharing_status='candidate_for_familysearch_review' AND e.medical=0
   AND e.event_date IS NOT NULL AND e.event_type IN ('birth','christening','death','burial','marriage','divorce')
 )
 SELECT event_id,person_id,name,prior_queue_position,event_type,event_date,event_place,source_table,source_record_id
 FROM eligible WHERE copy_number=1;
CREATE VIEW historical_medical_review_only AS
 SELECT entity_id,person_id,label,value,document_id,start_offset,end_offset FROM genealogy_medical_review
 WHERE sharing_status='historical_medical_review' AND method='explicit_medical_field';
"""


def latest(when):
    vals = list(map(int,when.split("-")))
    year = vals[0]
    month = vals[1] if len(vals) >= 2 else 12
    day = vals[2] if len(vals) == 3 else calendar.monthrange(year,month)[1]
    try:
        return dt.date(year,month,day)
    except ValueError:
        return None


def years_prior(years):
    return AS_OF.replace(year=AS_OF.year-years)


def clean_date(value):
    value = value.strip(" .,;:")
    if len(value)==4 and value.isdigit():
        return value if 1000 <= int(value) <= AS_OF.year else None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
        try:
            result = dt.date.fromisoformat(value)
            return value if result <= AS_OF else None
        except ValueError:
            return None
    month = re.search(rf"\b(?:{MONTH_RX})\b",value,re.I)
    year = re.search(YEAR_RX,value)
    if not month or not year:
        return None
    mon = next(i for i,m in enumerate(MONTHS,1) if m[:3].lower() == month.group()[:3].lower())
    day = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b",value,re.I)
    if day:
        try:
            d = dt.date(int(year.group()),mon,int(day.group(1)))
            return d.isoformat() if d <= AS_OF else None
        except ValueError:
            return None
    return f"{year.group()}-{mon:02d}" if int(year.group()) <= AS_OF.year else None


def compact(s):
    return " ".join(s.split())


def add_core(db, tree, mapped, people):
    events = []
    hint = {}
    def structured(p, kind, when, place, table, pk, medical=0):
        if when or place:
            events.append((p,kind,when,place,None,None,None,table,str(pk),None,"structured_legacy",medical))

    for canonical, originals in sorted(people.items()):
        births = sorted({v for p in originals if (v:=date(tree.people[p]["birth_sort_date"]))})
        deaths = sorted({v for p in originals if (v:=date(tree.people[p]["death_sort_date"]))})
        deadline = max(filter(None,map(latest,deaths)),default=None)
        plausible_death = deadline is not None and deadline <= AS_OF and not (
            births and max(filter(None,map(latest,births)),default=dt.date.min) > deadline and
            int(births[-1][:4]) > deadline.year
        )
        death_status = "legacy_recorded_death" if plausible_death else "death_not_established"
        qualified_conflict = any(
            date(tree.people[p]["death_sort_date"]) and not str(tree.people[p]["death_date"]).startswith("00")
            for p in originals
        )
        medical_status = ("historical_medical_review" if deadline and plausible_death and
                          not qualified_conflict and deadline <= years_prior(50)
                          else "private_medical_date_qualifier_review" if plausible_death and qualified_conflict
                          else "private_medical_under_50_years" if plausible_death else "private_medical_death_unverified")
        row = tree.people[canonical]
        db.execute("insert into genealogy_person values(?,?,?,?,?,?,?,?)",
                   (canonical,tree.name(canonical),row["review_scope"],births[0] if births else None,
                    deaths[-1] if deaths else None,deadline.isoformat() if deadline else None,death_status,medical_status))
        labels=set()
        for original in originals:
            for named in [tree.people[original],*tree.aliases[original]]:
                label=" ".join(filter(None,(named["given_name"],named["surname"])))
                if label and label!=tree.name(canonical):
                    labels.add(label)
        db.execute("insert into genealogy_person_search values(?,?,?)",(canonical,tree.name(canonical),"\n".join(sorted(labels))))
        for p in originals:
            pp = tree.people[p]
            for kind in STRUCTURED_KINDS:
                place = tree.locations.get(pp[f"{kind}_location_id"])
                structured(canonical,kind,date(pp[f"{kind}_sort_date"]),place,"individuals",p,
                           int(bool(place and MEDICAL_TERMS.search(place))))
        if death_status != "legacy_recorded_death":
            earlies = [d for p in originals for k in ("birth","christening") if (d:=date(tree.people[p][f"{k}_sort_date"]))]
            youngest = max(filter(None,map(latest,earlies)),default=None)
            age = ((AS_OF.year-youngest.year) - ((AS_OF.month,AS_OF.day)<(youngest.month,youngest.day))) if youngest else None
            burial = any(date(tree.people[p]["burial_sort_date"]) for p in originals)
            death_text = any(re.search(r"\b(?:died|deceased|stillborn)\b",str(tree.people[p]["death_date"] or ""),re.I)
                             or tree.people[p]["death_cause"] for p in originals)
            if death_text or burial or (age is not None and age >= 100 and youngest.year >= 1800):
                bases=["Legacy burial date with no usable recorded death date"] if burial else []
                if death_text:
                    bases.append("Legacy death or cause-of-death text with no usable recorded death date")
                hint[canonical] = (age,bases)
                if age is not None and age >= 100:
                    hint[canonical][1].append(f"at least {age} years from the most recent Legacy birth or christening estimate")
    for m, record in tree.marriages.items():
        location = tree.locations.get(record["marriage_location_id"])
        partners = tree.partners(record)
        for p in partners:
            structured(mapped[p],"marriage",date(record["marriage_sort_date"]),location,
                "marriages",m,int(bool(location and MEDICAL_TERMS.search(location))))
    event_types={r["event_type_id"]:r["event_type"] for r in tree.rows("event_types")}
    for row in tree.rows("events"):
        if row["record_type"]==0:
            p=mapped.get(row["owner_record_id"])
            if p:
                kind = normalize(event_types.get(row["event_type_id"])) or "legacy event"
                place = tree.locations.get(row["event_location_id"])
                structured(p,kind,date(row["event_sort_date"]),place,"events",row["event_id"],
                           int(bool(place and MEDICAL_TERMS.search(place))))
    insert_events(db,events)
    return hint


def insert_events(db,events):
    db.executemany("""insert into genealogy_life_event(person_id,event_type,event_date,event_place,document_id,
        start_offset,end_offset,source_table,source_record_id,evidence,inference_status,medical)
        values(?,?,?,?,?,?,?,?,?,?,?,?)""",events)


def store_relationships(db,tree,mapped):
    items=[]
    for child,parent,kind,mid,cid in confirmed_parent_links(tree):
        if mapped[child] != mapped[parent]:
            items.append((mapped[parent],mapped[child],tree.name(parent),tree.name(child),
                          f"legacy parent link type {kind}","children",str(cid),None,"structured_legacy"))
    for mid,row in tree.marriages.items():
        partners=sorted(tree.partners(row))
        if len(partners)==2 and mapped[partners[0]]!=mapped[partners[1]]:
            a,b=partners
            items.append((mapped[a],mapped[b],tree.name(a),tree.name(b),
                          "recorded couple or partnership","marriages",str(mid),None,"structured_legacy"))
    data=json.loads((DEST/"text-relationship-review.json").read_text())
    for r in data["household_roles"]:
        a=r["person_ids"][0] if len(r["person_ids"])==1 else None
        b=r["head_ids"][0] if len(r["head_ids"])==1 else None
        items.append((a,b,r["name_as_recorded"],r["household_head_as_recorded"],
                      r["role"],r["source"],r["locator"],r["quote"],"transcribed household role; identity review"))
    for r in json.loads((DEST/"checked-prose-links.json").read_text()):
        items.append((r["subject_id"],r["related_id"],r["subject"],r["related_person"],
                      r["relationship"],r["source"],None,r["text"],r["status"]))
    db.executemany("""insert into genealogy_relationship(from_person_id,to_person_id,from_name,to_name,kind,
        source,source_record_id,evidence,status) values(?,?,?,?,?,?,?,?,?)""",items)


def store_network(db):
    trees=json.loads((DEST/"small-family-trees.json").read_text())
    db.executemany("insert into genealogy_family_component values(?,?)", (
        (c["component_id"],p) for c in trees["components"] for p in c["people"]))
    db.executemany("insert into genealogy_family_household values(?,?)", (
        (h["legacy_marriage_id"],json.dumps(h,ensure_ascii=False)) for h in trees["households"]))
    with (DEST/"recorded-tree-bridges.csv").open(encoding="utf-8-sig",newline="") as handle:
        db.executemany("""insert into genealogy_tree_bridge(component_id,outside_id,tree_id,relationship,marriage_id,child_link_id)
            values(?,?,?,?,?,?)""",(
              (r["component_id"],r["outside_id"],r["tree_id"],r["relationship"],r["marriage_id"],r["child_link_id"] or None)
              for r in csv.DictReader(handle)))
    identities=json.loads((DEST/"identity-links.json").read_text())
    attachments={r["outside_legacy_id"]:r for r in json.loads((DEST/"new-attachment-proposals.json").read_text())}
    db.executemany("""insert into genealogy_identity_proposal(outside_legacy_id,tree_legacy_id,proposed_person_id,status,provenance_json)
        values(?,?,?,?,?)""", (
          (r["outside_legacy_id"],r["tree_legacy_id"],r["proposed_person_id"],r["status"],
           json.dumps(attachments.get(r["outside_legacy_id"],r),ensure_ascii=False)) for r in identities))


def extract_document(raw,model_entities,name_ids,owner_identity,deaths,hints):
    docid,source,loc,field,owner,text=raw
    text=text.replace("«tab»","     ")
    rows=[]
    bounds=set()
    private_field=field in MEDICAL_FIELDS
    if private_field:
        rows.append((docid,0,len(text),"medical history" if field=="medical" else "cause of death",
                     text,owner,1.0,1,"explicit_medical_field"))
    def person_for(label):
        ids=name_ids.get(normalize(label),())
        return next(iter(ids)) if len(ids)==1 else None
    for start,end,label,score in model_entities:
        value=text[start:end]
        if (start,end,label) in bounds:
            continue
        bounds.add((start,end,label))
        p=person_for(value) if label=="person" else None
        rows.append((docid,start,end,label,value,p,score,int(label in MEDICAL),"gliner"))
    for label,pattern in (
        ("email",r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b"),
        ("telephone",r"(?<!\d)(?:\+1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?!\d)"),
    ):
        for match in re.finditer(pattern,text,re.I):
            rows.append((docid,match.start(),match.end(),label,match.group(),None,1.0,0,"structured pattern"))
    for match in MEDICAL_TERMS.finditer(text):
        if (match.start(),match.end(),"medical term") not in bounds:
            rows.append((docid,match.start(),match.end(),"medical term",match.group(),None,1.0,1,"medical vocabulary"))
    named_rows=[r for r in rows if r[3]=="person" and r[5] is not None]
    for i,entity in enumerate(rows):
        if not entity[7] or entity[5] is not None:
            continue
        subjects={p[5] for p in named_rows if 0 <= entity[1]-p[2] <= 90
                  and MEDICAL_SUBJECT_VERB.search(text[p[2]:entity[1]])}
        if len(subjects)==1:
            rows[i]=(*entity[:5],next(iter(subjects)),*entity[6:])
    risk=bool(private_field or any(r[7] for r in rows))
    found = []
    fields=list(KEY_VALUE.finditer(text))
    for index, match in enumerate(fields):
        if match.group(1).casefold() != "event type":
            continue
        kind=EXPLICIT_TYPE.get(normalize(match.group(2)))
        if not kind:
            continue
        related={}
        for next_field in fields[index+1:index+5]:
            label=next_field.group(1).casefold()
            if label in ("name","event type") or next_field.start()-match.end()>420:
                break
            related.setdefault(label,next_field)
        if not related:
            continue
        name_match=fields[index-1] if index and fields[index-1].group(1).casefold()=="name" else None
        if name_match and match.start()-name_match.end()>150:
            name_match=None
        p=person_for(name_match.group(2)) if name_match else None
        when_match=related.get("event date")
        date_match=DATE_RX.search(when_match.group(2)) if when_match else None
        when=clean_date(date_match.group()) if date_match else None
        place_match=related.get("event place")
        place=place_match.group(2).strip(" ,") if place_match else None
        if not when and not place:
            continue
        begin=name_match.start() if name_match else match.start()
        end=max(r.end() for r in related.values())
        evidence=compact(text[begin:end])
        found.append((p,kind,when,place,docid,begin,end,source,loc,evidence,
                      "transcribed_event_named_subject" if p else "transcribed_event_unresolved_subject",
                      int(bool(private_field or MEDICAL_TERMS.search(evidence)))))
        if p is not None and p not in deaths and kind in ("death","burial") and when:
            hints[p].add(f"named {kind} entry in source document {docid}")
    for given in re.finditer(r"^Given Name:[ \t]*(.+)$",text,re.I|re.M):
        window=text[given.start():given.start()+530]
        attributes={}
        for line in window.splitlines():
            if not line.strip() or ":" not in line:
                break
            key,value=line.split(":",1)
            if len(key)<35:
                attributes[key.strip().lower()]=value.strip()
        if not all(key in attributes for key in ("surname","event date","arrival port")):
            continue
        recorded_name=f"{given.group(1).strip()} {attributes['surname']}"
        date_match=DATE_RX.search(attributes["event date"])
        when=clean_date(date_match.group()) if date_match else None
        if when is None:
            continue
        p=person_for(recorded_name)
        status="transcribed_event_named_subject" if p else "transcribed_event_unresolved_subject"
        owner_first,owner_last=owner_identity.get(owner,("",""))
        if (p is None and owner_first and
                normalize(attributes["surname"])==owner_last and
                fuzz.ratio(owner_first,normalize(given.group(1)))>=60):
            p=owner
            status="passenger_transcription_owner_name_variant"
        r=given.start()+len(window.rstrip())
        found.append((p,"immigration",when,attributes["arrival port"],docid,given.start(),r,
                      source,loc,compact(window),status,0))
    # Keep every text-based claim in source review. Offsets support replaying each fact in context.
    all_dates=list(DATE_RX.finditer(text))
    if not all_dates and not any(cue.search(text) for cue in EVENT_CUES.values()):
        return rows,found,risk
    people=[r for r in rows if r[3]=="person" and r[5] is not None]
    places=[r for r in rows if r[3]=="place"]
    known_events=set()
    for kind,pattern in EVENT_CUES.items():
        for verb in pattern.finditer(text):
            l=max(text.rfind("\n",max(0,verb.start()-155),verb.start()),
                  text.rfind(". ",max(0,verb.start()-155),verb.start()))
            l=max(l+1,verb.start()-110,0)
            right=[v for sep in ("\n",". ",";") if (v:=text.find(sep,verb.end(),verb.end()+180))!=-1]
            r=min([len(text),verb.end()+140,*right])
            dates=[m for m in all_dates if l <= m.start() < r and clean_date(m.group())]
            entities=[entity for entity in people if l <= entity[1] < r]
            chosen=None
            if entities:
                closest=min(entities,key=lambda e: (abs(e[2]-verb.start()),e[1]))
                # A surname or spouse mentioned after the verb does not establish the subject.
                if closest[2] <= verb.start()+2 and len({p[5] for p in entities if p[2] <= verb.start()+2})==1:
                    chosen=closest[5]
            attribution="named_subject_proposal" if chosen else "unresolved_subject"
            if chosen is None and (OWNER_FIELDS.get(field)==kind or (field=="death_cause" and kind=="death")):
                chosen=owner
                attribution="profile_field_context" if owner else attribution
            if any(e[6] is not None and e[5] <= verb.start() < e[6] and e[1] == kind for e in found):
                continue
            if not dates and kind not in {"obituary","probate","death","burial"}|MEDICAL_EVENT_TYPES:
                continue
            if not dates and chosen is None:
                continue
            selected=min(dates,key=lambda m:(abs(verb.end()-m.start()),m.start())) if dates else None
            when=clean_date(selected.group()) if selected else None
            location=min((e for e in places if l<=e[1]<r),key=lambda e:abs(e[1]-verb.end()),default=None)
            place=location[4] if location else None
            if (kind,when,chosen,l) in known_events:
                continue
            known_events.add((kind,when,chosen,l))
            phrase=compact(text[l:r])
            flag=int(bool(kind in MEDICAL_EVENT_TYPES or private_field or MEDICAL_TERMS.search(phrase)
                          or any(e[7] and l<=e[1]<r for e in rows)))
            found.append((chosen,kind,when,place,docid,l,r,source,loc,phrase,attribution,flag))
            if chosen is not None and chosen not in deaths and kind in ("death","burial","obituary") and (
                when and attribution=="named_subject_proposal" or OWNER_FIELDS.get(field) in ("death","burial")
            ):
                hints[chosen].add(f"{kind} mention in source document {docid}")
    return rows,found,risk


def build():
    temp=DIR/"transformed-tree.tmp"
    target=DIR/"transformed-tree.sqlite"
    if temp.exists():
        temp.unlink()
    tree=Tree(BASE)
    # review_profile_versions carries the existing scope for every Legacy version.
    scopes={p:s for p,s in tree.db.execute("select legacy_individual_id,scope from review_person_map")}
    for p, row in tree.people.items():
        row["review_scope"]=scopes[p]
    mapped=dict(tree.db.execute("select legacy_individual_id,proposed_person_id from review_person_map"))
    by_person=collections.defaultdict(list)
    for original,m in mapped.items():
        by_person[m].append(original)
    with sqlite3.connect(temp.as_uri(), uri=True) as db:
        tree.db.backup(db)
        db.executescript(SCHEMA)
        db.execute("attach database ? as staged",(CACHE.as_uri()+"?mode=ro",))
        n,done=db.execute("select (select count(*) from staged.chunk),(select count(*) from staged.ner_done)").fetchone()
        if n!=done:
            raise RuntimeError(f"GLiNER is still processing source chunks ({done}/{n})")
        db.executemany("insert into genealogy_metadata values(?,?)",(
            ("as_of",AS_OF.isoformat()),("medical_cutoff",years_prior(50).isoformat()),("entity_model",MODEL),
            ("policy","Ordinary fields may be reviewed when Legacy records a death. Medical-specific data is held for 50 years after the latest possible recorded death date. Unresolved subjects stay private."),
            ("source",str(BASE.name)),
        ))
        age_hints=add_core(db,tree,mapped,by_person)
        store_relationships(db,tree,mapped)
        store_network(db)
        deaths={p for p, in db.execute("select person_id from genealogy_person where death_status='legacy_recorded_death'")}
        db.execute("""insert into genealogy_document select d.id,d.kind,d.source,d.locator,d.field,m.proposed_person_id,
            d.owner_legacy_id,d.text,0 from staged.document d left join review_person_map m on m.legacy_individual_id=d.owner_legacy_id""")
        db.execute("insert into genealogy_document_file select * from staged.document_file")
        start_rows=db.execute("""select c.document_id,c.start+s.start,c.start+s.end,s.label,s.score
            from staged.document_chunk c join staged.ner_span s on s.chunk_hash=c.chunk_hash
            order by c.document_id,c.start+s.start,c.start+s.end,s.label,s.score desc""")
        spans=iter(start_rows)
        next_span=next(spans,None)
        name_ids=names_index(tree,mapped)
        owner_identity={p:(normalize(tree.people[p]["given_name"]).split()[0],normalize(tree.people[p]["surname"]))
                        for p in by_person if normalize(tree.people[p]["given_name"])}
        text_hints=collections.defaultdict(set)
        print(f"Transforming {n} completed GLiNER chunks",flush=True)
        for row in db.execute("select document_id,source,locator,field,owner_person_id,text from genealogy_document order by document_id"):
            docid=row[0]
            entities=[]
            while next_span and next_span[0]==docid:
                entities.append(next_span[1:])
                next_span=next(spans,None)
            extracted,events,medical=extract_document(row,entities,name_ids,owner_identity,deaths,text_hints)
            db.executemany("""insert or ignore into genealogy_entity(document_id,start_offset,end_offset,label,
                value,person_id,confidence,medical,method) values(?,?,?,?,?,?,?,?,?)""",extracted)
            insert_events(db,events)
            if medical:
                db.execute("update genealogy_document set medical_signal=1 where document_id=?",(docid,))
        db.execute("""UPDATE genealogy_life_event AS e
            SET inference_status='text_date_conflicts_with_recorded_lifespan'
            WHERE e.document_id IS NOT NULL AND e.event_date IS NOT NULL AND EXISTS (
                SELECT 1 FROM genealogy_person p WHERE p.person_id=e.person_id AND (
                  (p.recorded_birth IS NOT NULL AND CAST(substr(e.event_date,1,4) AS INTEGER) <
                    CAST(substr(p.recorded_birth,1,4) AS INTEGER)-2
                    AND e.event_type NOT IN ('birth','christening'))
                   OR (p.death_latest_possible IS NOT NULL AND
                      CAST(substr(e.event_date,1,4) AS INTEGER) > CAST(substr(p.death_latest_possible,1,4) AS INTEGER)
                      AND e.event_type NOT IN ('burial','probate','obituary'))
                )
            )""")
        for p in sorted(age_hints.keys()|text_hints.keys()):
            age,bases=age_hints.get(p,(None,[]))
            reasons=bases+sorted(text_hints.get(p,()))
            priority=1 if text_hints.get(p) or any("death or cause-of-death" in basis for basis in reasons) else (
                2 if any("burial date" in basis for basis in reasons) else 3)
            db.execute("""insert into obituary_hint(person_id,name,estimated_minimum_age,basis,source_record_ids,instruction,priority)
                values(?,?,?,?,?,?,?)""",(p,tree.name(p),age,"; ".join(reasons),json.dumps(by_person[p]),
                "This person might be dead. Search for an obituary.",priority))
        for fts in ("text","entity","event"):
            db.execute(f"insert into genealogy_{fts}_search(genealogy_{fts}_search) values('rebuild')")
        db.commit()
        summary={name:db.execute(sql).fetchone()[0] for name,sql in {
            "people":"select count(*) from genealogy_person",
            "source_text_records":"select count(*) from genealogy_document",
            "documents_with_usable_text":"select count(*) from genealogy_document_file where status='text scanned'",
            "documents_without_usable_text":"select count(*) from genealogy_document_file where status!='text scanned'",
            "gliner_chunks":"select count(*) from staged.ner_done",
            "entities":"select count(*) from genealogy_entity",
            "medical_entities":"select count(*) from genealogy_entity where medical=1",
            "structured_events":"select count(*) from genealogy_life_event where inference_status='structured_legacy'",
            "text_event_candidates":"select count(*) from genealogy_life_event where document_id is not null",
            "relationship_records":"select count(*) from genealogy_relationship",
            "tree_bridges":"select count(*) from genealogy_tree_bridge",
            "attachment_proposals":"select count(*) from genealogy_identity_proposal where status='new cross-tree identity proposal'",
            "obituary_hints":"select count(*) from obituary_hint",
            "familysearch_review_events":"select count(*) from familysearch_review_events",
            "historical_medical_field_review_rows":"select count(*) from historical_medical_review_only",
        }.items()}
        cols=("person_id","name","estimated_minimum_age","basis","source_record_ids","instruction","priority","status")
        with (DIR/"obituary-hints.csv").open("w",newline="",encoding="utf-8-sig") as handle:
            writer=csv.writer(handle)
            writer.writerow(cols)
            writer.writerows(spreadsheet_row(row) for row in db.execute(
                "select "+",".join(cols)+" from obituary_hint order by priority,estimated_minimum_age is null,estimated_minimum_age,person_id"))
        cols=("event_id","person_id","name","prior_queue_position","event_type","event_date","event_place","source_table","source_record_id")
        with (DIR/"familysearch-event-review.csv").open("w",newline="",encoding="utf-8-sig") as handle:
            writer=csv.writer(handle)
            writer.writerow(cols)
            writer.writerows(spreadsheet_row(row) for row in db.execute(
                "select "+",".join(cols)+" from familysearch_review_events order by prior_queue_position is null,prior_queue_position,person_id,event_type,event_date"))
        private_group_review.install(db)
        summary.update(private_group_review.exports(db, DIR))
    temp.replace(target)
    (DIR/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(json.dumps(summary,indent=2),flush=True)


def spreadsheet_row(row):
    return [("'" + value if isinstance(value,str) and value.startswith(("=","+","-","@","\r","\t")) else value)
            for value in row]


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--as-of",type=dt.date.fromisoformat,default=AS_OF)
    AS_OF=parser.parse_args().as_of
    build()
