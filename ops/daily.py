"""Mapleknot daily cloud job (GitHub Actions). Idempotent and resumable: all state lives in state/*.json in this repo.

Steps: 1) Amazon check per book (find ASIN by ISBN when unknown; verify the product page; read Best Sellers Rank,
which only appears after a first sale)  2) release up to N new pins (only for books whose Amazon page is verified;
never twice: state/released.json)  3) build site pages + one RSS feed per Pinterest board  4) read Mapleknot's public
Pinterest RSS to count published pins  5) write state/runs.jsonl + report.md.
Usage: python ops/daily.py [--no-network] [--release N]
"""
import datetime as dt, html, json, os, re, sys, time, urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SITE_URL = "https://mapleknotco.github.io/mapleknotco"
PROFILE_RSS = "https://www.pinterest.com/mapleknotbooks/feed.rss"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9", "Accept": "text/html,application/xhtml+xml"}
NOW = dt.datetime.now(dt.timezone.utc)


def P(*a):
    return os.path.join(ROOT, *a)


def load(rel, default):
    try:
        return json.load(open(P(rel), encoding="utf-8"))
    except FileNotFoundError:
        return default


def save(rel, obj):
    tmp = P(rel) + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    os.replace(tmp, P(rel))  # atomic: a crash never leaves half-written state


def fetch(url, tries=3):
    last = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except Exception as e:  # 503 from Amazon is common for bots: back off and retry
            last = e
            time.sleep(6 * (k + 1))
    return getattr(last, "code", 0) or 0, ""


def amazon_check(slug, b, st):
    """Returns status dict; never raises. Unknown = keep holding (safe default)."""
    s = st.get(slug, {})
    forced = load("state/config.json", {}).get("verified_live", {}).get(slug)  # ASIN confirmed Live on the KDP Bookshelf
    if forced:
        s.update({"asin": forced, "live": True})
        s.setdefault("live_since", NOW.date().isoformat())
    asin = s.get("asin") or b.get("asin")
    if not asin:
        code, body = fetch(f"https://www.amazon.com/s?k={b['isbn']}&i=stripbooks")
        if code == 200:
            for m in re.finditer(r'data-asin="(B0[A-Z0-9]{8}|\d{9}[\dX])"', body):
                seg = body[m.start(): m.start() + 4000]
                if b["title"].split(":")[0].lower()[:18] in html.unescape(seg).lower():
                    asin = m.group(1)
                    break
        s["last_search"] = {"at": NOW.isoformat(timespec="seconds"), "http": code, "asin": asin,
                             "blocked": "amazon_bot_check" if (code == 503 or "captcha" in body.lower()[:20000]) else None}
    if asin:
        code, body = fetch(f"https://www.amazon.com/dp/{asin}")
        if "captcha" in body.lower() and len(body) < 20000:  # Amazon bot check: never bypass; result = unknown
            s["last_dp"] = {"at": NOW.isoformat(timespec="seconds"), "http": code, "verified": None, "blocked": "amazon_bot_check"}
            s["asin"] = asin
            st[slug] = s
            return s
        ok = code == 200 and "Mapleknot" in body and b["title"].split(":")[0][:18].lower() in html.unescape(body).lower()
        bsr = re.search(r"Best Sellers Rank:?\s*</span>\s*#?([\d,]+)\s+in\s+Books", body) or re.search(r"#([\d,]+) in Books", body)
        s.update({"asin": asin, "last_dp": {"at": NOW.isoformat(timespec="seconds"), "http": code, "verified": ok}})
        if ok:
            s["live"] = True
            s.setdefault("live_since", NOW.date().isoformat())
        if bsr:
            rank = int(bsr.group(1).replace(",", ""))
            hist = s.setdefault("bsr", [])
            if not hist or hist[-1]["rank"] != rank:
                hist.append({"at": NOW.date().isoformat(), "rank": rank})
            s.setdefault("first_bsr", NOW.date().isoformat())  # a BSR exists only after at least one sale
    st[slug] = s
    return s


def amazon_url(slug, books, st):
    a = st.get(slug, {}).get("asin") or books[slug].get("asin")
    return f"https://www.amazon.com/dp/{a}" if a and st.get(slug, {}).get("live", books[slug].get("asin") is not None) else None


def release(cat, st, cfg, released):
    """Pick up to cfg.daily pins: books live only, round-robin across books, seasonal book first."""
    today = NOW.date().isoformat()
    if sum(1 for v in released.values() if v["date"] == today) >= cfg["daily"]:
        return []
    after = cfg.get("release_after", {})  # e.g. KDP "Publishing": product page verified, buy box not yet
    live = [s for s in cat["books"] if (st.get(s, {}).get("live") or cat["books"][s].get("asin"))
            and NOW.isoformat() >= after.get(s, "")]
    queue = [p for p in cat["pins"] if p["id"] not in released and p["book"] in live]
    order = sorted(live, key=lambda s: (0 if s in cfg.get("priority", []) else 1, s))
    picked, kinds = [], set()
    while queue and len(picked) < cfg["daily"]:
        progress = False
        for s in order:
            cand = [p for p in queue if p["book"] == s and (s, p["kind"]) not in kinds]
            if cand and len(picked) < cfg["daily"]:
                p = cand[0]
                picked.append(p); queue.remove(p); kinds.add((s, p["kind"])); progress = True
        if not progress:
            break
    for p in picked:
        released[p["id"]] = {"date": today, "at": NOW.isoformat(timespec="seconds")}
    return picked


# ---------------- site + feeds ----------------
CSS = """body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#fff8ec;color:#182654}
header{background:#ce3428;color:#fff;padding:14px 20px;display:flex;align-items:center;gap:12px}header img{height:56px}
header a{color:#fff;text-decoration:none;font-weight:800;font-size:28px;letter-spacing:1px}main{max-width:860px;margin:auto;padding:20px}
h1{font-size:30px;margin:10px 0}.btn{display:inline-block;padding:14px 22px;border-radius:999px;font-weight:800;text-decoration:none;margin:6px 8px 6px 0}
.amz{background:#ffd648;color:#182654}.dl{background:#182654;color:#fff}.pin{max-width:100%;border-radius:14px;box-shadow:0 6px 24px #0002}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px}.grid img{width:100%;border-radius:10px}
.note{font-size:14px;color:#55607a}footer{text-align:center;padding:30px;font-size:13px;color:#55607a}"""


def page(title, desc, body, img=None, canon=""):
    v = load("state/config.json", {}).get("pinterest_verify", "")
    meta = f'<meta name="p:domain_verify" content="{html.escape(v)}"/>' if v else ""
    og = f'<meta property="og:image" content="{SITE_URL}/{img}">' if img else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><meta name="description" content="{html.escape(desc)}">{meta}
<meta property="og:type" content="article"><meta property="og:title" content="{html.escape(title)}">
<meta property="og:description" content="{html.escape(desc)}">{og}<meta property="og:site_name" content="Mapleknot">
<link rel="canonical" href="{SITE_URL}/{canon}"><style>{CSS}</style></head><body>
<header><img src="{SITE_URL}/assets/pip.png" alt="Pip the squirrel"><a href="{SITE_URL}/">MAPLEKNOT</a></header><main>{body}</main>
<footer>Mapleknot · bold &amp; easy coloring books · Pip the squirrel hides on every page.<br>
Free printables are for personal and classroom use. Images were created with AI tools and finished by Mapleknot.</footer></body></html>"""


def build(cat, st, released):
    books = cat["books"]
    os.makedirs(P("p"), exist_ok=True)
    os.makedirs(P("feeds"), exist_ok=True)
    rel = [p for p in cat["pins"] if p["id"] in released]
    for p in cat["pins"]:
        b = books[p["book"]]
        url = amazon_url(p["book"], books, st)
        btns = ""
        if p.get("printable"):
            btns += f'<a class="btn dl" href="{SITE_URL}/{p["printable"]}" download>Download the free printable (PDF)</a>'
        btns += (f'<a class="btn amz" href="{url}" rel="noopener">See {html.escape(b["title"])} on Amazon</a>' if url
                 else '<span class="btn amz" style="opacity:.6">Coming soon to Amazon</span>')
        body = (f'<h1>{html.escape(p["title"])}</h1><p>{html.escape(p["description"])}</p>{btns}'
                f'<p><img class="pin" src="{SITE_URL}/{p["image"]}" alt="{html.escape(p["title"])}"></p>'
                f'<p><b>{html.escape(b["title"])}</b> · ages {b["ages"]} · {b["count"]} pictures, one per sheet · Pip the squirrel hides on every page.</p>{btns}'
                f'<p class="note">Colored examples are labelled "example colors"; the book pages are black-and-white line art.</p>')
        open(P("p", p["id"] + ".html"), "w", encoding="utf-8").write(page(p["title"], p["description"], body, p["image"], f"p/{p['id']}.html"))
    cards = "".join(f'<a href="{SITE_URL}/p/{p["id"]}.html"><img src="{SITE_URL}/{p["image"]}" alt="{html.escape(p["title"])}"></a>' for p in reversed(rel))
    shelf = ""
    for s, b in books.items():
        url = amazon_url(s, books, st)
        shelf += (f'<p><b>{html.escape(b["title"])}</b> (ages {b["ages"]}) ' +
                  (f'<a class="btn amz" href="{url}">On Amazon</a>' if url else '<span class="note">coming soon</span>') + '</p>')
    body = ("<h1>Free coloring pages &amp; activities from Mapleknot</h1><p>Bold, easy coloring pages for kids, with Pip the squirrel "
            "hiding on every page. Print a free page tonight, or get the whole book.</p>" + shelf + f'<div class="grid">{cards}</div>')
    open(P("index.html"), "w", encoding="utf-8").write(page("Mapleknot free coloring pages", "Free printable coloring pages and screen-free activities for kids from Mapleknot.", body, None, ""))
    # one RSS feed per board (Pinterest maps each feed to one board)
    feeds = {}
    for s_, b_ in books.items():
        feeds.setdefault(b_.get("feed", s_), []).append(s_)
    for s, members in feeds.items():
        b = books.get(s, books[members[0]])
        items = sorted([p for p in rel if p["book"] in members], key=lambda p: released[p["id"]]["at"])
        x = []
        for p in items:
            when = dt.datetime.fromisoformat(released[p["id"]]["at"]).strftime("%a, %d %b %Y %H:%M:%S +0000")
            link = f"{SITE_URL}/p/{p['id']}.html"
            img = f"{SITE_URL}/{p['image']}"
            x.append(f"<item><title>{html.escape(p['title'])}</title><link>{link}</link><guid isPermaLink=\"true\">{link}</guid>"
                     f"<description>{html.escape(p['description'])}</description><pubDate>{when}</pubDate>"
                     f"<enclosure url=\"{img}\" type=\"image/png\" length=\"{os.path.getsize(P(p['image']))}\"/>"
                     f"<media:content url=\"{img}\" medium=\"image\" type=\"image/png\"/></item>")
        feed = (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>'
                f"<title>Mapleknot: {html.escape(b['board'])}</title><link>{SITE_URL}/</link><description>{html.escape(b['board'])} from Mapleknot</description>"
                + "".join(x) + "</channel></rss>")
        open(P("feeds", f"{s}.xml"), "w", encoding="utf-8").write(feed)


def pinterest_count():
    code, body = fetch(PROFILE_RSS, tries=2)
    return {"http": code, "items": body.count("<item>") if code == 200 else None}


PNG_SIG = bytes([137, 80, 78, 71, 13, 10, 26, 10])
DROP = "https://raw.githubusercontent.com/epicpartyman100-svg/AmazonKDP/main/"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,40}$")
ASIN_RE = re.compile(r"^B0[A-Z0-9]{8}$")


def get_bytes(url):
    req = urllib.request.Request(url, headers={"User-Agent": "mapleknot-site"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def ingest_drop(log):
    """Pull new pins / books / config from the cloud director's public drop (epicpartyman100-svg/AmazonKDP).
    Everything is validated; anything invalid is skipped and logged, never half-applied."""
    try:
        man = json.loads(get_bytes(DROP + "drop/manifest.json"))
    except Exception as e:
        log.append(f"drop: manifest unavailable ({getattr(e, 'code', e)})")
        return
    cat = load("data/pins.json", {})
    cfg = load("state/config.json", {})
    seen = load("state/drops.json", {})
    changed = False
    for slug, b in (man.get("books") or {}).items():
        need = {"title", "ages", "count", "isbn", "board"}
        if ID_RE.match(slug) and need <= set(b) and slug not in cat["books"]:
            if b.get("feed") and b["feed"] not in cat["books"]:
                log.append(f"drop: book {slug} skipped (unknown feed {b['feed']})"); continue
            cat["books"][slug] = {k: b[k] for k in ("title", "ages", "count", "isbn", "board", "feed", "asin") if k in b}
            log.append(f"drop: new book {slug}"); changed = True
    have = {p["id"] for p in cat["pins"]}
    for it in man.get("pins") or []:
        pid = it.get("id", "")
        if pid in have or pid in seen:
            continue
        why = None
        if not ID_RE.match(pid) or it.get("book") not in cat["books"]:
            why = "bad id/book"
        elif not (0 < len(it.get("title", "")) <= 100 and 0 < len(it.get("description", "")) <= 500):
            why = "title/description length"
        if not why:
            try:
                png = get_bytes(DROP + it["image"])
                w, h = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
                if png[:8] != PNG_SIG or (w, h) != (1000, 1500) or len(png) > 6_000_000:
                    why = f"image not a 1000x1500 PNG ({w}x{h})"
                pdf = get_bytes(DROP + it["printable"]) if it.get("printable") else None
                if pdf is not None and (pdf[:4] != b"%PDF" or len(pdf) > 8_000_000):
                    why = "printable not a PDF"
            except Exception as e:
                why = f"download failed {getattr(e, 'code', e)}"
        if why:
            seen[pid] = {"at": NOW.isoformat(timespec="seconds"), "rejected": why}
            log.append(f"drop: pin {pid} rejected: {why}"); continue
        open(P("pins", pid + ".png"), "wb").write(png)
        rec = {k: it[k] for k in ("id", "book", "kind", "title", "description")}
        rec["kind"] = rec.get("kind") or "extra"
        rec["board"] = cat["books"][it["book"]]["board"]
        rec["image"] = f"pins/{pid}.png"
        rec["printable"] = None
        if pdf is not None:
            open(P("printables", pid + ".pdf"), "wb").write(pdf)
            rec["printable"] = f"printables/{pid}.pdf"
        cat["pins"].append(rec); have.add(pid)
        seen[pid] = {"at": NOW.isoformat(timespec="seconds"), "added": True}
        log.append(f"drop: pin {pid} added"); changed = True
    c = man.get("config") or {}
    for slug, asin in (c.get("verified_live") or {}).items():
        if slug in cat["books"] and ASIN_RE.match(str(asin)) and cfg.get("verified_live", {}).get(slug) != asin:
            cfg.setdefault("verified_live", {})[slug] = asin; log.append(f"drop: {slug} verified_live {asin}"); changed = True
    for slug, when in (c.get("release_after") or {}).items():
        if slug in cat["books"] and re.match(r"^\d{4}-\d\d-\d\d(T\d\d:\d\d)?$", str(when)) and cfg.get("release_after", {}).get(slug) != when:
            cfg.setdefault("release_after", {})[slug] = when; log.append(f"drop: {slug} release_after {when}"); changed = True
    if isinstance(c.get("daily"), int) and 1 <= c["daily"] <= 6 and c["daily"] != cfg.get("daily"):
        cfg["daily"] = c["daily"]; log.append(f"drop: daily {c['daily']}"); changed = True
    if isinstance(c.get("priority"), list) and all(x in cat["books"] for x in c["priority"]) and c["priority"] != cfg.get("priority"):
        cfg["priority"] = c["priority"]; log.append(f"drop: priority {c['priority']}"); changed = True
    if changed:
        save("data/pins.json", cat); save("state/config.json", cfg)
    save("state/drops.json", seen)


def main():
    args = sys.argv[1:]
    net = "--no-network" not in args
    if os.path.exists(P("state", "FAIL_TEST")):  # failure-recovery test hook: fail BEFORE touching state
        raise SystemExit("FAIL_TEST present: deliberate failure, state untouched")
    drop_log = []
    if net:
        ingest_drop(drop_log)
        for line in drop_log:
            print(line)
    if "--force" not in args and os.path.exists(P("state", "runs.jsonl")):
        last = open(P("state", "runs.jsonl"), encoding="utf-8").read().strip().splitlines()
        if last and json.loads(last[-1])["at"][:10] == NOW.date().isoformat():
            print("already ran today (UTC): no daily release/checks; early releases applied, site + feeds rebuilt.")
            cat, st, rel = load("data/pins.json", {}), load("state/books_status.json", {}), load("state/released.json", {})
            cfg = load("state/config.json", {})
            for pid in cfg.get("release_now", []):
                p = next((x for x in cat["pins"] if x["id"] == pid), None)
                if p and pid not in rel and st.get(p["book"], {}).get("live"):
                    rel[pid] = {"date": NOW.date().isoformat(), "at": NOW.isoformat(timespec="seconds"), "early": True}
                    print("early release", pid)
            save("state/released.json", rel)
            build(cat, st, rel)
            return
    cat = load("data/pins.json", {})
    cfg = load("state/config.json", {"daily": 4, "priority": ["xmas"]})
    st = load("state/books_status.json", {})
    released = load("state/released.json", {})
    if "--release" in args:
        cfg["daily"] = int(args[args.index("--release") + 1])
    for slug, asin in cfg.get("verified_live", {}).items():  # ASIN confirmed Live (KDP Bookshelf + product page)
        st.setdefault(slug, {}).update({"asin": asin, "live": True})
        st[slug].setdefault("live_since", NOW.date().isoformat())
    checks = {}
    if net:
        for slug, b in cat["books"].items():
            checks[slug] = amazon_check(slug, b, st)
    picked = release(cat, st, cfg, released)
    for pid in cfg.get("release_now", []):  # owner/Claude-approved early release of a specific pin (book page verified)
        p = next((x for x in cat["pins"] if x["id"] == pid), None)
        if p and pid not in released and (st.get(p["book"], {}).get("live") or cat["books"][p["book"]].get("asin")):
            released[pid] = {"date": NOW.date().isoformat(), "at": NOW.isoformat(timespec="seconds"), "early": True}
            picked.append(p)
    build(cat, st, released)
    pin = pinterest_count() if net else {}
    save("state/books_status.json", st)
    save("state/released.json", released)
    rec = {"at": NOW.isoformat(timespec="seconds"), "runner": os.environ.get("GITHUB_RUN_ID", "local"),
           "released_today": [p["id"] for p in picked], "released_total": len(released), "queue_left": len(cat["pins"]) - len(released),
           "books": {s: {k: v for k, v in c.items() if k in ("asin", "live", "first_bsr")} | {"bsr": (c.get("bsr") or [{}])[-1].get("rank")} for s, c in checks.items()},
           "pinterest_profile_rss": pin}
    with open(P("state", "runs.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    # report (posted as a GitHub issue comment by the workflow)
    lines = [f"## Mapleknot daily report {NOW.date()}", "",
             "| Book | Amazon | ASIN | Sales signal (BSR) |", "|---|---|---|---|"]
    for s, b in cat["books"].items():
        c = st.get(s, {})
        bsr = (c.get("bsr") or [{}])[-1].get("rank")
        read_ok = (c.get("last_dp") or {}).get("verified") is True
        sig = f"#{bsr:,} (sold at least 1 copy)" if bsr else ("no rank yet = no sale recorded" if read_ok else "UNAVAILABLE (page not readable today)")
        amz = "live" if c.get("live") else ("live (known ASIN)" if b.get("asin") else "not verified yet")
        if (c.get("last_dp") or {}).get("blocked") or (c.get("last_search") or {}).get("blocked"):
            amz += "; Amazon bot check blocked today's automatic check"
        lines.append(f"| {b['title']} | {amz} | {c.get('asin') or '-'} | {sig} |")
    lines += ["", f"Pins released today: {', '.join(rec['released_today']) or 'none'} · total released {len(released)} · queue {rec['queue_left']}",
              f"Pinterest profile RSS: {pin.get('items')} pins visible (HTTP {pin.get('http')}). 0 means the RSS auto-publish is not connected yet.",
              "Impressions/saves/outbound clicks: need Pinterest analytics access (owner action in README).",
              "Revenue: KDP has no API; a first Best Sellers Rank above = first sale. Expenses: $0 (no ads, free hosting)."]
    open(P("report.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
