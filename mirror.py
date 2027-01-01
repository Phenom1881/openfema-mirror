#!/usr/bin/env python3
"""
mirror.py

An independent copy of FEMA's open data, run by .github/workflows/mirror.yml.

  Cloudflare R2      the newest good copy of every file, at a fixed address
  Internet Archive   a dated copy of every version FEMA publishes

Four rules shape everything below.

  1. A good file is never replaced by a worse one. If FEMA's new version has
     lost more than 1 percent of its rows, or any column, the copy here stays,
     the new version is archived with "held" in its name, and an alert is raised.
  2. Contents are compared, not files. FEMA reissues record ids and refresh
     stamps, so a file can change in every byte and say nothing new.
  3. Removed records are named. A total can rise while records disappear.
  4. Uploads stop before storage reaches the size Cloudflare charges for.

  python mirror.py collect monthly      every dataset except the three largest
  python mirror.py collect risk-index   the National Risk Index
  python mirror.py collect ipaws        the IPAWS alert archive, year by year
  python mirror.py collect households   household registrations, state by state
  python mirror.py collect policies-1   flood policies, in three groups of states
  python mirror.py report               STATUS.md, CHANGES.md, manifest.json, and any
                                        alerts: alert.md, archive-alert.md

Copyright (c) 2026 DisasterData.IO. All rights reserved. FEMA's records are
public and are not claimed here.
"""
import datetime as dt
import functools
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile

import requests

# ------------------------------------------------------------------ settings

ROW_LOSS = 0.01         # hold a version that lost more than this share of its rows
ROW_LOSS_FLOOR = 25     # but not over this few, or a tenth of a very small list
ROW_LOSS_FOR = {        # lists that shrink in the normal course of things
    "TrainingClassSchedule": 0.8, "TrainingCourseCatalog": 0.3,
    "DataSets": 0.5, "DataSetFields": 0.5, "DataSetCodes": 0.5,
}
STORAGE_LIMIT = 9.0e9   # bytes. Cloudflare R2 is free to 10 GB

# How to tell one record from another, then what to call it in the change report.
RECORDS = {
    "DeclarationDenials": (["declarationRequestNumber"], ["declarationRequestNumber", "state", "incidentName"]),
    "DisasterDeclarationsSummaries": (["femaDeclarationString", "fipsCountyCode", "placeCode"],
                                      ["femaDeclarationString", "designatedArea"]),
    "FemaWebDisasterDeclarations": (["disasterNumber"], ["disasterNumber", "stateCode", "disasterName"]),
    "FemaWebDisasterSummaries": (["disasterNumber"], ["disasterNumber"]),
    "HazardMitigationGrantProgramDisasterSummaries": (["femaDeclarationString"], ["femaDeclarationString"]),
    "HazardMitigationPlanStatuses": (["planId", "mppGeoid", "communityIdNumber", "placeName"], ["planTitle", "placeName"]),
    "HmaSubapplications": (["subapplicationIdentifier"], ["subapplicationIdentifier", "subapplicantName"]),
    "MissionAssignments": (["maId", "maAmendNumber"], ["maId", "maAmendNumber"]),
    "NfipCommunityStatusBook": (["communityIdNumber"], ["communityIdNumber", "communityName"]),
    "PublicAssistanceFundedProjectsDetails": (["gmProjectId"], ["disasterNumber", "gmProjectId", "applicationTitle"]),
}
# The two lists DisasterData.IO is built on. Any record removed raises an alert.
WATCHED = {"DeclarationDenials", "DisasterDeclarationsSummaries"}
# What a removed record usually means, where that is known. Of the 14 denials that left FEMA's list
# between March and December 2026, 11 came back with a new decision date, two were later declared,
# and one was still under appeal.
USUALLY = {"DeclarationDenials": "FEMA takes a denial off this list while its appeal is open, so this usually means "
                                 "an appeal was filed"}
STAMPS = {"id", "hash", "lastrefresh", "asofdate"}    # change at every refresh, and say nothing

IPAWS = "IpawsArchivedAlerts"
HOUSEHOLDS = "IndividualsAndHouseholdsProgramValidRegistrations"
POLICIES = "NfipPolicies"
STATE_COLUMN = {HOUSEHOLDS: "damagedStateAbbreviation", POLICIES: "propertyState"}
# UN is FEMA's code for an unknown state, and a few records have no state at all.
STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
          "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR VI GU AS MP FM MH PW UN").split() + [""]
POLICY_GROUPS = {"policies-1": ["FL"], "policies-2": ["TX", "LA", "NJ", "CA"]}
POLICY_GROUPS["policies-3"] = [s for s in STATES if s not in sum(POLICY_GROUPS.values(), [])]
BY_YEAR = {"FL", "TX", "LA", "NJ", "CA", "SC", "NY", "NC"}    # too many policies for one download

API = "https://www.fema.gov/api/open"
AGENT = {"User-Agent": "DisasterData-Mirror/1.0 (+https://disasterdata.io)"}
RISK_PAGE = "https://www.fema.gov/about/openfema/data-sets/national-risk-index-data"
RISK_FILES = "https://www.fema.gov/about/reports-and-data/openfema/nri/%s/%s.zip"
RISK_TABLES = {
    "NRI_Table_Counties": "National Risk Index, Counties",
    "NRI_Table_CensusTracts": "National Risk Index, Census Tracts",
    "NRI_Table_States": "National Risk Index, States",
    "NRI_Table_Tribal_Counties": "National Risk Index, Tribal Areas",
}

NOTICE = ("This product uses the Federal Emergency Management Agency's OpenFEMA API, but is not endorsed by FEMA. "
          "The Federal Government or FEMA cannot vouch for the data or analyses derived from these data after the "
          "data have been retrieved from the Agency's website(s).")
PRIVACY = ("Some datasets describe individual households or policies with identifying details removed. FEMA's terms "
           "do not allow using them to identify anyone, or to decide a person's rights or eligibility for benefits.")

NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date()
RUN = os.environ.get("GITHUB_RUN_ID") or "local"
PRACTICE = os.environ.get("PRACTICE") == "true"
ACCEPT = {x.strip().lower() for x in os.environ.get("ACCEPT", "").split(",") if x.strip()}
# GitHub stops a job at six hours. Stop first, tidily: the next run carries on from there.
STOP_AT = time.time() + 60 * float(os.environ.get("MINUTES") or 330)
WORK = tempfile.mkdtemp(prefix="mirror-")


class Missing(Exception):
    """FEMA says the file does not exist."""


class Unread(Exception):
    """FEMA could not be read this time."""


class Stop(Exception):
    """End this job tidily. The next run carries on from here."""


def check_time():
    if time.time() > STOP_AT:
        raise Stop("Out of time")


def say(text):
    print(text, flush=True)


def summary(text):
    """A line on the run's page on GitHub."""
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def long_date(value):
    day = value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value)[:10])
    return f"{day:%B} {day.day}, {day.year}"


def size_text(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{max(1, round(n / 1e3))} KB"


# ------------------------------------------------------------- Cloudflare R2

@functools.lru_cache(None)
def r2():
    """The storage client, or None in a practice run without keys."""
    names = ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
    absent = [n for n in names if not os.environ.get(n)]
    if absent and PRACTICE:
        return None
    if absent:
        sys.exit("::error::Missing from this repository's Actions secrets: " + ", ".join(absent) + ". See README.md.")
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3", region_name="auto",
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        config=Config(retries={"max_attempts": 8, "mode": "standard"}, request_checksum_calculation="when_required",
                      response_checksum_validation="when_required"))


def bucket():
    return os.environ["R2_BUCKET"]


@functools.lru_cache(None)
def stored():
    """{name: bytes} for everything in the bucket."""
    if not r2():
        return {}
    pages = r2().get_paginator("list_objects_v2").paginate(Bucket=bucket())
    return {o["Key"]: o["Size"] for page in pages for o in page.get("Contents", [])}


def put(path, name, about=None):
    """Upload a file, unless it would take storage past the free amount."""
    size = os.path.getsize(path)
    if PRACTICE:
        return say(f"    practice run: would save {name} ({size_text(size)})")
    total = sum(stored().values()) - stored().get(name, 0) + size
    if total > STORAGE_LIMIT:
        sys.exit(f"::error::Saving {name} would bring storage to {total / 1e9:.1f} GB, past the {STORAGE_LIMIT / 1e9:.0f} GB "
                 "limit set in mirror.py. Nothing was overwritten.")
    from boto3.s3.transfer import TransferConfig
    kinds = {".json": "application/json", ".csv": "text/csv; charset=utf-8", ".txt": "text/plain; charset=utf-8",
             ".zip": "application/zip", ".parquet": "application/vnd.apache.parquet", ".zst": "application/zstd"}
    r2().upload_file(path, bucket(), name, Config=TransferConfig(multipart_threshold=64 << 20, multipart_chunksize=64 << 20),
                     ExtraArgs={"ContentType": kinds.get(os.path.splitext(name)[1], "application/octet-stream"),
                                "Metadata": about or {}})
    arrived = r2().head_object(Bucket=bucket(), Key=name)["ContentLength"]
    if arrived != size:
        sys.exit(f"::error::{name} arrived in storage as {arrived:,} bytes, not {size:,}.")
    stored()[name] = size


def put_text(text, name):
    path = os.path.join(WORK, "text" + os.path.splitext(name)[1])
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    put(path, name)


def fetch(name, path):
    r2().download_file(bucket(), name, path)
    return path


def status(key):
    """What the last run recorded about a file, or None."""
    if f"status/{key}.json" not in stored():
        return None
    return json.loads(r2().get_object(Bucket=bucket(), Key=f"status/{key}.json")["Body"].read())


def every_status():
    return [status(n[len("status/"):-len(".json")]) for n in sorted(stored()) if n.startswith("status/")]


def save_status(record):
    if not PRACTICE:
        put_text(json.dumps(record, indent=1), f"status/{record['key']}.json")


# ---------------------------------------------------------- Internet Archive

archive_is_down = False
archive_error = ""      # what the Archive said about the last upload it did not take


def archive_keys():
    """Both keys, without the spaces or line breaks a paste can bring along."""
    return [os.environ.get(n, "").strip() for n in ("IA_ACCESS_KEY", "IA_SECRET_KEY")]


def archive_ready():
    return all(archive_keys()) and not PRACTICE


def without_keys(text):
    for key in archive_keys():
        text = text.replace(key, "***") if key else text
    return text


@functools.lru_cache(None)
def archive_refusal():
    """Why the Internet Archive will not accept our keys, or "" if it does.

    Nothing is uploaded to find out. If the Archive can't be asked, the answer is
    "", and an upload will say what is wrong.
    """
    if not all(archive_keys()):
        return ""
    try:
        answer = requests.get("https://s3.us.archive.org/", params={"check_auth": 1}, timeout=60,
                              headers={"Authorization": "LOW {}:{}".format(*archive_keys())}).json()
    except (requests.RequestException, ValueError):
        return ""
    if answer.get("authorized") is not False:
        return ""
    reason = without_keys(str(answer.get("error") or "It gave no reason."))
    say(f"::warning::The Internet Archive does not accept IA_ACCESS_KEY and IA_SECRET_KEY: {reason} "
        "No dated copies can be made until both are saved again (step 2.3 in README.md).")
    return reason


def archive_item(day):
    """One item a month, for example disasterdata-openfema-2026-12."""
    return f"{os.environ.get('ARCHIVE_PREFIX') or 'disasterdata-openfema'}-{str(day)[:7]}"


def dated_name(key, extension, day, tag=""):
    """DeclarationDenials_v1_2026-12-25.parquet, or NfipPolicies_v3/NfipPolicies_v3_FL_2026-12-25.parquet."""
    folder, _, leaf = key.rpartition("/")
    stem = f"{folder}_{leaf}" if folder and (leaf in STATES + ["NONE"] or leaf.isdigit()) else leaf
    return (folder + "/" if folder else "") + f"{stem}_{str(day)[:10]}{tag}{extension}"


def archive_upload(path, item, name, tries):
    """True once the Internet Archive has confirmed the file, fingerprint and all."""
    global archive_is_down, archive_error
    import internetarchive
    month = dt.date.fromisoformat(item[-7:] + "-01")
    about = {
        "title": f"OpenFEMA Data, {month:%B %Y} (Unofficial Copy)",
        "mediatype": "data", "collection": "opensource_media", "date": item[-7:],
        "creator": "Federal Emergency Management Agency", "contributor": "DisasterData.IO",
        "subject": ["FEMA", "OpenFEMA", "disaster declarations", "emergency management", "open data"],
        "description": ("Datasets published by FEMA, copied by DisasterData.IO. The date in each file name is the day "
                        "it was copied. This is an unofficial copy. " + NOTICE + " " + PRIVACY),
    }
    session = internetarchive.get_session(config={"s3": dict(zip(("access", "secret"), archive_keys()))})
    try:
        # When the Archive is busy it answers "slow down". Wait a minute and ask again.
        session.get_item(item).upload_file(path, key=name, metadata=about, queue_derive=False, verify=True,
                                           retries=tries, retries_sleep=60, request_kwargs={"timeout": 900})
        return True
    except Exception as e:    # the library raises many kinds, and all of them mean "try again later"
        archive_error = without_keys(" ".join(str(e).split()))[:600]
        say(f"    the Internet Archive did not take {name}: {archive_error}")
        archive_is_down = True    # do not wait again for every file. The report job tries them once more
        return False


def archive(path, key, extension, tag="", keep=False):
    """Keep a dated copy. Returns its address, or "" if there is none yet.

    The newest copy of a file stays in R2, so the report job can archive it from there.
    Anything that would otherwise be lost (keep=True) is parked in R2 until the Archive takes it.
    """
    item, name = archive_item(TODAY), dated_name(key, extension, TODAY, tag)
    if PRACTICE:
        say(f"    practice run: would archive {name}")
    elif archive_ready() and not archive_is_down and not archive_refusal() and archive_upload(path, item, name, tries=15):
        return f"https://archive.org/download/{item}/{name}"
    elif archive_ready() and keep and room_for(os.path.getsize(path), name):
        put(path, f"waiting/{item}/{name}")
    return ""


def room_for(size, name):
    """Setting a file aside is worth doing only while there is free space for it."""
    if sum(stored().values()) + size <= STORAGE_LIMIT:
        return True
    say(f"::warning::No room to set aside {name}. That version will have no dated copy.")
    return False


def park(record):
    """The Archive has not taken this copy yet and it is about to be replaced, so set it aside in R2."""
    extension = record["file"][len("latest/" + record["key"]):]
    name = f"waiting/{archive_item(record['captured'])}/{dated_name(record['key'], extension, record['captured'])}"
    if room_for(record["bytes"], name):
        r2().copy_object(Bucket=bucket(), CopySource={"Bucket": bucket(), "Key": record["file"]}, Key=name)
        stored()[name] = record["bytes"]


def catch_up_archive():
    """Archive what is parked, then anything whose newest copy has no dated copy yet."""
    if not archive_ready() or archive_refusal():
        return
    path = os.path.join(WORK, "catch-up")
    for name in sorted(n for n in stored() if n.startswith("waiting/")):
        if time.time() > STOP_AT:
            return
        _, item, remote = name.split("/", 2)
        if not archive_upload(fetch(name, path), item, remote, tries=30):
            return
        r2().delete_object(Bucket=bucket(), Key=name)
        del stored()[name]
    for record in every_status():
        if time.time() > STOP_AT:
            return say("    Out of time. The next run carries on with the dated copies.")
        if record.get("captured") and not record.get("archive") and record["file"] in stored():
            extension = record["file"][len("latest/" + record["key"]):]
            item, name = archive_item(record["captured"]), dated_name(record["key"], extension, record["captured"])
            if not archive_upload(fetch(record["file"], path), item, name, tries=30):
                return
            record["archive"] = f"https://archive.org/download/{item}/{name}"
            save_status(record)


# ----------------------------------------------------------- reading from FEMA

def download(url, path, check, params=None):
    """Save url to path and return check(path), which raises if the file is not whole."""
    problem, not_found = "", 0
    for attempt in range(4):
        check_time()
        if attempt:
            time.sleep(45 * attempt)
        try:
            with requests.get(url, params=params, headers=AGENT, stream=True, timeout=(30, 300)) as r:
                if r.status_code in (404, 410):
                    not_found += 1
                    if not_found == 2:
                        raise Missing(f"FEMA answers {r.status_code}, page not found")
                if r.status_code != 200:
                    raise Unread(f"FEMA answers {r.status_code}" + (" (access denied)" if r.status_code == 403 else ""))
                with open(path, "wb") as f:
                    for block in r.iter_content(1 << 20):
                        check_time()
                        f.write(block)
            return check(path)
        except (requests.RequestException, Unread, OSError, ValueError) as e:
            problem = str(e)[:200] or type(e).__name__
            say(f"    try {attempt + 1} of 4: {problem}")
    raise Unread(problem)


def row_count(path):
    """Rows in a Parquet file. Raises ValueError if the download was cut short."""
    import pyarrow.parquet as pq
    return pq.ParquetFile(path).metadata.num_rows


@functools.lru_cache(None)
def catalog():
    """FEMA's own list of what it publishes."""
    path = os.path.join(WORK, "catalog.json")

    def check(p):
        with open(p, encoding="utf-8") as f:
            entries = json.load(f).get("OpenFemaDataSets") or []
        if len(entries) < 20:
            raise Unread(f"FEMA's list has only {len(entries)} datasets")
        return entries
    try:
        return download(f"{API}/v1/OpenFemaDataSets", path, check, {"$top": 1000})
    except (Unread, Missing) as e:
        sys.exit(f"::error::FEMA's list of datasets could not be read ({e}). Every copy here is untouched.")


def newest(name):
    """The catalog entry for a dataset's latest version, or None if FEMA stopped listing it."""
    entries = [e for e in catalog() if e["name"] == name]
    if not entries:
        say(f"  FEMA does not list {name}. The copy here is untouched, and the monthly run raises that alert.")
    return max(entries, key=lambda e: e["version"], default=None)


def refreshed(entry):
    return (entry.get("lastDataSetRefresh") or "")[:19]


# --------------------------------------------------------- comparing versions

@functools.lru_cache(None)
def db():
    import duckdb
    con = duckdb.connect()
    con.execute("set TimeZone = 'UTC'")
    con.execute(f"set temp_directory = '{WORK}'")
    return con


def columns(path):
    """{column: type} for a Parquet file."""
    return {r[0]: r[1] for r in db().execute(f"describe select * from read_parquet('{path}')").fetchall()}


def as_text(names, separator="chr(31)"):
    return f"concat_ws({separator}, " + ", ".join(f"coalesce(\"{n}\"::varchar, chr(30))" for n in names) + ")"


def fingerprint(path):
    """The same for two files whose records say the same thing, in any order."""
    names = sorted(c for c in columns(path) if c.lower() not in STAMPS)
    total, count = db().execute(
        f"select sum(md5_number_lower({as_text(names)})::hugeint), count(*) from read_parquet('{path}')").fetchone()
    return hashlib.sha256(f"{count}|{total}|{'|'.join(names)}".encode()).hexdigest()


def worse(old, new, dataset):
    """Why this version should not replace the last one, or ""."""
    if not old or not old.get("captured"):
        return ""
    if old.get("rows") and new.get("rows") is not None:
        lost = old["rows"] - new["rows"]
        allowed = max(2, min(ROW_LOSS_FLOOR, old["rows"] / 10), old["rows"] * ROW_LOSS_FOR.get(dataset, ROW_LOSS))
        if lost > allowed:
            return f"FEMA's version has {new['rows']:,} rows, down from {old['rows']:,}"
    dropped = sorted(set(old.get("columns") or []) - set(new.get("columns") or old.get("columns") or []))
    if dropped:
        return "FEMA's version is missing " + ("columns " if len(dropped) > 1 else "the column ") + ", ".join(dropped)
    return ""


def compare(old, old_path, new_path, new, dataset):
    """What changed between two versions of a table, with removed records named where they can be."""
    change = {"run": RUN, "date": str(TODAY), "before": old["rows"], "after": new["rows"]}
    shared = sorted(c for c in set(old["columns"]) & set(new["columns"]) if c.lower() not in STAMPS)
    key, label = RECORDS.get(dataset, ([], []))
    key = key if set(key) <= set(shared) else []
    for name, path in (("before", old_path), ("after", new_path)):
        db().execute(f"create or replace temp table {name} as select {as_text(key) if key else 'null'} as k, "
                     f"md5_number_lower({as_text(shared)}) as h from read_parquet('{path}')")
    count = ("select coalesce(sum(greatest(a.n - coalesce(b.n, 0), 0)), 0)::bigint from (select h, count(*) n from {0} group by h) a "
             "left join (select h, count(*) n from {1} group by h) b using (h)")
    gone = db().execute(count.format("before", "after")).fetchone()[0]
    fresh = db().execute(count.format("after", "before")).fetchone()[0]
    unique = db().execute("select (select count(distinct k) = count(*) from before) "
                          "and (select count(distinct k) = count(*) from after)").fetchone()[0]
    removed = 0
    if key:
        removed = db().execute("select count(*) from before anti join after using (k)").fetchone()[0]
    if key and unique:
        added = db().execute("select count(*) from after anti join before using (k)").fetchone()[0]
        change.update(added=added, removed=removed, edited=fresh - added)
    else:    # with no unique id, an edit looks the same as one record leaving and another arriving
        change.update(gone_or_edited=gone, new_or_edited=fresh)
    if removed:
        change["removed"] = removed
        rows = f"(select * from read_parquet('{old_path}') where {as_text(key)} not in (select k from after))"
        names = db().execute(f"select distinct {as_text(label, chr(39) + ', ' + chr(39))} t from {rows} order by t limit 5").fetchall()
        change["examples"] = [r[0].replace("\x1e", "").strip(", ")[:120] for r in names]
        path = os.path.join(WORK, "removed.csv")
        db().execute(f"copy {rows} to '{path}' (header, delimiter ',')")
        name = f"removed/{TODAY}/{old['key']}.csv"
        put(path, name)
        archive(path, f"removed/{old['key']}", ".csv", keep=True)
        change["removed_file"] = name
    return change


# ------------------------------------------------- deciding what to do with a file

def mark(key, title, state, note):
    """Record that a file is gone, held or unread. The good copy is not touched."""
    record = status(key) or {"key": key, "title": title}
    note += ". " + ("The last good copy stays in place." if record.get("captured") else "There is no copy here yet.")
    if record.get("state") != state:
        record.update(state=state, since=str(TODAY), alerted=False)
    record["note"] = note
    save_status(record)
    say(f"  {state.upper()}: {title}. {note}")
    summary(f"- **{title}**: {state}. {note}")


def settle(key, title, path, extension, facts, dataset="", detail=False):
    """A whole, fresh file has arrived. Keep it, hold it, or note that nothing changed."""
    old = status(key)
    have = bool(old and old.get("captured") and old.get("file") in stored())
    if have and old["fingerprint"] == facts["fingerprint"]:
        old.update(facts, title=title, checked=str(TODAY), state="ok", note="", alerted=False)
        save_status(old)
        return say("    no change")
    reason = worse(old, facts, dataset)
    if reason and dataset.lower() not in ACCEPT and key.lower() not in ACCEPT:
        if old.get("held") != facts["fingerprint"]:
            archive(path, key, extension, "_held", keep=True)
            old["held"] = facts["fingerprint"]
            save_status(old)
        return mark(key, title, "held", reason)
    new = {"key": key, "title": title, "file": f"latest/{key}{extension}", "bytes": os.path.getsize(path), **facts,
           "captured": str(NOW)[:16] + " UTC", "checked": str(TODAY), "state": "ok", "note": ""}
    with open(path, "rb") as f:
        new["sha256"] = hashlib.file_digest(f, "sha256").hexdigest()
    if have:
        new["change"] = {"run": RUN, "date": str(TODAY), "before": old.get("rows"), "after": new.get("rows")}
        if detail:
            before = fetch(old["file"], os.path.join(WORK, "before" + extension))
            new["change"] = compare(old, before, path, new, dataset)
            os.remove(before)
        extra = sorted(set(new.get("columns") or []) - set(old.get("columns") or new.get("columns") or []))
        if extra:
            new["change"]["new_columns"] = extra
    new["archive"] = archive(path, key, extension)
    if have and archive_ready() and not old.get("archive"):
        park(old)
    put(path, new["file"], {"sha256": new["sha256"], "captured": str(TODAY)})
    save_status(new)
    say(f"    {'updated' if have else 'first copy'}: {size_text(new['bytes'])}")
    summary(f"- **{title}**: {'updated' if have else 'first copy'}, "
            + (f"{new['rows']:,} rows, " if new.get("rows") else "") + size_text(new["bytes"]))


unread_in_a_row = 0


def current(record):
    """True if the last run left a good copy, and it is still in storage."""
    return bool(record and record.get("state") == "ok" and record.get("file") in stored())


def attempt(key, title, work):
    """Run work(). Trouble at FEMA's end is recorded and the job moves on. Anything else stops it, in red."""
    global unread_in_a_row
    say(f"  {title} ({key})")
    try:
        work()
        unread_in_a_row = 0
    except Missing as e:
        mark(key, title, "gone", str(e))
        unread_in_a_row = 0
    except Unread as e:
        mark(key, title, "unread", str(e))
        unread_in_a_row += 1
        if unread_in_a_row == 8:
            raise Stop("FEMA looks to be down: eight files in a row could not be read")
    finally:
        for leftover in os.listdir(WORK):
            if leftover != "catalog.json":
                target = os.path.join(WORK, leftover)
                shutil.rmtree(target, ignore_errors=True) if os.path.isdir(target) else os.remove(target)


# ---------------------------------------------------------------- collectors

def up_to_date(key, entry, by_hand=0):
    """True if there is nothing to do, because FEMA has not refreshed this since the last copy.

    On a schedule, a copy made in the last few days also counts, so that the second try only
    picks up what the first one missed. by_hand is the same allowance for a run started by hand.
    """
    record = status(key)
    if not current(record):
        return False
    if refreshed(entry) and record.get("fema_refresh") == refreshed(entry):
        record.update(checked=str(TODAY), retires=(entry.get("depDate") or "")[:10])
        save_status(record)
        return True
    days = 6 if os.environ.get("GITHUB_EVENT_NAME") == "schedule" else by_hand
    return (TODAY - dt.date.fromisoformat(record["checked"])).days < days


def table(entry):
    """One whole dataset."""
    name, version = entry["name"], entry["version"]
    key, url, expected = f"{name}_v{version}", f"{API}/v{version}/{name}", entry.get("recordCount")
    if up_to_date(key, entry):
        download(url, os.path.join(WORK, "probe.json"), lambda p: None, {"$top": 1})    # still being served?
        return say("    already current")

    def whole(path):
        rows = row_count(path)
        if not rows or rows < 0.99 * (expected or 0):
            raise Unread(f"only {rows:,} of {expected or 0:,} rows arrived")
        return rows
    path = os.path.join(WORK, "new.parquet")
    rows = download(url + ".parquet", path, whole)
    settle(key, entry["title"], path, ".parquet", {
        "rows": rows, "columns": columns(path), "fingerprint": fingerprint(path), "fema_refresh": refreshed(entry),
        "source": url + ".parquet", "retires": (entry.get("depDate") or "")[:10],
    }, name, detail=rows <= 2_000_000)


def collect_monthly():
    entries = [e for e in catalog() if e["name"] not in (IPAWS, *STATE_COLUMN)]
    for entry in sorted(entries, key=lambda e: e["name"]):
        if (entry.get("recordCount") or 0) > 10_000_000:
            mark(f"{entry['name']}_v{entry['version']}", entry["title"], "unread",
                 "It is new, and too large to copy in one piece. mirror.py needs to learn how to split it")
            continue
        attempt(f"{entry['name']}_v{entry['version']}", entry["title"], lambda: table(entry))
        time.sleep(1)
    # What FEMA has stopped listing since the last run.
    listed = {f"{e['name']}_v{e['version']}" for e in catalog()}
    for name in [n for n in stored() if n.startswith("status/")]:
        key = name[len("status/"):-len(".json")]
        dataset = key.split("/")[0]
        if re.search(r"_v\d+$", dataset) and dataset not in listed:
            record = status(key)
            if record.get("state") != "gone":
                mark(key, record["title"], "gone", "FEMA no longer lists this dataset")
    path = os.path.join(WORK, "fema_catalog.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(catalog(), f, indent=1)
    put(path, "catalog.json")
    archive(path, "fema_catalog", ".json")


def collect_risk_index():
    """FEMA publishes the National Risk Index apart from OpenFEMA, as zip files."""
    def newest_folder(path):
        with open(path, encoding="utf-8", errors="ignore") as f:
            found = re.findall(r"openfema/nri/(v\d+)/", f.read())
        if not found:
            raise Unread("the National Risk Index page lists no files")
        return max(found, key=lambda v: int(v[1:]))
    try:
        folder = download(RISK_PAGE, os.path.join(WORK, "page.html"), newest_folder)
    except (Unread, Missing):
        folder = "v120"    # December 2025, the newest when this was written

    def one(leaf, title):
        url, key, path = RISK_FILES % (folder, leaf), f"NationalRiskIndex/{leaf}", os.path.join(WORK, "new.zip")
        old = status(key)
        stamp = ""
        try:
            head = requests.head(url, headers=AGENT, timeout=60, allow_redirects=True)
            stamp = (head.headers.get("etag") or "") if head.ok else ""
        except requests.RequestException:
            pass
        if current(old) and stamp and old.get("fema_refresh") == stamp and old["source"] == url:
            old["checked"] = str(TODAY)
            save_status(old)
            return say("    FEMA has not changed it since the last copy")

        def whole(p):
            try:
                with zipfile.ZipFile(p) as z:    # a cut-off zip has no directory, and raises
                    if not z.testzip():
                        return sorted((i.filename, i.CRC) for i in z.infolist())
            except zipfile.BadZipFile:
                pass
            raise Unread("the zip file is damaged")
        contents = download(url, path, whole)
        settle(key, title, path, ".zip", {"rows": None, "fema_refresh": stamp, "source": url, "version": folder,
                                          "fingerprint": hashlib.sha256(repr(contents).encode()).hexdigest()})
    for leaf, title in RISK_TABLES.items():
        attempt(f"NationalRiskIndex/{leaf}", title, lambda: one(leaf, title))


def one_year(entry, year):
    """One year of alerts, as compressed text with one alert on each line.

    FEMA also offers the whole archive as one file, but that download stops at 1.3 million of 4.9 million
    alerts without an error. So ask for a month at a time, and check each against FEMA's own count.
    """
    import zstandard
    key, url = f"{IPAWS}_v{entry['version']}/{year}", f"{API}/v{entry['version']}/{IPAWS}"
    starts = [f"{year}-{month:02d}-01" for month in range(1, 13)] + [f"{year + 1}-01-01"]

    def between(start, end):
        return f"sent ge '{start}' and sent lt '{end}'"

    def number(where):
        def read(p):
            with open(p, encoding="utf-8") as f:
                n = json.load(f).get("metadata", {}).get("count")
            if n is None:
                raise Unread("FEMA sent no count")
            return n
        return download(url, os.path.join(WORK, "count.json"), read,
                        {"$count": "true", "$top": 1, "$select": "id", "$filter": where})

    expected, old = number(between(starts[0], starts[-1])), status(key)
    if not expected and not old:
        return say("    none on file")
    if current(old) and old["rows"] == expected:
        old.update(checked=str(TODAY), fema_refresh=refreshed(entry), retires=(entry.get("depDate") or "")[:10])
        save_status(old)
        return say("    no new alerts")

    rows, path, month = 0, os.path.join(WORK, "alerts.zst"), os.path.join(WORK, "month.jsonl")
    settings = zstandard.ZstdCompressionParameters.from_level(10, window_log=27, enable_ldm=True, threads=-1)
    with open(path, "wb") as f, zstandard.ZstdCompressor(compression_params=settings).stream_writer(f) as z:
        for start, end in zip(starts, starts[1:]):
            due = number(between(start, end))

            def whole(p):
                with open(p, "r+b") as raw:
                    lines = sum(block.count(b"\n") for block in iter(lambda: raw.read(1 << 20), b""))
                    if raw.tell():
                        raw.seek(-1, os.SEEK_END)
                        if raw.read(1) != b"\n":    # FEMA leaves the last line open
                            raw.write(b"\n")
                            lines += 1
                if lines < due:
                    raise Unread(f"only {lines:,} of {due:,} alerts arrived for {start[:7]}")
                return lines
            if due:
                rows += download(url, month, whole, {"$allrecords": "true", "$format": "jsonl", "$filter": between(start, end)})
                with open(month, "rb") as raw:
                    shutil.copyfileobj(raw, z, 1 << 22)
    settle(key, f"{entry['title']}, {year}", path, ".jsonl.zst", {
        "rows": rows, "fingerprint": f"{rows} alerts", "fema_refresh": refreshed(entry), "source": url,
        "retires": (entry.get("depDate") or "")[:10]}, IPAWS)


def collect_ipaws():
    entry = newest(IPAWS)
    for year in range(2011, TODAY.year + 1) if entry else []:    # the first alert is from 2011
        key = f"{IPAWS}_v{entry['version']}/{year}"
        if not up_to_date(key, entry, by_hand=2):
            attempt(key, f"{entry['title']}, {year}", lambda: one_year(entry, year))


def one_state(entry, state):
    """Every record for one state. The largest are fetched a year at a time and joined."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    name = entry["name"]
    url, key = f"{API}/v{entry['version']}/{name}", f"{name}_v{entry['version']}/{state or 'NONE'}"
    where = f"{STATE_COLUMN[name]} eq '{state}'"
    pieces = [where]
    if name == POLICIES and state in BY_YEAR:
        day = "policyEffectiveDate"
        pieces = ([f"{where} and {day} lt '2010-01-01'"]
                  + [f"{where} and {day} ge '{y}-01-01' and {day} lt '{y + 1}-01-01'" for y in range(2010, TODAY.year + 1)]
                  + [f"{where} and {day} ge '{TODAY.year + 1}-01-01'", f"{where} and {day} eq null"])
    files = []
    for i, piece in enumerate(pieces):
        files.append(os.path.join(WORK, f"piece{i:02d}.parquet"))
        download(url, files[-1], row_count, {"$allrecords": "true", "$format": "parquet", "$filter": piece})
    path = files[0]
    if len(files) > 1:
        path = os.path.join(WORK, "joined.parquet")
        schema = pa.schema([f.with_nullable(True) for f in pq.ParquetFile(files[0]).schema_arrow])
        try:
            with pq.ParquetWriter(path, schema, compression="zstd") as out:
                for piece in files:
                    for batch in pq.ParquetFile(piece).iter_batches(131072):
                        out.write_table(pa.Table.from_batches([batch]).select(schema.names).cast(schema))
                    os.remove(piece)
        except (pa.ArrowException, KeyError) as e:
            raise Unread(f"the yearly pieces do not fit together: {str(e)[:120]}")
    rows = row_count(path)
    if not rows and not status(key):
        return say("    none on file")
    settle(key, f"{entry['title']}, {state or 'No State Given'}", path, ".parquet", {
        "rows": rows, "columns": columns(path), "fingerprint": fingerprint(path), "fema_refresh": refreshed(entry),
        "source": url, "retires": (entry.get("depDate") or "")[:10]}, name)


def collect_by_state(name, states):
    entry = newest(name)
    for state in states if entry else []:
        key = f"{name}_v{entry['version']}/{state or 'NONE'}"
        if not up_to_date(key, entry, by_hand=2):    # a run that ran out of time can be started again
            attempt(key, f"{entry['title']}, {state or 'No State Given'}", lambda: one_state(entry, state))


# -------------------------------------------------------------------- report

def base_url():
    return (os.environ.get("MIRROR_URL") or "").rstrip("/")


def families(records):
    """{dataset: [records]}. Files copied by state or by year belong to one dataset."""
    groups = {}
    for r in records:
        head, _, leaf = r["key"].partition("/")
        groups.setdefault(head if leaf and head != "NationalRiskIndex" else r["key"], []).append(r)
    return groups


def in_parts(dataset, group):
    """True if the dataset is kept as several files, by state or by year."""
    return group[0]["key"] != dataset


def part(record):
    """FL, or 2026."""
    return record["key"].rpartition("/")[2]


def kind(group):
    return "Year" if part(group[0]).isdigit() else "State"


def files(group):
    """1 file, or 16 files."""
    return f"{len(group)} file" + ("" if len(group) == 1 else "s")


def plain_title(group):
    return group[0]["title"].rsplit(", ", 1)[0]


def problem_lines(problems):
    lines = []
    for dataset, group in families(problems).items():
        if not in_parts(dataset, group) or len(group) <= 3:
            lines += [f"- **{r['title']}**: {r['state']} since {long_date(r['since'])}. {r['note']}" for r in group]
            continue
        for state in sorted({r["state"] for r in group}):
            same = [r for r in group if r["state"] == state]
            names = [part(r) for r in same]
            reason = same[0]["note"] if len({r["note"] for r in same}) == 1 else f"For {names[0]}: {same[0]['note']}"
            lines.append(f"- **{plain_title(group)}**: {files(same)} {state} ({', '.join(names)}). {reason}")
    return lines


def change_line(dataset, group):
    """What changed in one dataset, in one line."""
    if in_parts(dataset, group):
        before, after = (sum(r["change"][k] or 0 for r in group) for k in ("before", "after"))
        fewer = [part(r) for r in group if (r["change"]["after"] or 0) < (r["change"]["before"] or 0)]
        return (f"- **{plain_title(group)}**: {before:,} to {after:,} rows, in {files(group)} by {kind(group).lower()}"
                + (f". Fewer rows than before in {', '.join(fewer)}." if fewer else "."))
    r = group[0]
    c, line = r["change"], f"- **{r['title']}**"
    if c.get("before") and c.get("after"):
        kinds = {"added": "added", "removed": "removed", "edited": "edited", "new_or_edited": "new or edited",
                 "gone_or_edited": "gone or edited"}
        parts = [f"{c[k]:,} {words}" for k, words in kinds.items() if c.get(k)]
        line += f": {c['before']:,} to {c['after']:,} rows" + (f" ({', '.join(parts)})" if parts else "")
    else:
        line += ": new version"
    if c.get("examples"):
        more = c["removed"] - len(c["examples"])
        line += ". Removed: " + "; ".join(c["examples"]) + (f"; and {more:,} more" if more > 0 else "")
        if base_url():
            line += f" ([full records]({base_url()}/{c['removed_file']}))"
        if dataset.rpartition("_v")[0] in USUALLY:
            line += ". " + USUALLY[dataset.rpartition("_v")[0]]
    if c.get("new_columns"):
        line += ". New columns: " + ", ".join(c["new_columns"])
    return line + "."


ARCHIVE_TOLD = "archive-alert.txt"    # in R2: the month the last alert about the Archive was raised


def archive_alert(copied, first_try):
    """Write archive-alert.md when files have no dated copy and the Archive is why.

    Once a month while it lasts. Keys it refuses are reported at once. Anything else may
    only mean it is busy, so that waits for the second try, like a FEMA source does.
    """
    missing = [r for r in copied if not r.get("archive")]
    reason = archive_refusal() if archive_ready() else ""
    if not missing or not (reason or archive_error):
        if ARCHIVE_TOLD in stored() and not missing:
            r2().delete_object(Bucket=bucket(), Key=ARCHIVE_TOLD)
            del stored()[ARCHIVE_TOLD]
        return
    if not reason and first_try:
        return
    month = str(TODAY)[:7]
    if ARCHIVE_TOLD in stored() and r2().get_object(Bucket=bucket(), Key=ARCHIVE_TOLD)["Body"].read().decode().strip() == month:
        return
    lines = [f"{len(missing):,} of {len(copied):,} files have no dated copy at the Internet Archive. "
             "The newest copies in Cloudflare are not affected.", ""]
    if reason:
        lines += ["The Archive does not accept our keys. It said:", "", f"> {reason}", "", "To fix it:", "",
                  "1. Sign in to archive.org with the account made for this, and open https://archive.org/account/s3.php.",
                  "2. Copy both keys. They only work as a pair.",
                  "3. In this repository, go to **Settings > Secrets and variables > Actions** and save them again as "
                  "`IA_ACCESS_KEY` and `IA_SECRET_KEY`.",
                  "4. Go to **Actions > Mirror FEMA Data > Run workflow** and choose **Internet Archive only**. "
                  "It uploads everything that was missed."]
    else:
        lines += ["Its answer to the last upload was:", "", f"> {archive_error}", "",
                  "Every run tries again, so this often clears by itself. To try now, go to "
                  "**Actions > Mirror FEMA Data > Run workflow** and choose **Internet Archive only**."]
    with open("archive-alert.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    put_text(month, ARCHIVE_TOLD)


def report():
    catch_up_archive()
    # A file deleted from the bucket by hand was withdrawn on purpose, so leave it off the page.
    records = [r for r in every_status() if not r.get("captured") or r["file"] in stored()]
    records.sort(key=lambda r: r["title"])
    copied = [r for r in records if r.get("captured")]
    problems = [r for r in records if r.get("state") != "ok"]
    groups = families(copied)
    listed = json.loads(r2().get_object(Bucket=bucket(), Key="catalog.json")["Body"].read()) if "catalog.json" in stored() else []

    # Anything FEMA lists that is not here yet, or is here only in part.
    short = []
    for e in listed:
        group = groups.get(f"{e['name']}_v{e['version']}")
        have = sum(r["rows"] or 0 for r in group or [])
        if not group and not any(r["key"] == f"{e['name']}_v{e['version']}" for r in problems):
            short.append(f"- **{e['title']}**: not copied yet.")
        elif group and in_parts(f"{e['name']}_v{e['version']}", group) and have < 0.999 * (e.get("recordCount") or 0):
            short.append(f"- **{e['title']}**: {have:,} of FEMA's {e['recordCount']:,} rows are copied so far.")

    undated = sum(not r.get("archive") for r in copied)
    if undated and archive_ready():
        short.append(f"- **Dated copies**: {undated:,} of {len(copied):,} files have none at the Internet Archive yet.")

    write_status(copied, groups, problem_lines(problems) + short)
    write_manifest(copied)
    changed = [r for r in copied if (r.get("change") or {}).get("run") == RUN]
    changes = [change_line(d, g) for d, g in families(changed).items()]
    if changes:
        write_changes(changes)

    # Each problem raises one alert, when it first appears. A source that could not be
    # read gets its second try, three days later, before anyone is told.
    first_try = os.environ.get("GITHUB_EVENT_NAME") == "schedule" and TODAY.day in (3, 4, 5, 10, 11, 12)
    fresh = [r for r in problems if not r.get("alerted") and not (r["state"] == "unread" and first_try)]
    alerts = problem_lines(fresh)
    alerts += [change_line(d, g) for d, g in families(changed).items()
               if d.rpartition("_v")[0] in WATCHED and g[0]["change"].get("removed")]
    if alerts:
        with open("alert.md", "w", encoding="utf-8") as f:
            f.write("The mirror found something at FEMA worth a look.\n\n" + "\n".join(alerts)
                    + "\n\nREADME.md explains each kind of alert and what to do about it.\n")
    for r in fresh:
        r["alerted"] = True
        save_status(r)
    archive_alert(copied, first_try)
    say(f"{len(copied)} files, {len(changed)} changed, {len(problems)} need a look, {len(alerts)} in this alert")


def write_status(copied, groups, attention):
    def latest(r):
        return f"[{size_text(r['bytes'])}]({base_url()}/{r['file']})" if base_url() else size_text(r["bytes"])

    def dated(r):
        return f"[{r['captured'][:10]}]({r['archive']})" if r.get("archive") else "not yet"

    out = ["# Mirror Status", "",
           f"Updated {long_date(TODAY)}. {len(copied):,} files, {sum(r.get('rows') or 0 for r in copied):,} rows, "
           f"{size_text(sum(r['bytes'] for r in copied))}. Storage in use: {sum(stored().values()) / 1e9:.1f} of 10 free GB.", ""]
    out += ["## Needs a Look", ""] + attention + [""] if attention else ["Every dataset FEMA lists has a good copy here.", ""]
    retiring = [g[0] for g in groups.values() if g[0].get("retires") and g[0]["state"] != "gone"]
    if retiring:
        out += ["## Retiring Soon", ""]
        out += [f"- **{r['title']}** ({r['key'].split('/')[0]}): FEMA plans to retire it on {long_date(r['retires'])}." for r in retiring]
        out += [""]
    out += ["## Datasets", "", "| Dataset | Rows | Latest Copy | Last Checked | Dated Copy |", "|---|---:|---:|---|---|"]
    for dataset, group in groups.items():
        if in_parts(dataset, group):
            size = size_text(sum(r["bytes"] for r in group))
            out.append(f"| {plain_title(group)}, {files(group)} by {kind(group).lower()}, listed below "
                       f"| {sum(r['rows'] for r in group):,} | {size} | {min(r['checked'] for r in group)} | |")
        else:
            r = group[0]
            version = r["key"].rpartition("_v")[2] if "_v" in r["key"] else str(r.get("version"))[1:]
            rows = f"{r['rows']:,}" if r.get("rows") else "zip file"
            out.append(f"| {r['title']}, v{version} | {rows} | {latest(r)} | {r['checked']} | {dated(r)} |")
    for dataset, group in groups.items():
        if in_parts(dataset, group):
            out += ["", f"## {plain_title(group)}, by {kind(group)}", "",
                    f"| {kind(group)} | Rows | Latest Copy | Dated Copy |", "|---|---:|---:|---|"]
            out += [f"| {part(r)} | {r['rows']:,} | {latest(r)} | {dated(r)} |"
                    for r in sorted(group, key=lambda r: r["key"])]
    out += ["", "## Notice", "", NOTICE, "", PRIVACY, ""]
    with open("STATUS.md", "w", encoding="utf-8") as f:
        f.write("\n".join(out))


def write_manifest(copied):
    kept = ("key", "title", "state", "note", "file", "rows", "bytes", "sha256", "captured", "checked", "fema_refresh",
            "source", "archive")
    with open("manifest.json", "w", encoding="utf-8") as f:
        json.dump({"updated": str(NOW)[:16] + " UTC", "notice": NOTICE, "privacy": PRIVACY,
                   "files": [{k: r.get(k) for k in kept} for r in copied]}, f, indent=1)
    put("manifest.json", "manifest.json")
    put_text("FEMA's open data, copied by DisasterData.IO. An unofficial copy.\nmanifest.json lists every file.\n\n"
             + NOTICE + "\n\n" + PRIVACY + "\n", "README.txt")


def write_changes(changes):
    heading = "# What Changed\n\nEach time FEMA's data differs from the last copy, newest first.\n"
    earlier = ""
    if os.path.exists("CHANGES.md"):
        with open("CHANGES.md", encoding="utf-8") as f:
            earlier = f.read().replace(heading, "", 1)
    with open("CHANGES.md", "w", encoding="utf-8") as f:
        f.write(heading + f"\n## {long_date(TODAY)}\n\n" + "\n".join(changes) + "\n" + earlier)


# ---------------------------------------------------------------------- main

def main(args):
    jobs = {"monthly": collect_monthly, "risk-index": collect_risk_index, "ipaws": collect_ipaws,
            "households": lambda: collect_by_state(HOUSEHOLDS, STATES),
            **{g: functools.partial(collect_by_state, POLICIES, states) for g, states in POLICY_GROUPS.items()}}
    if args == ["report"]:
        work = report
    elif len(args) == 2 and args[0] == "collect" and args[1] in jobs:
        work = jobs[args[1]]
    else:
        sys.exit(__doc__)
    r2()
    archive_refusal()    # say so at the top of the log, and in a practice run too
    try:
        work()
    except Stop as e:
        say(f"::warning::{e}. What was finished is saved, and the next run carries on from here.")
    finally:
        shutil.rmtree(WORK, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv[1:])
