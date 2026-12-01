#!/usr/bin/env python3
"""
Flux RSS personnalisé pour « La journée (est encore jeune) » (Radio-Canada OHdio).

Le flux officiel externe de Radio-Canada ne contient qu'une sélection
d'épisodes (environ 1 par semaine). Ce script construit un flux complet
à partir de la liste quotidienne publiée sur OHdio :
  1. lit la page de l'émission et en extrait la liste des épisodes ;
  2. pour chaque épisode, récupère titre, date, durée, résumé et mediaId ;
  3. résout l'URL audio directe via l'API publique de validation de
     Radio-Canada (services.radio-canada.ca) — l'audio reste hébergé
     par Radio-Canada, rien n'est recopié ;
  4. écrit un flux RSS 2.0 + iTunes valide pour Pocket Casts et cie.

Usage : python3 generate_feed.py [--limit 30] [--out feed.xml]
"""
import argparse, concurrent.futures, html, json, os, re, sys, time as _time, urllib.error, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, time, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from xml.sax.saxutils import escape

SERIES_URL = "https://ici.radio-canada.ca/ohdio/balados/9887/la-journee-est-encore-jeune"
SERIES_TITLE = "La journée (est encore jeune)"
SERIES_DESC = ("Jean-Philippe Wauthier et ses complices, dont le bel Olivier Niquet, "
               "passent l'actualité dans le tordeur, avec l'esprit mordant et affûté "
               "qu'on leur connaît. Évidemment, Jean-Sébastien Girard y fait quelques "
               "saucettes. Les fans de l'émission culte La soirée est (encore) jeune en "
               "retrouveront l'énergie, le plaisir et le côté juste assez piquant.")
COVER = ("https://images.radio-canada.ca/w_1400,h_1400/v1/audio/partenaire-externe/1x1/"
         "la-journee-est-encore-jeune-visuel-partenaire-externe.jpg")
VALIDATION = "https://services.radio-canada.ca/media/validation/v2/?appCode=medianet&idMedia={mid}&output=json"
TORONTO = timezone(timedelta(hours=-5), "EST")  # les dates du flux officiel sont en heure de l'Est
MIN_DURATION = 1200  # secondes : exclut les courts segments, garde les épisodes complets

HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
           "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
           "Accept-Language": "fr-CA,fr;q=0.9"}
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"

def fetch(url, timeout=30):
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            # 429/503 = limitation de débit probable : on attend plus longtemps.
            last = e; _time.sleep((10 if e.code in (429, 503) else 2) * (attempt + 1))
        except Exception as e:
            last = e; _time.sleep(2 * (attempt + 1))
    raise last

def parse_duration(text):
    parts = [int(p) for p in (text or "0").strip().split(":")]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec

def previous_feed(path):
    """Relit le flux déjà publié (s'il existe) : sert de cache pour éviter de
    refaire des dizaines d'appels réseau à chaque exécution, et de filet de
    sécurité si la page de l'émission est temporairement inaccessible."""
    if not os.path.exists(path):
        return None
    try:
        channel = ET.parse(path).getroot().find("channel")
        items, order = {}, []
        for it in channel.findall("item"):
            link = (it.findtext("link") or "").strip()
            enc = it.find("enclosure")
            if not link or enc is None or not enc.get("url"):
                continue
            pub = parsedate_to_datetime(it.findtext("pubDate"))
            epnum = it.findtext(ITUNES + "episode")
            items[link] = {
                "url": link,
                "title": (it.findtext("title") or "").strip(),
                "duration": parse_duration(it.findtext(ITUNES + "duration")),
                "media_id": None,
                "date": pub.astimezone(TORONTO).date().isoformat(),
                "summary": (it.findtext("description") or "").strip(),
                "episode_number": epnum.strip() if epnum else None,
                "audio_url": enc.get("url"),
                "length": enc.get("length", "0"),
                "cached": True,
            }
            order.append(link)
        if not items:
            return None
        newest = max(items[u]["date"] for u in order)
        return {"items": items, "order": order, "newest": newest}
    except Exception as e:
        print(f"Flux précédent illisible ({path}) : {e}", file=sys.stderr)
        return None

def head_length(audio_url):
    # taille du fichier (en-tête seulement). Un HEAD qui échoue ne doit pas
    # faire planter tout le flux : on continue avec une taille inconnue ("0").
    try:
        req = urllib.request.Request(audio_url, method="HEAD", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.headers.get("Content-Length", "0")
    except Exception as e:
        print(f"HEAD impossible pour {audio_url} ({e}) — taille mise à 0", file=sys.stderr)
        return "0"

def fetch_json(url):
    return json.loads(fetch(url))

def episode_urls():
    page = fetch(SERIES_URL)
    m = re.search(r'<script id=JSONLDCONTENT[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("JSON-LD introuvable sur la page de l'émission (page bloquée ou modifiée ?)")
    data = json.loads(m.group(1))
    series = [g for g in data["@graph"] if g.get("@type") == "PodcastSeries"][0]
    return [e["@id"].replace("#episode", "") for e in series["episode"]]

def episode_info(url):
    d = fetch(url)
    title = re.search(r'"share":\{"title":"([^"]+)"', d)
    dur = re.search(r'"durationInSeconds":(\d+)', d)
    mid = re.search(r'"mediaId":"(\d+)"', d)
    date = re.search(r'"broadcastedFirstTimeAt":"([^"]+)"', d)
    summ = re.search(r'"broadcastedFirstTimeAt":"[^"]+","credits":"(?:[^"\\]|\\.)*","hasTranscription":(?:true|false),"isBroadcastedReplay":(?:true|false),"sponsoredContentWarning":null,"summary":"((?:[^"\\]|\\.)*)"', d)
    epnum = re.search(r'"title":"Épisode (\d+) -', d)
    if not (title and dur and mid and date):
        return None
    summary = ""
    if summ:
        summary = json.loads(f'"{summ.group(1)}"')
        summary = html.unescape(re.sub(r"<[^>]+>", "", summary)).strip()
    return {
        "url": url,
        "title": html.unescape(title.group(1)).strip(),
        "duration": int(dur.group(1)),
        "media_id": mid.group(1),
        "date": date.group(1)[:10],
        "summary": summary,
        "episode_number": epnum.group(1) if epnum else None,
    }

def resolve_audio(ep):
    # Épisode déjà connu : on réutilise l'URL audio et la taille du flux
    # précédent — aucun appel réseau. Seule exception : taille inconnue ("0"),
    # on retente un HEAD pour la compléter.
    if ep.get("cached") and ep.get("audio_url"):
        if ep.get("length") in (None, "", "0"):
            ep["length"] = head_length(ep["audio_url"])
        return ep
    data = fetch_json(VALIDATION.format(mid=ep["media_id"]))
    audio_url = data.get("url")
    if not audio_url:
        return None
    ep["audio_url"] = audio_url
    ep["length"] = head_length(audio_url)
    return ep


def safe_episode_info(url):
    # Un épisode dont la page échoue (réseau transitoire) ne doit pas faire
    # planter tout le flux : on le saute, il reviendra à la prochaine exécution.
    try:
        return episode_info(url)
    except Exception as e:
        print(f"Épisode sauté ({url}) : {e}", file=sys.stderr)
        return None

def safe_resolve_audio(ep):
    try:
        return resolve_audio(ep)
    except Exception as e:
        print(f"Audio non résolu, épisode sauté ({ep.get('url', '?')}) : {e}", file=sys.stderr)
        return None

def rfc822(date_str):
    d = datetime.combine(datetime.fromisoformat(date_str).date(), time(14, 30), tzinfo=TORONTO)
    return format_datetime(d)

def fmt_duration(sec):
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"

def build_feed(episodes, feed_url=""):
    now = format_datetime(datetime.now(timezone.utc))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
           'xmlns:atom="http://www.w3.org/2005/Atom" xmlns:content="http://purl.org/rss/1.0/modules/content/">',
           "<channel>",
           f"<title>{escape(SERIES_TITLE)} — flux personnalisé (quotidien)</title>",
           f"<link>{SERIES_URL}</link>",
           "<language>fr-ca</language>",
           f"<description>{escape(SERIES_DESC)}</description>",
           "<copyright>© ICI Radio-Canada — audio hébergé par Radio-Canada, flux généré pour usage personnel</copyright>",
           f"<lastBuildDate>{now}</lastBuildDate>",
           "<itunes:author>Radio-Canada</itunes:author>",
           "<itunes:owner><itunes:name>ICI Radio-Canada</itunes:name></itunes:owner>",
           f'<itunes:image href="{COVER}"/>',
           "<itunes:explicit>no</itunes:explicit>",
           '<itunes:category text="Society &amp; Culture"/>',
           f"<image><url>{COVER}</url><title>{escape(SERIES_TITLE)}</title><link>{SERIES_URL}</link></image>"]
    if feed_url:
        out.append(f'<atom:link href="{escape(feed_url)}" rel="self" type="application/rss+xml"/>')
    for ep in episodes:
        out += ["<item>",
                f"<title>{escape(ep['title'])}</title>",
                f"<link>{escape(ep['url'])}</link>",
                f'<guid isPermaLink="false">ohdio-9887-{ep["url"].split("/")[-2]}</guid>',
                f"<pubDate>{rfc822(ep['date'])}</pubDate>",
                f"<description>{escape(ep['summary'])}</description>",
                f"<content:encoded><![CDATA[<p>{escape(ep['summary'])}</p><p>Épisode diffusé sur ICI Première et publié sur OHdio : <a href=\"{escape(ep['url'])}\">{escape(ep['url'])}</a></p>]]></content:encoded>",
                f'<enclosure url="{escape(ep["audio_url"])}" length="{ep["length"]}" type="audio/mp4"/>',
                f"<itunes:duration>{fmt_duration(ep['duration'])}</itunes:duration>",
                "<itunes:author>Radio-Canada</itunes:author>",
                "<itunes:explicit>no</itunes:explicit>"]
        if ep.get("episode_number"):
            out.append(f"<itunes:episode>{ep['episode_number']}</itunes:episode>")
        out.append("</item>")
    out += ["</channel>", "</rss>", ""]
    return "\n".join(out)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--out", default="feed.xml")
    ap.add_argument("--feed-url", default="")
    args = ap.parse_args()

    prev = previous_feed(args.out)
    try:
        urls = episode_urls()
    except Exception as e:
        if not prev:
            raise
        # Page de l'émission inaccessible : on reconstruit depuis le flux
        # précédent plutôt que de faire échouer toute l'étape.
        print(f"Page de l'émission inaccessible ({e}) — repli sur le flux précédent", file=sys.stderr)
        urls = list(prev["order"])
    print(f"{len(urls)} épisodes listés sur OHdio", file=sys.stderr)
    cached = prev["items"] if prev else {}
    infos = [cached[u] for u in urls if u in cached]
    to_fetch = [u for u in urls if u not in cached]
    print(f"{len(infos)} épisodes repris du flux précédent, {len(to_fetch)} à récupérer", file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        infos += [i for i in ex.map(safe_episode_info, to_fetch) if i]
    infos = [i for i in infos if i["duration"] >= MIN_DURATION]
    infos.sort(key=lambda e: e["date"], reverse=True)
    infos = infos[: args.limit]
    print(f"{len(infos)} épisodes complets retenus", file=sys.stderr)
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        episodes = [e for e in ex.map(safe_resolve_audio, infos) if e]
    episodes.sort(key=lambda e: e["date"], reverse=True)
    # Garde-fou : ne jamais écraser un bon flux par un flux vide ou dégradé
    # (ex. OHdio bloque temporairement le serveur d'exécution).
    if prev and (not episodes
                 or episodes[0]["date"] < prev["newest"]
                 or len(episodes) < len(prev["order"]) - 2):
        print("Résultat dégradé par rapport au flux précédent — fichier conservé tel quel", file=sys.stderr)
        return
    if not episodes:
        print("Aucun épisode résolu et aucun flux précédent — échec", file=sys.stderr)
        sys.exit(1)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(build_feed(episodes, args.feed_url))
    print(f"Flux écrit dans {args.out} : {len(episodes)} épisodes", file=sys.stderr)
    for e in episodes:
        print(f"  {e['date']}  {e['title']}", file=sys.stderr)

if __name__ == "__main__":
    main()
