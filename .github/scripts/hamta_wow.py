"""Hämtar WoW Forever-statistik för gängets karaktärer från Blizzards officiella API.

Kräver en gratis API-klient från https://develop.battle.net (client credentials).
Repo-secrets: BLIZZARD_CLIENT_ID och BLIZZARD_CLIENT_SECRET. Saknas de avslutas
skriptet utan fel, så arbetsflödet inte går rött innan Erik lagt in nycklarna.

Forever har inga realms: karaktären heter förnamn-efternamn, namespace profile-forever-eu.
API:t är inte officiellt dokumenterat än, så varje del hämtas för sig och fel loggas
utan att stoppa resten. Karaktärer syns först från level 10, efter en utloggning.

Resultat:
- council/data/wow/<slug>.json: senaste profilen + historik (bara räknare som ändrats per dag)
- council/data/wow-topplista.md: gänget rankat per räknare + vad som hänt senaste 7 dagarna
"""
import base64
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
REGION = os.environ.get("WOW_REGION", "eu")
API = os.environ.get("WOW_API", f"https://{REGION}.api.blizzard.com")
TOKEN_URL = os.environ.get("WOW_TOKEN_URL", "https://oauth.battle.net/token")
NAMESPACE = f"profile-forever-{REGION}"
LOCALE = "en_GB"
ROOT = Path(os.environ.get("WOW_ROOT", "."))
GANGET = ROOT / "council/gänget.md"
OUT = ROOT / "council/data/wow"
TOPP = ROOT / "council/data/wow-topplista.md"
HISTORY_DAYS = 120

# Delarna vi hämtar utöver grundprofilen (sökväg efter /profile/wow/character/<slug>).
PARTS = {
    "statistics": "/achievements/statistics",
    "achievements": "/achievements",
    "professions": "/professions",
    "mounts": "/collections/mounts",
    "pets": "/collections/pets",
    "titles": "/titles",
    "pvp": "/pvp-summary",
    "quests": "/quests/completed",
    "equipment": "/equipment",
}


def characters():
    """Karaktärsnamn ur avsnittet 'WoW Forever' i gänget.md (rader '- Förnamn Efternamn')."""
    text = GANGET.read_text(encoding="utf-8")
    m = re.search(r"\*\*WoW Forever-karaktärer[^\n]*\n(.*?)(?:\n\n|\Z)", text, re.S)
    if not m:
        return []
    return [re.sub(r"\s*\(.*\)\s*$", "", line[2:]).strip()
            for line in m.group(1).splitlines() if line.startswith("- ")]


def slug(name):
    return "-".join(name.lower().split())


def token(cid, secret):
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    req = urllib.request.Request(TOKEN_URL, data=b"grant_type=client_credentials",
                                 headers={"Authorization": f"Basic {auth}", "User-Agent": UA,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["access_token"]


def get(tok, path):
    url = (f"{API}/profile/wow/character/{path}?"
           + urllib.parse.urlencode({"namespace": NAMESPACE, "locale": LOCALE}))
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:  # nätverksfel ska inte stoppa resten
        return 0, str(e)
    finally:
        time.sleep(0.2)


def name_of(x):
    if isinstance(x, dict):
        return x.get("name") or x.get("type") or x.get("display_string")
    return x


def flatten_stats(data):
    """{'Deaths / Falling deaths': 14, ...} ur categories → sub_categories → statistics."""
    out = {}

    def walk(cat, prefix):
        label = f"{prefix}{cat.get('name', '?')}"
        for s in cat.get("statistics") or []:
            q = s.get("quantity")
            if isinstance(q, (int, float)):
                out[f"{label} / {s.get('name', s.get('id'))}"] = q
        for sub in cat.get("sub_categories") or []:
            walk(sub, f"{label} / ")

    for c in (data or {}).get("categories") or []:
        walk(c, "")
    return out


def summarize(raw):
    p = raw.get("profile") or {}
    s = {
        "name": " ".join(x for x in (p.get("name"), p.get("surname")) if x) or None,
        "level": p.get("level"),
        "class": name_of(p.get("character_class")),
        "race": name_of(p.get("race")),
        "faction": name_of(p.get("faction")),
        "guild": name_of(p.get("guild")),
        "ruleset": name_of(p.get("ruleset")),
        "itemLevel": p.get("equipped_item_level") or p.get("average_item_level"),
        "achievementPoints": p.get("achievement_points"),
        "lastLogin": p.get("last_login_timestamp"),
    }
    prof = raw.get("professions") or {}
    skills = {}
    for group in ("primaries", "secondaries"):
        for pr in prof.get(group) or []:
            for tier in pr.get("tiers") or [pr]:
                lvl = tier.get("skill_points")
                if lvl is not None:
                    skills[name_of(pr.get("profession"))] = lvl
    s["professions"] = skills
    s["mounts"] = len((raw.get("mounts") or {}).get("mounts") or [])
    s["pets"] = len((raw.get("pets") or {}).get("pets") or [])
    s["titles"] = [name_of(t) for t in (raw.get("titles") or {}).get("titles") or []]
    pvp = raw.get("pvp") or {}
    s["honorableKills"] = pvp.get("honorable_kills")
    s["questsCompleted"] = len((raw.get("quests") or {}).get("quests") or []) or None
    ach = raw.get("achievements") or {}
    s["achievementsCompleted"] = ach.get("total_quantity")
    s["equipment"] = [{"slot": name_of(i.get("slot")), "name": i.get("name"),
                       "quality": name_of(i.get("quality")), "level": (i.get("level") or {}).get("value")}
                      for i in (raw.get("equipment") or {}).get("equipped_items") or []]
    return s


def counters(summary, stats):
    """Allt som kan jämföras över tid: statistikfliken + några profilsiffror."""
    c = dict(stats)
    for k in ("level", "achievementPoints", "mounts", "pets", "honorableKills", "questsCompleted"):
        if isinstance(summary.get(k), (int, float)):
            c[f"Profil / {k}"] = summary[k]
    for prof, lvl in (summary.get("professions") or {}).items():
        c[f"Profil / yrke {prof}"] = lvl
    return c


def update_history(old, today, now_counters):
    """Historik som lista av {date, changed}: bara räknare som ändrats sedan förra dagen."""
    hist = [h for h in (old or {}).get("history") or [] if h.get("date") != today]
    state = {}
    for h in hist:
        state.update(h.get("changed") or {})
    changed = {k: v for k, v in now_counters.items() if state.get(k) != v}
    if changed or not hist:
        hist.append({"date": today, "changed": changed})
    cutoff = (datetime.fromisoformat(today) - timedelta(days=HISTORY_DAYS)).date().isoformat()
    # Slå ihop det som är äldre än gränsen till en baslinje så att historiken inte växer för evigt.
    base, keep = {}, []
    for h in hist:
        (base.update(h["changed"]) if h["date"] < cutoff else keep.append(h))
    if base:
        keep.insert(0, {"date": cutoff, "changed": base, "baseline": True})
    return keep


def state_at(hist, day):
    st = {}
    for h in hist:
        if h["date"] <= day:
            st.update(h["changed"])
    return st


def fmt(v):
    return f"{int(v):,}".replace(",", " ") if float(v).is_integer() else f"{v:,.1f}".replace(",", " ")


def topplista(players, today):
    """Markdown med gänget rankat per räknare och skillnader senaste 7 dagarna."""
    week_ago = (datetime.fromisoformat(today) - timedelta(days=7)).date().isoformat()
    lines = [
        "# WoW Forever: gänget i siffror (genereras av hamta_wow.py, redigera inte för hand)",
        "",
        f"Hämtat {today} från Blizzards Profile API (namespace {NAMESPACE}). Rådata i `council/data/wow/`.",
        "Räknare som är 0 skickas inte av API:t, så en karaktär som saknas i en rad har 0 (eller inte startat).",
        "",
        "## Karaktärerna",
        "| Karaktär | Level | Klass | Ras | Item level | Achievement points | Mounts | Senast inloggad |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for p in players:
        s = p["summary"]
        last = (datetime.fromtimestamp(s["lastLogin"] / 1000, timezone.utc).strftime("%Y-%m-%d")
                if s.get("lastLogin") else "")
        lines.append(f"| {p['name']} | {s.get('level') or ''} | {s.get('class') or ''} | {s.get('race') or ''} | "
                     f"{s.get('itemLevel') or ''} | {s.get('achievementPoints') or ''} | {s.get('mounts') or ''} | {last} |")
    lines.append("")

    now = {p["name"]: state_at(p["history"], today) for p in players}
    # Bara karaktärer som har en snapshot från minst en vecka sedan kan jämföras över veckan.
    old_enough = {p["name"] for p in players if any(h["date"] <= week_ago for h in p["history"])}
    before = {p["name"]: state_at(p["history"], week_ago) for p in players if p["name"] in old_enough}
    has_week = len(old_enough) >= 2
    keys = sorted({k for st in now.values() for k in st})

    def section(title, values):
        rows = []
        for k in keys:
            vals = {n: v[k] for n, v in values.items() if v.get(k)}
            if len(vals) < 2:  # kräver minst två att jämföra
                continue
            ranked = sorted(vals.items(), key=lambda kv: -kv[1])
            rows.append(f"| {k} | " + ", ".join(f"{n} {fmt(v)}" for n, v in ranked) + " |")
        if rows:
            lines.extend([f"## {title}", "| Räknare | Rankning (högst först) |", "|---|---|", *rows, ""])

    if has_week:
        delta = {n: {k: now[n].get(k, 0) - before[n].get(k, 0) for k in keys} for n in before}
        section(f"Senaste 7 dagarna ({week_ago} till {today})", delta)
    else:
        lines.extend(["## Senaste 7 dagarna", "Inte nog med historik än (dagliga snapshots började nyss).", ""])
    section("Totalt", now)
    TOPP.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    cid, secret = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not cid or not secret:
        print("BLIZZARD_CLIENT_ID/BLIZZARD_CLIENT_SECRET saknas, hoppar över WoW Forever.")
        return 0
    names = characters()
    if not names:
        print("Inga WoW Forever-karaktärer i council/gänget.md.")
        return 0
    tok = token(cid, secret)
    OUT.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()
    players = []
    for name in names:
        sl = slug(name)
        path = urllib.parse.quote(sl)
        raw, status = {}, {}
        st, raw["profile"] = get(tok, path)
        status["profile"] = st
        if st != 200:
            print(f"{name}: profil {st} (syns först från level 10 efter utloggning)")
        else:
            for key, suffix in PARTS.items():
                st, data = get(tok, path + suffix)
                status[key] = st
                raw[key] = data if st == 200 else None
        file = OUT / f"{sl}.json"
        old = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
        if status["profile"] != 200 and old:
            # Behåll gammal data om Blizzard tillfälligt svarar fel.
            old["lastError"] = {"date": today, "status": status}
            file.write_text(json.dumps(old, ensure_ascii=False, indent=1), encoding="utf-8")
            players.append({"name": name, "summary": old["summary"], "history": old["history"]})
            continue
        if status["profile"] != 200:
            continue
        summary = summarize(raw)
        stats = flatten_stats(raw.get("statistics"))
        history = update_history(old, today, counters(summary, stats))
        doc = {"name": name, "slug": sl, "fetchedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "status": status, "summary": summary, "statistics": stats, "history": history}
        file.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        players.append({"name": name, "summary": summary, "history": history})
        print(f"{name}: level {summary.get('level')}, {len(stats)} räknare, status {status}")
    if players:
        topplista(players, today)
    return 0


if __name__ == "__main__":
    sys.exit(main())
