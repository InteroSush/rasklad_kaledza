#!/usr/bin/env python3
"""Downloads the schedule from raspisanie.nikasoft.ru and stores it as small files:

  site/data/index.json   dictionaries (names -> permanent ids), periods, holidays, who is "current"
  site/data/p/<id>.json  one file per NIKA period: timetable, teacher timetable and exchanges

NIKA renumbers groups/teachers in every export, so everything is keyed by NAME through a permanent,
append-only registry (index.json -> names). Old period files are never deleted.
Usage:  python3 scripts/fetch_schedule.py            (download)
        python3 scripts/fetch_schedule.py --file X   (X: NIKA .js file or one of our older JSON files)
"""
import argparse, hashlib, json, os, re, sys, time, urllib.request
from datetime import datetime
from pathlib import Path

BASE = os.environ.get("NIKA_BASE", "https://raspisanie.nikasoft.ru")
SCHEDULE_ID = os.environ.get("SCHEDULE_ID", "25711519")
DATA = Path(__file__).resolve().parent.parent / "site" / "data"
CHUNKS, INDEX = DATA / "p", DATA / "index.json"
META = ["DUALWEEK", "WEEKDAYNUM", "LESSONSINDAY", "FIRSTLESSONNUM", "EXPORT_DATE", "EXPORT_TIME", "LESSON_TIMES", "LESSON_TIMES_BY_DAY"]
KINDS = {"c": "CLASSES", "t": "TEACHERS", "s": "SUBJECTS", "r": "ROOMS", "g": "CLASSGROUPS"}
FIELD = {"s": "s", "t": "t", "c": "c", "g": "g", "r": "r"}      # lesson key -> registry kind
dump = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
norm = lambda s: " ".join(str(s).split())
day = lambda s: datetime.strptime(s, "%d.%m.%Y")

def get(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 schedule-sync"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:
            print(f"GET {url} failed ({attempt + 1}/3): {e}", file=sys.stderr); time.sleep(3)
    sys.exit(f"Could not download {url}")

def parse(raw):
    text = raw.decode("utf-8-sig")
    if text.lstrip().startswith("{"):
        return json.loads(text)
    i = text.index("var NIKA=")
    return json.JSONDecoder().raw_decode(text[text.index("{", i):])[0]

class Registry:
    """name -> permanent id, per kind; only ever grows."""
    def __init__(self, names):
        self.names = names
        self.rev = {k: {v: i for i, v in names[k].items()} for k in names}
    def get(self, kind, name):
        name = norm(name)
        if name not in self.rev[kind]:
            new = str(max((int(i) for i in self.names[kind]), default=-1) + 1)
            self.names[kind][new] = name; self.rev[kind][name] = new
        return self.rev[kind][name]

def write(path, text):
    old = path.read_text(encoding="utf-8") if path.exists() else None
    if old == text: return False
    path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text, encoding="utf-8"); return True

def ingest(nika):
    idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {}
    idx.setdefault("names", {}); idx.setdefault("PERIODS", {}); idx.setdefault("HOLIDAY_TRANSFER", {}); idx.setdefault("courses", {})
    for k in KINDS: idx["names"].setdefault(k, {})
    reg = Registry(idx["names"])
    tr = {k: {nid: reg.get(k, name) for nid, name in nika.get(f, {}).items()} for k, f in KINDS.items()}
    def mp(kind, v):
        return [tr[kind].get(x, x) for x in v] if isinstance(v, list) else tr[kind].get(v, v)
    def lesson(l):
        return {k: (mp(FIELD[k], v) if k in FIELD else v) for k, v in l.items()}
    exp_date = day(nika["EXPORT_DATE"])
    plist = sorted(nika["PERIODS"].items(), key=lambda kv: int(kv[0]))
    def period_of(ds):
        d = day(ds)
        return next((p for p, v in plist if day(v["b"]) <= d <= day(v["e"])), None)
    ex = {"cx": {}, "tx": {}}                       # period -> entity -> date -> lessons
    for key, src, kind in (("cx", "CLASS_EXCHANGE", "c"), ("tx", "TEACH_EXCHANGE", "t")):
        for eid, dates in nika.get(src, {}).items():
            for ds, ls in dates.items():
                p = period_of(ds)
                if p is None:
                    print(f"warning: exchange on {ds} is outside every period, skipped", file=sys.stderr); continue
                ex[key].setdefault(p, {}).setdefault(tr[kind][eid], {})[ds] = {n: lesson(l) for n, l in ls.items()}
    changed = False
    for pid, per in plist:
        new = {"cs": {tr["c"][c]: {k: lesson(l) for k, l in ls.items()} for c, ls in nika["CLASS_SCHEDULE"].get(pid, {}).items()},
               "ts": {tr["t"][t]: {k: lesson(l) for k, l in ls.items()} for t, ls in nika["TEACH_SCHEDULE"].get(pid, {}).items()}}
        path = CHUNKS / f"{pid}.json"
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        for key in ("cx", "tx"):
            merged = {}                              # past days are frozen, today and later are replaced by the new export
            for eid, dates in old.get(key, {}).items():
                for ds, ls in dates.items():
                    if day(ds) < exp_date: merged.setdefault(eid, {})[ds] = ls
            for eid, dates in ex[key].get(pid, {}).items():
                merged.setdefault(eid, {}).update(dates)
            new[key] = merged
        text = dump(new)
        changed |= write(path, text)
        idx["PERIODS"][pid] = {"b": per["b"], "e": per["e"], "fwm": per.get("fwm"), "h": hashlib.sha1(text.encode()).hexdigest()[:8]}
    for k in META:
        if k in nika: idx[k] = nika[k]
        else: idx.pop(k, None)
    idx["HOLIDAY_TRANSFER"].update(nika.get("HOLIDAY_TRANSFER", {}))
    for cid, course in nika.get("CLASS_COURSES", {}).items():
        idx["courses"][tr["c"][cid]] = course
    idx["current"] = {k: sorted(tr[k].values(), key=int) for k in ("c", "t", "r")}
    idx["source"] = nika.get("source") or idx.get("source", "")
    changed |= write(INDEX, dump(idx))
    return changed, len(plist)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--file")
    a = ap.parse_args()
    if a.file:
        raw, name = Path(a.file).read_bytes(), Path(a.file).name
    else:
        name = get(f"{BASE}/check/{SCHEDULE_ID}.html").decode("utf-8-sig").strip()
        if not re.fullmatch(r"[\w.-]+\.js", name): sys.exit(f"Unexpected check response: {name[:80]!r}")
        raw = get(f"{BASE}/static/public/{name}")
    nika = parse(raw)
    for k in ("CLASS_SCHEDULE", "TEACHERS", "CLASSES", "PERIODS"):
        if not nika.get(k): sys.exit(f"Parsed data has no {k}")
    nika.setdefault("source", name)
    changed, n = ingest(nika)
    print(f"{nika['source']}: {'updated' if changed else 'no changes'} ({n} periods in export)")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f: f.write(f"changed={'true' if changed else 'false'}\n")

if __name__ == "__main__":
    main()
