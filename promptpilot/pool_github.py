"""Optional GitHub receiver. One process per repository, no write token."""
import argparse
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib import request, error, parse


def dump(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def read(path, default=None):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else default


def api(path, bearer="", body=None, etag=""):
    headers = {"User-Agent": "PromptPilot-pool", "Accept": "application/vnd.github+json"}
    if bearer:
        headers["Authorization"] = "Bearer " + bearer
    if etag:
        headers["If-None-Match"] = etag
    req = request.Request("https://api.github.com/" + path,
                          None if body is None else json.dumps(body).encode(), headers)
    try:
        with request.urlopen(req, timeout=12) as response:
            return json.load(response), response.headers
    except error.HTTPError as exc:
        if exc.code == 304:
            return None, exc.headers
        raise


def jwt(app):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    def enc(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=")
    now = int(time.time())
    key = serialization.load_pem_private_key(app["pem"].encode(), password=None)
    payload = {"iss": str(app["id"]), "iat": now-60, "exp": now+480}
    raw = enc(b'{"alg":"RS256","typ":"JWT"}') + b"." + enc(json.dumps(payload).encode())
    return (raw + b"." + enc(key.sign(raw, padding.PKCS1v15(), hashes.SHA256()))).decode()


PERMS = dict(issues="read", pull_requests="read", checks="read", statuses="read",
             contents="read", actions="read")
EVENTS = ["issues", "issue_comment", "pull_request", "pull_request_review",
          "check_suite", "workflow_run", "push", "status"]


def independent_of_plan(ship, head, rows, repo):
    """Check only the bounded set already nominated for shipping, with no extra API calls."""
    if (not head or head != ship.get("headRefOid") or not ship.get("headRefName")
            or ship["headRefName"].lower().startswith("plan/")):
        return False
    paths = [f.get("path") for f in (ship.get("files") or {}).get("nodes", [])]
    links = ship.get("closingIssuesReferences") or {}
    if (not paths or len(paths) != ship.get("changedFiles")
            or not all(p and p.startswith(("internal/", "cmd/", "docs/", "e2e/", "tools/")) for p in paths)
            or (links.get("pageInfo") or {}).get("hasNextPage") is not False
            or not links.get("nodes")):
        return False
    for issue in links["nodes"]:
        row = rows.get(str(issue["number"]))
        if ((issue.get("repository") or {}).get("nameWithOwner") != repo
                or not row or row["pr"] or {"plan-needed", "plan-in-review"} & set(row["labels"])):
            return False
    return True


class Gateway:
    def __init__(self, root):
        self.root = Path(root)
        self.conf = read(self.root/"config.json")
        self.repo = self.conf["repo"]
        self.url = self.conf["url"]
        self.lock = threading.Lock()
        self.public = self.root/"cache.json"
        self.cache = read(self.public, dict(repo=self.repo, events=0, rows={}, generation=0,
                                           scanned=0, captured=0, hits=0, requests=0))
        if self.cache["repo"] != self.repo:
            raise ValueError("repository mismatch")
        self.app = read(self.root/"app.json")
        self.token = ""
        self.expiry = 0
        self.pages = {}
        self.wake = threading.Event()

    def setup(self, nonce):
        setup = read(self.root/"registration.json")
        if (self.app or not setup or setup["until"] < time.time()
                or not hmac.compare_digest(nonce, setup["nonce"])):
            raise ValueError
        manifest = dict(name=self.conf["name"], url=self.url, public=False,
                        redirect_url=self.url+"/github/callback",
                        hook_attributes=dict(url=self.url+"/github/events", active=True),
                        default_permissions=PERMS, default_events=EVENTS)
        form = html.escape(json.dumps(manifest), quote=True)
        return ('<!doctype html><meta charset="utf-8"><title>PromptPilot</title>'
                '<h2>PromptPilot · '+html.escape(self.repo)+'</h2>'
                '<p>Доступ к данным только для чтения. При установке выберите только этот репозиторий.</p>'
                '<form method="post" action="https://github.com/settings/apps/new?state='+setup["state"]+'">'
                '<input type="hidden" name="manifest" value="'+form+'">'
                '<button>Создать GitHub App</button></form>')

    def convert(self, code, state):
        with self.lock:
            setup = read(self.root/"registration.json")
            if (self.app or not setup or setup["until"] < time.time()
                    or not hmac.compare_digest(state, setup["state"])
                    or not re.fullmatch(r"[A-Za-z0-9_-]{10,180}", code)):
                raise ValueError
            obj, _ = api("app-manifests/"+code+"/conversions", body={})
            if (obj["owner"]["login"].lower() != self.repo.split("/")[0]
                    or obj["name"] != self.conf["name"] or obj.get("public", False)
                    or not obj["webhook_secret"] or not re.fullmatch("[a-z0-9-]+", obj["slug"])
                    or any(v != "read" for v in obj["permissions"].values())):
                raise ValueError
            app = {k: obj[k] for k in ("id", "slug", "pem", "webhook_secret")}
            dump(self.root/"app.json", app)
            self.app = app
            self.wake.set()
            (self.root/"registration.json").unlink()
            return "https://github.com/apps/"+app["slug"]+"/installations/new"

    def receive(self, raw, signature):
        keys = [self.conf["secret"]]
        if self.app:
            keys.append(self.app["webhook_secret"])
        if not any(hmac.compare_digest(signature, "sha256="+hmac.new(
                key.encode(), raw, hashlib.sha256).hexdigest()) for key in keys):
            raise ValueError
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError
        if obj.get("installation") and obj.get("action") in ("created", "added"):
            self.wake.set()
        if (obj.get("zen") or obj.get("installation")) and not obj.get("repository"):
            return
        if obj.get("repository", {}).get("full_name", "").lower() != self.repo:
            raise ValueError
        digest = hashlib.sha256(raw).hexdigest()
        with self.lock:
            c = self.cache
            if digest in c.get("recent", []):
                return
            c["recent"] = (c.get("recent", [])+[digest])[-256:]
            c["events"] += 1
            c["generation"] += 1
            c["last_event"] = int(time.time())
            item = obj.get("pull_request") or obj.get("issue") or {}
            number = item.get("number")
            if type(number) is int and number > 0:
                c["changed"] = list(dict.fromkeys(c.get("changed", [])+[number]))[-200:]
            dump(self.public, c)

    def access(self):
        if not self.app:
            return ""
        if self.expiry < time.time():
            auth = jwt(self.app)
            installation, _ = api("repos/"+self.repo+"/installation", auth)
            obj, _ = api("app/installations/"+str(int(installation["id"]))+"/access_tokens",
                         auth, {"repositories": [self.repo.split("/")[1]], "permissions": PERMS})
            if any(v != "read" for v in obj["permissions"].values()):
                raise ValueError
            self.token, self.expiry = obj["token"], time.time()+3000
        return self.token

    def sync(self):
        token = self.access()
        with self.lock:
            generation = self.cache["generation"]
        rows, hits, calls, remaining = {}, 0, 0, None
        retried = False

        def snapshot_read(*args, **kwargs):
            # One extra request for the entire scan. Only list pages and the
            # read-only GraphQL query below use this, never token creation.
            nonlocal calls, retried
            calls += 1
            try:
                return api(*args, **kwargs)
            except error.HTTPError as exc:
                if (retried or exc.code not in (502, 503, 504)
                        or exc.headers.get("Retry-After") is not None
                        or exc.headers.get("X-RateLimit-Remaining") == "0"
                        or (remaining is not None and 0 <= remaining < 8)):
                    raise
                exc.close()
            retried = True
            time.sleep(1)
            calls += 1
            return api(*args, **kwargs)

        for page in range(1, 21):
            path = f"repos/{self.repo}/issues?state=open&sort=created&direction=asc&per_page=100&page={page}"
            key = (bool(token), page)
            tag, old = self.pages.get(key, ("", []))
            items, headers = snapshot_read(path, token, etag=tag)
            remaining = int(headers.get("X-RateLimit-Remaining", -1))
            if items is None:
                items = old
                hits += 1
            else:
                items = [{"number": x["number"], "pr": "pull_request" in x, "comments": x["comments"],
                          "updated": x["updated_at"], "labels": [v["name"] for v in x["labels"]]}
                         for x in items]
                self.pages[key] = (headers.get("ETag", ""), items)
            rows.update({str(x["number"]): x for x in items})
            if len(items) < 100:
                break
            if 0 <= remaining < 8:
                raise ValueError
        else:
            raise ValueError
        if not token:
            # Open repositories can serve basic PR heads before App installation.
            for page in range(1, 21):
                if 0 <= remaining < 8:
                    raise ValueError
                key = ("heads", page)
                tag, old = self.pages.get(key, ("", []))
                pulls, headers = snapshot_read(
                    f"repos/{self.repo}/pulls?state=open&per_page=100&page={page}", etag=tag)
                remaining = int(headers.get("X-RateLimit-Remaining", -1))
                if pulls is None:
                    heads = old
                    hits += 1
                else:
                    heads = {str(x["number"]): x["head"]["sha"] for x in pulls}
                    self.pages[key] = (headers.get("ETag", ""), heads)
                for n, sha in heads.items():
                    if n in rows and rows[n]["pr"]:
                        rows[n]["head"] = sha
                if len(heads) < 100:
                    break
        history = None
        if token:
            if __package__:
                from .pool_flow import merged_history
            else:
                from pool_flow import merged_history
            query = """query($owner:String!, $name:String!, $cursor:String) {
              repository(owner:$owner,name:$name) {
                pullRequests(first:50,states:OPEN,after:$cursor) {
                  nodes {number headRefOid reviewDecision isDraft mergeStateStatus commits(last:1) {
                    nodes {commit {statusCheckRollup {state}}}}}
                  pageInfo {hasNextPage endCursor}
                }
              }
            }"""
            owner, name = self.repo.split("/")
            cursor = None
            history_query = query.replace("pullRequests(first:50", """
                shipping:pullRequests(first:8,states:OPEN,labels:["ship"],baseRefName:"main") {
                  nodes {number headRefOid headRefName changedFiles files(first:24) {nodes {path}}
                         closingIssuesReferences(first:8) {
                           nodes {number repository {nameWithOwner}} pageInfo {hasNextPage}}}
                }
                history:pullRequests(first:50,states:MERGED,baseRefName:"main",
                                      orderBy:{field:UPDATED_AT,direction:DESC}) {
                  nodes {number mergedAt updatedAt}
                  pageInfo {hasNextPage}
                }
                pullRequests(first:50""")
            for _ in range(40):
                obj, _headers = snapshot_read("graphql", token, dict(
                    query=query if cursor else history_query,
                    variables=dict(owner=owner, name=name, cursor=cursor)))
                if obj.get("errors"):
                    raise ValueError
                if cursor is None:
                    repository = obj["data"]["repository"]
                    history = merged_history(repository.get("history"))
                    shipping = {p["number"]:p for p in (repository.get("shipping") or {}).get("nodes", [])}
                prs = obj["data"]["repository"]["pullRequests"]
                for pr in prs["nodes"]:
                    row = rows.get(str(pr["number"]))
                    if row and row["pr"]:
                        # REST pages may be reused on 304. Never reuse a prior overlap certificate.
                        row = rows[str(pr["number"])] = dict(row)
                        row.pop("plan_safe", None)
                        ship = shipping.get(pr["number"])
                        if ship and independent_of_plan(ship, pr["headRefOid"], rows, self.repo):
                            row["plan_safe"] = pr["headRefOid"]
                        commits = pr["commits"]["nodes"]
                        roll = commits[0]["commit"]["statusCheckRollup"] if commits else None
                        row.update(head=pr["headRefOid"], review=pr["reviewDecision"],
                                   draft=pr.get("isDraft"), merge_state=pr.get("mergeStateStatus"),
                                   ci=roll["state"] if roll else None)
                if not prs["pageInfo"]["hasNextPage"]:
                    break
                cursor = prs["pageInfo"]["endCursor"]
            else:
                raise ValueError
        with self.lock:
            c = self.cache
            if generation == c["generation"]:
                c["changed"] = []
            c.update(captured=int(time.time()), rows=rows, scanned=generation, hits=c["hits"]+hits,
                     requests=c["requests"]+calls, remaining=remaining,
                     mode="app" if token else "public", failure=None, merged_main=history)
            dump(self.public, c)

        if token and time.time() - (c.get("delivery") or {}).get("at", 0) > 900:
            try:
                if __package__:
                    from .pool_flow import delivery
                else:
                    from pool_flow import delivery
                snapshot = delivery(self.repo, int(time.time()), lambda q, body: api(q, token, body)[0])
                with self.lock:
                    c["delivery"] = snapshot
                    dump(self.public, c)
            except Exception:
                print("Delivery report unavailable", flush=True)
        if token and (self.root/"decision-rules.json").exists():
            try:
                if __package__:
                    from . import pool_decisions
                else:
                    import pool_decisions
                pool_decisions.refresh(self.root, dict(c, scanned=generation, rows=rows),
                                       lambda q: api("graphql", token, {"query": q})[0])
            except Exception:
                # A failed optional report must not invalidate the scheduling cache.
                print("Decision report unavailable", flush=True)

    def loop(self):
        due = 0
        while True:
            alive = self.root/"alive"
            if not alive.exists() or time.time()-alive.stat().st_mtime >= 30:
                alive.touch()
            c = self.cache
            delay = 90 if self.app else 900
            if time.time() >= due and (c["generation"] != c["scanned"]
                                       or time.time()-c["captured"] >= 900
                                       or (self.app and c.get("mode") != "app")):
                try:
                    self.sync()
                except Exception as exc:
                    with self.lock:
                        c["failure"] = getattr(exc, "code", type(exc).__name__)
                        dump(self.public, c)
                    delay = 180 if self.app else 900
                    if isinstance(exc, error.HTTPError):
                        if exc.code == 401:
                            self.expiry = 0
                        delay = max(delay, int(exc.headers.get("Retry-After", "0")))
                        if exc.headers.get("X-RateLimit-Remaining") == "0":
                            delay = max(delay, int(exc.headers["X-RateLimit-Reset"])-int(time.time())+60)
                due = time.time()+delay
            if self.wake.wait(4):
                self.wake.clear()
                due = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            parts = parse.urlsplit(self.path)
            gateway = self.server.gateway
            if parts.path == "/github/callback":
                args = parse.parse_qs(parts.query)
                url = gateway.convert(args["code"][0], args["state"][0])
                self.send_response(303)
                self.send_header("Location", url)
                payload = b""
            elif parts.path.startswith("/github/setup/"):
                payload = gateway.setup(parts.path.split("/")[-1]).encode()
                self.send_response(200)
            else:
                raise ValueError
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; form-action https://github.com")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            self.send_error(403)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/github/events" or not 0 < size <= 2**21:
                raise ValueError
            self.server.gateway.receive(self.rfile.read(size), self.headers.get("X-Hub-Signature-256", ""))
            self.send_response(202)
            self.end_headers()
        except Exception:
            self.send_error(403)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("--init", nargs=3, metavar=("REPO", "URL", "NAME"))
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", default=8743, type=int)
    p.add_argument("--register", action="store_true")
    a = p.parse_args()
    os.umask(0o077)
    root = a.directory
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if a.init:
        repo, url, name = a.init
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"https://[\w.-]+", url):
            p.error("invalid repository or HTTPS origin")
        with (root/"config.json").open("x") as f:
            json.dump(dict(repo=repo.lower(), url=url, name=name, secret=secrets.token_urlsafe(40)), f)
        return
    gateway = Gateway(root)
    if a.register:
        if gateway.app:
            p.error("already registered")
        nonce = secrets.token_urlsafe(32)
        dump(root/"registration.json", dict(until=int(time.time())+86400, nonce=nonce, state=secrets.token_urlsafe(32)))
        print(gateway.url+"/github/setup/"+nonce)
        return
    server = ThreadingHTTPServer((a.bind, a.port), Handler)
    server.gateway = gateway
    threading.Thread(target=gateway.loop, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
