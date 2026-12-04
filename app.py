#!/usr/bin/env python3
"""Small local Flask UI over a gdu JSON scan. No filesystem walking is done here."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

ROOT = os.path.abspath(os.environ.get("GDU_WEB_ROOT", "/data/data/com.termux/files"))
HOME = str(Path.home())
CACHE_DIR = os.path.abspath(os.environ.get("GDU_WEB_CACHE", os.path.join(HOME, ".cache", "gdu-web")))
SCAN_FILE = os.path.join(CACHE_DIR, "scan.json")
DB_FILE = os.path.join(CACHE_DIR, "index.sqlite3")
TRASH_DIR = os.path.abspath(os.environ.get("GDU_WEB_TRASH", os.path.join(HOME, ".trash")))
TRASH_RETENTION_SECONDS = 30 * 24 * 60 * 60
TRASH_CLEANUP_INTERVAL_SECONDS = 6 * 60 * 60
TRASH_NAME_TIMESTAMP = re.compile(r"^(\d{10})-[0-9a-fA-F]{8}-")
APP_DIR = os.path.dirname(os.path.abspath(__file__))

os.makedirs(CACHE_DIR, exist_ok=True)
app = Flask(__name__, static_folder=None)
state_lock = threading.Lock()
scan_state = {"running": False, "error": None, "started": None, "finished": None}
index_lock = threading.Lock()


def _connect(db_file: str = DB_FILE) -> sqlite3.Connection:
    db = sqlite3.connect(db_file, timeout=30)
    db.row_factory = sqlite3.Row
    return db


def build_index(scan_path: str, db_path: str = DB_FILE) -> dict:
    """Stream the nested gdu JSON into SQLite; this parses gdu output, never walks disk."""
    tmp_db = db_path + ".building"
    try:
        os.unlink(tmp_db)
    except FileNotFoundError:
        pass

    db = sqlite3.connect(tmp_db)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("CREATE TABLE nodes (path TEXT PRIMARY KEY, parent TEXT, name TEXT NOT NULL, is_dir INTEGER NOT NULL, size INTEGER NOT NULL, mtime INTEGER, child_count INTEGER NOT NULL DEFAULT 0)")
    decoder = json.JSONDecoder()
    with open(scan_path, "r", encoding="utf-8") as stream:
        text = stream.read()

    pos = 0

    def ws(p: int) -> int:
        while p < len(text) and text[p].isspace():
            p += 1
        return p

    pos = ws(pos)
    if pos >= len(text) or text[pos] != "[":
        raise ValueError("gdu JSON must be a top-level array")
    pos = ws(pos + 1)
    header = []
    for i in range(3):
        value, pos = decoder.raw_decode(text, pos)
        header.append(value)
        pos = ws(pos)
        if i < 2:
            if text[pos] != ",":
                raise ValueError("Unexpected gdu JSON header")
            pos = ws(pos + 1)
    meta = header[2] if isinstance(header[2], dict) else {}
    pos = ws(pos)
    if text[pos] != ",":
        raise ValueError("Missing gdu tree payload")
    pos = ws(pos + 1)

    root_info = {}

    def parse_directory(parent_path: str | None = None) -> dict:
        nonlocal pos
        pos = ws(pos)
        if pos >= len(text) or text[pos] != "[":
            raise ValueError("Expected directory array in gdu JSON")
        pos = ws(pos + 1)
        directory_meta, pos = decoder.raw_decode(text, pos)
        if not isinstance(directory_meta, dict) or not directory_meta.get("name"):
            raise ValueError("Missing directory name in gdu JSON")
        pos = ws(pos)
        name = str(directory_meta["name"])
        if parent_path is None:
            path = os.path.normpath(name)
            if path != ROOT:
                raise ValueError(f"gdu scan root {path!r} does not match configured root {ROOT!r}")
            parent = None
            display_name = os.path.basename(path.rstrip(os.sep)) or path
        else:
            path = os.path.normpath(os.path.join(parent_path, name))
            parent = parent_path
            display_name = name
        mtime = directory_meta.get("mtime")
        db.execute(
            "INSERT INTO nodes(path,parent,name,is_dir,size,mtime,child_count) VALUES(?,?,?,?,?,?,0)",
            (path, parent, display_name, 1, 0, mtime),
        )
        total_size = 0
        child_count = 0
        first = True
        while True:
            pos = ws(pos)
            if pos >= len(text):
                raise ValueError("Unexpected end of gdu JSON")
            if text[pos] == "]":
                pos += 1
                break
            if first:
                if text[pos] != ",":
                    raise ValueError("Expected comma after gdu directory metadata")
                pos = ws(pos + 1)
                first = False
            else:
                if text[pos] != ",":
                    raise ValueError("Expected comma between gdu entries")
                pos = ws(pos + 1)
            if text[pos] == "[":
                child = parse_directory(path)
                child_count += 1
                total_size += child["size"]
            elif text[pos] == "{":
                entry, pos = decoder.raw_decode(text, pos)
                entry_name = str(entry.get("name", ""))
                if not entry_name or entry_name in {".", ".."}:
                    continue
                entry_path = os.path.normpath(os.path.join(path, entry_name))
                value = entry.get("dsize")
                if value is None:
                    value = entry.get("asize", 0)
                try:
                    entry_size = max(0, int(value or 0))
                except (ValueError, TypeError, OverflowError):
                    entry_size = 0
                try:
                    entry_mtime = int(entry["mtime"]) if entry.get("mtime") is not None else None
                except (ValueError, TypeError, OverflowError):
                    entry_mtime = None
                db.execute(
                    "INSERT OR REPLACE INTO nodes(path,parent,name,is_dir,size,mtime,child_count) VALUES(?,?,?,?,?,?,0)",
                    (entry_path, path, entry_name, 0, entry_size, entry_mtime),
                )
                child_count += 1
                total_size += entry_size
            else:
                raise ValueError(f"Unexpected gdu tree token at offset {pos}")
        db.execute("UPDATE nodes SET size=?, child_count=? WHERE path=?", (total_size, child_count, path))
        result = {"path": path, "size": total_size, "child_count": child_count, "name": display_name}
        if parent_path is None:
            root_info.update(result)
        return result

    parse_directory()
    pos = ws(pos)
    if pos >= len(text) or text[pos] != "]":
        raise ValueError("Unexpected data after gdu tree")
    db.execute("CREATE INDEX nodes_parent_size ON nodes(parent,size DESC)")
    db.execute("CREATE INDEX nodes_parent_name ON nodes(parent,name COLLATE NOCASE)")
    db.execute("CREATE INDEX nodes_parent_mtime ON nodes(parent,mtime DESC)")
    db.execute("CREATE TABLE scan_meta (key TEXT PRIMARY KEY, value TEXT)")
    db.executemany(
        "INSERT INTO scan_meta(key,value) VALUES(?,?)",
        [("root", ROOT), ("scanned_at", str(meta.get("timestamp", int(time.time())))), ("gdu_version", str(meta.get("progver", "unknown")))],
    )
    db.commit()
    db.close()
    os.replace(tmp_db, db_path)
    return root_info


def _index_existing_worker() -> None:
    try:
        with index_lock:
            if not os.path.isfile(DB_FILE):
                build_index(SCAN_FILE)
        with state_lock:
            scan_state.update(running=False, error=None, finished=int(time.time()))
    except Exception as exc:
        with state_lock:
            scan_state.update(running=False, error=str(exc), finished=int(time.time()))


def _db_ready() -> bool:
    if os.path.isfile(DB_FILE):
        return True
    if os.path.isfile(SCAN_FILE):
        with state_lock:
            if not scan_state["running"]:
                scan_state.update(running=True, error=None, started=int(time.time()), finished=None)
                threading.Thread(target=_index_existing_worker, daemon=True, name="gdu-index").start()
        return False
    return False


def _scan_worker() -> None:
    with state_lock:
        scan_state.update(running=True, error=None, started=int(time.time()), finished=None)
    scan_json = SCAN_FILE + ".new"
    try:
        try:
            os.unlink(scan_json)
        except FileNotFoundError:
            pass
        subprocess.run(
            ["gdu", "-n", "-p", "-o", scan_json, ROOT],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        with index_lock:
            build_index(scan_json)
            os.replace(scan_json, SCAN_FILE)
        with state_lock:
            scan_state.update(running=False, error=None, finished=int(time.time()))
    except Exception as exc:  # reported to the local UI, not swallowed
        try:
            if os.path.exists(scan_json):
                os.unlink(scan_json)
        except OSError:
            pass
        with state_lock:
            scan_state.update(running=False, error=str(exc), finished=int(time.time()))


def start_scan() -> bool:
    with state_lock:
        if scan_state["running"]:
            return False
        scan_state["running"] = True
        scan_state["error"] = None
    thread = threading.Thread(target=_scan_worker, daemon=True, name="gdu-scan")
    thread.start()
    return True


def normalized_path(raw: str | None) -> str:
    candidate = os.path.abspath(os.path.normpath(raw or ROOT))
    try:
        if os.path.commonpath((ROOT, candidate)) != ROOT:
            raise ValueError("Path is outside the scan root")
    except ValueError:
        raise ValueError("Path is outside the scan root")
    return candidate


def _like_search(q: str) -> str:
    return "%" + q.replace("%", "\\%").replace("_", "\\_") + "%"


@app.get("/")
def index_page():
    return send_from_directory(os.path.join(APP_DIR, "static"), "index.html")


@app.get("/api/scan")
def api_scan():
    if request.args.get("refresh") == "1":
        start_scan()
    elif not _db_ready():
        start_scan()
    if not os.path.isfile(DB_FILE):
        with state_lock:
            status = dict(scan_state)
        return jsonify({"ready": False, "root": ROOT, "scan": status}), 202
    with _connect() as db:
        root = db.execute("SELECT size,child_count FROM nodes WHERE path=?", (ROOT,)).fetchone()
        meta = {row["key"]: row["value"] for row in db.execute("SELECT key,value FROM scan_meta")}
        count = db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    with state_lock:
        status = dict(scan_state)
    return jsonify({
        "ready": True,
        "root": ROOT,
        "size": int(root["size"] if root else 0),
        "item_count": int(root["child_count"] if root else 0),
        "indexed_entries": int(count),
        "scanned_at": meta.get("scanned_at"),
        "gdu_version": meta.get("gdu_version"),
        "scan": status,
    })


@app.get("/api/tree")
def api_tree():
    if not _db_ready():
        start_scan()
        return jsonify({"error": "Scan is starting; retry shortly."}), 503
    try:
        path = normalized_path(request.args.get("path"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    sort = request.args.get("sort", "size")
    order_sql = {
        "size": "size DESC, name COLLATE NOCASE ASC",
        "name": "name COLLATE NOCASE ASC, size DESC",
        "time": "mtime DESC, name COLLATE NOCASE ASC",
    }.get(sort)
    if order_sql is None:
        return jsonify({"error": "sort must be size, name, or time"}), 400
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(200, max(1, int(request.args.get("limit", "100"))))
    except ValueError:
        return jsonify({"error": "offset and limit must be integers"}), 400
    query = request.args.get("q", "")[:200]
    clauses = ["parent=?"]
    params: list = [path]
    if query:
        clauses.append("instr(lower(name),lower(?))>0")
        params.append(query)
    where = " AND ".join(clauses)
    with _connect() as db:
        parent = db.execute("SELECT path,name,is_dir,size,mtime,child_count FROM nodes WHERE path=?", (path,)).fetchone()
        if parent is None or not parent["is_dir"]:
            return jsonify({"error": "Directory not found in scan index"}), 404
        total = db.execute(f"SELECT COUNT(*) FROM nodes WHERE {where}", params).fetchone()[0]
        max_size = db.execute("SELECT MAX(size) FROM nodes WHERE parent=?", (path,)).fetchone()[0] or 0
        rows = db.execute(
            f"SELECT path,name,is_dir,size,mtime,child_count FROM nodes WHERE {where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    items = []
    for row in rows:
        size = int(row["size"] or 0)
        ratio = min(1.0, size / max_size) if max_size else 0.0
        items.append({
            "path": row["path"],
            "name": row["name"],
            "type": "directory" if row["is_dir"] else "file",
            "size": size,
            "mtime": row["mtime"],
            "item_count": int(row["child_count"] or 0) if row["is_dir"] else None,
            "ratio": ratio,
        })
    return jsonify({
        "path": path,
        "name": parent["name"],
        "size": int(parent["size"] or 0),
        "item_count": int(parent["child_count"] or 0),
        "parent": os.path.dirname(path) if path != ROOT else None,
        "sort": sort,
        "query": query,
        "offset": offset,
        "limit": limit,
        "total": int(total),
        "items": items,
    })


def cleanup_expired_trash(now: float | None = None) -> dict:
    """Permanently remove trash entries older than 30 days, without following links."""
    now = time.time() if now is None else now
    cutoff = now - TRASH_RETENTION_SECONDS
    result = {"deleted": 0, "errors": 0, "skipped": 0}
    try:
        os.makedirs(TRASH_DIR, exist_ok=True)
        # Never recursively clean a redirected trash directory.
        if os.path.realpath(TRASH_DIR) != TRASH_DIR:
            app.logger.error("Skipping trash cleanup: ~/.trash resolves outside its configured path")
            return result
        with os.scandir(TRASH_DIR) as entries:
            for entry in entries:
                match = TRASH_NAME_TIMESTAMP.match(entry.name)
                try:
                    # Our trash names record move-time, since rename preserves the original mtime.
                    # For legacy/manual entries use ctime, which changes when they are moved in.
                    moved_at = float(match.group(1)) if match else entry.stat(follow_symlinks=False).st_ctime
                    if moved_at > cutoff:
                        result["skipped"] += 1
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                    else:
                        os.unlink(entry.path)
                    result["deleted"] += 1
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    result["errors"] += 1
                    app.logger.warning("Could not purge expired trash item %s: %s", entry.path, exc)
    except OSError as exc:
        result["errors"] += 1
        app.logger.warning("Trash cleanup unavailable at %s: %s", TRASH_DIR, exc)
    if result["deleted"] or result["errors"]:
        app.logger.info(
            "30-day trash cleanup: deleted=%s entries, errors=%s",
            result["deleted"], result["errors"],
        )
    return result


def _trash_cleanup_loop() -> None:
    while True:
        cleanup_expired_trash()
        time.sleep(TRASH_CLEANUP_INTERVAL_SECONDS)


def start_trash_cleanup_scheduler() -> None:
    threading.Thread(target=_trash_cleanup_loop, daemon=True, name="trash-cleanup").start()


def _guard_delete(raw: str) -> str:
    candidate = os.path.abspath(os.path.normpath(raw))
    root_real = os.path.realpath(ROOT)
    try:
        if os.path.commonpath((ROOT, candidate)) != ROOT:
            raise ValueError("Deletion outside the scan root is forbidden")
        resolved = os.path.realpath(candidate)
        if os.path.commonpath((root_real, resolved)) != root_real:
            raise ValueError("Resolved path is outside the scan root")
    except ValueError:
        raise ValueError("Deletion outside the scan root is forbidden")
    if candidate == ROOT:
        raise ValueError("The scan root itself cannot be deleted")
    protected = os.path.join(ROOT, "usr")
    try:
        in_protected_tree = (
            os.path.commonpath((protected, candidate)) == protected
            or os.path.commonpath((protected, resolved)) == protected
        )
    except ValueError:
        in_protected_tree = False
    if in_protected_tree:
        raise ValueError("Deletion of Termux usr and its contents is forbidden")
    try:
        in_trash_tree = os.path.commonpath((TRASH_DIR, candidate)) == TRASH_DIR
    except ValueError:
        in_trash_tree = False
    if in_trash_tree:
        raise ValueError("Items already in ~/.trash cannot be moved to trash again")
    if not os.path.lexists(candidate):
        raise FileNotFoundError("Path no longer exists")
    return candidate


@app.post("/api/delete")
def api_delete():
    body = request.get_json(silent=True) or {}
    paths = body.get("paths")
    if isinstance(body.get("path"), str) and paths is None:
        paths = [body["path"]]
    if not isinstance(paths, list) or not paths or len(paths) > 200:
        return jsonify({"error": "Provide 1 to 200 paths"}), 400
    try:
        targets = sorted({_guard_delete(str(value)) for value in paths}, key=len)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 403

    os.makedirs(TRASH_DIR, exist_ok=True)
    moved = []
    errors = []
    with _connect() as db:
        for path in targets:
            # A parent target may already have carried this child into the trash.
            if not os.path.lexists(path):
                continue
            indexed = db.execute("SELECT parent,size FROM nodes WHERE path=?", (path,)).fetchone()
            old_parent = indexed["parent"] if indexed else os.path.dirname(path)
            old_size = int(indexed["size"] or 0) if indexed else 0
            basename = os.path.basename(path.rstrip(os.sep)) or "item"
            destination = os.path.join(TRASH_DIR, f"{int(time.time())}-{uuid.uuid4().hex[:8]}-{basename}")
            try:
                shutil.move(path, destination)
                if indexed:
                    # Adjust each surviving ancestor's usage and the immediate parent's item count.
                    current = old_parent
                    first_parent = True
                    while current:
                        db.execute(
                            "UPDATE nodes SET size=MAX(0,size-?), child_count=CASE WHEN ? THEN MAX(0,child_count-1) ELSE child_count END WHERE path=?",
                            (old_size, 1 if first_parent else 0, current),
                        )
                        first_parent = False
                        current = os.path.dirname(current) if current != ROOT else None
                    prefix = path.rstrip(os.sep) + os.sep
                    db.execute("DELETE FROM nodes WHERE path=? OR substr(path,1,?)=?", (path, len(prefix), prefix))
                    db.commit()
                moved.append({"path": path, "trash_path": destination})
            except OSError as exc:
                errors.append({"path": path, "error": str(exc)})
    status = 207 if errors else 200
    return jsonify({"moved": moved, "errors": errors, "trash": TRASH_DIR}), status


if __name__ == "__main__":
    start_trash_cleanup_scheduler()
    app.run(host="127.0.0.1", port=8001, threaded=True, debug=False)
