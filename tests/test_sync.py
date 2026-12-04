"""Tests for plex-jellyfin-sync: the merge rules, and whole runs against in-memory fake servers."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import plex_jellyfin_sync as s  # noqa: E402

CLOCK = [1_800_000_000]


def tick(sec=600):
    CLOCK[0] += sec


def iso(ts):
    return s.iso(ts)


# ---------------------------------------------------------------- fakes

class FakePlex:
    def __init__(self):
        self.items = {}       # rk -> metadata dict
        self.catalog = {}     # discover key -> watchlist metadata (anything that can be added)
        self.wl = []          # discover keys, in order
        self.pls = {}         # rk -> {"title", "entries": [(itemid, rk)]}
        self.next_id = 1000
        self.writes = 0
        self.fail_scrobble = 0  # make the next n scrobbles fail, like a server that went away

    def add(self, rk, typ, title, path, ids, guid=None):
        self.items[rk] = {"ratingKey": rk, "type": typ, "title": title, "guid": guid or f"plex://{typ}/{rk}g",
                          "Media": [{"Part": [{"file": path}]}],
                          "Guid": [{"id": f"{k}://{v}"} for k, v in ids.items()]}

    def sections(self, names):
        return [{"key": "1", "type": "movie", "title": "Movies"}, {"key": "2", "type": "show", "title": "TV"}]

    def paged(self, path, params=None, base=None, size=1000):
        params = params or {}
        typ = {1: "movie", 4: "episode", 2: "show"}[params.get("type")]
        out = [m for m in self.items.values() if m["type"] == typ]
        if "unwatched" in params:
            out = [m for m in out if m.get("viewCount")]
        if "inProgress" in params:
            out = [m for m in out if m.get("viewOffset")]
        if "userRating>>" in params:
            out = [m for m in out if m.get("userRating")]
        return [dict(m) for m in out]

    def item(self, rk):
        return dict(self.items[rk]) if rk in self.items else None

    def scrobble(self, rk):
        if self.fail_scrobble:
            self.fail_scrobble -= 1
            raise ConnectionError("Plex went away")
        m = self.items[rk]
        self.writes += 1
        m["viewCount"] = (m.get("viewCount") or 0) + 1
        m["viewOffset"] = None
        m["lastViewedAt"] = CLOCK[0]

    def unscrobble(self, rk):
        self.writes += 1
        for k in ("viewCount", "viewOffset", "lastViewedAt"):
            self.items[rk].pop(k, None)

    def progress(self, rk, pos):
        self.writes += 1
        if pos:  # like the real server, time=0 is ignored
            self.items[rk]["viewOffset"] = pos * 1000
            self.items[rk]["lastViewedAt"] = CLOCK[0]

    def rate(self, rk, rating):
        self.writes += 1
        if rating == -1 or rating is None:
            self.items[rk].pop("userRating", None)
        else:
            self.items[rk]["userRating"] = float(rating)

    def watchlist(self):
        return [dict(self.catalog[k]) for k in self.wl]

    def watchlist_add(self, key):
        self.writes += 1
        if key not in self.wl:
            self.wl.append(key)

    def watchlist_remove(self, key):
        self.writes += 1
        self.wl.remove(key)

    def playlists(self):
        return [{"ratingKey": k, "title": v["title"]} for k, v in self.pls.items()]

    def playlist_items(self, prk):
        return [{"ratingKey": rk, "playlistItemID": iid} for iid, rk in self.pls[prk]["entries"]]

    def _entries(self, rks):
        out = []
        for rk in rks:
            self.next_id += 1
            out.append((self.next_id, rk))
        return out

    def playlist_create(self, title, rks):
        self.writes += 1
        self.next_id += 1
        prk = f"pl{self.next_id}"
        self.pls[prk] = {"title": title, "entries": self._entries(rks)}
        return prk

    def playlist_add(self, prk, rks):
        self.writes += 1
        self.pls[prk]["entries"] += self._entries(rks)

    def playlist_remove(self, prk, iid):
        self.writes += 1
        self.pls[prk]["entries"] = [e for e in self.pls[prk]["entries"] if e[0] != iid]

    def playlist_delete(self, prk):
        self.writes += 1
        del self.pls[prk]


class FakeJF:
    def __init__(self):
        self.items = {}
        self.colls = {}       # id -> {"name", "ids": []}
        self.pls = {}         # id -> {"name", "entries": [(entryid, itemid)]}
        self.next_id = 5000
        self.writes = 0

    def add(self, jid, typ, name, path, ids):
        self.items[jid] = {"Id": jid, "Type": typ, "Name": name, "Path": path, "ProviderIds": ids,
                           "UserData": {"Played": False, "PlayCount": 0, "PlaybackPositionTicks": 0}}

    def items_(self, types, fields="Path,ProviderIds", **extra):
        want = set(types.split(","))
        if want == {"Playlist"}:
            return [{"Id": k, "Name": v["name"], "Type": "Playlist"} for k, v in self.pls.items()]
        return [_copy(i) for i in self.items.values() if i["Type"] in want]

    def userdata(self, jid):
        return dict(self.items[jid]["UserData"]) if jid in self.items else None

    def set_userdata(self, jid, d):
        self.writes += 1
        ud = self.items[jid]["UserData"]
        for k, v in d.items():
            if v is not None:
                ud[k] = v

    def unplayed(self, jid):
        self.writes += 1
        ud = self.items[jid]["UserData"]
        ud.update({"Played": False, "PlayCount": 0, "PlaybackPositionTicks": 0})
        ud.pop("LastPlayedDate", None)

    def clear_rating(self, jid):
        self.writes += 1
        self.items[jid]["UserData"].pop("Rating", None)

    def collection(self, name):
        return next((k for k, v in self.colls.items() if v["name"] == name), None)

    def collection_items(self, cid):
        return [_copy(self.items[i]) for i in self.colls[cid]["ids"]]

    def collection_create(self, name, ids):
        self.writes += 1
        self.colls["c1"] = {"name": name, "ids": list(ids)}
        return "c1"

    def collection_add(self, cid, ids):
        self.writes += 1
        self.colls[cid]["ids"] += [i for i in ids if i not in self.colls[cid]["ids"]]

    def collection_remove(self, cid, ids):
        self.writes += 1
        self.colls[cid]["ids"] = [i for i in self.colls[cid]["ids"] if i not in ids]

    def playlists(self):
        return self.items_("Playlist")

    def playlist_items(self, pid):
        return [{"Id": i, "PlaylistItemId": e} for e, i in self.pls[pid]["entries"]]

    def _entries(self, ids):
        out = []
        for i in ids:
            self.next_id += 1
            out.append((f"e{self.next_id}", i))
        return out

    def playlist_create(self, name, ids):
        self.writes += 1
        self.next_id += 1
        pid = f"jp{self.next_id}"
        self.pls[pid] = {"name": name, "entries": self._entries(ids)}
        return pid

    def playlist_add(self, pid, ids):
        self.writes += 1
        self.pls[pid]["entries"] += self._entries(ids)

    def playlist_remove(self, pid, entry_ids):
        self.writes += 1
        self.pls[pid]["entries"] = [e for e in self.pls[pid]["entries"] if e[0] not in entry_ids]

    def playlist_delete(self, pid):
        self.writes += 1
        del self.pls[pid]


def _copy(i):
    c = dict(i)
    c["UserData"] = dict(i["UserData"])
    return c


def make_servers(n_movies=4, n_eps=3):
    p, j = FakePlex(), FakeJF()
    for n in range(n_movies):
        p.add(f"m{n}", "movie", f"Movie {n}", f"/movies/M{n}.mkv", {"imdb": f"tt{n}", "tmdb": str(n)})
        j.add(f"J{n}", "Movie", f"Movie {n}", f"/movies/M{n}.mkv", {"Imdb": f"tt{n}", "Tmdb": str(n)})
        p.catalog[f"m{n}g"] = {"guid": f"plex://movie/m{n}g", "type": "movie", "title": f"Movie {n}",
                               "Guid": [{"id": f"imdb://tt{n}"}]}
    for n in range(n_eps):
        p.add(f"e{n}", "episode", f"Ep {n}", f"/tv/Show/E{n}.mkv", {"tvdb": str(900 + n)})
        j.add(f"JE{n}", "Episode", f"Ep {n}", f"/tv/Show/E{n}.mkv", {"Tvdb": str(900 + n)})
    return p, j


class Harness:
    def __init__(self, test, p, j, **cfg):
        self.p, self.j = p, j
        self.dir = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.dir)
        self.cfg = dict(s.DEFAULTS, JELLYFIN_USER="u", STATE_DIR=self.dir, **cfg)
        # the fake keeps its item store in .items; give the Sync a view whose items() is the query
        self.jview = _JFView(j)

    def run(self, **kw):
        tick(60)
        sync = s.Sync(self.cfg, now=CLOCK[0], plex=self.p, jf=self.jview, **kw)
        with _quiet():
            return sync.run()


class _JFView:
    def __init__(self, fake):
        self.f = fake

    def items(self, types, fields="Path,ProviderIds", **extra):
        return self.f.items_(types, fields, **extra)

    def __getattr__(self, name):
        return getattr(self.f, name)


class _quiet:
    def __enter__(self):
        self.old = sys.stdout
        sys.stdout = open(os.devnull, "w")

    def __exit__(self, *a):
        sys.stdout.close()
        sys.stdout = self.old


def pstate(p, rk):
    return s.plex_state(p.items[rk])


def jstate(j, jid):
    return s.jf_state(j.items[jid]["UserData"])


# ---------------------------------------------------------------- pure rules

class Rules(unittest.TestCase):
    def test_first_contact_watched_wins(self):
        p = s.St(True, 1, 0, None, 100)
        j = s.St(False, 0, 300, None, 200)
        to_p, to_j = s.plan_watch(p, j, None, None, 1000)
        self.assertIsNone(to_p)
        self.assertEqual(to_j.kind, "played")

    def test_first_contact_newer_resume_point(self):
        p = s.St(False, 0, 100, None, 100)
        j = s.St(False, 0, 900, None, 200)
        to_p, to_j = s.plan_watch(p, j, None, None, 1000)
        self.assertEqual((to_p.kind, to_p.pos), ("unplayed", 900))
        self.assertIsNone(to_j)

    def test_first_contact_skips_old_resume_points(self):
        p = s.St(False, 0, 100, None, 1000)
        j = s.DEFAULT
        self.assertEqual(s.plan_watch(p, j, None, None, 1000 + 200 * 86400, 112 * 86400), (None, None))
        to_p, to_j = s.plan_watch(p, j, None, None, 1000 + 20 * 86400, 112 * 86400)
        self.assertEqual(to_j.pos, 100)

    def test_conflict_newer_wins(self):
        b = s.St(False, 0, 0, None, 0)
        p = s.St(True, 1, 0, None, 500)        # watched in Plex at 500
        j = s.St(False, 0, 1200, None, 700)    # resumed in Jellyfin at 700
        to_p, to_j = s.plan_watch(p, j, b, b, 1000)
        self.assertEqual((to_p.kind, to_p.pos), ("unplayed", 1200))
        self.assertIsNone(to_j)

    def test_watched_item_resume_point_ignored(self):
        b = s.St(True, 1, 0, None, 100)
        p = s.St(True, 1, 600, None, 900)      # rewatch started, not finished
        self.assertEqual(s.plan_watch(p, b, b, b, 1000), (None, None))

    def test_rewatch_adds_plays(self):
        b = s.St(True, 1, 0, None, 100)
        p = s.St(True, 3, 0, None, 900)
        to_p, to_j = s.plan_watch(p, b, b, b, 1000)
        self.assertEqual((to_j.kind, to_j.delta, to_j.rewatch), ("played", 2, True))

    def test_target_ops(self):
        played = s.St(True, 2, 0, None, 5)
        fresh = s.DEFAULT
        self.assertEqual(s.target_ops(s.Target("played", 0, 9, 1, False), played), [])
        self.assertEqual(s.target_ops(s.Target("played", 0, 9, 1, True), played), [("played", 9, 1)])
        self.assertEqual(s.target_ops(s.Target("unplayed", 300, 9, 0, False), played),
                         [("unplayed",), ("progress", 300, 9)])
        self.assertEqual(s.target_ops(s.Target("unplayed", 0, 9, 0, False), s.St(False, 0, 400, None, 1)),
                         [("unplayed",)])
        self.assertEqual(s.target_ops(s.Target("unplayed", 0, 9, 0, False), fresh), [])

    def test_keep_resume_off_by_default(self):
        cfg = s.load_config(env={"JELLYFIN_USER": "u"})
        self.assertEqual(cfg["KEEP_REWATCH_RESUME"], "no")
        self.assertEqual(s.load_config(env={"JELLYFIN_USER": "u", "KEEP_REWATCH_RESUME": "True"})
                         ["KEEP_REWATCH_RESUME"], "yes")
        with self.assertRaises(s.SyncError):
            s.load_config(env={"JELLYFIN_USER": "u", "KEEP_REWATCH_RESUME": "maybe"})

    def test_keep_resume_rewatch_partway(self):
        b = s.St(True, 1, 0, None, 100)
        p = s.St(True, 1, 600, None, 900)      # rewatch stopped at 10:00
        to_p, to_j = s.plan_watch(p, b, b, b, 1000, keep_resume=True)
        self.assertIsNone(to_p)
        self.assertEqual((to_j.kind, to_j.pos, to_j.delta, to_j.t), ("played", 600, 0, 900))
        self.assertEqual(s.target_ops(to_j, b), [("resume", 600, 900)])
        # Plex and Jellyfin round differently: a few seconds apart is the same resume point
        self.assertEqual(s.plan_watch(p._replace(pos=605), b._replace(pos=600), p, b._replace(pos=600), 1000,
                                      keep_resume=True), (None, None))

    def test_keep_resume_finished_rewatch_clears_resume_point(self):
        b = s.St(True, 1, 600, None, 100)      # both sides: watched, rewatch stopped at 10:00
        p = s.St(True, 2, 0, None, 900)        # rewatch finished in Plex
        to_p, to_j = s.plan_watch(p, b, b, b, 1000, keep_resume=True)
        self.assertEqual((to_j.kind, to_j.pos, to_j.delta, to_j.rewatch), ("played", 0, 1, True))
        self.assertEqual(s.target_ops(to_j, b), [("played", 900, 1)])   # marking watched clears it

    def test_keep_resume_cleared_without_a_new_play(self):
        b = s.St(True, 3, 600, None, 100)
        j = s.St(True, 3, 0, None, 900)        # "mark watched" in Jellyfin: resume point gone, same count
        to_p, to_j = s.plan_watch(b, j, b, b, 1000, keep_resume=True)
        self.assertIsNone(to_j)
        self.assertEqual(s.target_ops(to_p, b), [("clear-resume", 3)])
        self.assertEqual(s.plan_watch(b, j, b, b, 1000), (None, None))  # setting off: ignored

    def test_keep_resume_both_moved_newer_wins(self):
        b = s.St(True, 1, 0, None, 100)
        p = s.St(True, 1, 600, None, 900)
        j = s.St(True, 1, 1200, None, 950)
        to_p, to_j = s.plan_watch(p, j, b, b, 1000, keep_resume=True)
        self.assertEqual((to_p.kind, to_p.pos), ("played", 1200))
        self.assertIsNone(to_j)

    def test_keep_resume_first_contact(self):
        now = 1000 + 200 * 86400
        age = 112 * 86400
        p = s.St(True, 1, 600, None, now - 50)
        j = s.St(True, 2, 0, None, now - 100)
        self.assertEqual(s.plan_watch(p, j, None, None, now, age), (None, None))       # off: unchanged
        to_p, to_j = s.plan_watch(p, j, None, None, now, age, keep_resume=True)        # newer one wins
        self.assertEqual((to_p, to_j.kind, to_j.pos, to_j.delta), (None, "played", 600, 0))
        old = p._replace(last=1000)
        self.assertEqual(s.plan_watch(old, j._replace(last=900), None, None, now, age, keep_resume=True),
                         (None, None))                                                 # too old: left
        to_p, to_j = s.plan_watch(p, s.DEFAULT, None, None, now, age, keep_resume=True)
        self.assertEqual(s.target_ops(to_j, s.DEFAULT), [("played", now - 50, 1), ("resume", 600, now - 50)])
        to_p, to_j = s.plan_watch(old, s.DEFAULT, None, None, now, age, keep_resume=True)
        self.assertEqual(s.target_ops(to_j, s.DEFAULT), [("played", 1000, 1)])

    def test_rating(self):
        n = s.St(False, 0, 0, None, 0)
        r8 = n._replace(rating=8.0)
        self.assertEqual(s.plan_rating(r8, n, None, None), (None, ("set", 8.0)))
        self.assertEqual(s.plan_rating(n, r8, n, n), (("set", 8.0), None))
        self.assertEqual(s.plan_rating(r8, n, r8, r8), (("set", None), None))

    def test_merge_sets(self):
        add_p, add_j, rm_p, rm_j, nb = s.merge_sets({"a", "b", "x"}, {"a", "c", "y"}, {"a", "b", "c"})
        self.assertEqual((add_p, add_j, rm_p, rm_j, nb), ({"y"}, {"x"}, {"b"}, {"c"}, {"a", "x", "y"}))
        self.assertEqual(s.merge_sets({"a"}, {"b"}, None), ({"b"}, {"a"}, set(), set(), {"a", "b"}))

    def test_conf_and_path_map(self):
        c = s.parse_conf('# x\nPLEX_URL="http://h:1"\nexport JELLYFIN_USER=bob\nBAD\n')
        self.assertEqual(c, {"PLEX_URL": "http://h:1", "JELLYFIN_USER": "bob"})
        pm = s.parse_path_map("/data=/media; /data/tv=/tv")
        self.assertEqual(s.map_path("/data/tv/a.mkv", pm), "/tv/a.mkv")
        self.assertEqual(s.map_path("/data/movies/a.mkv", pm), "/media/movies/a.mkv")

    def test_pairing_by_path_then_unique_id(self):
        pidx = {"1": ["movie", ["/p/a.mkv"], {"imdb": "tt1"}, "plex://movie/1", "A"],
                "2": ["movie", ["/p/b.mkv"], {"imdb": "tt2"}, "plex://movie/2", "B"],
                "3": ["movie", ["/p/c.mkv"], {"imdb": "tt3"}, "plex://movie/3", "C"]}
        jitems = {"x": {"Type": "Movie", "Path": "/j/a.mkv", "ProviderIds": {"Imdb": "tt9"}},
                  "y": {"Type": "Movie", "Path": "/elsewhere/b.mkv", "ProviderIds": {"Imdb": "tt2"}},
                  "z1": {"Type": "Movie", "Path": "/z1.mkv", "ProviderIds": {"Imdb": "tt3"}},
                  "z2": {"Type": "Movie", "Path": "/z2.mkv", "ProviderIds": {"Imdb": "tt3"}}}
        by_rk, by_jid = s.pair_items(pidx, jitems, s.parse_path_map("/p=/j"))
        self.assertEqual(by_rk, {"1": "x", "2": "y"})  # tt3 is ambiguous in Jellyfin: not paired


# ---------------------------------------------------------------- whole runs

class WatchSync(unittest.TestCase):
    def setUp(self):
        self.p, self.j = make_servers()
        self.h = Harness(self, self.p, self.j, SYNC_WATCHLIST="off", SYNC_PLAYLISTS="off")

    def settle(self):
        """A run after a sync must change nothing (no ping-pong)."""
        wp, wj = self.p.writes, self.j.writes
        self.assertEqual(self.h.run(), 0)
        self.assertEqual((self.p.writes, self.j.writes), (wp, wj))

    def test_first_run_merges_and_settles(self):
        self.p.items["m0"].update(viewCount=1, lastViewedAt=CLOCK[0] - 5000)
        self.j.items["J1"]["UserData"].update(Played=True, PlayCount=1, LastPlayedDate=iso(CLOCK[0] - 4000))
        self.j.items["JE0"]["UserData"].update(PlaybackPositionTicks=600 * s.TICKS, LastPlayedDate=iso(CLOCK[0] - 100))
        self.h.run()
        self.assertTrue(jstate(self.j, "J0").played)
        self.assertTrue(pstate(self.p, "m1").played)
        self.assertEqual(pstate(self.p, "e0").pos, 600)
        self.settle()

    def test_each_direction_and_back(self):
        self.h.run()
        tick()
        self.j.items["J2"]["UserData"].update(Played=True, PlayCount=1, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        self.assertTrue(pstate(self.p, "m2").played)
        self.settle()
        tick()
        self.p.unscrobble("m2")
        self.h.run()
        self.assertFalse(jstate(self.j, "J2").played)
        self.settle()
        tick()
        self.p.progress("e1", 1500)
        self.h.run()
        self.assertEqual(jstate(self.j, "JE1").pos, 1500)
        self.settle()
        tick()
        self.j.items["JE1"]["UserData"].update(PlaybackPositionTicks=2000 * s.TICKS, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        self.assertEqual(pstate(self.p, "e1").pos, 2000)
        self.settle()
        tick()  # resume point cleared in Jellyfin clears it in Plex too
        self.j.items["JE1"]["UserData"].update(PlaybackPositionTicks=0)
        self.h.run()
        self.assertEqual(pstate(self.p, "e1").pos, 0)
        self.settle()

    def test_watched_clears_resume_point_in_jellyfin(self):
        self.p.progress("m3", 700)
        self.h.run()
        tick()
        self.p.scrobble("m3")
        self.h.run()
        st = jstate(self.j, "J3")
        self.assertTrue(st.played)
        self.assertEqual(st.pos, 0)
        self.settle()

    def test_rewatch_and_ratings(self):
        self.p.scrobble("m0")
        self.h.run()
        tick()
        self.p.scrobble("m0")
        self.h.run()
        self.assertEqual(jstate(self.j, "J0").count, 2)
        self.settle()
        self.j.items["J0"]["UserData"].update(PlayCount=3, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        self.assertEqual(pstate(self.p, "m0").count, 3)
        self.settle()
        self.p.rate("m1", 8)
        self.h.run()
        self.assertEqual(jstate(self.j, "J1").rating, 8.0)
        self.settle()
        self.j.clear_rating("J1")
        self.h.run()
        self.assertIsNone(pstate(self.p, "m1").rating)
        self.settle()

    def test_unwatch_limit(self):
        for n in range(4):
            self.p.scrobble(f"m{n}")
        self.h.run()
        self.h.cfg["MAX_UNWATCH"] = "2"
        for n in range(4):
            self.p.unscrobble(f"m{n}")
        w = self.j.writes
        with self.assertRaises(s.SyncError):
            tick(60)
            sync = s.Sync(self.h.cfg, now=CLOCK[0], plex=self.p, jf=self.h.jview)
            with _quiet():
                sync.run()
        self.assertEqual(self.j.writes, w)
        self.assertEqual(self.h.run(force=True), 4)
        self.assertFalse(jstate(self.j, "J0").played)

    def test_deleted_plex_item_is_not_unwatched(self):
        self.p.scrobble("m0")
        self.h.run()
        del self.p.items["m0"]
        self.h.run()
        self.assertTrue(jstate(self.j, "J0").played)

    def test_one_way(self):
        self.h.cfg["SYNC_WATCHED"] = "plex-to-jellyfin"
        self.j.items["J1"]["UserData"].update(Played=True, PlayCount=1, LastPlayedDate=iso(CLOCK[0]))
        self.p.scrobble("m0")
        self.h.run()
        self.assertTrue(jstate(self.j, "J0").played)
        self.assertFalse(pstate(self.p, "m1").played)


class KeepRewatchResume(unittest.TestCase):
    """KEEP_REWATCH_RESUME=yes: a watched item keeps a resume point, both ways."""

    def setUp(self):
        self.p, self.j = make_servers()
        self.h = Harness(self, self.p, self.j, SYNC_WATCHLIST="off", SYNC_PLAYLISTS="off",
                         KEEP_REWATCH_RESUME="yes")

    settle = WatchSync.settle

    def watched_both(self, rk, jid, plays=1):
        for _ in range(plays):  # one play per run: a first run copies just one play
            self.p.scrobble(rk)
            self.h.run()
            tick()
        self.assertEqual(jstate(self.j, jid).count, plays)

    def test_plex_rewatch_partway_and_finished(self):
        self.watched_both("m0", "J0")
        self.p.progress("m0", 1500)
        self.h.run()
        st = jstate(self.j, "J0")
        self.assertEqual((st.played, st.count, st.pos), (True, 1, 1500))
        self.settle()
        tick()
        self.p.progress("m0", 2400)            # stopped again, later on
        self.h.run()
        self.assertEqual(jstate(self.j, "J0").pos, 2400)
        self.settle()
        tick()
        self.p.scrobble("m0")                  # finished: one more play, resume point gone
        self.h.run()
        st = jstate(self.j, "J0")
        self.assertEqual((st.played, st.count, st.pos), (True, 2, 0))
        self.settle()

    def test_jellyfin_rewatch_partway_and_finished(self):
        self.watched_both("e0", "JE0", plays=2)
        # a Jellyfin client stops partway; its ticks don't round to whole seconds
        self.j.items["JE0"]["UserData"].update(PlaybackPositionTicks=900 * s.TICKS + 4_321_987,
                                               LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        st = pstate(self.p, "e0")
        self.assertEqual((st.played, st.count, st.pos), (True, 2, 900))
        self.settle()
        tick()
        self.p.items["e0"]["viewOffset"] = 905_999  # Plex's own client nudges it by a few seconds: no event
        self.settle()
        tick()
        self.j.items["JE0"]["UserData"].update(PlayCount=3, PlaybackPositionTicks=0, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        st = pstate(self.p, "e0")
        self.assertEqual((st.played, st.count, st.pos), (True, 3, 0))
        self.settle()

    def test_resume_point_cleared_without_a_new_play(self):
        self.watched_both("m1", "J1", plays=3)
        self.j.items["J1"]["UserData"].update(PlaybackPositionTicks=700 * s.TICKS, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        self.assertEqual(pstate(self.p, "m1").pos, 700)
        tick()
        self.j.items["J1"]["UserData"].update(PlaybackPositionTicks=0, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        st = pstate(self.p, "m1")
        self.assertEqual((st.played, st.count, st.pos), (True, 3, 0))  # unscrobble + 3 scrobbles
        self.settle()

    def test_interrupted_clear_is_finished_next_run(self):
        self.watched_both("m1", "J1", plays=2)
        self.p.progress("m1", 700)
        self.h.run()
        tick()
        self.j.items["J1"]["UserData"].update(PlaybackPositionTicks=0, LastPlayedDate=iso(CLOCK[0]))
        self.p.fail_scrobble = 1               # Plex goes away right after the unscrobble
        with self.assertRaises(ConnectionError):
            self.h.run()
        self.assertFalse(pstate(self.p, "m1").played)
        self.h.run()                           # finishes the clear; Jellyfin is never unwatched
        self.assertEqual(pstate(self.p, "m1")[:3], (True, 2, 0))
        self.assertEqual(jstate(self.j, "J1")[:3], (True, 2, 0))
        self.settle()

    def test_turning_it_on_copies_nothing_old(self):
        self.h.cfg["KEEP_REWATCH_RESUME"] = "no"
        self.watched_both("m2", "J2")
        self.p.progress("m2", 1000)            # a rewatch from before the setting was on
        self.h.run()
        self.assertEqual(jstate(self.j, "J2").pos, 0)
        self.h.cfg["KEEP_REWATCH_RESUME"] = "yes"
        self.settle()                          # existing resume points on watched items stay as they are
        tick()
        self.p.progress("m2", 1300)            # the next change is copied
        self.h.run()
        self.assertEqual(jstate(self.j, "J2")[:3], (True, 1, 1300))
        self.settle()

    def test_off_ignores_rewatch_resume_points(self):
        self.h.cfg["KEEP_REWATCH_RESUME"] = "no"
        self.watched_both("m3", "J3")
        self.p.progress("m3", 1500)
        self.j.items["J3"]["UserData"].update(PlaybackPositionTicks=800 * s.TICKS, LastPlayedDate=iso(CLOCK[0]))
        self.settle()
        self.assertEqual(pstate(self.p, "m3").pos, 1500)
        self.assertEqual(jstate(self.j, "J3").pos, 800)


class WatchlistSync(unittest.TestCase):
    def setUp(self):
        self.p, self.j = make_servers()
        self.h = Harness(self, self.p, self.j, SYNC_PLAYLISTS="off")

    def coll(self):
        return set(self.j.colls["c1"]["ids"]) if self.j.colls else set()

    def test_both_ways(self):
        self.p.wl = ["m0g"]
        self.h.run()
        self.assertEqual(self.coll(), {"J0"})            # created from the Plex watchlist
        self.j.collection_add("c1", ["J1"])
        self.h.run()
        self.assertEqual(self.p.wl, ["m0g", "m1g"])      # added in Jellyfin -> Plex watchlist
        self.assertEqual(self.h.run(), 0)
        self.p.watchlist_remove("m0g")
        self.h.run()
        self.assertEqual(self.coll(), {"J1"})            # removed in Plex -> removed in Jellyfin
        self.j.collection_remove("c1", ["J1"])
        self.h.run()
        self.assertEqual(self.p.wl, [])                  # removed in Jellyfin -> removed in Plex
        self.assertEqual(self.h.run(), 0)

    def test_watched_movie_leaves_both(self):
        self.p.wl = ["m2g"]
        self.h.run()
        tick()
        self.j.items["J2"]["UserData"].update(Played=True, PlayCount=1, LastPlayedDate=iso(CLOCK[0]))
        self.h.run()
        self.assertEqual(self.p.wl, [])
        self.assertEqual(self.coll(), set())
        self.assertEqual(self.h.run(), 0)

    def test_not_in_library_waits(self):
        self.p.catalog["zzg"] = {"guid": "plex://movie/zzg", "type": "movie", "title": "Later",
                                 "Guid": [{"id": "imdb://tt77"}]}
        self.p.wl = ["zzg"]
        self.h.run()
        self.assertEqual(self.coll(), set())
        self.p.add("m77", "movie", "Later", "/movies/L.mkv", {"imdb": "tt77"}, guid="plex://movie/zzg")
        self.j.add("J77", "Movie", "Later", "/movies/L.mkv", {"Imdb": "tt77"})
        self.h.run()
        self.assertEqual(self.coll(), {"J77"})


class PlaylistSync(unittest.TestCase):
    def setUp(self):
        self.p, self.j = make_servers()
        self.h = Harness(self, self.p, self.j, SYNC_WATCHLIST="off")

    def jnames(self):
        return {v["name"]: [i for _, i in v["entries"]] for v in self.j.pls.values()}

    def pnames(self):
        return {v["title"]: [rk for _, rk in v["entries"]] for v in self.p.pls.values()}

    def test_create_edit_delete_both_ways(self):
        self.p.playlist_create("Mine", ["m0", "e1"])
        self.j.playlist_create("Theirs", ["J2"])
        self.h.run()
        self.assertEqual(self.jnames()["Mine"], ["J0", "JE1"])
        self.assertEqual(self.pnames()["Theirs"], ["m2"])
        self.assertEqual(self.h.run(), 0)
        pid = next(k for k, v in self.j.pls.items() if v["name"] == "Mine")
        self.j.playlist_add(pid, ["J3"])
        prk = next(k for k, v in self.p.pls.items() if v["title"] == "Mine")
        self.p.playlist_remove(prk, self.p.pls[prk]["entries"][0][0])   # m0 out in Plex
        self.h.run()
        self.assertEqual(self.pnames()["Mine"], ["e1", "m3"])
        self.assertEqual(self.jnames()["Mine"], ["JE1", "J3"])
        self.assertEqual(self.h.run(), 0)
        self.p.playlist_delete(prk)
        self.h.run()
        self.assertNotIn("Mine", self.jnames())
        self.assertIn("Theirs", self.jnames())

    def test_same_name_is_merged_not_duplicated(self):
        self.p.playlist_create("Same", ["m0"])
        self.j.playlist_create("Same", ["J1"])
        self.h.run()
        self.assertEqual(len(self.p.pls), 1)
        self.assertEqual(sorted(self.pnames()["Same"]), ["m0", "m1"])
        self.assertEqual(sorted(self.jnames()["Same"]), ["J0", "J1"])


if __name__ == "__main__":
    unittest.main()
