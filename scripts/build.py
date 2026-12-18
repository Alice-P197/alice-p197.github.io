#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the hub page from data/hub.json + live GitHub data + site probes.

Usage:
    GITHUB_TOKEN=... python scripts/build.py
Outputs:
    index.html             rendered page
    data/hub-data.json     live snapshot (stats / sites / latest releases)

The build is fail-closed: if repos or releases cannot be fetched, or most site
probes fail, it exits non-zero without touching index.html / hub-data.json.
"""
import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_PATH = os.path.join(ROOT, "data", "hub.json")
TPL_PATH = os.path.join(ROOT, "scripts", "template.html")
OUT_HTML = os.path.join(ROOT, "index.html")
SNAPSHOT = os.path.join(ROOT, "data", "hub-data.json")
API = "https://api.github.com"
UA = "alice-p197-hub-builder"
TZ_CN = dt.timezone(dt.timedelta(hours=8))
CST = dt.datetime.now(TZ_CN)
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
TL_LIMIT = 40


def esc(s):
    return html.escape(str(s or ""), quote=True)


def to_cn(iso):
    """UTC ISO timestamp -> UTC+8 ISO string (for consistent display & sorting)."""
    if not iso:
        return ""
    try:
        d = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(TZ_CN).isoformat()
    except Exception:  # noqa: BLE001
        return iso


def md(iso_cn):
    return (iso_cn or "")[5:10] or "--"


def _wait_for(e, attempt):
    hdr = e.headers or {}
    ra = hdr.get("Retry-After")
    if ra:
        try:
            return min(60, max(1, int(ra)))
        except ValueError:
            pass
    if hdr.get("X-RateLimit-Remaining") == "0":
        try:
            return min(70, max(1, int(hdr.get("X-RateLimit-Reset")) - int(time.time()) + 1))
        except (TypeError, ValueError):
            pass
    return 2 + attempt * 3


def api_get(path):
    url = API + path
    last = None
    for attempt in range(5):
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Authorization": "Bearer " + TOKEN} if TOKEN else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                return None
            if e.code in (403, 429, 502, 503, 504):
                wait = _wait_for(e, attempt)
                print("  api retry %s %s -> %ss" % (e.code, path, wait), file=sys.stderr)
                time.sleep(wait)
                continue
            raise
        except Exception as e:  # noqa: BLE001 - transient network issues
            last = e
            time.sleep(2 + attempt * 2)
    raise last


def fetch_repos(owner):
    repos, page = [], 1
    while True:
        batch = api_get("/users/%s/repos?per_page=100&type=owner&sort=pushed&page=%d" % (owner, page))
        if not isinstance(batch, list) or not batch:
            raise SystemExit("GitHub API returned no repos (page %d); refusing to publish an empty hub" % page)
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    # public, real repos only: never leak private repos into the public page,
    # and "-" is an empty placeholder repo
    def keep(r):
        return (r.get("name") and r["name"] not in ("-",) and not r.get("private")
                and (r.get("visibility") or "public") == "public")
    pub = [r for r in repos if keep(r)]
    if not pub:
        raise SystemExit("no public repos returned; aborting")
    if len(pub) != len(repos):
        print("      skipped %d private/placeholder repos" % (len(repos) - len(pub)))
    return pub


def fetch_releases(owner, repo):
    data = api_get("/repos/%s/%s/releases?per_page=100" % (owner, repo))
    if data is None:
        return []
    if not isinstance(data, list):
        raise RuntimeError("unexpected releases payload for " + repo)
    return sorted([x for x in data if not x.get("draft")],
                  key=lambda x: x.get("published_at") or x.get("created_at") or "", reverse=True)


_OPENER_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_OPENER_PROXY = urllib.request.build_opener()


def probe(url):
    """Return (live: bool, status). status 403/429/0/str means unknown."""
    last = None
    for opener in (_OPENER_DIRECT, _OPENER_PROXY):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (hub-probe)"})
            with opener.open(req, timeout=15) as r:
                return 200 <= r.status < 400, r.status
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                return False, e.code
            return False, e.code
        except Exception as e:  # noqa: BLE001
            last = e
    return False, str(last)[:80] if last else 0


def site_url(owner, repo, meta, repo_obj):
    if meta.get("url", "").startswith(("http://", "https://")):
        return meta["url"]
    hp = ((repo_obj or {}).get("homepage") or "").strip()
    if hp.startswith(("http://", "https://")):
        # normalise the <owner>.github.io host casing, keep other custom domains
        return re.sub(r"^https?://[^/]+\.github\.io(?=/|$)",
                      "https://%s.github.io" % owner.lower(), hp, flags=re.I)
    if repo.lower() == owner.lower() + ".github.io":
        return "https://%s.github.io/" % owner.lower()
    return "https://%s.github.io/%s/" % (owner.lower(), repo)


def render_products(cfg, repos_by, rel_by, sites_by, gh):
    groups = cfg.get("product_groups", [])
    out = []
    for g in groups:
        items = [p for p in cfg["products"] if p.get("group") == g["id"]]
        if not items:
            continue
        cards = []
        for p in items:
            repo = p["repo"]
            rels = rel_by.get(repo, [])
            site = sites_by.get(repo)
            links = []
            if site:
                links.append((p.get("site_label") or "官网", site["url"], "primary"))
            if rels:
                links.append(("下载", "%s/%s/releases" % (gh, repo), "" if links else "primary"))
            links.append(("源码", "%s/%s" % (gh, repo), "" if links else "primary"))
            for e in p.get("extra", []):
                links.append((e["label"], e["url"], ""))
            if p.get("badge"):
                badge = p["badge"]
            elif rels and rels[0].get("tag_name"):
                badge = rels[0]["tag_name"] + (" · " + p["platform"] if p.get("platform") else "")
            else:
                badge = ""
            primary_u = links[0][1]
            search = " ".join([p["name"], repo, p.get("desc", ""), badge, g["name"]])
            lk = "".join('<a class="%s" href="%s" target="_blank" rel="noopener">%s</a>' % (
                "primary" if cls == "primary" else "", esc(u), esc(lbl)) for lbl, u, cls in links)
            cards.append(
                '<article class="pcard" data-s="%s" data-t="%s" data-k="产品" data-u="%s">'
                '<div class="p-top"><span class="pid">%s</span><span class="p-ver">%s</span></div>'
                '<h4 class="p-name">%s</h4>'
                '<div class="p-repo">%s</div>'
                '<p class="p-desc">%s</p>'
                '<div class="p-links">%s</div>'
                '</article>' % (
                    esc(search), esc(p["name"]), esc(primary_u), esc(p["id"]), esc(badge),
                    esc(p["name"]), esc(repo), esc(p.get("desc", "")), lk))
        out.append(
            '<div class="pgroup rv">'
            '<div class="pg-head"><h3 class="pg-name">%s</h3><span class="pg-en">%s</span>'
            '<span class="pg-line"></span><span class="pg-cnt">%d</span></div>'
            '<div class="pgrid">%s</div></div>' % (
                esc(g["name"]), esc(g.get("en", "")), len(items), "".join(cards)))
    return "\n".join(out)


def render_sites(sites):
    cards = []
    for i, s in enumerate(sites):
        live = s["live"]
        st = '<span class="st"><i></i>LIVE</span>' if live else '<span class="st off"><i></i>OFFLINE</span>'
        disp = s["url"].replace("https://", "").replace("http://", "").rstrip("/")
        if disp.startswith("alice-p197.github.io"):
            disp = disp[len("alice-p197.github.io"):] or "/"
        cards.append(
            '<a class="site" href="%s" target="_blank" rel="noopener" data-s="%s" data-t="%s" data-k="站点" data-u="%s">'
            '<div class="site-top"><span>S-%02d</span>%s</div>'
            '<div class="site-name">%s</div>'
            '<div class="site-path">%s</div>'
            '<div class="site-desc">%s</div></a>' % (
                esc(s["url"]), esc(" ".join([s["name"], s["desc"], s["url"]])), esc(s["name"]),
                esc(s["url"]), i + 1, st, esc(s["name"]), esc(disp), esc(s["desc"])))
    return "\n".join(cards)


def render_repos(cfg, repos, gh):
    titles = cfg.get("repo_titles", {})
    by_name = {r["name"]: r for r in repos}
    seen = set()
    blocks = []
    for cat, names in cfg.get("repo_categories", {}).items():
        items = []
        for n in names:
            if n in by_name and n not in seen:
                items.append(by_name[n])
                seen.add(n)
        if items:
            blocks.append((cat, items))
    extra = sorted([r for r in repos if r["name"] not in seen],
                   key=lambda r: r.get("pushed_at") or "", reverse=True)
    if extra:
        blocks.append(("其他", extra))

    chips = ['<button class="fchip on" type="button" aria-pressed="true" data-filter="all">全部<i>%d</i></button>' % len(repos)]
    html_blocks = []
    for i, (cat, items) in enumerate(blocks):
        cid = "cat-%d" % i
        short = cat.split(" · ")[0] if " · " in cat else cat
        chips.append('<button class="fchip" type="button" aria-pressed="false" data-filter="%s" title="%s">%s<i>%d</i></button>' % (
            cid, esc(cat), esc(short), len(items)))
        rows = []
        for r in items:
            name = r["name"]
            title = titles.get(name) or name
            desc = r.get("description") or ""
            url = "%s/%s" % (gh, name)
            lang = r.get("language") or ""
            pushed = to_cn(r.get("pushed_at"))
            rows.append(
                '<a class="row" href="%s" target="_blank" rel="noopener" data-s="%s" data-t="%s" data-k="仓库" data-u="%s">'
                '<span class="cn"><span class="nm">%s</span><span class="repo">%s</span></span>'
                '<span class="meta"><span class="lang" title="主要语言">%s</span>'
                '<span class="date" title="最近更新 %s">%s</span></span></a>' % (
                    esc(url), esc(" ".join([title, name, desc, lang])), esc(title), esc(url),
                    esc(title), esc(name), esc(lang), esc(pushed[:10] or ""), esc(md(pushed))))
        html_blocks.append(
            '<div class="catblock rv" data-cat="%s">'
            '<div class="cathead"><span class="dot"></span><h3>%s</h3><span class="n">%d 个仓库</span><span class="rule"></span></div>'
            '<div class="rows">%s</div></div>' % (cid, esc(cat), len(items), "".join(rows)))
    return "".join(chips), "\n".join(html_blocks)


def render_timeline(events, titles, limit=TL_LIMIT):
    shown = events[:limit]
    groups = []
    cur = None
    for e in shown:
        ym = (e["date"] or "")[:7]
        if ym != cur:
            cur = ym
            groups.append([ym, []])
        groups[-1][1].append(e)
    out = []
    for ym, items in groups:
        try:
            y, m = ym.split("-")
            label = "%s 年 %s 月" % (y, m.lstrip("0"))
        except Exception:  # noqa: BLE001
            label = ym
        rows = []
        for e in items:
            nm = e["name"] or e["tag"]
            rtitle = titles.get(e["repo"]) or e["repo"]
            rows.append(
                '<a class="titem" href="%s" target="_blank" rel="noopener" data-s="%s" data-t="%s" data-k="发布" data-u="%s">'
                '<span class="tdate">%s</span><span class="trepo" title="%s">%s</span>'
                '<span class="tname" title="%s">%s</span><span class="ttag">%s</span></a>' % (
                    esc(e["url"]), esc(" ".join([rtitle, e["repo"], nm, e["tag"]])), esc(nm),
                    esc(e["url"]), esc(md(e["date"])), esc(e["repo"]), esc(rtitle),
                    esc(nm), esc(nm), esc(e["tag"])))
        out.append('<div class="tmonth"><b>%s</b><span class="n">%d 条</span><span class="line"></span></div>%s' % (
            esc(label), len(items), "".join(rows)))
    return "\n".join(out)


def main():
    cfg = json.load(open(CFG_PATH, encoding="utf-8"))
    owner = cfg["brand"]["github"]
    gh = "https://github.com/" + owner
    titles = cfg.get("repo_titles", {})
    release_exclude = set(cfg.get("release_exclude", []))

    print("[1/4] fetching repos for", owner)
    repos = fetch_repos(owner)
    repos_by = {r["name"]: r for r in repos}
    print("      repos:", len(repos), "(public)")

    print("[2/4] fetching releases")
    rel_by, failures = {}, []
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(fetch_releases, owner, r["name"]): r["name"] for r in repos}
        for f in cf.as_completed(futs):
            name = futs[f]
            try:
                rel_by[name] = f.result()
            except Exception as e:  # noqa: BLE001
                failures.append((name, str(e)[:80]))
    if failures:
        raise SystemExit("releases fetch failed for %d repo(s): %s — aborting" % (len(failures), failures[:5]))
    for name in release_exclude:
        rel_by[name] = []
    total_releases = sum(len(v) for v in rel_by.values())
    print("      releases:", total_releases)

    print("[3/4] building sites & probing")
    prev_live = {}
    if os.path.exists(SNAPSHOT):
        try:
            prev_live = {x["repo"]: x.get("live") for x in json.load(open(SNAPSHOT, encoding="utf-8")).get("sites", [])}
        except Exception:  # noqa: BLE001
            prev_live = {}
    site_metas = cfg.get("sites", {})
    self_repo = (owner + ".github.io").lower()
    ordered = [(repo, meta) for repo, meta in site_metas.items() if repo.lower() != self_repo]
    known = {repo.lower() for repo, _ in ordered}
    for r in repos:
        if r.get("has_pages") and r["name"].lower() not in known and r["name"].lower() != self_repo:
            desc = (r.get("description") or "").strip()
            ordered.append((r["name"], {"name": r["name"], "desc": desc.split("。")[0][:60]}))
    sites = []
    for repo, meta in ordered:
        url = site_url(owner, repo, meta, repos_by.get(repo))
        sites.append({"repo": repo, "name": meta.get("name") or repo, "desc": meta.get("desc", ""),
                      "url": url, "live": False, "status": 0})
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(probe, s["url"]): s for s in sites}
        for f in cf.as_completed(futs):
            s = futs[f]
            ok, status = f.result()
            s["status"] = status
            if ok:
                s["live"] = True
            elif status in (403, 429, 0) or isinstance(status, str):
                # unknown (blocked / timeout): fall back to the previous snapshot
                s["live"] = bool(prev_live.get(s["repo"], False))
    unknown = sum(1 for s in sites if s["status"] in (403, 429, 0) or isinstance(s["status"], str))
    if sites and unknown > len(sites) // 2:
        raise SystemExit("site probe failed for %d/%d sites — aborting" % (unknown, len(sites)))
    live_n = sum(1 for s in sites if s["live"])
    print("      sites: %d (live %d, unknown %d)" % (len(sites), live_n, unknown))
    sites_by_repo = {s["repo"]: s for s in sites}
    for s in sites:
        if not s["live"]:
            print("      OFFLINE:", s["url"], s["status"])

    # releases: one row per repo (its latest release) for the timeline
    latest_events = []
    for name, rels in rel_by.items():
        if not rels:
            continue
        x = rels[0]
        latest_events.append({
            "repo": name, "tag": x.get("tag_name") or "",
            "name": (x.get("name") or x.get("tag_name") or "").strip(),
            "date": to_cn(x.get("published_at") or x.get("created_at") or ""),
            "url": x.get("html_url") or ("%s/%s/releases" % (gh, name)),
        })
    latest_events.sort(key=lambda e: e["date"], reverse=True)

    # config sanity warnings
    missing_products = [p["repo"] for p in cfg["products"] if p["repo"] not in repos_by]
    if missing_products:
        print("      WARN products with no public repo:", missing_products)
    all_cat = [n for names in cfg.get("repo_categories", {}).values() for n in names]
    missing_cats = [n for n in all_cat if n not in repos_by]
    if missing_cats:
        print("      WARN categorized repos missing:", missing_cats)

    print("[4/4] rendering")
    token = {
        "TITLE": esc(cfg["brand"]["title"]),
        "DESC": esc("%s：%d 个产品、%d 个在线站点、%d 个公开仓库、%d 次发布。" % (
            cfg["brand"].get("title") or cfg["brand"]["name"], len(cfg["products"]), live_n, len(repos), total_releases)),
        "BRAND_NAME": esc(cfg["brand"]["name"]),
        "BRAND_TITLE": esc(cfg["brand"].get("title") or cfg["brand"]["name"]),
        "BRAND_EN": esc(cfg["brand"].get("en", "")),
        "HEADLINE_HTML": re.sub(r"([A-Za-z0-9]+)$", r"<em>\1</em>", esc(cfg["brand"].get("headline", ""))),
        "GITHUB_URL": esc(gh),
        "GITHUB_HANDLE": esc(owner),
        "YEAR": str(CST.year),
        "WX_NAME": esc(cfg["wechat"]["name"]),
        "WX_ID": esc(cfg["wechat"]["id"]),
        "WX_DESC": esc(cfg["wechat"].get("desc", "")),
        "WX_TAGS": "".join("<span>%s</span>" % esc(t) for t in cfg["wechat"].get("tags", [])),
        "WX_AVATAR": esc(cfg["wechat"].get("avatar", "assets/wechat-avatar.jpg")),
        "WX_QR": esc(cfg["wechat"].get("qr", "assets/wechat-qr.png")),
        "STAT_REPOS": str(len(repos)),
        "STAT_SITES": str(live_n),
        "STAT_RELEASES": str(total_releases),
        "STAT_UPDATED_LONG": CST.strftime("%Y-%m-%d"),
        "STAT_PRODUCTS": str(len(cfg["products"])),
        "PRODUCTS_HTML": render_products(cfg, repos_by, rel_by, sites_by_repo, gh),
        "SITE_LIVE": str(live_n),
        "SITE_CNT": str(len(sites)),
        "SITE_CNT_TEXT": ("%d 个 · 全部在线" % len(sites)) if live_n == len(sites) else ("%d / %d 在线" % (live_n, len(sites))),
        "SITES_HTML": render_sites(sites),
        "REPO_FILTERS": None,
        "REPOS_HTML": None,
        "REPO_CNT": str(len(repos)),
        "REL_CNT": str(total_releases),
        "REL_SHOWN": str(min(TL_LIMIT, len(latest_events))),
        "TIMELINE_HTML": render_timeline(latest_events, titles, TL_LIMIT),
        "UPDATED_FULL": CST.strftime("%Y-%m-%d %H:%M") + "（UTC+8）",
    }
    chips, blocks = render_repos(cfg, repos, gh)
    token["REPO_FILTERS"] = chips
    token["REPOS_HTML"] = blocks

    tpl = open(TPL_PATH, encoding="utf-8").read()
    need = set(re.findall(r"\{\{(\w+)\}\}", tpl))
    missing = sorted(need - set(token))
    if missing:
        raise SystemExit("template tokens missing in build.py: %s" % missing)
    page = re.sub(r"\{\{(\w+)\}\}", lambda m: token[m.group(1)], tpl)

    snap = {
        "generated_at": CST.isoformat(timespec="seconds"),
        "owner": owner,
        "stats": {"repos": len(repos), "sites": len(sites), "sites_live": live_n,
                  "releases": total_releases, "products": len(cfg["products"])},
        "sites": [{"repo": s["repo"], "url": s["url"], "live": s["live"], "status": s["status"]} for s in sites],
        "latest": [{k: e[k] for k in ("repo", "tag", "name", "date")} for e in latest_events[:20]],
        "repos": [{"name": r["name"], "pushed_at": r.get("pushed_at"), "language": r.get("language"),
                   "has_pages": r.get("has_pages"), "releases": len(rel_by.get(r["name"], []))} for r in repos],
    }
    os.makedirs(os.path.dirname(SNAPSHOT), exist_ok=True)
    tmp_html, tmp_snap = OUT_HTML + ".tmp", SNAPSHOT + ".tmp"
    open(tmp_html, "w", encoding="utf-8", newline="\n").write(page)
    json.dump(snap, open(tmp_snap, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp_html, OUT_HTML)
    os.replace(tmp_snap, SNAPSHOT)
    print("done: repos=%d sites=%d/%d live releases=%d repos_with_release=%d -> index.html (%d bytes)" % (
        len(repos), live_n, len(sites), total_releases, len(latest_events), os.path.getsize(OUT_HTML)))


if __name__ == "__main__":
    main()
