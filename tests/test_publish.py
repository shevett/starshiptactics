import datetime
import json
import tempfile
import unittest
from pathlib import Path

from simulator import cli, paths
from simulator import publish as site

from .helpers import REPO, unit, write_scenario


class Publish(unittest.TestCase):
    def tearDown(self):
        paths.set_work(None)

    def test_publish_lists_a_run_once_and_unpublish_takes_it_off(self):
        with tempfile.TemporaryDirectory() as d:
            scen = write_scenario(d, scenario={"duration_s": 20, "title": "Tea & <cakes>", "summary": "A quiet one."},
                                  units=[unit("a"), unit("b", faction="blue", count=2, pos=(2e8, 0, 0))])
            work = Path(d) / "work"
            go = ["--work", str(work), "publish", str(scen), "--root", str(REPO)]
            self.assertEqual(cli.main(go), 0)                       # no run yet: it runs the simulation first
            root = work.resolve() / "site"
            run = root / "runs" / "t"
            for f in ("metadata.json", "state.jsonl", "events.jsonl", "report.html", "card.json"):
                self.assertTrue((run / f).is_file(), f)
            self.assertTrue((root / "viewer" / "index.html").is_file() and (root / "banner.png").is_file())
            card = json.loads((run / "card.json").read_text())
            self.assertEqual((card["title"], card["summary"], card["scenario"]), ("Tea & <cakes>", "A quiet one.", "t"))
            self.assertEqual([(s["faction"], s["ships"]) for s in card["sides"]], [("red", 1), ("blue", 2)])
            page = (root / "index.html").read_text()
            self.assertIn("Tea &amp; &lt;cakes&gt;", page)          # scenario text cannot inject markup
            self.assertNotIn("<cakes>", page)
            self.assertIn('href="viewer/?run=runs/t"', page)
            self.assertIn('href="runs/t/report.html"', page)
            self.assertNotIn("{{", page)
            # the viewer resolves ?run= against its own folder's parent, which is where runs/ is
            self.assertIn('new URL("../" + run', (root / "viewer" / "index.html").read_text())

            (run / "stale.txt").write_text("left over")
            self.assertEqual(cli.main(go), 0)                       # again: still one folder, and it is replaced whole
            self.assertEqual(site.published(), ["t"])
            self.assertFalse((run / "stale.txt").exists())

            self.assertEqual(cli.main(go + ["--as", "t-variant"]), 0)
            self.assertEqual(sorted(site.published()), ["t", "t-variant"])
            self.assertEqual(cli.main(go + ["--as", "../escape"]), 2)
            self.assertEqual(cli.main(["--work", str(work), "unpublish", "t"]), 0)
            self.assertEqual(site.published(), ["t-variant"])
            self.assertNotIn("runs/t/report.html", (root / "index.html").read_text())
            self.assertEqual(cli.main(["--work", str(work), "unpublish", "t"]), 2)
            self.assertEqual(cli.main(["--work", str(work), "publish"]), 0)      # no scenario: just the landing page

    def test_newest_first_and_the_copy_never_deletes(self):
        with tempfile.TemporaryDirectory() as d:
            paths.set_work(d)
            for name, when in (("old", "2026-01-01 09:00"), ("new", "2026-03-01 09:00")):
                run = site.site_dir() / "runs" / name
                run.mkdir(parents=True)
                (run / "card.json").write_text(json.dumps({"name": name, "title": name, "published": when, "sides": []}))
            self.assertEqual(site.published(), ["new", "old"])
            page = site.rebuild(datetime.datetime(2026, 3, 2)).read_text()
            self.assertLess(page.index("runs/new/"), page.index("runs/old/"))
            self.assertIn("UPDATED 2026-03-02", page)
            for line in site.copy_commands():
                self.assertNotIn("--delete", line)
            self.assertIn("--dry-run", site.copy_commands()[0])

    def test_a_scenario_without_a_title_uses_its_id_and_leading_comment(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.yaml"
            f.write_text("# First line,\n# second line.\nscenario:\n  id: x\n")
            self.assertEqual(site._words(f, "x"), ("x", "First line, second line."))


if __name__ == "__main__":
    unittest.main()
