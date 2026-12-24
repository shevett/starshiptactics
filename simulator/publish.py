"""The public site: a landing page that lists published runs, each with its replay and its after-action report.

    <work>/site/
        index.html              the landing page, rebuilt from the cards below on every publish
        banner.png
        viewer/index.html       the tactical viewer
        runs/<name>/            metadata.json state.jsonl events.jsonl missiles.jsonl report.html card.json

<work>/site/ is the master copy: it is built here and copied to the web server by hand (the command prints the rsync
line). A run is on the site only if it was published, under one name, so publishing again replaces it; --as gives the
same run a second name, to keep a variant beside it. Nothing here deletes anything on the server.
"""
import datetime
import html
import json
import os
import re
import shutil
from pathlib import Path

import yaml

from . import paths
from .report import write as write_report

TEMPLATES = Path(__file__).resolve().parent / "site"
RUN_FILES = ("metadata.json", "state.jsonl", "events.jsonl", "missiles.jsonl")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def site_dir():
    return paths.work_dir() / "site"


def target():
    """Where the site is copied to (host:directory/), from $STARSHIP_PUBLISH_TO or the one line of <work>/publish.target.
    Kept out of the checkout, so the server's name is not in the repository."""
    t = os.environ.get("STARSHIP_PUBLISH_TO")
    f = paths.work_dir() / "publish.target"
    if not t and f.is_file():
        t = f.read_text().strip()
    return (t.rstrip("/") + "/") if t else None


def check_name(name):
    if not NAME.match(str(name)):
        raise ValueError(f"'{name}' cannot be a published name: use letters, digits, '-', '_' and '.' only")
    return str(name)


def _words(scenario_file, scenario_id):
    """(title, summary) of a scenario: its `title` and `summary` lines, else its id and the comment at the top of the file."""
    text = Path(scenario_file).read_text()
    sc = (yaml.safe_load(text) or {}).get("scenario") or {}
    lead = []
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        lead.append(line.lstrip("#").strip())
    return str(sc.get("title") or scenario_id), " ".join(str(sc.get("summary") or " ".join(lead)).split())


def _span(seconds):
    m = int(round(seconds / 60.0))
    return f"{m // 60} h {m % 60:02d} m" if m >= 60 else f"{m} min"


def card(run, name, title, summary, when):
    """What the landing page says about one run, worked out from the run itself."""
    meta = json.loads((Path(run) / "metadata.json").read_text())
    ships = [o for o in meta["objects"] if o.get("kind") == "ship"]
    left = set()
    with open(Path(run) / "events.jsonl") as f:
        for line in f:
            if '"hyper_departure"' in line:
                left.add(json.loads(line)["actor_id"])
    whole = meta.get("final_integrity") or {}
    sides = []
    for fac in meta.get("factions") or sorted({o.get("faction") for o in ships}):
        mine = [o for o in ships if o.get("faction") == fac]
        classes = {}
        for o in mine:
            classes[o["class"]] = classes.get(o["class"], 0) + 1
        sides.append({"faction": fac, "ships": len(mine),
                      "classes": [{"class": c, "count": n} for c, n in classes.items()],
                      "destroyed": sum(1 for o in mine if whole.get(o["id"], 1.0) <= 0.0),
                      "damaged": sum(1 for o in mine if 0.0 < whole.get(o["id"], 1.0) < 1.0),
                      "withdrew": sum(1 for o in mine if o["id"] in left)})
    return {"name": name, "scenario": meta.get("scenario_id"), "title": title, "summary": summary, "published": when,
            "system": meta.get("system"), "duration_s": meta.get("elapsed_s"), "sides": sides,
            "missiles": (meta.get("missiles") or {}).get("launched", 0)}


def publish(run, name, title, summary, now=None):
    """Put a finished run on the local site under `name` (replacing what was there) and rebuild the landing page."""
    run, name = Path(run), check_name(name)
    for f in RUN_FILES[:3]:
        if not (run / f).is_file():
            raise FileNotFoundError(f"{run} is not a finished run (no {f})")
    write_report(run)
    dest = site_dir() / "runs" / name
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for f in RUN_FILES + ("report.html",):
        if (run / f).is_file():
            shutil.copy2(run / f, dest / f)
    when = (now or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M")
    (dest / "card.json").write_text(json.dumps(card(run, name, title, summary, when), indent=1))
    rebuild()
    return dest


def unpublish(name):
    dest = site_dir() / "runs" / check_name(name)
    if not dest.is_dir():
        raise FileNotFoundError(f"nothing is published as '{name}': the site has {', '.join(published()) or 'no runs'}")
    shutil.rmtree(dest)
    rebuild()


def cards():
    """Every published run's card, newest first."""
    found = []
    for f in sorted((site_dir() / "runs").glob("*/card.json")):
        found.append(json.loads(f.read_text()))
    return sorted(found, key=lambda c: (c.get("published", ""), c["name"]), reverse=True)


def published():
    return [c["name"] for c in cards()]


FACTION_WORDS = {"destroyed": "destroyed", "damaged": "damaged", "withdrew": "withdrew by hyper"}


def _card_html(c):
    e = html.escape
    sides, fates = [], []
    for s in c["sides"]:
        fac = str(s["faction"])
        fleet = ", ".join(f"{k['count']} × {e(str(k['class']).replace('_', ' ').title())}" for k in s["classes"])
        sides.append(f'<li class="side side-{e(fac) if fac in ("red", "blue") else "other"}"><b>{e(fac.upper())}</b><span>{fleet}</span></li>')
        said = [f"{s[k]} {w}" for k, w in FACTION_WORDS.items() if s.get(k)]
        if said:
            fates.append(f"{e(fac.title())}: {', '.join(said)}")
    lost = sum(s.get("destroyed", 0) for s in c["sides"])
    outcome = "; ".join(fates) if fates else "No losses on either side"
    if fates and not lost and not any(s.get("damaged") for s in c["sides"]):
        outcome += " · no losses"
    fired = int(c.get("missiles") or 0)
    name = e(c["name"])
    return f'''    <article class="run">
      <header><span class="tag">SCENARIO {e(str(c.get("scenario") or c["name"]))}</span><time>{e(c.get("published", ""))}</time></header>
      <h3>{e(c["title"])}</h3>
      <p class="summary">{e(c.get("summary") or "")}</p>
      <ul class="forces">{"".join(sides)}</ul>
      <dl class="stats">
        <div><dt>Duration</dt><dd>{e(_span(float(c.get("duration_s") or 0.0)))}</dd></div>
        <div><dt>Missiles</dt><dd>{f"{fired:,} launched" if fired else "none fired"}</dd></div>
        <div class="wide"><dt>Outcome</dt><dd>{outcome}</dd></div>
      </dl>
      <nav><a class="btn go" href="viewer/?run=runs/{name}">&#9654; Watch the replay</a><a class="btn" href="runs/{name}/report.html">After-action report</a></nav>
    </article>'''


def rebuild(now=None):
    """Write the landing page, the banner and the viewer into the local site from the checkout and the cards."""
    site = site_dir()
    (site / "viewer").mkdir(parents=True, exist_ok=True)
    (site / "runs").mkdir(exist_ok=True)
    shutil.copy2(paths.REPO / "viewer" / "index.html", site / "viewer" / "index.html")
    shutil.copy2(TEMPLATES / "banner.png", site / "banner.png")
    all_cards = cards()
    body = "\n".join(_card_html(c) for c in all_cards) or '    <p class="none">No engagements have been published yet.</p>'
    page = (TEMPLATES / "index.html").read_text()
    for key, value in (("{{RUNS}}", body), ("{{COUNT}}", str(len(all_cards))), ("{{NOUN}}", "ENGAGEMENT" if len(all_cards) == 1 else "ENGAGEMENTS"),
                       ("{{UPDATED}}", (now or datetime.datetime.now()).strftime("%Y-%m-%d")),
                       ("{{YEAR}}", str((now or datetime.datetime.now()).year))):
        page = page.replace(key, value)
    (site / "index.html").write_text(page)
    return site / "index.html"


def copy_commands():
    """The lines to copy the local site to the server: a rehearsal first, then the real one. Neither deletes anything there."""
    src, to = f"{site_dir()}/", target() or "<host>:<directory>/"
    return [f"rsync -rtvz --dry-run {src} {to}", f"rsync -rtvz {src} {to}"]
