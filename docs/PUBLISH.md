# Publishing runs to the public site

The site is a landing page that lists published runs; each has an interactive replay (the tactical viewer) and its
after-action report. It is plain files, built on this machine and copied to the web server by hand.

    python3 -m simulator publish incursion04               put this run on the site (or replace it), rebuild the landing page
    python3 -m simulator publish incursion04 --as NAME     the same run under a second name, to keep a variant beside it
    python3 -m simulator unpublish NAME                    take a run off, rebuild the landing page
    python3 -m simulator publish                           just rebuild the landing page (after editing its template)
    python3 -m simulator serve --site                      look at the local copy at http://localhost:8000/

`publish` makes sure the stored run is current (it re-runs the simulation if the scenario, its data or the simulator
has changed; `--no-run` publishes the stored run as it is), writes the report, copies the run into the local site,
rebuilds the landing page, and prints the two `rsync` lines that copy the site to the server: a rehearsal and the real
one. Neither deletes anything on the server.

A run is on the site only when it has been published, and under one name, so running a scenario thirty times while
tuning it changes nothing on the site, and publishing it thirty times still leaves one entry.

## Where things are

    <work>/site/                    the master copy of the site (rebuildable; not in git)
        index.html banner.png       the landing page
        viewer/index.html           the viewer, copied from viewer/ in the checkout
        runs/<name>/                metadata.json state.jsonl events.jsonl missiles.jsonl report.html card.json
        runs/<name>/files.html      the files the run was made from, to read; source/ holds them as they are
    <work>/publish.target           one line, host:directory/ — where the site goes (or $STARSHIP_PUBLISH_TO)
    simulator/site/index.html       the landing page's template (design, wording); simulator/site/banner.png

`card.json` is what the landing page says about a run: the scenario's `title` and `summary` (two optional lines under
`scenario:` in its file; without them, the id and the comment at the top of the file), the two sides, how long it
ran, missiles fired, and losses and withdrawals, all taken from the run. Runs are listed newest first. Changing a
title or summary changes the scenario file, so the next publish re-runs the simulation.

## The scenario files page

Each run's card has a "Scenario files" button. The page behind it shows the files the run was made from, grouped as
scenario, system, ships and missiles, and rules: exactly the files named in the run's own record (`metadata.json`,
`source_file_sha256`), copied when it is published. They are per run, so a later change to `classes/ships.yaml` does
not alter what an earlier run is shown to have used. A file that no longer matches the run's record (possible only
with `--no-run`) is left out and named. The files go up as they are, comments included.

## The viewer on the site

The replay shows short captions over the ships as things happen ("Hyper translation · 3 ships", "Accelerating",
"Sensor contact · 4 ships", "Breaking orbit · withdrawing", "Breaking off pursuit", "Made orbit"), folded together when
several ships do the same thing at once; each rides with its ship and fades after a few seconds of playing. A ship
that has made orbit is labelled so, and its orbit is drawn as a faint ring. "Changeover" marks a ship turning over to
brake for its destination. Captions can be turned off, all together or by group, under Display options. Opening a run shows a short welcome tour; a visitor can hide it for that run, or bring it back from Display options, and
the browser remembers these choices. A link can open a run at a moment and playing (which skips the tour): `viewer/?run=runs/<name>&t=13585&speed=60&play=1`.

## Removing a run from the server

`unpublish` removes it from the local site and prints the one `ssh ... rm -r` line for the server. The `rsync` lines
never delete, so until that is run the old folder stays reachable by its address, though nothing links to it.

## The web server

Any server that serves files will do. `state.jsonl` is several megabytes of text and compresses well; with Apache:

    AddType application/x-ndjson .jsonl
    AddType text/plain .yaml
    AddOutputFilterByType DEFLATE application/x-ndjson application/json text/html
