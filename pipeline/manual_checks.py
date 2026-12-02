"""
Manual (web-search) checks of flagged sales, applied to every screen's candidates.

The checks live outside this public repository: a list of flagged homes, even
with no names, should not be published. run_daily.py reads them from CHECKS_DIR
(default pipeline/.cache), which the daily job points at the private repo's
checks/ folder.

Files in CHECKS_DIR (all optional; a missing file means no checks of that kind):
  listing_checks.json            DC house sales (read by listing_checks.py too)
  pattern_checks.json            DC pattern screens (OTR 'Unusual', comps both ways, resold lower)
  maryland_listing_checks.json   Montgomery + Prince George's
  fairfax_listing_checks.json    Fairfax
  arlington_notes.json           Arlington
  weekly_checks.json             checks added by weekly_listing_check.py, any jurisdiction

A check is matched to a candidate by jurisdiction, property id and sale date,
whatever screen flagged the sale: it is a check of the sale, not of the screen.
"""
from __future__ import annotations

import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKS_DIR = os.environ.get("CHECKS_DIR") or os.path.join(HERE, ".cache")

# Verdicts that give the sale an ordinary explanation. Anything else
# (keep, keep_low_priority, possible_data_error, unclear) leaves it open.
OVER_ASK_KEEP = 0.10  # same as listing_checks.py
EXPLAINED = {"cleared", "normal_bidding", "bidding_war", "normal_bidding_or_flip", "explained",
             "probably_explained", "data_error", "set_aside"}


def _load(name):
    p = os.path.join(CHECKS_DIR, name)
    if not os.path.exists(p):
        return []
    return json.load(open(p))


def _dc_listing_verdict(e):
    """The verdict listing_checks.py would give a DC listing-check entry, without the sale price
    (sold-over-ask needs the price; those entries stay open here and are classified in
    listing_checks.py, which has it)."""
    if e.get("lender_sale"):
        return "cleared"
    if e.get("explained_by"):
        return "explained"
    if not e.get("listed") or e.get("delisted_before_sale"):
        return "keep"
    return None  # listed: depends on price vs ask


def load_checks():
    """{(jurisdiction, id, sale_date): check} with check = {verdict, notes, sources, checked, file}."""
    out = {}

    def add(j, pid, date, verdict, e, file):
        out[(j, pid.strip(), date)] = {"verdict": verdict, "notes": e.get("notes", ""),
                                       "sources": e.get("sources", []), "checked": e.get("checked", ""),
                                       "file": file, "last_ask": e.get("last_ask")}

    for e in _load("listing_checks.json"):
        add("DC", e["ssl"], e["sale_date"], _dc_listing_verdict(e), e, "listing_checks.json")
    for e in _load("pattern_checks.json"):
        if e.get("ssl"):
            add("DC", e["ssl"], e["sale_date"], e.get("verdict"), e, "pattern_checks.json")
        else:  # a few early condo checks were recorded by address only (no id, no date)
            out[("DC-ADDR", norm_addr(e["address"]), "")] = {
                "verdict": e.get("verdict"), "notes": e.get("notes", ""), "sources": e.get("sources", []),
                "checked": e.get("checked", ""), "file": "pattern_checks.json", "last_ask": None}
    for e in _load("maryland_listing_checks.json"):
        add("MD", e["acct"], e["sale_date"], e.get("verdict"), e, "maryland_listing_checks.json")
    for e in _load("fairfax_listing_checks.json"):
        add("FX", e["parid"], e["sale_date"], e.get("verdict"), e, "fairfax_listing_checks.json")
    for e in _load("arlington_notes.json"):
        add("ARL", e["rpc"], e["sale_date"], e.get("verdict"), e, "arlington_notes.json")
    for e in _load("weekly_checks.json"):  # newest wins: weekly checks can revisit an old one
        add(e["jurisdiction"], e["id"], e["sale_date"], e.get("verdict"), e, "weekly_checks.json")
    return out


def norm_addr(a):
    """'100 EXAMPLE ST SW # 1 WASHINGTON DC 20000' and '100 EXAMPLE ST SW #1' -> '100 EXAMPLE ST SW #1'."""
    a = re.split(r"\s+WASHINGTON\b", (a or "").upper())[0]
    return re.sub(r"\s+", " ", re.sub(r"#\s*", "#", a)).strip()


def key_parts(key):
    """('DC'|'ARL'|'MD'|'FX', property id, sale date) from a run_daily candidate key."""
    parts = key.split("|")
    j, date, pid = parts[0], parts[-1], parts[-2]
    return j, pid.split("-")[0].strip(), date


def lookup(checks, cand):
    """The check recorded for this candidate's sale, or None."""
    j, pid, date = key_parts(cand["key"])
    hit = checks.get((j, pid, date))
    if hit is None and j == "DC":
        hit = checks.get(("DC-ADDR", norm_addr(cand.get("address")), ""))
    return hit


def apply(cands, checks):
    """Mark candidates explained by a recorded check (in place); return how many changed."""
    n = 0
    for c in cands:
        chk = lookup(checks, c)
        if chk and chk["verdict"] is None:  # DC entry, publicly listed: same rule as listing_checks.verdict()
            ask, price = chk.get("last_ask"), c.get("price")
            over = price / ask - 1 if ask and price else None
            chk = {**chk, "verdict": "cleared" if over is None or over <= 0 else
                   "normal_bidding" if over < OVER_ASK_KEEP else "keep"}
        c["manual_check"] = chk["verdict"] if chk else None
        if chk and not c["explained"] and chk["verdict"] in EXPLAINED:
            c["explained"] = True
            c["reason"] = f"manual check ({chk['checked'] or 'undated'}): {chk['verdict']}: {chk['notes']}"[:400]
            n += 1
    return n
