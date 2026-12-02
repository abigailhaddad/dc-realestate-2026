"""
Weekly listing check: one web search per queued sale, recorded as a manual check.

The daily job writes the queue (PRIVATE_OUT/todo.json): high-side house and DC condo flags with no ordinary
explanation and no listing check yet, newly flagged first, then largest price. This script takes the first
--limit of them, asks Claude (with web search) whether each was publicly listed and at what asking price,
and appends the result to CHECKS_DIR/weekly_checks.json, which run_daily.py applies from then on.

The model reports facts (listed? last asking price? taken off the market first? lender sale? a documented cause
like a rebuild?) with source URLs. The verdict comes from those facts by the same rule as listing_checks.py:
  sold at or below the last asking price -> cleared; under 10% above -> normal_bidding; otherwise, or never
  listed, or delisted first -> keep. A claim that the house was listed counts only if at least one of its source
  URLs came back from the search itself; otherwise the verdict is 'unclear' (stays open).

No owner, buyer or seller names are asked for or stored.

    ANTHROPIC_API_KEY=... CHECKS_DIR=... PRIVATE_OUT=... python3 weekly_listing_check.py --limit 15
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date

import manual_checks

HERE = os.path.dirname(os.path.abspath(__file__))
PRIVATE_OUT = os.environ.get("PRIVATE_OUT") or os.path.join(HERE, ".cache", "daily")
MODEL = "claude-opus-5-5"
# Opus 5.5 list prices, per million tokens; web search $10 per 1,000 searches.
PRICE_IN, PRICE_OUT, PRICE_SEARCH = 4.0, 20.0, 0.01
# Spending limits (2026-12-02, first version, no run observed yet): a check is a handful of searches and maybe
# 30-80K tokens of results, so roughly $0.20-0.50. $2 a sale and $15 a run (15 sales) are about 3-4x that.
# Recalibrate after the first runs.
MAX_USD_SALE = 2.0
MAX_USD_RUN = 15.0
OVER_ASK_KEEP = manual_checks.OVER_ASK_KEEP

PLACE = {"DC": "Washington, DC", "ARL": "Arlington, VA", "MD": "Maryland", "FX": "Fairfax County, VA"}

SCHEMA = {
    "type": "object",
    "properties": {
        "listed": {"type": "boolean", "description": "publicly listed for sale (MLS / broker / listing site) before this sale"},
        "last_ask": {"type": ["number", "null"], "description": "last asking price before the sale, dollars"},
        "delisted_before_sale": {"type": "boolean", "description": "taken off the market before it sold (sold off-market after)"},
        "lender_sale": {"type": "boolean", "description": "foreclosure, REO or lender take-back"},
        "explained_by": {"type": ["string", "null"], "description": "a documented ordinary cause for the price (rebuilt or much larger house per the listing, teardown/land sale, bidding war), else null"},
        "data_error": {"type": ["string", "null"], "description": "evidence the recorded price or date is wrong (e.g. listing records show a different sale price), else null"},
        "sale_found": {"type": "boolean", "description": "a source confirms this sale (price and month)"},
        "notes": {"type": "string", "description": "one or two sentences: what the sources show, with dates and prices. No person's name."},
        "sources": {"type": "array", "items": {"type": "string"}, "description": "URLs of the pages that show the facts above"},
    },
    "required": ["listed", "last_ask", "delisted_before_sale", "lender_sale", "explained_by", "data_error",
                 "sale_found", "notes", "sources"],
    "additionalProperties": False,
}


def prompt(c):
    j, _, _ = manual_checks.key_parts(c["key"])
    return (
        f"A public-records screen flagged this home sale as priced far above comparable sales:\n"
        f"  Address: {c['address']} ({PLACE.get(j, c['jurisdiction'])})\n"
        f"  Sale date: {c['date']}\n  Recorded price: ${c['price']:,.0f}\n  Why flagged: {c['flag_reason']}\n\n"
        "Search the web (listing sites, brokerages, MLS-sourced pages, local news) to find out whether the home was "
        "publicly listed before this sale, the last asking price, whether it was taken off the market before it sold, "
        "and anything that explains the price (e.g. the listing shows a rebuilt or much larger house than county records, "
        "a teardown, a bidding war). Also note if listing records show a different sale price or date (a data error).\n"
        "Report only what the pages you found show, with their URLs. If you find nothing, say listed=false and explain "
        "what you searched. Do not include any person's name (owner, buyer, seller, agent) in your answer."
    )


def seen_sources(f, seen_urls):
    """The cited URLs that came back from the search or a fetch (trailing slash ignored)."""
    seen = {s.rstrip("/") for s in seen_urls}
    return [u for u in f["sources"] if u.rstrip("/") in seen]


def verdict(c, f, seen_urls):
    """Same rule as listing_checks.verdict, from the model's facts. Returns (verdict, why)."""
    good = seen_sources(f, seen_urls)
    if f["data_error"] and good:
        return "data_error", f["data_error"]
    if f["lender_sale"] and good:
        return "cleared", "lender sale / foreclosure take-back"
    if f["explained_by"] and good:
        return "explained", f["explained_by"]
    if not f["listed"]:
        return "keep", "no public listing found (possible off-market sale)"
    if not good:
        return "unclear", "said to be listed, but no cited source came back from the search"
    ask = f["last_ask"]
    if f["delisted_before_sale"]:
        if ask and c["price"] > ask:
            return "keep", f"delisted, then sold {100 * (c['price'] / ask - 1):.0f}% above the last asking price"
        return "keep", "delisted before the sale"
    if not ask:
        return "cleared", "publicly listed (asking price not found)"
    over = c["price"] / ask - 1
    if over <= 0:
        return "cleared", "listed; sold at asking" if abs(over) < 0.0005 else f"listed; sold {100 * -over:.1f}% below asking"
    if over < OVER_ASK_KEEP:
        return "normal_bidding", f"listed; sold {100 * over:.1f}% above asking"
    return "keep", f"listed; sold {100 * over:.0f}% above asking"


def check_one(client, c):
    """Run one check. Returns (facts, urls the search returned, cost in dollars)."""
    messages = [{"role": "user", "content": prompt(c)}]
    # The basic tool versions, not the 2026 ones with dynamic filtering: those can pass results through code
    # execution, and the source check below needs every URL to come back in a search or fetch result block.
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 8},
             {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 6}]
    cost, seen = 0.0, set()
    for _ in range(6):  # pause_turn resumes
        r = client.messages.create(model=MODEL, max_tokens=8000, tools=tools, messages=messages,
                                   output_config={"format": {"type": "json_schema", "schema": SCHEMA}})
        u = r.usage
        searches = getattr(getattr(u, "server_tool_use", None), "web_search_requests", 0) or 0
        cost += (u.input_tokens + (getattr(u, "cache_read_input_tokens", 0) or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)) \
            * PRICE_IN / 1e6 + u.output_tokens * PRICE_OUT / 1e6 + searches * PRICE_SEARCH
        for b in r.content:
            d = b.model_dump() if hasattr(b, "model_dump") else dict(b)
            for item in (d.get("content") or []) if isinstance(d.get("content"), list) else []:
                if isinstance(item, dict) and item.get("url"):
                    seen.add(item["url"])
            if isinstance(d.get("content"), dict) and d["content"].get("url"):
                seen.add(d["content"]["url"])
            if d.get("type") == "web_fetch_tool_result" and d.get("url"):
                seen.add(d["url"])
        if cost > MAX_USD_SALE:
            raise RuntimeError(f"over the ${MAX_USD_SALE} limit for one sale (${cost:.2f})")
        if r.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": r.content})
            continue
        if r.stop_reason != "end_turn":
            raise RuntimeError(f"stopped with {r.stop_reason}")
        text = next(b.text for b in reversed(r.content) if b.type == "text")
        return json.loads(text), seen, cost
    raise RuntimeError("still paused after 6 resumes")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=15)
    a = ap.parse_args(argv)
    import anthropic
    client = anthropic.Anthropic()

    todo = json.load(open(os.path.join(PRIVATE_OUT, "todo.json")))
    checks = manual_checks.load_checks()
    todo = [c for c in todo if manual_checks.lookup(checks, c) is None]
    batch = todo[: a.limit]
    path = os.path.join(manual_checks.CHECKS_DIR, "weekly_checks.json")
    recorded = json.load(open(path)) if os.path.exists(path) else []
    today, spent, results, failed = date.today().isoformat(), 0.0, [], []
    for c in batch:
        if spent > MAX_USD_RUN - MAX_USD_SALE:
            failed.append((c, f"skipped: run spending limit (${MAX_USD_RUN}) nearly reached"))
            continue
        try:
            f, seen, cost = check_one(client, c)
        except Exception as e:  # one failed check is reported, not recorded as a verdict
            failed.append((c, f"{type(e).__name__}: {e}"))
            continue
        spent += cost
        v, why = verdict(c, f, seen)
        j, pid, d = manual_checks.key_parts(c["key"])
        e = {"jurisdiction": j, "id": pid, "sale_date": d, "address": c["address"], "price": c["price"],
             "screen": c["screen"], "verdict": v, "why": why, "listed": f["listed"], "last_ask": f["last_ask"],
             "delisted_before_sale": f["delisted_before_sale"], "notes": f["notes"], "sources": f["sources"],
             "sources_seen_in_search": seen_sources(f, seen), "checked": today, "model": MODEL,
             "cost_usd": round(cost, 3)}
        recorded.append(e)
        results.append(e)
        with open(path, "w") as fh:  # save after each check so a later failure loses nothing
            json.dump(recorded, fh, indent=1)
        print(f"{v:15} ${c['price']:>12,.0f} {c['address'][:45]:45} {why} (${cost:.2f})", flush=True)

    open_ = [e for e in results if e["verdict"] not in manual_checks.EXPLAINED]
    L = [f"# Weekly listing check, {today}", "",
         f"Checked {len(results)} of {len(todo)} sales waiting for a listing check "
         f"({len(batch)} taken this week, newest flags first); {len(failed)} failed. Spent ${spent:.2f}.", "",
         f"**Still open after the search: {len(open_)}**", ""]
    for e in open_:
        L.append(f"- **{e['address']}**, {e['sale_date']}, ${e['price']:,.0f} ({e['screen']}): {e['verdict']}, {e['why']}. "
                 f"{e['notes']} " + " ".join(f"<{u}>" for u in e["sources"]))
    L += ["", "Explained by the search:", ""]
    L += [f"- {e['address']}, {e['sale_date']}: {e['verdict']}, {e['why']}" for e in results if e not in open_]
    if failed:
        L += ["", "Failed (not recorded; retried next week):", ""] + [f"- {c['address']}: {why}" for c, why in failed]
    report = "\n".join(L) + "\n"
    with open(os.path.join(PRIVATE_OUT, "weekly_report.md"), "w") as fh:
        fh.write(report)
    print(report)
    return 1 if failed and not results else 0


if __name__ == "__main__":
    sys.exit(main())
