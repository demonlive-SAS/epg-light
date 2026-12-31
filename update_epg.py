import gzip
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

try:
    from lxml import etree as lxml_etree
    HAS_LXML = True
except ImportError:
    HAS_LXML = False

# Settings
NAME = "light"
M3U_URL = os.getenv("M3U_URL")  # from GitHub Secret

PAST_HOURS = 6                   # keep shows that ended up to this long ago
MAX_BYTES = 95 * 1024 * 1024     # safety margin under GitHub's 100 MB limit
# (days ahead, description length), tried in order until the file fits
LEVELS = [(3, 200), (2, 150), (2, 80), (1, 80), (1, 0)]
KEEP = {"title", "sub-title", "desc", "category", "episode-num",
        "new", "live", "previously-shown"}

# Paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "epgs")
os.makedirs(OUTPUT_DIR, exist_ok=True)
OUTPUT_FILE_GZ = os.path.join(OUTPUT_DIR, f"{NAME}-epg.xml.gz")

SHARE = "https://epgshare01.online/epgshare01/epg_ripper_{}.xml.gz"
MJH = "https://github.com/matthuisman/i.mjh.nz/raw/"
DEMON = "https://github.com/demonlive-SAS/"

IPTV_CODES = (
    "al am au at bs by be bo ba br bg ca co cr hr cz dk do sv fi fr ge de gh "
    "gr gt hn hk hu is in id il it jm jp lv lt lu mk my mt mx me nl nz ni ng "
    "no pa py pl pt ro ru rs sg za es se ch tw th tt tr ug gb us ve zw"
).split()

URLS = [
    *(SHARE.format(n) for n in (
        "US2", "US_LOCALS1", "CA2", "UK1", "MX1", "AU1", "US_SPORTS1",
        "DUMMY_CHANNELS", "TBNPLUS1")),
    'http://platinumxmedia.xyz:80/xmltv.php?username=Limitless_discord&password=jKJvVnMHB6mhwrqBRwhCumNLJDUSAt',
    'http://mains.services/xmltv.php?username=tmo247line&password=65s4d64vgfdfbae4',
    DEMON + 'samstvplus/raw/refs/heads/main/output/samsung_tvplus.xml.gz',
    DEMON + 'buddy_tcl_playlist/raw/refs/heads/main/tcl_epg.xml',
    MJH + 'refs/heads/master/nzau/epg.xml.gz',
    MJH + 'master/Plex/all.xml.gz',
    'https://raw.githubusercontent.com/BuddyChewChew/dummy-epg-project/refs/heads/main/epg.xml',
    MJH + 'master/Roku/all.xml',
    'https://github.com/BuddyChewChew/xumo-playlist-generator/raw/refs/heads/main/playlists/xumo_epg.xml.gz',
    'https://raw.githubusercontent.com/matthuisman/i.mjh.nz/refs/heads/master/PlutoTV/all.xml',
    DEMON + 'fast-bally/raw/refs/heads/main/ballys.xml',
    *(f"https://iptv-epg.org/files/epg-{c}.xml" for c in IPTV_CODES),
    DEMON + 'demonfast/raw/refs/heads/main/fast.xml.gz',
]


def get_tvg_ids_from_remote_m3u():
    """Download the M3U and extract tvg-id values."""
    if not M3U_URL:
        print("CRITICAL: No M3U_URL secret found.")
        return None
    print("Downloading M3U...")
    try:
        response = requests.get(M3U_URL, timeout=30)
        if response.status_code != 200:
            print(f"Failed to download M3U: {response.status_code}")
            return None
        ids = set(re.findall(r'tvg-id="([^"]+)"', response.text))
        print(f"Successfully mapped {len(ids)} channels from your playlist.")
        return ids
    except Exception as e:
        print(f"Error fetching M3U: {type(e).__name__}")
        return None


def parse_xml(content):
    """Strict parse, then lxml recovery, then strip illegal characters."""
    try:
        return ET.fromstring(content)
    except ET.ParseError:
        pass
    if HAS_LXML:
        try:
            parser = lxml_etree.XMLParser(recover=True)
            root = lxml_etree.fromstring(content, parser=parser)
            return ET.fromstring(lxml_etree.tostring(root))
        except Exception:
            pass
    try:
        return ET.fromstring(
            re.sub(rb'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', b'', content))
    except ET.ParseError as e:
        print(f"  ! Error: {e}")
        return None


def fetch_and_parse(url):
    name = url.split('/')[-1].split('?')[0]  # keeps passwords out of logs
    print(f"Fetching EPG: {name}")
    try:
        response = requests.get(url, timeout=60)
        if response.status_code != 200:
            print(f"  ! HTTP {response.status_code}")
            return None
        content = response.content
        if content[:2] == b'\x1f\x8b':
            content = gzip.decompress(content)
        return parse_xml(content)
    except Exception as e:
        print(f"  ! Error: {type(e).__name__}")
        return None


def parse_time(value):
    """Parse XMLTV time such as '20261230180000 +0000'. No offset means UTC."""
    try:
        parts = value.split()
        offset = parts[1] if len(parts) > 1 else "+0000"
        return datetime.strptime(f"{parts[0][:14]} {offset}", "%Y%m%d%H%M%S %z")
    except (AttributeError, IndexError, ValueError):
        return None


def in_window(prog, now, days):
    start = parse_time(prog.get("start"))
    end = parse_time(prog.get("stop")) or start
    if start and start > now + timedelta(days=days):
        return False
    return not (end and end < now - timedelta(hours=PAST_HOURS))


def slim(elem, max_desc):
    """Drop icons, credits, ratings, duplicate languages and whitespace."""
    seen = set()
    for child in list(elem):
        tag = child.tag
        repeat = tag in seen and tag != "episode-num"
        if tag not in KEEP or repeat or (tag == "desc" and not max_desc):
            elem.remove(child)
            continue
        seen.add(tag)
        child.tail = None
        if child.text:
            child.text = child.text.strip()
            if tag == "desc" and len(child.text) > max_desc:
                child.text = child.text[:max_desc].rstrip() + "…"
    elem.text = elem.tail = None


def write_epg(channels, programmes):
    root = ET.Element('tv', {"generator-info-name": "BuddyChewChew-Light-GZ-Only"})
    root.extend(channels)
    root.extend(programmes)
    with gzip.open(OUTPUT_FILE_GZ, 'wb') as f:
        ET.ElementTree(root).write(f, encoding='utf-8', xml_declaration=True)
    return os.path.getsize(OUTPUT_FILE_GZ)


def main():
    valid_ids = get_tvg_ids_from_remote_m3u()
    if not valid_ids:
        sys.exit("Stopping: the M3U filter is required to stay under size limits.")

    now = datetime.now(timezone.utc)
    days, max_desc = LEVELS[0]
    channels, programmes = [], []
    seen_channels, seen_programmes = set(), set()

    for url in URLS:
        epg = fetch_and_parse(url)
        if epg is None:
            continue

        for channel in epg.findall('channel'):
            cid = channel.get('id')
            if cid in valid_ids and cid not in seen_channels:
                seen_channels.add(cid)
                channel.tail = None
                channels.append(channel)

        for prog in epg.findall('programme'):
            ch = prog.get('channel')
            if ch not in valid_ids or not in_window(prog, now, days):
                continue
            # compare real times so different timezone formats still match
            key = (ch, parse_time(prog.get('start')) or prog.get('start'))
            if key in seen_programmes:
                continue
            seen_programmes.add(key)

            title = prog.find('title')
            if title is not None and title.text in ('NHL Hockey', 'Live: NFL Football'):
                sub = prog.find('sub-title')
                if sub is not None and sub.text:
                    title.text = f"{title.text} {sub.text}"
            slim(prog, max_desc)
            programmes.append(prog)

    for days, max_desc in LEVELS:
        programmes = [p for p in programmes if in_window(p, now, days)]
        for p in programmes:
            slim(p, max_desc)
        size = write_epg(channels, programmes)
        print(f"{days} day(s), {max_desc}-char descriptions: "
              f"{size / 1024 / 1024:.2f} MB")
        if size <= MAX_BYTES:
            print("EPG generation complete.")
            return

    os.remove(OUTPUT_FILE_GZ)
    sys.exit("Still too large at the smallest setting. Remove sources or channels.")


if __name__ == "__main__":
    main()
