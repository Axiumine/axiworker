#!/usr/bin/env python3
"""Put the two Axiworker dashboards into Grafana through its HTTP API (standard library only).

    grafana_api.py deploy  --url URL --token-file FILE --folder NAME --backup-dir DIR [--ca-file FILE] [--dry-run] DASHBOARD.json ...
    grafana_api.py restore --url URL --token-file FILE [--ca-file FILE] BACKUP_DIR

`deploy` creates the folder when it is missing, saves the dashboard that is there now (if any) to BACKUP_DIR/<uid>.json, then writes
the new one with overwrite. `restore` writes every BACKUP_DIR/*.json back. Grafana keeps its own version history as well.

The token is read from a file (one line), sent only in the Authorization header and never printed or put in an error message.
Exit code 0 on success, 1 on any failure.
"""

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request


class ApiError(Exception):
    pass


class Grafana:
    def __init__(self, url, token, ca_file=None, timeout=20):
        self.base = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.context = None
        if self.base.startswith("https://"):
            self.context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()

    def call(self, method, path, body=None, ok=(200,)):
        """One request. Returns (status, parsed JSON or None). Raises ApiError with the path, the status and Grafana's message only."""
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.context) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(f"{method} {path}: cannot reach Grafana ({type(e).__name__})") from None
        try:
            doc = json.loads(raw) if raw else None
        except ValueError:
            doc = None
        if status not in ok:
            msg = doc.get("message") if isinstance(doc, dict) else None
            raise ApiError(f"{method} {path}: HTTP {status}" + (f": {str(msg)[:200]}" if msg else ""))
        return status, doc

    def find_folder(self, title):
        _, folders = self.call("GET", "/api/folders?limit=1000")
        for f in folders or []:
            if f.get("title") == title:
                return f
        return None

    def ensure_folder(self, title, dry=False):
        f = self.find_folder(title)
        if f is not None:
            return f
        if dry:
            print(f"  + create folder {title!r}")
            return {"uid": None, "title": title}
        _, f = self.call("POST", "/api/folders", {"title": title})
        print(f"created folder {title!r}")
        return f

    def current(self, uid):
        """The dashboard that is in Grafana now: {"dashboard": ..., "folderUid": ...} or None."""
        status, doc = self.call("GET", "/api/dashboards/uid/" + urllib.parse.quote(uid, safe=""), ok=(200, 404))
        if status == 404 or not isinstance(doc, dict):
            return None
        return {"dashboard": doc["dashboard"], "folderUid": (doc.get("meta") or {}).get("folderUid")}

    def write(self, dashboard, folder_uid, message):
        dashboard = dict(dashboard, id=None)
        body = {"dashboard": dashboard, "overwrite": True, "message": message}
        if folder_uid:
            body["folderUid"] = folder_uid
        _, doc = self.call("POST", "/api/dashboards/db", body)
        if not isinstance(doc, dict) or doc.get("status") != "success":
            raise ApiError(f"POST /api/dashboards/db: unexpected answer for {dashboard.get('uid')}")
        return doc


def read_token(path):
    try:
        with open(path, encoding="utf-8") as f:
            token = f.readline().strip()
    except OSError as e:
        raise ApiError(f"cannot read the token file: {e.strerror}") from None
    if not token:
        raise ApiError("the token file is empty")
    if any(c.isspace() for c in token):
        raise ApiError("the token file holds more than a token on its first line")
    return token


def load_dashboard(path):
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or not doc.get("uid") or not doc.get("title"):
        raise ApiError(f"{os.path.basename(path)} is not a dashboard (no uid or title)")
    if "__inputs" in doc:
        raise ApiError(f"{os.path.basename(path)} is the grafana.com form (__inputs); use the file of grafana/dashboards, not library/")
    return doc


def deploy(g, files, folder, backup_dir, dry):
    docs = [load_dashboard(p) for p in files]
    target = g.ensure_folder(folder, dry)
    if not dry:
        os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    for doc in docs:
        uid = doc["uid"]
        now = g.current(uid)
        if dry:
            print(f"  + {'replace' if now else 'create'} dashboard {uid} ({doc['title']}) in folder {folder!r}")
            continue
        if now is not None:
            path = os.path.join(backup_dir, uid + ".json")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(now, f, indent=1)
            print(f"saved the old {uid} in {path}")
        res = g.write(doc, target.get("uid"), "axiworker deploy")
        print(f"DEPLOYED dashboard {uid} (version {res.get('version')}) in folder {folder!r}")
    if dry:
        print("dry run: nothing was changed")
    return 0


def restore(g, backup_dir):
    names = sorted(n for n in os.listdir(backup_dir) if n.endswith(".json"))
    if not names:
        raise ApiError(f"no saved dashboards in {backup_dir}")
    for n in names:
        with open(os.path.join(backup_dir, n), encoding="utf-8") as f:
            saved = json.load(f)
        g.write(saved["dashboard"], saved.get("folderUid"), "axiworker rollback")
        print(f"restored dashboard {saved['dashboard'].get('uid')}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("deploy", "restore"):
        p = sub.add_parser(name)
        p.add_argument("--url", required=True)
        p.add_argument("--token-file", required=True)
        p.add_argument("--ca-file")
        if name == "deploy":
            p.add_argument("--folder", required=True)
            p.add_argument("--backup-dir", required=True)
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("files", nargs="+")
        else:
            p.add_argument("backup_dir")
    a = ap.parse_args(argv)
    try:
        g = Grafana(a.url, read_token(a.token_file), a.ca_file)
        if a.cmd == "deploy":
            return deploy(g, a.files, a.folder, a.backup_dir, a.dry_run)
        return restore(g, a.backup_dir)
    except (ApiError, OSError, ValueError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
