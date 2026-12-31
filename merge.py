"""Normalize vendor exports and reduce a tenant event set in a stable order."""

import json
import re
import unicodedata
from collections import defaultdict
from datetime import UTC, date, datetime
from hashlib import sha256
from itertools import combinations
from typing import Annotated, Literal

from nicknames import NickNamer
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

RISK = {"Low": 1, "Moderate": 2, "High": 3, "Very High": 4}
MEASURES = {"CBP", "GSD", "EED"}
NAMES = NickNamer()
Text = Annotated[str, Field(min_length=1, max_length=160)]
Source = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,48}$")]


def digest(obj):
    return sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not value.tzinfo:
        raise ValueError("timezone required")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        raise ValueError("date required")
    return date.fromisoformat(value).isoformat()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    @field_validator("*", mode="before")
    @classmethod
    def valid_text(cls, v):
        if isinstance(v, str) and (
            "\0" in v or any(0xD800 <= ord(c) <= 0xDFFF for c in v)
        ):
            raise ValueError("invalid text")
        return v


class Preferences(Model):
    phone: StrictBool | None = None
    sms: StrictBool | None = None
    do_not_contact: StrictBool | None = None


class Member(Model):
    member_key: Text
    first_name: Text | None = None
    last_name: Text | None = None
    sex: Text | None = None
    birth_year: int | None = Field(None, ge=1850, le=date.today().year)
    preferred_language: Text | None = None
    phone: Text | None = None
    care_manager: Text | None = None
    risk_level: Literal["Low", "Moderate", "High", "Very High"] | None = None
    open_gaps: list[Literal["CBP", "GSD", "EED"]] | None = None
    last_contact_at: str | None = None
    last_contact_outcome: Text | None = None
    contact_prefs: Preferences | None = None
    deceased_date: str | None = None


class Claim(Model):
    member_key: Text
    code: Text
    service_date: str
    received_date: str
    note: str | None = Field(None, max_length=500)


class Outcome(Model):
    member_key: Text
    last_contact_at: str
    last_contact_outcome: Text


def normalize(kind, raw, snapshot):
    row = (
        {"member": Member, "claim": Claim, "outcome": Outcome}[kind]
        .model_validate(raw)
        .model_dump(exclude_none=True)
    )
    if kind == "claim":
        for field in ("service_date", "received_date"):
            day(row[field])
        if row["received_date"] < row["service_date"]:
            raise ValueError("date order")
        row["code"] = row["code"].upper()
        row.pop("note", None)
        stamp = row["service_date"]
    else:
        if "last_contact_at" in row:
            row["last_contact_at"] = utc(row["last_contact_at"])
        elif "last_contact_outcome" in row:
            raise ValueError("contact time required")
        if "deceased_date" in row:
            day(row["deceased_date"])
        if "open_gaps" in row:
            row["open_gaps"] = sorted(set(row["open_gaps"]))
        if kind == "member" and len(row) < 2:
            raise ValueError("empty update")
        if kind == "outcome":
            return row["last_contact_at"], row
        stamp = snapshot
    return utc(stamp + "T00:00:00Z"), row


def clean(s):
    return "".join(
        c for c in unicodedata.normalize("NFKC", s).casefold() if c.isalnum()
    )


def related(a, b):
    return a == b or a in NAMES.nicknames_of(b) or b in NAMES.nicknames_of(a)


def groups(profiles, review):
    # Only join complete cliques. A weak bridge must never join two families.
    blocks = defaultdict(list)
    by_name = defaultdict(list)
    for alias, r in profiles.items():
        first, last = clean(r.get("first_name", "")), clean(r.get("last_name", ""))
        phone = re.sub(r"\D", "", r.get("phone", ""))
        year = r.get("birth_year")
        if not (first and last and year):
            review.add(alias)
            continue
        if len(phone) >= 10:
            blocks[last, phone, year].append((alias, first, r.get("sex")))
        by_name[first, last, year].append((alias, phone))
    neighbors = {a: {a} for a in profiles}
    for block in blocks.values():
        if len(block) > 30:
            review.update(a for a, _, _ in block)
            continue
        for (a, x, s), (b, y, t) in combinations(block, 2):
            if related(x, y) and s and s == t:
                neighbors[a].add(b)
                neighbors[b].add(a)
            else:
                review.update((a, b))
    for block in by_name.values():
        if len(block) > 1 and (
            len(set(p for _, p in block)) > 1 or len(block[0][1]) < 10
        ):
            review.update(a for a, _ in block)
    for a, cluster in neighbors.items():
        if any(neighbors[b] != cluster for b in cluster):
            review.update(cluster)
            yield [a]
        elif a == min(cluster):
            yield sorted(cluster)


def reduce_events(events):
    members, claims, contacts = defaultdict(list), defaultdict(list), defaultdict(list)
    review, seen = set(), set()
    profiles = defaultdict(dict)
    for e in events:
        a = e["source"], e["member_key"]
        row = e["payload"]
        when = utc(e["event_time"])
        kind = e["kind"]
        if kind == "claim":
            claims[a].append(row)
            continue
        identity = (a, when, kind)
        if identity in seen:
            review.add(a)
        seen.add(identity)
        if kind == "member":
            members[a].append((when, e["fingerprint"], row))
            profiles[a].update(row)
        if row.get("last_contact_at"):
            contacts[a].append(
                (
                    row["last_contact_at"],
                    e["fingerprint"],
                    row.get("last_contact_outcome"),
                )
            )
    for aliases in groups(profiles, review):
        ordered = sorted(item for a in aliases for item in members[a])
        merged, prefs = {}, {}
        gap_day = None
        death = None
        for when, _, row in ordered:
            merged.update(row)
            if "open_gaps" in row:
                gap_day = when[:10]
            if "deceased_date" in row:
                death = min(death or row["deceased_date"], row["deceased_date"])
            for k, v in row.get("contact_prefs", {}).items():
                prefs[k] = (
                    (prefs.get(k, False) or v)
                    if k == "do_not_contact"
                    else (prefs.get(k, True) and v)
                )
        latest = max(
            (x for a in aliases for x in contacts[a]), default=(None, None, None)
        )
        gaps = set(merged.get("open_gaps", []))
        qualifying = {
            r["code"]
            for a in aliases
            for r in claims[a]
            if gap_day
            and gap_day < r["service_date"]
            and gap_day[:4] == r["service_date"][:4]
            and r["code"] in MEASURES
        }
        disputed = bool(review.intersection(aliases))
        merged.update(
            member_key=aliases[0][1],
            source=aliases[0][0],
            snapshot_date=ordered[-1][0][:10],
            last_contact_at=latest[0],
            last_contact_outcome=latest[2],
            contact_prefs=prefs,
            deceased_date=death,
            needs_review=disputed,
            closed_by_claim=sorted(gaps & qualifying),
            open_gaps=sorted(gaps - qualifying),
        )
        merged["outreach_eligible"] = bool(
            merged["open_gaps"]
            and not disputed
            and not death
            and prefs.get("do_not_contact") is False
            and prefs.get("phone")
            and merged.get("phone")
        )
        yield aliases, merged
