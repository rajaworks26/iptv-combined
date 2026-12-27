import sys
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from merge_epg import (  # noqa: E402
    country_compatible,
    external_stem_norm,
    merge_source,
    norm_name,
)


class NormTests(unittest.TestCase):
    def test_norm_strips_quality_and_brackets(self):
        self.assertEqual(norm_name("Newsmax TV [1080p]"), "newsmax")
        self.assertEqual(norm_name("PTV Sports [720p]"), "ptvsports")
        self.assertEqual(norm_name("Hallmark Movies & More"), "hallmarkmoviesandmore")

    def test_external_stem(self):
        self.assertEqual(external_stem_norm("Newsmax.TV.HD.us2"), "newsmax")
        self.assertEqual(external_stem_norm("plex.tv.Hallmark.Movies.&.More.plex"),
                         "hallmarkmoviesandmore")
        self.assertEqual(external_stem_norm("ptvsports.pk"), "ptvsports")


class CountryGuardTests(unittest.TestCase):
    def test_wrong_country_blocked(self):
        self.assertFalse(country_compatible("Vision.in", "Vision (India)", "ca"))
        self.assertFalse(country_compatible("DiscoveryScience.us",
                                            "Discovery Science (United States)", "in"))
        self.assertFalse(country_compatible("ARYNews.pk", "ARY News", "ca"))

    def test_same_country_and_fast_allowed(self):
        self.assertTrue(country_compatible("PTVSports.pk", "PTV Sports", "pk"))
        self.assertTrue(country_compatible("abc123hash", "Frasier", "us"))
        self.assertTrue(country_compatible("TRTWorld.tr", "TRT World", "uk"))


class MergeSourceTests(unittest.TestCase):
    def test_name_match_remaps_programmes(self):
        now = datetime.now(timezone.utc)
        start = (now + timedelta(hours=1)).strftime("%Y%m%d%H%M%S %z")
        stop = (now + timedelta(hours=2)).strftime("%Y%m%d%H%M%S %z")
        guide = f"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
<channel id="ptvsports.pk"><display-name>PTV Sports</display-name></channel>
<channel id="news.pk"><display-name>News</display-name></channel>
<programme start="{start}" stop="{stop}" channel="ptvsports.pk">
<title>Cricket</title></programme>
<programme start="{start}" stop="{stop}" channel="news.pk">
<title>Bulletin</title></programme>
</tv>"""
        cache = ROOT / "tests" / "_epg_cache"
        cache.mkdir(exist_ok=True)
        url = "https://example.test/epg-pk.xml"
        import re
        key = re.sub(r"[^A-Za-z0-9]+", "_", url)[-80:]
        (cache / key).write_text(guide, encoding="utf-8")
        try:
            root = ET.Element("tv")
            gained = merge_source(
                root, "test", "pk", url,
                uncovered={"PTVSports.pk@HD", "SomeNews.pk"},
                name_to_ids={"ptvsports": {"PTVSports.pk@HD"}, "news": {"SomeNews.pk"}},
                id_to_name={"PTVSports.pk@HD": "PTV Sports", "SomeNews.pk": "News"},
                lower=now - timedelta(hours=12),
                upper=now + timedelta(hours=72),
                cache_dir=str(cache),
            )
        finally:
            (cache / key).unlink(missing_ok=True)
            cache.rmdir()
        # PTV Sports matched by name; generic "News" must not be guessed.
        self.assertEqual(gained, {"PTVSports.pk@HD"})
        programmes = root.findall("programme")
        self.assertEqual(len(programmes), 1)
        self.assertEqual(programmes[0].get("channel"), "PTVSports.pk@HD")
        self.assertEqual(programmes[0].findtext("title"), "Cricket")


if __name__ == "__main__":
    unittest.main()
