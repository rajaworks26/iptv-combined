"""Merge extra public XMLTV guides into the generated EPG.

The iptv-org grabber only covers channels that have a guide mapping in
guides.json, which left final coverage near 43%. This step fills the gaps
from other free public guides (i.mjh.nz FAST guides, epgshare01,
iptv-epg.org, open-epg) by:

1. exact tvg-id match, then
2. unique normalized channel-name match (external channel id stem or
   display-name), remapping programmes onto our tvg-id.

Only channels with no programmes yet are filled, so existing guide data is
never duplicated or overwritten. Name matches are country-guarded: a guide
from one country is not attached to a channel identified as another
country. Ambiguous names (matching more than one of our channels) and
generic names are skipped rather than guessed.
"""

import argparse
import collections
import gzip
import io
import json
import re
import shutil
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

# (label, country code or "", url). Order matters: most authoritative
# (exact-id FAST guides) first, broad community guides after.
EXTRA_SOURCES = [
    ("mjh Pluto US", "us", "https://i.mjh.nz/PlutoTV/us.xml.gz"),
    ("mjh Pluto CA", "ca", "https://i.mjh.nz/PlutoTV/ca.xml.gz"),
    ("mjh Samsung US", "us", "https://i.mjh.nz/SamsungTVPlus/us.xml.gz"),
    ("mjh Samsung CA", "ca", "https://i.mjh.nz/SamsungTVPlus/ca.xml.gz"),
    ("mjh Samsung IN", "in", "https://i.mjh.nz/SamsungTVPlus/in.xml.gz"),
    ("mjh Plex US", "us", "https://i.mjh.nz/Plex/us.xml.gz"),
    ("mjh Plex CA", "ca", "https://i.mjh.nz/Plex/ca.xml.gz"),
    ("mjh Roku", "", "https://i.mjh.nz/Roku/all.xml.gz"),
    ("tubi", "us", "https://raw.githubusercontent.com/BuddyChewChew/app-m3u-generator/main/playlists/tubi_epg.xml"),
    ("epgshare US2", "us", "https://epgshare01.online/epgshare01/epg_ripper_US2.xml.gz"),
    ("epgshare CA2", "ca", "https://epgshare01.online/epgshare01/epg_ripper_CA2.xml.gz"),
    ("epgshare IN1", "in", "https://epgshare01.online/epgshare01/epg_ripper_IN1.xml.gz"),
    ("epgshare IN4", "in", "https://epgshare01.online/epgshare01/epg_ripper_IN4.xml.gz"),
    ("epgshare UK1", "uk", "https://epgshare01.online/epgshare01/epg_ripper_UK1.xml.gz"),
    ("epgshare PLEX1", "", "https://epgshare01.online/epgshare01/epg_ripper_PLEX1.xml.gz"),
    ("epgshare Asian TV", "ca", "https://epgshare01.online/epgshare01/epg_ripper_ASIANTELEVISION1.xml.gz"),
    ("epgshare AMC", "", "https://epgshare01.online/epgshare01/epg_ripper_AMCCHANNELS1.xml.gz"),
    # iptv-epg.org US file is ~324 MB compressed for ~30k local variants;
    # deliberately excluded. PK/IN/CA are kept.
    ("iptv-epg PK", "pk", "https://iptv-epg.org/files/epg-pk.xml.gz"),
    ("iptv-epg IN", "in", "https://iptv-epg.org/files/epg-in.xml.gz"),
    ("iptv-epg CA", "ca", "https://iptv-epg.org/files/epg-ca.xml.gz"),
    ("open-epg India", "in", "https://www.open-epg.com/files/india.xml.gz"),
]

MAX_SOURCE_BYTES = 80 * 1024 * 1024
COUNTRIES = {"us", "ca", "in", "pk"}
GENERIC_NAMES = {
    "news", "sports", "movies", "movie", "music", "kids", "general",
    "entertainment", "documentary", "comedy", "drama", "action", "family",
    "lifestyle", "travel", "food", "history", "science", "nature",
    "weather", "business", "local", "public", "education", "culture",
    "animation", "classic", "retro", "world", "international", "one",
    "plus", "extra", "prime", "gold", "star", "zee", "sony", "colors",
    "dd", "ptv", "geo", "ary", "hum", "sun", "cbc", "ctv", "global",
    "city", "abc", "nbc", "cbs", "fox", "pbs", "cnn", "bbc", "sky",
    "hbo", "mtv", "espn", "tsn", "dazn", "vision", "capital", "alert",
    "goal", "live", "channel",
}
NAME_COUNTRY_HINTS = {
    "india": "in", "canada": "ca", "united states": "us", "usa": "us",
    "pakistan": "pk", "uk": "uk", "united kingdom": "uk",
}


def norm_name(name):
    cleaned = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", (name or "").lower())
    cleaned = re.sub(
        r"\b(hd|sd|fhd|uhd|4k|2160p|1080p|720p|576p|480p|live|tv|channel|"
        r"east|west|pacific|atlantic|national)\b",
        "",
        cleaned,
    )
    cleaned = cleaned.replace("&", "and").replace("+", "plus")
    return re.sub(r"[^a-z0-9]+", "", cleaned)


def id_country(tvg_id):
    match = re.search(r"\.([a-z]{2})(?:@|$)", (tvg_id or "").lower())
    return match.group(1) if match else ""


def name_country_hint(name):
    for hint in re.findall(r"\(([^)]*)\)", (name or "").lower()):
        if hint.strip() in NAME_COUNTRY_HINTS:
            return NAME_COUNTRY_HINTS[hint.strip()]
    return ""


def country_compatible(tvg_id, channel_name, source_country):
    if not source_country:
        return True
    hint = name_country_hint(channel_name)
    if hint and hint != source_country:
        return False
    own = id_country(tvg_id)
    if own in COUNTRIES and source_country != own:
        return False
    return True


def external_stem_norm(external_id):
    stem = (external_id or "").lower()
    stem = re.sub(r"^plex\.tv\.", "", stem)
    parts = re.split(r"[.\-_ ]+", stem)
    while parts and parts[-1] in COUNTRIES | {"uk", "gb", "us2", "ca2", "plex", "es", "hd", "sd"}:
        parts.pop()
    return norm_name(" ".join(parts))


def parse_timestamp(value):
    value = (value or "").strip()
    try:
        return datetime.strptime(value, "%Y%m%d%H%M%S %z")
    except ValueError:
        try:
            return datetime.strptime(value[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def open_source(url, cache_dir=None):
    """Return a binary stream of (decompressed) XMLTV for a source URL."""
    if cache_dir:
        key = re.sub(r"[^A-Za-z0-9]+", "_", url)[-80:]
        cached = Path(cache_dir) / key
        if cached.exists() and cached.stat().st_size > 100:
            raw = cached.read_bytes()
            return io.BytesIO(gzip.decompress(raw) if url.endswith(".gz") else raw)
    # Some guide hosts intermittently return HTTP 500 (iptv-epg.org did for
    # its PK/CA files during a build); retry the open a few times before
    # giving up on the source.
    response = None
    last_error = None
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            response = urllib.request.urlopen(request, timeout=120)
            break
        except Exception as error:
            last_error = error
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    if response is None:
        raise last_error
    length = response.headers.get("Content-Length")
    if length and int(length) > MAX_SOURCE_BYTES:
        response.close()
        raise ValueError(f"source too large: {int(length)} bytes")
    if url.endswith(".gz"):
        return gzip.GzipFile(fileobj=response)
    return response


def merge_source(root, label, source_country, url, uncovered, name_to_ids,
                 id_to_name, lower, upper, cache_dir=None):
    """Add programmes for uncovered channels from one external guide.

    Returns the set of our tvg-ids that gained at least one programme.
    """
    stream = open_source(url, cache_dir)
    ext_to_ours = {}
    claimed = set()
    gained = set()
    seen_programmes = set()
    existing_channel_ids = {c.get("id") for c in root.findall("channel")}

    depth = 0
    ext_root = None
    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            depth += 1
            if depth == 1:
                ext_root = elem
            continue
        depth -= 1
        if elem.tag == "channel" and depth == 1:
            ext_id = elem.get("id", "")
            names = [d.text or "" for d in elem.findall("display-name")]
            elem.clear()
            if not ext_id or ext_id in ext_to_ours:
                continue
            if re.search(r"static|dummy", ext_id, re.IGNORECASE):
                continue
            hit = None
            if ext_id in uncovered and ext_id not in claimed:
                hit = ext_id
            else:
                candidates = [external_stem_norm(ext_id)] + [norm_name(n) for n in names]
                for candidate in candidates:
                    if not candidate or candidate in GENERIC_NAMES or len(candidate) < 3:
                        continue
                    matches = {
                        t for t in name_to_ids.get(candidate, set())
                        if t in uncovered and t not in claimed
                        and country_compatible(t, id_to_name.get(t, ""), source_country)
                    }
                    if len(matches) == 1:
                        hit = next(iter(matches))
                        break
            if hit:
                ext_to_ours[ext_id] = hit
                claimed.add(hit)
        elif elem.tag == "programme" and depth == 1:
            ext_id = elem.get("channel", "")
            ours = ext_to_ours.get(ext_id)
            if ours is None and ext_id in uncovered and ext_id not in claimed:
                ours = ext_id
                ext_to_ours[ext_id] = ours
                claimed.add(ours)
            if ours is None:
                elem.clear()
                continue
            start = parse_timestamp(elem.get("start"))
            stop = parse_timestamp(elem.get("stop")) or start
            title = elem.findtext("title") or ""
            key = (ours, elem.get("start"), title)
            if (start is None or stop < lower or start > upper or not title.strip()
                    or key in seen_programmes):
                elem.clear()
                continue
            seen_programmes.add(key)
            elem.set("channel", ours)
            root.append(elem)
            gained.add(ours)
        elif depth == 1:
            elem.clear()
        if depth == 1:
            # Detach processed top-level elements from the external tree so
            # large guides do not accumulate empty shells in memory.
            # Programmes already appended to our tree stay there.
            if ext_root is not None:
                ext_root.clear()

    for tvg_id in sorted(gained):
        if tvg_id not in existing_channel_ids:
            channel = ET.SubElement(root, "channel", {"id": tvg_id})
            display = ET.SubElement(channel, "display-name")
            display.text = id_to_name.get(tvg_id, tvg_id)
    print(f"{label}: +{len(gained)} channels")
    return gained


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--m3u", default="build_staging/combined.m3u")
    parser.add_argument("--xml", default="combined.xml")
    parser.add_argument("--report", default="build_staging/report.json")
    parser.add_argument("--active", default="data/epg_active_ids.json")
    parser.add_argument("--cache-dir", default=None,
                        help="Reuse previously downloaded guide files (local testing)")
    args = parser.parse_args()

    m3u_text = Path(args.m3u).read_text(encoding="utf-8", errors="ignore")
    id_to_name = {}
    for line in m3u_text.splitlines():
        if line.startswith("#EXTINF"):
            match = re.search(r'tvg-id="([^"]+)"', line)
            if match:
                id_to_name.setdefault(match.group(1), line.rsplit(",", 1)[-1].strip())
    wanted = set(id_to_name)

    tree = ET.parse(args.xml)
    root = tree.getroot()

    now = datetime.now(timezone.utc)
    lower = now - timedelta(hours=12)
    upper = now + timedelta(hours=72)

    # Prune existing programmes outside the window first, so "covered"
    # means a channel really has current/upcoming listings. A channel
    # element with zero programmes does not count as covered.
    for programme in list(root.findall("programme")):
        start = parse_timestamp(programme.get("start"))
        stop = parse_timestamp(programme.get("stop")) or start
        if (stop and stop < lower) or (start and start > upper):
            root.remove(programme)
    covered = {p.get("channel") for p in root.findall("programme")} & wanted
    print(f"EPG coverage before extra sources: {len(covered)}/{len(wanted)} "
          f"({100 * len(covered) / max(len(wanted), 1):.1f}%)")

    extra = {}
    for label, country, url in EXTRA_SOURCES:
        uncovered = wanted - covered
        if not uncovered:
            break
        name_to_ids = collections.defaultdict(set)
        for tvg_id in uncovered:
            normalized = norm_name(id_to_name.get(tvg_id, ""))
            if len(normalized) >= 3:
                name_to_ids[normalized].add(tvg_id)
        try:
            gained = merge_source(
                root, label, country, url, uncovered, name_to_ids,
                id_to_name, lower, upper, cache_dir=args.cache_dir,
            )
        except Exception as error:  # one dead source must not kill the EPG
            print(f"Warning: skipped {label} ({url}): {error}")
            continue
        if gained:
            extra[label] = len(gained)
            covered |= gained

    covered &= wanted
    Path(args.active).parent.mkdir(parents=True, exist_ok=True)
    Path(args.active).write_text(json.dumps(sorted(covered), separators=(",", ":")) + "\n")

    report_path = Path(args.report)
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["epg_final_covered_ids"] = len(covered)
        report["epg_final_percent"] = round(100 * len(covered) / max(len(wanted), 1), 1)
        report["epg_extra_sources"] = extra
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    tree.write(args.xml, encoding="utf-8", xml_declaration=True)
    with open(args.xml, "rb") as source, gzip.open(
        args.xml + ".gz", "wb", compresslevel=9
    ) as target:
        shutil.copyfileobj(source, target)
    print(f"Final EPG coverage: {len(covered)}/{len(wanted)} "
          f"({100 * len(covered) / max(len(wanted), 1):.1f}%)")


if __name__ == "__main__":
    main()
