"""End-to-end tests: runs the real script against fake Raindrop and GoodLinks servers."""
import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

class W: pass
w = W()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, code, obj=None):
        b = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def go(self):
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        m, p = self.command, u.path
        if m != "GET": w.writes.append((m, p, body))
        if self.headers["Authorization"] != "Bearer t": return self.out(401, {})
        if p.startswith("/r/"):
            w.rcalls += 1
            if w.limit429: w.limit429 -= 1; return self.out(429, {})
            if p == "/r/raindrops/0":
                src = w.stale if w.stale is not None else w.rd
                hits = [d for d in src.values() if not d["removed"]]
                i = int(q["page"]) * 50
                return self.out(200, {"result": True, "items": hits[i:i+50], "count": len(hits) + w.short})
            if p == "/r/raindrop" and m == "POST":
                d = rd(body["link"], *body["tags"]); d["title"] = body.get("title"); d["created"] = body.get("created")
                return self.out(200, {"result": True, "item": d})
            d = w.rd.get(p.split("/")[-1])
            if not d: return self.out(404, {})
            if m == "PUT": d["tags"] = body["tags"]
            if m == "DELETE":
                assert not d["removed"], "would be erased permanently"
                d["removed"] = True
            return self.out(200, {"result": True, "item": d})
        p = p[2:]
        if w.gdown: return self.out(503, {})
        live = {i: l for i, l in w.gl.items() if not l["trash"]}
        if p == "/lists/all":
            L = [l for l in live.values() if l["url"] not in w.hidden]
            o, k = int(q["offset"]), int(q["limit"])
            return self.out(200, {"data": L[o:o+k], "hasMore": len(L) > o+k})
        if p == "/links" and m == "GET":
            for l in live.values():
                if q["url"] == l.get("orig") or canon(l["url"]) == canon(q["url"]) and not l.get("orig"): return self.out(200, l)
            return self.out(404, {})
        if p == "/links" and m == "POST":
            if not body["url"].startswith("http"): return self.out(400, {})
            for l in live.values():
                if canon(l["url"]) == canon(body["url"]): break
            else:
                l = gl(body["url"], None); l["tags"] = drop_parents(body.get("tags") or []); l["title"] = body.get("title")
            l["readAt"] = "now" if body["read"] else None; l["addedAt"] = body.get("addedAt")
            return self.out(200, l if w.post_returns else None)
        if p == "/links" and m == "DELETE":
            if q["id"] not in live: return self.out(404, {})
            live[q["id"]]["trash"] = True; return self.out(204)
        l = live.get(p.split("/")[-1])
        if not l: return self.out(404, {})
        if m == "PATCH":
            if "read" in body: l["readAt"] = "now" if body["read"] else None
            t = [x for x in l["tags"] or [] if x not in body.get("removedTags", [])]
            l["tags"] = drop_parents(t + [x for x in body.get("addedTags", []) if x not in t])
        self.out(200, l)
    do_GET = do_PUT = do_POST = do_PATCH = do_DELETE = go

def drop_parents(tags): return [t for t in tags if not any(o.startswith(t + "/") for o in tags)]
def canon(u): return u.split("?ref=")[0]  # GoodLinks may treat some addresses as one

def rd(url, *tags):
    i = str(len(w.rd) + 1)
    w.rd[i] = {"_id": int(i), "link": url, "title": "T " + url, "tags": list(tags), "created": "2020-01-02T03:04:05.678Z", "removed": False, "collection": {"$id": -1}}
    return w.rd[i]
def gl(url, read="old", tags=None):
    i = f"g{len(w.gl)+1}"
    w.gl[i] = {"id": i, "url": url, "readAt": read, "trash": False, "tags": tags, "addedAt": "2021-01-01T00:00:00Z"}
    return w.gl[i]
def find(url): return next((l for l in w.gl.values() if l["url"] == url and not l["trash"]), None)

srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{srv.server_port}"
SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "raindrop_goodlinks_sync.py")

class T(unittest.TestCase):
    def setUp(self):
        w.rd, w.gl, w.writes, w.rcalls, w.stale, w.short, w.gdown, w.limit429, w.post_returns, w.hidden = {}, {}, [], 0, None, 0, False, 0, True, set()
        self.dir = tempfile.mkdtemp()
    def run_(self, *a, code=0, **env):
        w.writes.clear(); w.rcalls = 0
        r = subprocess.run([sys.executable, SCRIPT, *a], capture_output=True, text=True,
            env={**os.environ, "RAINDROP_API": B+"/r", "GOODLINKS_API": B+"/g", "RAINDROP_TOKEN": "t", "GOODLINKS_TOKEN": "t", "RGS_DATA_DIR": self.dir, **env})
        self.assertEqual(r.returncode, code, r.stdout + r.stderr); self.assertNotIn("Traceback", r.stderr)
        return r.stdout + r.stderr
    def stable(self): self.run_(); self.assertEqual(w.writes, [])
    def pair(self, u="https://a", *tags):
        d = rd(u, *(tags or ("x", "_readlater"))); self.run_(); return d, find(u)

    def put(self, name, data):
        with open(os.path.join(self.dir, name), "w") as f: json.dump(data, f)

    # --- first match
    def test_everything_copied_both_ways(self):
        rd("https://a", "x", "_readlater"); rd("https://b", "y"); gl("https://c", None, ["z"]); gl("https://d", "old", ["q"]); self.run_()
        self.assertIsNone(find("https://a")["readAt"]); self.assertEqual(find("https://a")["tags"], ["x"])
        self.assertTrue(find("https://b")["readAt"]); self.assertEqual(find("https://b")["addedAt"], "2020-01-02T03:04:05Z")
        t = {d["link"]: d["tags"] for d in w.rd.values()}
        self.assertEqual(t["https://c"], ["z", "_readlater"]); self.assertEqual(t["https://d"], ["q"]); self.stable()
    def test_union_ignores_case(self):
        d = rd("https://a", "x", "Mac"); l = gl("http://www.a/", "old", ["mac", "y"]); self.run_()
        self.assertEqual(d["tags"], ["x", "Mac", "y"]); self.assertEqual(l["tags"], ["mac", "y", "x"]); self.assertEqual(l["readAt"], "old")
        self.assertEqual((len(w.rd), len(w.gl)), (1, 1)); self.stable()
    def test_first_match_unread_wins(self):
        d = rd("https://a"); gl("https://a", None); rd("https://b", "_readlater"); l = gl("https://b"); self.run_()
        self.assertEqual(d["tags"], ["_readlater"]); self.assertIsNone(l["readAt"]); self.stable()
    def test_different_pages_not_matched(self):
        rd("https://a/#one"); rd("https://a/?p=1"); gl("https://a/#two"); self.run_(); self.assertEqual((len(w.rd), len(w.gl)), (3, 3)); self.stable()
    def test_migration_and_backup(self):
        d = rd("https://a", "x", "_readlater"); l = gl("https://a", None, ["y"]); e = rd("https://b", "_readlater"); e["removed"] = True; m = gl("https://b", None)
        self.put("state.json", {"pairs": {"1": {"goodlinks_id": "g1", "url": "https://a", "unread": True}, "2": {"goodlinks_id": "g2", "url": "https://b", "unread": True}},
                   "skipped": {}, "started": True}); self.run_()
        self.assertEqual(set(d["tags"]), {"x", "y", "_readlater"}); self.assertEqual(set(l["tags"]), {"x", "y"}); self.assertTrue(m["trash"])
        self.assertEqual(len([f for f in os.listdir(self.dir) if f.startswith("backup")]), 1); self.stable()
        self.assertEqual(len([f for f in os.listdir(self.dir) if f.startswith("backup")]), 1)
    # --- later changes
    def test_read_and_unread(self):
        d, l = self.pair(); l["readAt"] = "n"; self.run_(); self.assertEqual(d["tags"], ["x"]); self.stable()
        l["readAt"] = None; self.run_(); self.assertEqual(d["tags"], ["x", "_readlater"]); self.stable()
        d["tags"] = ["x"]; self.run_(); self.assertTrue(l["readAt"]); self.stable()
        d["tags"] = ["x", "_readlater"]; self.run_(); self.assertIsNone(l["readAt"]); self.stable()
    def test_tag_changes(self):
        d, l = self.pair("https://a", "x", "y"); l["readAt"] = "kept"
        d["tags"] = ["y", "new"]; l["tags"] = ["x", "y", "gl"]; self.run_()
        self.assertEqual(set(d["tags"]), {"y", "new", "gl"}); self.assertEqual(set(l["tags"]), {"y", "new", "gl"}); self.assertEqual(l["readAt"], "kept"); self.stable()
        l["tags"] = None; self.run_(); self.assertEqual(d["tags"], []); self.stable()
    def test_parent_tags_goodlinks_drops(self):
        d = rd("https://a", "fonts/sans"); l = gl("https://a", "old", ["fonts"]); e = rd("https://b", "fonts", "fonts/x"); self.run_()
        self.assertEqual(l["tags"], ["fonts/sans"]); self.assertEqual(set(d["tags"]), {"fonts", "fonts/sans"}); self.assertEqual(e["tags"], ["fonts", "fonts/x"]); self.stable()
        f = rd("https://a", "fonts"); self.run_(); self.assertEqual(set(f["tags"]), {"fonts", "fonts/sans"}); self.stable()
        g = rd("https://c", "fonts"); self.run_(); m = find("https://c"); m["tags"] = ["fonts/serif"]; self.run_()
        self.assertEqual(g["tags"], ["fonts", "fonts/serif"]); self.stable()
        g["tags"] = ["fonts"]; self.run_(); self.assertEqual(m["tags"], []); self.stable()
    def test_unread_tag_never_reaches_goodlinks(self):
        rd("https://a", "x", "_readlater"); rd("https://b", "_ReadLater"); l = gl("https://c"); c = rd("https://c"); self.run_()
        c["tags"] = ["_readlater", "y"]; self.run_(); self.assertIsNone(l["readAt"]); self.assertEqual(l["tags"], ["y"])
        for k in w.gl.values(): self.assertFalse([t for t in k["tags"] or [] if t.lower() == "_readlater"]); self.assertIsNone(k["readAt"])
        self.stable()
    # --- deletes
    def test_deleted_in_gl(self):
        d, l = self.pair("https://a", "x"); l["trash"] = True; self.run_(); self.assertTrue(d["removed"]); self.stable()
    def test_deleted_in_rd(self):
        d, l = self.pair(); d["removed"] = True; self.run_(); self.assertTrue(l["trash"]); self.stable()
        d["removed"] = False; self.run_(); self.assertIsNotNone(find("https://a")); self.stable()
    def test_purged_in_rd(self):
        d, l = self.pair(); w.rd.clear(); self.run_(); self.assertTrue(l["trash"]); self.stable()
    def test_deleted_in_both(self):
        d, l = self.pair(); d["removed"] = l["trash"] = True; self.stable()
    def test_replaced_not_deleted(self):
        d, l = self.pair("https://a", "x"); l["trash"] = True; n = gl("https://a", "old"); self.run_()
        self.assertFalse(d["removed"]); self.assertEqual(n["tags"], ["x"]); self.stable()
        n["trash"] = True; e = rd("https://a", "x"); self.run_(); self.assertFalse(e["removed"]); self.assertIsNotNone(find("https://a")); self.stable()
    def test_duplicates(self):
        a = rd("https://a", "x"); b = rd("https://a", "y"); self.run_(); self.assertEqual(len(w.gl), 1); self.assertEqual(set(b["tags"]), {"x", "y"}); self.stable()
        a["removed"] = True; self.stable(); self.assertIsNotNone(find("https://a"))
        b["removed"] = True; self.run_(); self.assertIsNone(find("https://a")); self.stable()
    def test_goodlinks_sees_one_address(self):
        a = rd("https://a", "x"); b = rd("https://a?ref=1", "y"); self.run_(); self.assertEqual(len(w.gl), 1)
        self.run_(); self.assertEqual(set(find("https://a")["tags"]), {"x", "y"}); self.assertEqual(set(b["tags"]), {"x", "y"}); self.stable()
        a["removed"] = True; self.stable(); self.assertFalse(b["removed"])
    def test_redirected_pages_keep_their_own_link(self):
        h = rd("https://h", "home"); p = rd("https://h/post", "p"); gl("https://h", "old"); l = gl("https://h", "old"); l["orig"] = "https://h/post"
        self.run_(); self.run_(); self.stable(); self.assertEqual(len(w.gl), 2)
        p["tags"].append("new"); self.run_(); self.assertIn("new", l["tags"]); self.assertNotIn("new", h["tags"]); self.stable()
        l["trash"] = True; self.run_(); self.assertTrue(p["removed"]); self.assertFalse(h["removed"]); self.stable()
    def test_stale_raindrop_list(self):
        d, l = self.pair("https://a", "x"); w.stale = {}; self.stable()
        w.stale = json.loads(json.dumps(w.rd)); l["tags"] = ["x", "y"]; self.run_(); self.stable(); self.assertEqual(l["tags"], ["x", "y"])
    def test_unlisted_new_link_is_no_delete(self):
        d = rd("https://a"); w.hidden = {"https://a"}; self.run_(); self.run_(); self.assertFalse(d["removed"])
        w.hidden = set(); self.run_(); self.stable(); self.assertEqual(len(w.gl), 1)
    # --- safety
    def test_dry_run(self):
        rd("https://a", "_readlater"); self.assertIn("1 change would", self.run_("--dry-run")); self.assertEqual(w.writes, [])
        self.assertFalse([f for f in os.listdir(self.dir) if f != "lock"])
    def test_outages(self):
        d, l = self.pair(); w.gdown = True; self.run_(code=1); self.assertEqual(w.writes, [])
        self.assertEqual(self.run_("--scheduled"), ""); w.gdown = False
        w.short = 1; self.run_(code=1); self.assertEqual(w.writes, []); w.short = 0
        self.run_(code=1, GOODLINKS_API="http://127.0.0.1:1"); self.assertEqual(w.writes, [])
        self.assertIn("token", self.run_("--scheduled", code=1, RAINDROP_TOKEN="bad"))
        self.assertEqual(self.run_("--scheduled", code=1, RAINDROP_TOKEN="bad"), ""); self.stable()
    def test_mass_delete_refused(self):
        for i in range(120): rd(f"https://a/{i}", "x")
        self.run_(); self.assertEqual(len(w.gl), 120); self.stable(); self.assertEqual(w.rcalls, 3)
        for l in w.gl.values(): l["trash"] = True
        self.run_(code=1); self.assertEqual(w.writes, []); self.assertFalse(any(d["removed"] for d in w.rd.values()))
        self.run_("--force"); self.assertTrue(all(d["removed"] for d in w.rd.values())); self.stable()
    def test_mass_read_refused(self):
        for i in range(30): rd(f"https://a/{i}", "_readlater")
        self.run_()
        for l in w.gl.values(): l["readAt"] = "n"
        self.run_(code=1); self.assertEqual(w.writes, []); self.run_("--force"); self.stable()
    def test_bad_url_and_empty_post_reply(self):
        w.post_returns = False; d = rd("ftp://a", "_readlater"); rd("https://b", "_readlater"); self.run_()
        self.assertIsNotNone(find("https://b")); self.stable(); self.assertFalse(d["removed"])
        d["link"] = "https://a"; self.run_(); self.assertIsNotNone(find("https://a")); self.stable()
    def test_raindrop_api_addresses_left_alone(self):
        u = "https://api.raindrop.io/rest/v1/raindrop"
        a = rd(u, "x"); b = rd(u, "y", "_readlater"); rd("https://api.raindrop.io/v2/raindrop/5/file?type=application/pdf"); rd("https://app.raindrop.io/x")
        self.run_(); self.assertEqual(len(w.gl), 1); self.assertEqual((a["tags"], b["tags"]), (["x"], ["y", "_readlater"])); self.stable()
        l = gl(u, None, ["z"]); self.stable(); a["removed"] = True; self.stable(); l["trash"] = True; self.stable(); self.assertFalse(b["removed"])
    def test_429(self):
        w.limit429 = 1; rd("https://a", "_readlater"); self.run_(); self.assertIsNotNone(find("https://a"))
    def test_damaged_state(self):
        self.put("library.json", {}); self.assertIn("damaged", self.run_(code=1))

unittest.main()
