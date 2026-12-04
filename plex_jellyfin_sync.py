#!/usr/bin/env python3
"""plex-jellyfin-sync: keep one Plex account and one Jellyfin user in step, both ways.

Each run compares both servers with what they looked like after the last run, and copies every change
to the other side:
  - watch state: watched / unwatched, play count, resume point, star rating
  - the Plex watchlist <-> a Jellyfin collection (default "Want to watch")
  - playlists (adds, removals, new and deleted playlists)

When both sides changed the same thing between two runs, the newer change wins. On the first run nothing
is unwatched or removed: watched on either side means watched on both, and lists are merged.

Python 3.10+, standard library only. Usage:
  plex_jellyfin_sync.py [--config FILE] [--dry-run] [--loop SECONDS] [--force] [--reindex]
Settings come from the config file and/or environment variables; see plex-jellyfin-sync.conf.example.
"""
import argparse
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime, timezone

VERSION = "1.1.0"

DEFAULTS = {
    "PLEX_URL": "http://127.0.0.1:32400",
    "PLEX_TOKEN": "",
    "PLEX_TOKEN_FILE": "",
    "PLEX_PREFERENCES": "",
    "PLEX_LIBRARIES": "",
    "JELLYFIN_URL": "http://127.0.0.1:8096",
    "JELLYFIN_API_KEY": "",
    "JELLYFIN_API_KEY_FILE": "",
    "JELLYFIN_USER": "",
    "STATE_DIR": "./state",
    "SYNC_WATCHED": "both",
    "SYNC_WATCHLIST": "both",
    "SYNC_PLAYLISTS": "both",
    "WATCHLIST_COLLECTION": "Want to watch",
    "WATCHLIST_REMOVE_WATCHED_MOVIES": "yes",
    "PATH_MAP": "",
    "MAX_UNWATCH": "25",
    "MAX_REMOVALS": "25",
    "INDEX_MAX_AGE_HOURS": "24",
    "RESUME_MAX_AGE_DAYS": "112",
    "KEEP_REWATCH_RESUME": "no",
    "HTTP_TIMEOUT": "60",
}
DIRECTIONS = ("both", "plex-to-jellyfin", "jellyfin-to-plex", "off")
YES, NO = ("yes", "true", "on", "1"), ("no", "false", "off", "0", "")
LIB = "identifier=com.plexapp.plugins.library"
DISCOVER = "https://discover.provider.plex.tv"
POS_TOL = 10  # seconds: resume points closer than this count as the same
TICKS = 10_000_000


class SyncError(Exception):
    pass


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- config

def parse_conf(text):
    """KEY=VALUE lines, # comments, optional quotes (same syntax as a shell env file)."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def load_config(path=None, env=None):
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as f:
            cfg.update({k: v for k, v in parse_conf(f.read()).items() if k in DEFAULTS})
    for k in DEFAULTS:
        if k in env:
            cfg[k] = env[k]
    for k in ("SYNC_WATCHED", "SYNC_WATCHLIST", "SYNC_PLAYLISTS"):
        cfg[k] = cfg[k].strip().lower()
        if cfg[k] not in DIRECTIONS:
            raise SyncError(f"{k} must be one of {', '.join(DIRECTIONS)}")
    v = cfg["KEEP_REWATCH_RESUME"].strip().lower()
    if v not in YES + NO:
        raise SyncError("KEEP_REWATCH_RESUME must be yes or no")
    cfg["KEEP_REWATCH_RESUME"] = "yes" if v in YES else "no"
    if not cfg["JELLYFIN_USER"]:
        raise SyncError("JELLYFIN_USER is not set")
    return cfg


def secret(cfg, name, file_key):
    if cfg.get(name):
        return cfg[name].strip()
    if cfg.get(file_key):
        with open(cfg[file_key], encoding="utf-8") as f:
            return f.read().strip()
    return ""


def plex_token(cfg):
    t = secret(cfg, "PLEX_TOKEN", "PLEX_TOKEN_FILE")
    if not t and cfg.get("PLEX_PREFERENCES"):
        with open(cfg["PLEX_PREFERENCES"], encoding="utf-8") as f:
            m = re.search(r'PlexOnlineToken="([^"]+)"', f.read())
        t = m.group(1) if m else ""
    if not t:
        raise SyncError("no Plex token: set PLEX_TOKEN, PLEX_TOKEN_FILE or PLEX_PREFERENCES")
    return t


def parse_path_map(s):
    """'plexprefix=jellyfinprefix;...' -> list of (plex, jellyfin) prefixes, longest first."""
    pairs = []
    for part in s.split(";"):
        if "=" in part:
            a, b = part.split("=", 1)
            pairs.append((a.strip(), b.strip()))
    return sorted(pairs, key=lambda p: -len(p[0]))


def map_path(path, path_map):
    for a, b in path_map:
        if path.startswith(a):
            return b + path[len(a):]
    return path


# ---------------------------------------------------------------- time

def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def epoch(s):
    if not s:
        return 0
    return int(datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())


def when(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


# ---------------------------------------------------------------- watch state model (pure, tested)

# played, play count, resume point (s), rating (0-10 or None), last played (epoch)
St = namedtuple("St", "played count pos rating last")
DEFAULT = St(False, 0, 0, None, 0)
# what one side should become: kind "played" | "unplayed"; pos = resume point (s): for "played" only with
# KEEP_REWATCH_RESUME, otherwise None (a watched item's resume point is left out); t = when it happened;
# delta = extra plays to add to the play count; rewatch = the source was already watched before
Target = namedtuple("Target", "kind pos t delta rewatch")


def st_from_list(v):
    return St(bool(v[0]), int(v[1]), int(v[2]), v[3], int(v[4])) if v else None


def is_default(s):
    return not s.played and not s.pos and s.rating is None


def plex_state(m):
    vc = int(m.get("viewCount") or 0)
    r = m.get("userRating")
    return St(vc > 0, vc, int(m.get("viewOffset") or 0) // 1000, float(r) if r else None,
              int(m.get("lastViewedAt") or 0))


def jf_state(ud):
    ud = ud or {}
    r = ud.get("Rating")
    played = bool(ud.get("Played"))
    return St(played, int(ud.get("PlayCount") or 0) if played else 0,
              int(ud.get("PlaybackPositionTicks") or 0) // TICKS, float(r) if r else None,
              epoch(ud.get("LastPlayedDate")))


def watch_event(c, b, now, keep_resume=False):
    """What changed in one side's watch state since the base. A watched item's resume point (a rewatch
    stopped partway) is ignored, unless keep_resume (KEEP_REWATCH_RESUME) is on."""
    if c.played and (not b.played or c.count > b.count):
        return Target("played", c.pos if keep_resume else None, c.last or now,
                      max(1, c.count - b.count) if b.played else 1, b.played)
    if b.played and not c.played:
        return Target("unplayed", c.pos, c.last if c.pos else now, 0, False)
    if not c.played and abs(c.pos - b.pos) > POS_TOL:
        return Target("unplayed", c.pos, c.last or now, 0, False)
    if keep_resume and c.played and abs(c.pos - b.pos) > POS_TOL:
        return Target("played", c.pos, c.last or now, 0, False)
    return None


def same_target(a, b):
    return a.kind == b.kind and abs((a.pos or 0) - (b.pos or 0)) <= POS_TOL


def plan_watch(p, j, bp, bj, now, resume_max_age=None, keep_resume=False):
    """-> (target for Plex, target for Jellyfin); None means leave that side alone.
    resume_max_age (s): on first contact, older resume points are not copied (like Plex, whose Continue
    Watching skips items not played for 16 weeks)."""
    if bp is None or bj is None:  # first contact: watched anywhere wins; else the newer resume point
        old = bool(resume_max_age) and max(p.last, j.last) < now - resume_max_age

        def resume(s):  # a watched item's resume point travels with it only if it's kept and recent
            if not keep_resume:
                return None
            return 0 if resume_max_age and s.last < now - resume_max_age else s.pos

        if p.played and j.played:
            if not keep_resume or abs(p.pos - j.pos) <= POS_TOL or old:
                return None, None
            if p.last >= j.last:
                return None, Target("played", p.pos, p.last, 0, False)
            return Target("played", j.pos, j.last, 0, False), None
        if p.played:
            return None, Target("played", resume(p), p.last or now, 1, False)
        if j.played:
            return Target("played", resume(j), j.last or now, 1, False), None
        if abs(p.pos - j.pos) <= POS_TOL or old:
            return None, None
        if p.last >= j.last:
            return None, Target("unplayed", p.pos, p.last, 0, False)
        return Target("unplayed", j.pos, j.last, 0, False), None
    ep, ej = watch_event(p, bp, now, keep_resume), watch_event(j, bj, now, keep_resume)
    if ep and ej:
        if same_target(ep, ej):
            return None, None
        return (None, ep) if ep.t >= ej.t else (ej, None)
    return ej, ep


def plan_rating(p, j, bp, bj):
    """-> (rating for Plex, rating for Jellyfin); each is None (leave) or ('set', value-or-None)."""
    if p.rating == j.rating:
        return None, None
    if bp is None or bj is None:
        if p.rating is None:
            return ("set", j.rating), None
        return None, ("set", p.rating)  # Plex wins when both are set: Jellyfin keeps no rating time
    pc, jc = p.rating != bp.rating, j.rating != bj.rating
    if pc:
        return None, ("set", p.rating)
    if jc:
        return ("set", j.rating), None
    return None, None


def target_ops(target, other):
    """Turn a target into the write operations needed on a side whose current state is `other`.
    Ops: ('played', t, delta) ('unplayed',) ('progress', pos, t); and on a watched item (KEEP_REWATCH_RESUME)
    ('resume', pos, t) to set its resume point and ('clear-resume', play count) to clear it."""
    ops = []
    if target.kind == "played":
        pos = other.pos
        if not other.played or target.rewatch:
            ops.append(("played", target.t, target.delta))
            pos = 0  # marking an item watched clears its resume point, on both servers
        if target.pos is not None and abs(pos - target.pos) > POS_TOL:
            ops.append(("resume", target.pos, target.t) if target.pos > 0 else ("clear-resume", other.count))
        return ops
    if other.played or (target.pos == 0 and other.pos > 0):
        ops.append(("unplayed",))
        other = DEFAULT
    if target.pos > 0 and abs(other.pos - target.pos) > POS_TOL:
        ops.append(("progress", target.pos, target.t))
    return ops


# ---------------------------------------------------------------- set merges (pure, tested)

def merge_sets(plex, jf, base):
    """Three-way merge of two sets of shared keys with the last agreed set.
    -> (add_to_plex, add_to_jf, remove_from_plex, remove_from_jf, new_base)."""
    if base is None:  # first contact: union
        return jf - plex, plex - jf, set(), set(), plex | jf
    removed = (base - plex) | (base - jf)
    add_plex = (jf - base) - plex - removed
    add_jf = (plex - base) - jf - removed
    rm_plex = plex & removed
    rm_jf = jf & removed
    new_base = (plex | jf) - removed
    return add_plex, add_jf, rm_plex, rm_jf, new_base


# ---------------------------------------------------------------- HTTP

class Http:
    def __init__(self, timeout):
        self.timeout = timeout

    def __call__(self, method, url, headers=None, body=None):
        data = json.dumps(body).encode() if body is not None else None
        h = {"Accept": "application/json", **(headers or {})}
        if data is not None:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        for attempt in (1, 2, 3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    if raw and r.headers.get_content_type() == "application/json":
                        return json.loads(raw)
                    return None
            except urllib.error.HTTPError:
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                if attempt == 3:
                    raise
                time.sleep(5 * attempt)


def q(params):
    return ("?" + urllib.parse.urlencode(params, doseq=True)) if params else ""


class Plex:
    def __init__(self, http, url, token, dry):
        self.http, self.url, self.dry = http, url.rstrip("/"), dry
        self.h = {"X-Plex-Token": token, "X-Plex-Client-Identifier": "plex-jellyfin-sync",
                  "X-Plex-Product": "plex-jellyfin-sync", "X-Plex-Version": VERSION}
        self._mid = None

    def get(self, path, params=None, base=None, start=None, size=None):
        h = dict(self.h)
        if start is not None:
            h.update({"X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(size)})
        return self.http("GET", (base or self.url) + path + q(params), h)["MediaContainer"]

    def paged(self, path, params=None, base=None, size=1000):
        out, start = [], 0
        while True:
            mc = self.get(path, params, base, start, size)
            page = mc.get("Metadata", [])
            out += page
            total = mc.get("totalSize")
            start += len(page)
            if not page or len(page) < size or (total is not None and start >= int(total)):
                return out

    def write(self, method, path, params=None, base=None):
        if self.dry:
            return None
        return self.http(method, (base or self.url) + path + q(params), self.h)

    def machine_id(self):
        if not self._mid:
            self._mid = self.get("/")["machineIdentifier"]
        return self._mid

    def sections(self, names):
        want = {n.strip().lower() for n in names.split(",") if n.strip()}
        secs = [s for s in self.get("/library/sections").get("Directory", []) if s["type"] in ("movie", "show")]
        if want:
            secs = [s for s in secs if s["title"].lower() in want]
        return secs

    def item(self, rk):
        try:
            md = self.get(f"/library/metadata/{rk}").get("Metadata", [])
            return md[0] if md else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    # watch-state writes
    def scrobble(self, rk):
        self.write("GET", "/:/scrobble", {"key": rk, "identifier": "com.plexapp.plugins.library"})

    def unscrobble(self, rk):
        self.write("GET", "/:/unscrobble", {"key": rk, "identifier": "com.plexapp.plugins.library"})

    def progress(self, rk, pos):
        self.write("GET", "/:/progress", {"key": rk, "identifier": "com.plexapp.plugins.library",
                                          "time": pos * 1000, "state": "stopped"})

    def rate(self, rk, rating):
        self.write("PUT", "/:/rate", {"key": rk, "identifier": "com.plexapp.plugins.library",
                                      "rating": -1 if rating is None else rating})

    # watchlist (plex.tv)
    def watchlist(self):
        return self.paged("/library/sections/watchlist/all", {"includeGuids": 1}, base=DISCOVER, size=100)

    def watchlist_add(self, discover_key):
        self.write("PUT", "/actions/addToWatchlist", {"ratingKey": discover_key}, base=DISCOVER)

    def watchlist_remove(self, discover_key):
        self.write("PUT", "/actions/removeFromWatchlist", {"ratingKey": discover_key}, base=DISCOVER)

    # playlists
    def uri(self, rks):
        return f"server://{self.machine_id()}/com.plexapp.plugins.library/library/metadata/{','.join(rks)}"

    def playlists(self):
        return [p for p in self.get("/playlists", {"playlistType": "video"}).get("Metadata", [])
                if not p.get("smart")]

    def playlist_items(self, prk):
        return self.get(f"/playlists/{prk}/items").get("Metadata", [])

    def playlist_create(self, title, rks):
        if self.dry:
            return None
        mc = self.http("POST", self.url + "/playlists" + q({"type": "video", "title": title, "smart": 0,
                                                             "uri": self.uri(rks)}), self.h)
        return mc["MediaContainer"]["Metadata"][0]["ratingKey"]

    def playlist_add(self, prk, rks):
        self.write("PUT", f"/playlists/{prk}/items", {"uri": self.uri(rks)})

    def playlist_remove(self, prk, item_id):
        self.write("DELETE", f"/playlists/{prk}/items/{item_id}")

    def playlist_delete(self, prk):
        self.write("DELETE", f"/playlists/{prk}")


class Jellyfin:
    def __init__(self, http, url, key, user, dry):
        self.http, self.url, self.dry = http, url.rstrip("/"), dry
        self.h = {"Authorization": f'MediaBrowser Token="{key}"'}
        users = self.get("/Users")
        match = [u for u in users if u["Name"].lower() == user.lower()]
        if not match:
            raise SyncError(f"Jellyfin user {user!r} not found")
        self.uid = match[0]["Id"]

    def get(self, path, params=None):
        return self.http("GET", self.url + path + q(params), self.h)

    def write(self, method, path, params=None, body=None):
        if self.dry:
            return None
        return self.http(method, self.url + path + q(params), self.h, body)

    def items(self, types, fields="Path,ProviderIds", **extra):
        p = {"Recursive": "true", "IncludeItemTypes": types, "EnableImages": "false", "userId": self.uid, **extra}
        if fields:
            p["Fields"] = fields
        return self.get("/Items", p)["Items"]

    def userdata(self, jid):
        try:
            return self.get(f"/UserItems/{jid}/UserData", {"userId": self.uid})
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def set_userdata(self, jid, d):
        self.write("POST", f"/UserItems/{jid}/UserData", {"userId": self.uid}, d)

    def unplayed(self, jid):
        self.write("DELETE", f"/UserPlayedItems/{jid}", {"userId": self.uid})

    def clear_rating(self, jid):
        self.write("DELETE", f"/UserItems/{jid}/Rating", {"userId": self.uid})

    # collections
    def collection(self, name):
        found = self.get("/Items", {"Recursive": "true", "IncludeItemTypes": "BoxSet", "userId": self.uid,
                                    "SearchTerm": name})["Items"]
        found = [c for c in found if c["Name"] == name]
        return found[0]["Id"] if found else None

    def collection_items(self, cid):
        return self.get("/Items", {"ParentId": cid, "userId": self.uid, "Fields": "ProviderIds",
                                   "EnableImages": "false"})["Items"]

    def collection_create(self, name, ids):
        if self.dry:
            return None
        return self.http("POST", self.url + "/Collections" + q({"name": name, "ids": ",".join(ids),
                                                                "isLocked": "true"}), self.h)["Id"]

    def collection_add(self, cid, ids):
        for i in range(0, len(ids), 50):
            self.write("POST", f"/Collections/{cid}/Items", {"ids": ",".join(ids[i:i + 50])})

    def collection_remove(self, cid, ids):
        for i in range(0, len(ids), 50):
            self.write("DELETE", f"/Collections/{cid}/Items", {"ids": ",".join(ids[i:i + 50])})

    # playlists
    def playlists(self):
        return self.items("Playlist", fields="")

    def playlist_items(self, pid):
        return self.get(f"/Playlists/{pid}/Items", {"userId": self.uid, "EnableImages": "false"})["Items"]

    def playlist_create(self, name, ids):
        if self.dry:
            return None
        return self.http("POST", self.url + "/Playlists", self.h,
                         {"Name": name, "Ids": ids, "UserId": self.uid, "MediaType": "Video"})["Id"]

    def playlist_add(self, pid, ids):
        for i in range(0, len(ids), 50):
            self.write("POST", f"/Playlists/{pid}/Items", {"ids": ",".join(ids[i:i + 50]), "userId": self.uid})

    def playlist_remove(self, pid, entry_ids):
        for i in range(0, len(entry_ids), 50):
            self.write("DELETE", f"/Playlists/{pid}/Items", {"entryIds": ",".join(entry_ids[i:i + 50])})

    def playlist_delete(self, pid):
        self.write("DELETE", f"/Items/{pid}")


# ---------------------------------------------------------------- matching

def plex_ids(m):
    out = {}
    for g in m.get("Guid", []) or []:
        k, _, v = g.get("id", "").partition("://")
        if k and v:
            out[k.lower()] = v
    return out


def plex_files(m):
    return [p["file"] for md in m.get("Media", []) or [] for p in md.get("Part", []) or [] if p.get("file")]


def plex_title(m):
    if m.get("type") == "episode":
        return f"{m.get('grandparentTitle', '')} S{int(m.get('parentIndex') or 0):02d}E{int(m.get('index') or 0):02d} {m.get('title', '')}"
    return f"{m.get('title', '')} ({m.get('year', '')})" if m.get("year") else m.get("title", "")


def jf_title(i):
    if i.get("Type") == "Episode":
        return f"{i.get('SeriesName', '')} S{int(i.get('ParentIndexNumber') or 0):02d}E{int(i.get('IndexNumber') or 0):02d} {i.get('Name', '')}"
    return f"{i.get('Name', '')} ({i.get('ProductionYear', '')})" if i.get("ProductionYear") else i.get("Name", "")


def index_entry(m):
    """Compact Plex index record: [type, files, provider ids, plex guid, title]."""
    return [m.get("type"), plex_files(m), plex_ids(m), m.get("guid", ""), plex_title(m)]


def pair_items(pindex, jitems, path_map):
    """Pair Plex rating keys with Jellyfin ids: by file path, then by a provider id that is unique on both
    sides. -> (jid_by_rk, rk_by_jid)."""
    jid_by_path, jby_id = {}, {}
    for jid, i in jitems.items():
        if i.get("Path"):
            jid_by_path[i["Path"]] = jid
        typ = i["Type"].lower()
        for k, v in (i.get("ProviderIds") or {}).items():
            if v:
                jby_id.setdefault((typ, k.lower(), str(v)), []).append(jid)
    jid_by_rk, rk_by_jid = {}, {}
    pby_id = {}
    for rk, (typ, files, ids, _, _) in pindex.items():
        for f in files:
            jid = jid_by_path.get(map_path(f, path_map))
            if jid and jid not in rk_by_jid:
                jid_by_rk[rk], rk_by_jid[jid] = jid, rk
                break
        for k, v in ids.items():
            pby_id.setdefault((typ, k, str(v)), []).append(rk)
    for rk, (typ, files, ids, _, _) in pindex.items():
        if rk in jid_by_rk:
            continue
        for k, v in ids.items():
            js, ps = jby_id.get((typ, k, str(v)), []), pby_id.get((typ, k, str(v)), [])
            if len(js) == 1 and len(ps) == 1 and js[0] not in rk_by_jid:
                jid_by_rk[rk], rk_by_jid[js[0]] = js[0], rk
                break
    return jid_by_rk, rk_by_jid


# ---------------------------------------------------------------- the sync

class Sync:
    def __init__(self, cfg, dry=False, force=False, reindex=False, now=None, plex=None, jf=None):
        self.cfg, self.dry, self.force, self.reindex = cfg, dry, force, reindex
        self.now = int(now or time.time())
        http = Http(int(cfg["HTTP_TIMEOUT"]))
        self.plex = plex or Plex(http, cfg["PLEX_URL"], plex_token(cfg), dry)
        self.jf = jf or Jellyfin(http, cfg["JELLYFIN_URL"], secret(cfg, "JELLYFIN_API_KEY", "JELLYFIN_API_KEY_FILE"),
                                 cfg["JELLYFIN_USER"], dry)
        self.path_map = parse_path_map(cfg["PATH_MAP"])
        self.state_dir = cfg["STATE_DIR"]
        self.state_file = os.path.join(self.state_dir, "sync-state.json")
        self.index_file = os.path.join(self.state_dir, "plex-index.json")
        self.counts = {"to_plex": 0, "to_jf": 0, "watchlist": 0, "playlists": 0}
        self.keep_resume = cfg.get("KEEP_REWATCH_RESUME") == "yes"
        self.st = {}

    # ------------------------------------------------ state files
    def load(self, path, default):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        return default

    def save(self, path, data):
        if self.dry:
            return
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, path)

    # ------------------------------------------------ snapshots
    def plex_index(self, sections, force=False):
        idx = self.load(self.index_file, {})
        age = self.now - idx.get("at", 0)
        if force or self.reindex or age > float(self.cfg["INDEX_MAX_AGE_HOURS"]) * 3600 or not idx.get("items"):
            t = time.time()
            items, shows = {}, {}
            for s in sections:
                typ = 1 if s["type"] == "movie" else 4
                for m in self.plex.paged(f"/library/sections/{s['key']}/all", {"type": typ, "includeGuids": 1}, size=2000):
                    items[m["ratingKey"]] = index_entry(m)
                if s["type"] == "show":
                    for m in self.plex.paged(f"/library/sections/{s['key']}/all", {"type": 2, "includeGuids": 1}, size=2000):
                        shows[m["ratingKey"]] = [m.get("guid", ""), plex_ids(m), m.get("title", "")]
            idx = {"at": self.now, "items": items, "shows": shows}
            self.save(self.index_file, idx)
            log(f"Plex index: {len(items)} items, {len(shows)} shows ({time.time() - t:.0f} s)")
        return idx

    def plex_snapshot(self, sections):
        """Every movie/episode with a non-default watch state (watched, in progress or rated)."""
        snap = {}
        for s in sections:
            typ = 1 if s["type"] == "movie" else 4
            for flt in ({"unwatched": 0}, {"inProgress": 1}, {"userRating>>": 0}):
                for m in self.plex.paged(f"/library/sections/{s['key']}/all", {"type": typ, "includeGuids": 1, **flt}):
                    snap[m["ratingKey"]] = m
        return snap

    # ------------------------------------------------ main
    def run(self):
        st = self.st = self.load(self.state_file, {"version": 2})
        sections = self.plex.sections(self.cfg["PLEX_LIBRARIES"])
        if not sections:
            raise SyncError("no Plex movie or show libraries found")
        idx = self.plex_index(sections)
        self.finish_plex_recounts(st)
        psnap = self.plex_snapshot(sections)
        for rk, m in psnap.items():  # newly added items are in the snapshot before the next re-index
            idx["items"].setdefault(rk, index_entry(m))
        jlist = self.jf.items("Movie,Episode")
        jitems = {i["Id"]: i for i in jlist}
        jid_by_rk, rk_by_jid = pair_items(idx["items"], jitems, self.path_map)

        # Jellyfin items with state that have no Plex partner may be new in Plex: re-index (at most hourly)
        lonely = [jid for jid, i in jitems.items() if jid not in rk_by_jid and not is_default(jf_state(i.get("UserData")))]
        if lonely and self.now - idx.get("at", 0) > 3600:
            idx = self.plex_index(sections, force=True)
            for rk, m in psnap.items():
                idx["items"].setdefault(rk, index_entry(m))
            jid_by_rk, rk_by_jid = pair_items(idx["items"], jitems, self.path_map)
        self.idx, self.jitems, self.psnap = idx, jitems, psnap
        self.jid_by_rk, self.rk_by_jid = jid_by_rk, rk_by_jid

        # Watch state records each item's new base right after its writes, so it is saved even when a
        # later step fails. The list steps work on a copy that is kept only when the whole step succeeded:
        # a half-done step is planned again next run, and its writes are all safe to repeat.
        try:
            if self.cfg["SYNC_WATCHED"] != "off":
                self.sync_watched(st)
            if self.cfg["SYNC_WATCHLIST"] != "off" and self.cfg["WATCHLIST_COLLECTION"]:
                w = json.loads(json.dumps(st.get("watchlist", {})))
                self.sync_watchlist(w)
                st["watchlist"] = w
            if self.cfg["SYNC_PLAYLISTS"] != "off":
                pl = json.loads(json.dumps(st.get("playlists", [])))
                pl = self.sync_playlists(pl)
                st["playlists"] = pl
        finally:
            st["version"] = 2
            self.save(self.state_file, st)

        c = self.counts
        changed = sum(c.values())
        if changed:
            log(f"ok: {c['to_plex']} to Plex, {c['to_jf']} to Jellyfin, {c['watchlist']} watchlist, "
                f"{c['playlists']} playlist changes" + (" (dry run, nothing written)" if self.dry else ""))
        else:
            log("ok: no changes")
        st["last_run"] = self.now
        self.save(self.state_file, st)
        return changed

    # ------------------------------------------------ 1. watch state
    def sync_watched(self, st):
        direction = self.cfg["SYNC_WATCHED"]
        base = st.setdefault("watched", {})
        keys = set()
        for rk in self.psnap:
            if rk in self.jid_by_rk:
                keys.add(f"{rk}|{self.jid_by_rk[rk]}")
        for jid, i in self.jitems.items():
            if jid in self.rk_by_jid and not is_default(jf_state(i.get("UserData"))):
                keys.add(f"{self.rk_by_jid[jid]}|{jid}")
        keys |= set(base)

        plans = []
        for key in sorted(keys):
            rk, jid = key.split("|")
            if jid not in self.jitems or self.jid_by_rk.get(rk) != jid:
                base.pop(key, None)  # item gone or re-paired; its new pair starts fresh
                continue
            b = base.get(key)
            bp, bj = (st_from_list(b["p"]), st_from_list(b["j"])) if b else (None, None)
            if rk in self.psnap:
                p = plex_state(self.psnap[rk])
            elif bp is not None and not is_default(bp):
                m = self.plex.item(rk)  # its state was cleared, or the item is gone: check
                if m is None:
                    base.pop(key, None)
                    continue
                p = plex_state(m)
            else:
                p = DEFAULT
            j = jf_state(self.jitems[jid].get("UserData"))
            to_plex, to_jf = plan_watch(p, j, bp, bj, self.now, float(self.cfg["RESUME_MAX_AGE_DAYS"]) * 86400,
                                        self.keep_resume)
            r_plex, r_jf = plan_rating(p, j, bp, bj)
            if direction == "plex-to-jellyfin":
                to_plex = r_plex = None
            elif direction == "jellyfin-to-plex":
                to_jf = r_jf = None
            ops_p = target_ops(to_plex, p) if to_plex else []
            ops_j = target_ops(to_jf, j) if to_jf else []
            if r_plex:
                ops_p.append(("rate", r_plex[1]))
            if r_jf:
                ops_j.append(("rate", r_jf[1]))
            plans.append((key, rk, jid, p, j, ops_p, ops_j))

        unwatch = sum(1 for *_, op, oj in plans for o in op + oj if o[0] == "unplayed")
        limit = int(self.cfg["MAX_UNWATCH"])
        if unwatch > limit and not self.force:
            raise SyncError(f"{unwatch} items would be marked unwatched (limit MAX_UNWATCH={limit}); "
                            "nothing was changed. Check both servers, then run once with --force if it's right.")

        for key, rk, jid, p, j, ops_p, ops_j in plans:
            title = jf_title(self.jitems[jid])
            if ops_p:
                for o in ops_p:
                    log(f"  -> Plex     {title}: {describe(o)}")
                    self.apply_plex(rk, o)
                self.counts["to_plex"] += 1
                if not self.dry:
                    m = self.plex.item(rk)
                    p = plex_state(m) if m else p
            if ops_j:
                for o in ops_j:
                    log(f"  -> Jellyfin {title}: {describe(o)}")
                    self.apply_jf(jid, o, j)
                self.counts["to_jf"] += 1
                if not self.dry:
                    j = jf_state(self.jf.userdata(jid))
            if is_default(p) and is_default(j):
                base.pop(key, None)
            else:
                base[key] = {"p": list(p), "j": list(j)}

    def apply_plex(self, rk, o):
        if o[0] == "played":
            self.plex.scrobble(rk)
        elif o[0] == "unplayed":
            self.plex.unscrobble(rk)
        elif o[0] in ("progress", "resume"):  # on a watched item, progress keeps it watched
            self.plex.progress(rk, o[1])
        elif o[0] == "clear-resume":
            self.plex_recount(rk, max(1, o[1]))
        elif o[0] == "rate":
            self.plex.rate(rk, o[1])

    def plex_recount(self, rk, count):
        """Clear a watched item's resume point in Plex, keeping its play count. Plex ignores progress
        time=0, and only unscrobble clears the resume point: so unscrobble, then scrobble `count` times
        (neither adds a history entry). The planned count is saved first, so a run that stops halfway
        finishes it next time instead of reading the item as unwatched."""
        if self.dry:
            return
        pending = self.st.setdefault("plex_recount", {})
        pending[rk] = count
        self.save(self.state_file, self.st)
        self.plex.unscrobble(rk)
        for _ in range(count):
            self.plex.scrobble(rk)
        del pending[rk]

    def finish_plex_recounts(self, st):
        pending = st.get("plex_recount") or {}
        for rk, count in list(pending.items()):
            m = self.plex.item(rk)
            have = int((m or {}).get("viewCount") or 0)
            if m and have < count:
                log(f"  -> Plex     {plex_title(m)}: finishing an interrupted resume-point clear ({count} plays)")
                for _ in range(count - have):
                    self.plex.scrobble(rk)
            if not self.dry:
                del pending[rk]
        if not pending:
            st.pop("plex_recount", None)

    def apply_jf(self, jid, o, cur):
        if o[0] == "played":
            # watched wins over a resume point (with KEEP_REWATCH_RESUME, a 'resume' op may follow)
            self.jf.set_userdata(jid, {"Played": True, "PlayCount": max(1, cur.count + o[2]),
                                       "LastPlayedDate": iso(o[1]), "PlaybackPositionTicks": 0})
        elif o[0] == "unplayed":
            self.jf.unplayed(jid)
        elif o[0] == "progress":
            self.jf.set_userdata(jid, {"Played": False, "PlaybackPositionTicks": o[1] * TICKS,
                                       "LastPlayedDate": iso(o[2])})
        elif o[0] == "resume":  # keeps Played and the play count
            self.jf.set_userdata(jid, {"PlaybackPositionTicks": o[1] * TICKS, "LastPlayedDate": iso(o[2])})
        elif o[0] == "clear-resume":
            self.jf.set_userdata(jid, {"PlaybackPositionTicks": 0})
        elif o[0] == "rate":
            if o[1] is None:
                self.jf.clear_rating(jid)
            else:
                self.jf.set_userdata(jid, {"Rating": o[1]})

    # ------------------------------------------------ 2. watchlist <-> collection
    def sync_watchlist(self, w):
        direction = self.cfg["SYNC_WATCHLIST"]
        name = self.cfg["WATCHLIST_COLLECTION"]
        pairs = w.setdefault("pairs", {})      # plex guid -> {"jf": id, "title", "at", "type"}
        warned = set(w.get("warned", []))

        wl = {m["guid"]: m for m in self.plex.watchlist() if m.get("guid")}
        cid = self.jf.collection(name)
        members = {i["Id"]: i for i in self.jf.collection_items(cid)} if cid else {}
        if not cid and pairs:
            log(f"  collection '{name}' is missing: recreating it from the Plex watchlist")
            for g in pairs:
                pairs[g]["readd"] = True

        by_id = {}

        def jf_for(m):
            if not by_id:
                pool = [i for i in self.jitems.values() if i["Type"] == "Movie"]
                pool += self.jf.items("Series", fields="ProviderIds")
                for i in pool:
                    for k, v in (i.get("ProviderIds") or {}).items():
                        if v:
                            by_id.setdefault((i["Type"], k.lower(), str(v)), i["Id"])
            typ = "Series" if m.get("type") == "show" else "Movie"
            for k, v in plex_ids(m).items():
                if (typ, k, v) in by_id:
                    return by_id[(typ, k, v)]
            return None

        def plex_guid_for(item):
            if item["Type"] == "Movie":
                rk = self.rk_by_jid.get(item["Id"])
                return self.idx["items"].get(rk, [None, None, None, ""])[3] if rk else ""
            ids = {k.lower(): str(v) for k, v in (item.get("ProviderIds") or {}).items() if v}
            for guid, sids, _ in self.idx.get("shows", {}).values():
                if any(ids.get(k) == v for k, v in sids.items()):
                    return guid
            return ""

        add_jf, rm_jf, add_plex, rm_plex = [], [], [], []
        jf_paired = {p["jf"] for p in pairs.values()}
        for g, rec in list(pairs.items()):
            in_w, in_c = g in wl, rec["jf"] in members
            if rec.pop("readd", False) and in_w:
                add_jf.append((g, rec["jf"], rec["title"]))
                continue
            if in_w and in_c:
                if (rec.get("type") == "movie" and self.cfg["WATCHLIST_REMOVE_WATCHED_MOVIES"] == "yes"):
                    j = jf_state((self.jitems.get(rec["jf"]) or {}).get("UserData"))
                    if j.played and j.last > rec["at"]:
                        rm_plex.append((g, rec["title"] + " (watched)"))
                        rm_jf.append((g, rec["jf"], rec["title"] + " (watched)"))
            elif in_c:      # gone from the Plex watchlist
                rm_jf.append((g, rec["jf"], rec["title"]))
            elif in_w:      # removed from the collection
                rm_plex.append((g, rec["title"]))
            else:
                del pairs[g]
        for g, m in wl.items():
            if g in pairs:
                continue
            jid = jf_for(m)
            if not jid:
                continue    # not in the library (yet)
            if jid in jf_paired:
                continue
            pairs[g] = {"jf": jid, "title": m.get("title", ""), "at": self.now, "type": m.get("type")}
            jf_paired.add(jid)
            if jid not in members:
                add_jf.append((g, jid, m.get("title", "")))
        for jid, item in members.items():
            if jid in jf_paired:
                continue
            g = plex_guid_for(item)
            if g in pairs:
                continue  # that title is already paired with another Jellyfin item
            if not g.startswith("plex://"):
                if jid not in warned:
                    log(f"  watchlist: '{item.get('Name')}' is in the collection but not in a Plex library; "
                        "it can't go on the Plex watchlist")
                    warned.add(jid)
                continue
            pairs[g] = {"jf": jid, "title": item.get("Name", ""), "at": self.now,
                        "type": "show" if item["Type"] == "Series" else "movie"}
            if g not in wl:
                add_plex.append((g, item.get("Name", "")))

        if direction == "plex-to-jellyfin":
            for g, _ in add_plex + rm_plex:
                pairs.pop(g, None)
            add_plex, rm_plex = [], []
        elif direction == "jellyfin-to-plex":
            for g, *_ in add_jf + rm_jf:
                pairs.pop(g, None)
            add_jf, rm_jf = [], []
        n_rm = len(rm_jf) + len(rm_plex)
        if n_rm > int(self.cfg["MAX_REMOVALS"]) and not self.force:
            raise SyncError(f"{n_rm} watchlist removals planned (limit MAX_REMOVALS); nothing was changed. "
                            "Run once with --force if it's right.")

        for g, t in add_plex:
            log(f"  -> Plex     watchlist + {t}")
            self.plex.watchlist_add(g.rsplit("/", 1)[1])
        for g, t in rm_plex:
            log(f"  -> Plex     watchlist - {t}")
            self.plex.watchlist_remove(g.rsplit("/", 1)[1])
        if add_jf:
            ids = [j for _, j, _ in add_jf]
            for _, _, t in add_jf:
                log(f"  -> Jellyfin {name} + {t}")
            if not cid:
                log(f"  creating collection '{name}'")
                cid = self.jf.collection_create(name, ids[:50])
                ids = ids[50:]
            if cid and ids:
                self.jf.collection_add(cid, ids)
        if rm_jf and cid:
            for _, _, t in rm_jf:
                log(f"  -> Jellyfin {name} - {t}")
            self.jf.collection_remove(cid, sorted({j for _, j, _ in rm_jf}))
        for g, *_ in rm_plex + rm_jf:
            pairs.pop(g, None)
        self.counts["watchlist"] += len(add_plex) + len(rm_plex) + len(add_jf) + len(rm_jf)
        w["warned"] = sorted(warned & set(members))

    # ------------------------------------------------ 3. playlists
    def sync_playlists(self, links):
        """links: [{"plex": rk, "jf": id, "title", "items": [pair keys]}]; returns the new list."""
        direction = self.cfg["SYNC_PLAYLISTS"]
        pp = {p["ratingKey"]: p for p in self.plex.playlists()}
        jp = {p["Id"]: p for p in self.jf.playlists()}

        gone_p = [l for l in links if l["plex"] not in pp]
        gone_j = [l for l in links if l["jf"] not in jp]
        for side, gone in (("Plex", gone_p), ("Jellyfin", gone_j)):
            if len(gone) >= 2 and len(gone) == len(links):
                raise SyncError(f"all {len(links)} linked playlists are missing on {side}; nothing was changed")

        for l in list(links):
            p_ok, j_ok = l["plex"] in pp, l["jf"] in jp
            if p_ok and j_ok:
                continue
            links.remove(l)
            if p_ok and direction in ("both", "jellyfin-to-plex"):
                log(f"  -> Plex     playlist '{l['title']}' deleted (it was deleted in Jellyfin)")
                self.plex.playlist_delete(l["plex"])
                pp.pop(l["plex"])
                self.counts["playlists"] += 1
            elif j_ok and direction in ("both", "plex-to-jellyfin"):
                log(f"  -> Jellyfin playlist '{l['title']}' deleted (it was deleted in Plex)")
                self.jf.playlist_delete(l["jf"])
                jp.pop(l["jf"])
                self.counts["playlists"] += 1

        linked_p = {l["plex"] for l in links}
        linked_j = {l["jf"] for l in links}
        jp_by_name = {}
        for jid, p in jp.items():
            if jid not in linked_j:
                jp_by_name.setdefault(p["Name"], jid)
        for prk, p in pp.items():
            if prk in linked_p:
                continue
            jid = jp_by_name.pop(p["title"], None)
            if jid:
                links.append({"plex": prk, "jf": jid, "title": p["title"], "items": None})
                linked_j.add(jid)
            elif direction in ("both", "plex-to-jellyfin"):
                links.append({"plex": prk, "jf": None, "title": p["title"], "items": None})
        for jid, p in jp.items():
            if jid not in linked_j and direction in ("both", "jellyfin-to-plex"):
                links.append({"plex": None, "jf": jid, "title": p["Name"], "items": None})

        for l in links:
            self.sync_playlist(l, direction)
        return [l for l in links if l["plex"] and l["jf"]]

    def sync_playlist(self, l, direction):
        title = l["title"]
        pitems = self.plex.playlist_items(l["plex"]) if l["plex"] else []
        jitems = self.jf.playlist_items(l["jf"]) if l["jf"] else []
        p_entries = {}   # pair key -> plex playlistItemID
        for m in pitems:
            jid = self.jid_by_rk.get(m["ratingKey"])
            if jid:
                p_entries.setdefault(f"{m['ratingKey']}|{jid}", m.get("playlistItemID"))
        j_entries = {}   # pair key -> jellyfin PlaylistItemId
        for i in jitems:
            rk = self.rk_by_jid.get(i["Id"])
            if rk:
                j_entries.setdefault(f"{rk}|{i['Id']}", i.get("PlaylistItemId"))
        base = set(l["items"]) if l.get("items") is not None else None
        add_p, add_j, rm_p, rm_j, new_base = merge_sets(set(p_entries), set(j_entries), base)
        if direction == "plex-to-jellyfin":
            add_p, rm_p = set(), set()
        elif direction == "jellyfin-to-plex":
            add_j, rm_j = set(), set()
        n_rm = len(rm_p) + len(rm_j)
        if n_rm > int(self.cfg["MAX_REMOVALS"]) and not self.force:
            raise SyncError(f"playlist '{title}': {n_rm} removals planned (limit MAX_REMOVALS); nothing was "
                            "changed in it. Run once with --force if it's right.")
        order = [f"{m['ratingKey']}|{self.jid_by_rk[m['ratingKey']]}" for m in pitems if m["ratingKey"] in self.jid_by_rk]
        order += [f"{self.rk_by_jid[i['Id']]}|{i['Id']}" for i in jitems if i["Id"] in self.rk_by_jid]
        add_p = [k for k in dict.fromkeys(order) if k in add_p]
        add_j = [k for k in dict.fromkeys(order) if k in add_j]

        if not l["jf"] and add_j:
            log(f"  -> Jellyfin playlist '{title}' created with {len(add_j)} items")
            l["jf"] = self.jf.playlist_create(title, [k.split("|")[1] for k in add_j]) or "dry-run"
            add_j = []
            self.counts["playlists"] += 1
        if not l["plex"] and add_p:
            log(f"  -> Plex     playlist '{title}' created with {len(add_p)} items")
            l["plex"] = self.plex.playlist_create(title, [k.split("|")[0] for k in add_p]) or "dry-run"
            add_p = []
            self.counts["playlists"] += 1
        if add_j and l["jf"]:
            log(f"  -> Jellyfin playlist '{title}' +{len(add_j)}")
            self.jf.playlist_add(l["jf"], [k.split("|")[1] for k in add_j])
        if rm_j and l["jf"]:
            log(f"  -> Jellyfin playlist '{title}' -{len(rm_j)}")
            self.jf.playlist_remove(l["jf"], [j_entries[k] for k in rm_j])
        if add_p and l["plex"]:
            log(f"  -> Plex     playlist '{title}' +{len(add_p)}")
            self.plex.playlist_add(l["plex"], [k.split("|")[0] for k in add_p])
        for k in rm_p:
            if l["plex"]:
                self.plex.playlist_remove(l["plex"], p_entries[k])
        if rm_p:
            log(f"  -> Plex     playlist '{title}' -{len(rm_p)}")
        self.counts["playlists"] += len(add_p) + len(add_j) + len(rm_p) + len(rm_j)
        l["items"] = sorted(new_base)


def backup(cfg, path):
    """Write both sides' current state to one JSON file: everything this tool can change."""
    sync = Sync(cfg, dry=True)
    plex, jf = sync.plex, sync.jf
    sections = plex.sections(cfg["PLEX_LIBRARIES"])
    keep = ("ratingKey", "type", "title", "grandparentTitle", "parentIndex", "index", "year", "guid",
            "viewCount", "viewOffset", "lastViewedAt", "userRating", "lastRatedAt")
    psnap = sync.plex_snapshot(sections)
    out = {"made": iso(time.time()), "version": VERSION,
           "plex": {"items": [dict({k: m.get(k) for k in keep}, files=plex_files(m)) for m in psnap.values()],
                    "watchlist": [{k: m.get(k) for k in ("guid", "type", "title", "year")} for m in plex.watchlist()],
                    "playlists": [{"ratingKey": p["ratingKey"], "title": p["title"],
                                   "items": [m["ratingKey"] for m in plex.playlist_items(p["ratingKey"])]}
                                  for p in plex.playlists()]},
           "jellyfin": {"items": [{"Id": i["Id"], "Type": i["Type"], "Name": jf_title(i), "Path": i.get("Path"),
                                   "UserData": i.get("UserData")}
                                  for i in jf.items("Movie,Episode")
                                  if not is_default(jf_state(i.get("UserData")))],
                        "playlists": [{"Id": p["Id"], "Name": p["Name"],
                                       "items": [i["Id"] for i in jf.playlist_items(p["Id"])]}
                                      for p in jf.playlists()]}}
    cid = jf.collection(cfg["WATCHLIST_COLLECTION"]) if cfg["WATCHLIST_COLLECTION"] else None
    out["jellyfin"]["collection"] = {"Id": cid, "Name": cfg["WATCHLIST_COLLECTION"],
                                     "items": [i["Id"] for i in jf.collection_items(cid)] if cid else []}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    log(f"backup: {len(out['plex']['items'])} Plex and {len(out['jellyfin']['items'])} Jellyfin items with a "
        f"watch state, {len(out['plex']['watchlist'])} on the watchlist, written to {path}")


def describe(o):
    if o[0] == "played":
        return f"watched ({when(o[1])})" + (f", +{o[2]} plays" if o[2] > 1 else "")
    if o[0] == "unplayed":
        return "unwatched"
    if o[0] == "progress":
        return f"resume at {o[1] // 60}:{o[1] % 60:02d} ({when(o[2])})"
    if o[0] == "resume":
        return f"still watched, resume at {o[1] // 60}:{o[1] % 60:02d} ({when(o[2])})"
    if o[0] == "clear-resume":
        return "still watched, resume point cleared"
    if o[0] == "rate":
        return "rating cleared" if o[1] is None else f"rating {o[1]:g}/10"
    return str(o)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Two-way sync of watch state, watchlist and playlists between "
                                             "a Plex account and a Jellyfin user.")
    ap.add_argument("--config", help="config file (KEY=VALUE lines); environment variables override it")
    ap.add_argument("--dry-run", action="store_true", help="print what would change; write nothing")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="keep running, one sync every SECONDS")
    ap.add_argument("--force", action="store_true", help="go past the MAX_UNWATCH / MAX_REMOVALS safety limits")
    ap.add_argument("--reindex", action="store_true", help="rebuild the Plex item index now")
    ap.add_argument("--backup", metavar="FILE", help="save both servers' current state to a JSON file and exit")
    ap.add_argument("--version", action="version", version=f"plex-jellyfin-sync {VERSION}")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
    except (SyncError, OSError) as e:
        log(f"config error: {e}")
        return 2
    if a.backup:
        try:
            backup(cfg, a.backup)
            return 0
        except Exception as e:
            log(f"backup failed: {type(e).__name__}: {e}")
            return 1
    while True:
        rc = 0
        try:
            Sync(cfg, dry=a.dry_run, force=a.force, reindex=a.reindex).run()
        except SyncError as e:
            log(f"error: {e}")
            rc = 2
        except Exception as e:  # network errors etc.: report, and keep looping in --loop mode
            log(f"error: {type(e).__name__}: {e}")
            if os.environ.get("DEBUG"):
                traceback.print_exc()
            rc = 1
        if not a.loop:
            return rc
        a.reindex = False
        time.sleep(a.loop)


if __name__ == "__main__":
    sys.exit(main())
