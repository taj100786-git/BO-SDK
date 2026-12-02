import csv
import datetime
import copy
import html
import io
import json
import os
import socket
import secrets
import threading
from http.cookies import SimpleCookie
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from requests.adapters import HTTPAdapter

PORT = 8888
BACKUP_ROOT = r"C:\Development\BO SDK\Backup"
SCHEDULE_FILE = r"C:\Development\BO SDK\backup_schedules.json"
SCHEDULE_LOCK = threading.Lock()
AUDIT_CSV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sap_bo_audit.csv")
AUDIT_CSV_LOCK = threading.Lock()
LAST_HEARTBEAT = "Initializing..."

# ==============================================================================
# GLOBAL PERSISTENT TLS CONNECTION POOL & TOKEN CACHE
# ==============================================================================
HTTP_SESSION = requests.Session()
_adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=1)
HTTP_SESSION.mount("https://", _adapter)
HTTP_SESSION.mount("http://", _adapter)

TOKEN_CACHE = {}
TOKEN_LOCK = threading.Lock()
TOKEN_TTL_SECONDS = 1200  # Reuse SAP BO token for 20 minutes across tasks

# Browser sessions are stored server-side; the browser receives only an opaque,
# HttpOnly session cookie. Separate browsers do not share BO credentials.
ACTIVE_SESSION = {}
ACTIVE_SESSION_LOCK = threading.Lock()
SESSION_COOKIE_NAME = "bo_nexus_session"
SESSION_TTL_SECONDS = 8 * 60 * 60



# ==============================================================================
# APPEND-ONLY CSV TASK AUDIT
# ==============================================================================
AUDIT_FIELDS = [
    "run_id", "started_at", "completed_at", "duration_seconds", "task_type",
    "execution_mode", "bo_server", "bo_username", "auth_type", "folder_id",
    "include_subfolders", "run_status", "total_items", "success_items",
    "skipped_items", "failed_items", "summary", "object_id", "object_name",
    "object_type", "item_status", "old_value", "new_value", "details",
    "file_path", "file_size_bytes"
]

def init_audit_csv():
    """Create the CSV audit file and header when it does not exist."""
    with AUDIT_CSV_LOCK:
        if not os.path.exists(AUDIT_CSV_PATH) or os.path.getsize(AUDIT_CSV_PATH) == 0:
            os.makedirs(os.path.dirname(AUDIT_CSV_PATH), exist_ok=True)
            with open(AUDIT_CSV_PATH, "w", newline="", encoding="utf-8-sig") as f:
                csv.DictWriter(f, fieldnames=AUDIT_FIELDS).writeheader()

def store_task_audit(task_type, rows, *, started_at=None, duration_seconds=0,
                     bo_server="", username="", auth_type="", folder_id="",
                     include_subfolders=None, execution_mode="LIVE", summary="",
                     backup_directory="", overall_status=None, object_type=""):
    """Append one row per item to CSV. No passwords or logon tokens are recorded."""
    init_audit_csv()
    rows = rows or []
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    started = started_at or now
    def status_of(row):
        return str(row[2]) if len(row) > 2 else "INFO"
    success = sum(1 for r in rows if any(x in status_of(r).upper() for x in ("UPDATED", "BACKED UP", "PREVIEW MATCH", "INVENTORY", "ACCESS")))
    skipped = sum(1 for r in rows if "SKIPPED" in status_of(r).upper())
    failed = sum(1 for r in rows if "FAILED" in status_of(r).upper())
    if overall_status:
        run_status = overall_status
    elif failed and success:
        run_status = "PARTIAL_SUCCESS"
    elif failed:
        run_status = "FAILED"
    else:
        run_status = "SUCCESS"
    run_id = secrets.token_hex(8)
    common = {
        "run_id": run_id, "started_at": started, "completed_at": now,
        "duration_seconds": round(float(duration_seconds or 0), 2),
        "task_type": task_type, "execution_mode": execution_mode,
        "bo_server": bo_server, "bo_username": username, "auth_type": auth_type,
        "folder_id": str(folder_id or ""),
        "include_subfolders": "" if include_subfolders is None else int(bool(include_subfolders)),
        "run_status": run_status, "total_items": len(rows), "success_items": success,
        "skipped_items": skipped, "failed_items": failed, "summary": summary
    }
    records = []
    for row in rows:
        vals = list(row) + [""] * max(0, 4 - len(row))
        obj_id, obj_name, item_status, details = vals[:4]
        details = str(details)
        file_path = ""
        file_size = ""
        old_value = ""
        new_value = ""
        import re
        if task_type == "SENDER_EMAIL_UPDATE":
            match = re.search(r"Changed '(.*?)' -> '(.*?)'", details)
            if not match:
                match = re.search(r"([^ ]+@[^ ]+)\s+-->\s+([^ ]+@[^ ]+)", details)
            if match:
                old_value, new_value = match.group(1).strip(" '"), match.group(2).strip(" '")
        elif task_type == "LOGO_REPLACEMENT":
            if "new reference:" in details:
                new_value = details.split("new reference:", 1)[-1].strip()
            if "old reference(s):" in details:
                old_value = details.split("old reference(s):", 1)[-1].split("; new reference:", 1)[0].strip()
        elif task_type == "REPORT_FORMATTING":
            new_value = details[:1000]
        if task_type in ("REPORT_BACKUP", "SCHEDULED_REPORT_BACKUP"):
            m = re.search(r"Saved (.+?\.wid) \(([0-9.]+) KB\)", details)
            if m:
                file_path = os.path.join(backup_directory, m.group(1)) if backup_directory else m.group(1)
                file_size = int(float(m.group(2)) * 1024)
        records.append({**common, "object_id": obj_id, "object_name": obj_name,
                        "object_type": object_type or task_type, "item_status": item_status,
                        "old_value": old_value, "new_value": new_value, "details": details,
                        "file_path": file_path, "file_size_bytes": file_size})
    if not records:
        records.append({**common, "object_type": object_type or task_type})
    with AUDIT_CSV_LOCK:
        with open(AUDIT_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=AUDIT_FIELDS, extrasaction="ignore")
            writer.writerows(records)
    return run_id


def get_pooled_headers(base_url, username, password, auth_type, force_refresh=False):
    """Reuses both the global TLS connection pool and active SAP BO Logon Token."""
    cache_key = (base_url, username, auth_type, password)
    now = time.time()

    with TOKEN_LOCK:
        cached = TOKEN_CACHE.get(cache_key)
        if cached and not force_refresh and (now - cached["ts"] < TOKEN_TTL_SECONDS):
            return {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-SAP-LogonToken": cached["token"]
            }

        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        res = HTTP_SESSION.post(
            f"{base_url}/logon/long",
            headers=headers,
            json={"userName": username, "password": password, "auth": auth_type},
            timeout=30
        )
        res.raise_for_status()
        token = res.headers.get("X-SAP-LogonToken")
        TOKEN_CACHE[cache_key] = {"token": token, "ts": now}
        headers["X-SAP-LogonToken"] = token
        return headers


def bo_request(method, url, base_url, creds, **kwargs):
    """Executes an HTTP call on the pooled TLS session with auto-retry on expired token."""
    username, password, auth_type = creds
    headers = get_pooled_headers(base_url, username, password, auth_type)
    req_headers = dict(headers)
    if "headers" in kwargs:
        req_headers.update(kwargs.pop("headers"))

    res = HTTP_SESSION.request(method, url, headers=req_headers, **kwargs)
    if res.status_code == 401:
        headers = get_pooled_headers(base_url, username, password, auth_type, force_refresh=True)
        req_headers["X-SAP-LogonToken"] = headers["X-SAP-LogonToken"]
        res = HTTP_SESSION.request(method, url, headers=req_headers, **kwargs)
    return res


def cms_query(base_url, creds, query_str):
    res = bo_request("POST", f"{base_url}/v1/cmsquery", base_url, creds, json={"query": query_str}, timeout=45)
    res.raise_for_status()
    return res.json().get("entries", [])


def resolve_folder_full_path(base_url, creds, folder_id, cache):
    if folder_id in cache:
        return cache[folder_id]

    parts = []
    curr_id = folder_id
    visited = set()

    while curr_id and curr_id not in (0, 4) and curr_id not in visited:
        visited.add(curr_id)
        if curr_id in cache:
            parts.insert(0, cache[curr_id])
            break
        entries = cms_query(
            base_url, creds,
            f"SELECT SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_ID = {curr_id}"
        )
        if not entries:
            break
        node = entries[0]
        name = node.get("SI_NAME", f"Folder_{curr_id}")
        if name == "Root Folder":
            break
        parts.insert(0, name)
        curr_id = node.get("SI_PARENTID", 0)

    full_path = " / ".join(parts) if parts else f"Folder_{folder_id}"
    cache[folder_id] = full_path
    return full_path


def search_folders_with_paths(base_url, creds, search_term):
    safe_term = search_term.replace("'", "''").strip()
    where_clause = f"AND SI_NAME LIKE '%{safe_term}%'" if safe_term else ""
    # Folder lookup must not silently stop at the first 100 matches.
    entries = cms_query_all_by_id(
        base_url, creds,
        "SI_ID, SI_NAME, SI_PARENTID",
        f"SI_KIND = 'Folder' {where_clause}"
    )
    cache = {}
    results = []
    for e in entries:
        fid = e.get("SI_ID")
        full_path = resolve_folder_full_path(base_url, creds, fid, cache)
        results.append({"id": fid, "label": f"{full_path} (ID: {fid})"})
    results.sort(key=lambda x: x["label"].lower())
    return results


def cms_query_all_by_id(base_url, creds, select_fields, where_clause, page_size=1000):
    """Read all matching CMS objects in stable SI_ID pages, avoiding TOP-result truncation."""
    all_entries = []
    last_id = 0
    while True:
        query = (f"SELECT TOP {int(page_size)} {select_fields} FROM CI_INFOOBJECTS "
                 f"WHERE ({where_clause}) AND SI_ID > {last_id} ORDER BY SI_ID ASC")
        page = cms_query(base_url, creds, query)
        if not page:
            break
        all_entries.extend(page)
        ids = [int(item.get("SI_ID", 0)) for item in page if str(item.get("SI_ID", "")).isdigit()]
        if not ids:
            break
        next_last = max(ids)
        if next_last <= last_id or len(page) < page_size:
            break
        last_id = next_last
    return all_entries


def get_webi_reports(base_url, creds, folder_id=None, include_subfolders=True):
    """Return every WebI document in a folder scope, or across the accessible repository."""
    if folder_id in (None, "", "ALL"):
        where = "SI_KIND = 'Webi' AND SI_INSTANCE = 0"
    else:
        folder_id = int(folder_id)
        relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
        where = f"SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    return cms_query_all_by_id(base_url, creds, "SI_ID, SI_NAME, SI_PARENTID", where)


def run_repository_inventory(base_url, creds, folder_id=None, include_subfolders=True):
    """Inventory folders and WebI documents, including resolved repository paths."""
    if folder_id in (None, "", "ALL"):
        folder_where = "SI_KIND = 'Folder'"
    else:
        folder_id = int(folder_id)
        relation = f"(SI_ID = {folder_id} OR SI_ANCESTOR = {folder_id})" if include_subfolders else f"SI_ID = {folder_id}"
        folder_where = f"SI_KIND = 'Folder' AND {relation}"
    folders = cms_query_all_by_id(base_url, creds, "SI_ID, SI_NAME, SI_PARENTID", folder_where)
    reports = get_webi_reports(base_url, creds, folder_id, include_subfolders)
    path_cache = {}
    rows = []
    for folder in folders:
        fid = folder.get("SI_ID")
        try:
            path = resolve_folder_full_path(base_url, creds, fid, path_cache)
        except Exception:
            path = f"Folder_{fid}"
        rows.append([fid, folder.get("SI_NAME", ""), "INVENTORY", f"Folder | {path}"])
    for report in reports:
        rid = report.get("SI_ID")
        parent_id = report.get("SI_PARENTID")
        try:
            path = resolve_folder_full_path(base_url, creds, parent_id, path_cache) if parent_id else ""
        except Exception:
            path = f"Folder_{parent_id}"
        rows.append([rid, report.get("SI_NAME", ""), "INVENTORY", f"WebI | {path}"])
    rows.sort(key=lambda r: (str(r[3]).lower(), str(r[1]).lower(), str(r[0])))
    return rows


def sanitize_filename(name):
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if c in invalid else c for c in str(name)).strip()
    return cleaned or "Unnamed"


# ==============================================================================
# MODULE 1: BULK LOGO UPDATER (PARALLEL + BATCHED + POOLED TLS)
# ==============================================================================
def _process_single_logo_doc(base_url, creds, doc_id, doc_name, new_logo, dry_run):
    matches_found = 0
    old_logo_refs = []
    try:
        res = bo_request("GET", f"{base_url}/raylight/v1/documents/{doc_id}/reports", base_url, creds, timeout=45)
        res.raise_for_status()
        tabs = res.json().get("reports", {}).get("report", [])
        if isinstance(tabs, dict):
            tabs = [tabs]

        for r in tabs:
            rep_id = r.get("id")
            el_res = bo_request(
                "GET", f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements?allInfo=true",
                base_url, creds, timeout=45
            )
            el_res.raise_for_status()
            elements = el_res.json().get("elements", {}).get("element", [])
            if isinstance(elements, dict):
                elements = [elements]

            for el in elements:
                el_id = el.get("id")
                el_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements/{el_id}"

                if "style" in el:
                    detail = el
                else:
                    detail = bo_request("GET", el_url, base_url, creds, timeout=30).json().get("element", {})

                img = detail.get("style", {}).get("background", {}).get("image", {})
                src = img.get("@src", "")
                disp = img.get("@display", "")

                if src.lower().startswith("bores://") and disp.lower() == "stretch":
                    matches_found += 1
                    old_src = src
                    old_logo_refs.append(old_src)
                    if not dry_run:
                        detail["style"]["background"]["image"]["@src"] = new_logo
                        bo_request("PUT", el_url, base_url, creds, json={"element": detail}, timeout=30).raise_for_status()

        if matches_found > 0:
            if dry_run:
                old_refs = ", ".join(sorted(set(old_logo_refs)))
                return [doc_id, doc_name, "PREVIEW MATCH", f"Found {matches_found} logo(s); old reference(s): {old_refs}; new reference: {new_logo}"]
            bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}", base_url, creds, data="", timeout=45).raise_for_status()
            old_refs = ", ".join(sorted(set(old_logo_refs)))
            return [doc_id, doc_name, "UPDATED", f"Updated {matches_found} logo(s); old reference(s): {old_refs}; new reference: {new_logo}"]
        return [doc_id, doc_name, "SKIPPED", "No matching bores:// + Stretch logo found"]

    except Exception as e:
        err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
        return [doc_id, doc_name, "FAILED", f"Error: {err_msg[:200]}"]
    finally:
        try:
            bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", base_url, creds, timeout=15)
        except Exception:
            pass



# SAP WebI REST element types. Only these element-level styles are eligible for
# table formatting. PageZone, Section, Visualization and other report/canvas
# elements are deliberately excluded.
WEBI_TABLE_ELEMENT_TYPES = {"VTABLE", "HTABLE", "XTABLE", "FORM"}
WEBI_CELL_ELEMENT_TYPES = {"CELL"}  # standalone/free cells; never report/page backgrounds
WEBI_FORMAT_ELEMENT_TYPES = WEBI_TABLE_ELEMENT_TYPES | WEBI_CELL_ELEMENT_TYPES


def _get_webi_element_type(element_detail, element_summary=None):
    """Read the WebI element type from JSON attribute or plain field variants."""
    for source in (element_detail, element_summary or {}):
        if not isinstance(source, dict):
            continue
        for key in ("@type", "type", "elementType", "@elementType"):
            value = source.get(key)
            if value:
                return str(value).strip().upper()
    return ""


def _apply_webi_formatting(element_detail, formatting, element_type=None):
    """Apply formatting only to the root style of a verified table/cell element.

    Do not recursively walk the payload: nested style objects can represent
    report/page/section backgrounds, which must remain unchanged.
    """
    resolved_type = str(element_type or _get_webi_element_type(element_detail)).strip().upper()
    if resolved_type not in WEBI_FORMAT_ELEMENT_TYPES:
        return 0, 0

    style = element_detail.get("style") if isinstance(element_detail, dict) else None
    if not isinstance(style, dict):
        # A recognized table/cell without a style block is not safe to mutate.
        return 0, 0

    changed = 0
    if any(k in formatting for k in ("font_family", "font_size", "font_color", "bold", "italic")):
        font = style.get("font")
        if not isinstance(font, dict):
            font = {}
            style["font"] = font
        mapping = {
            "font_family": "@face", "font_size": "@size", "font_color": "@rgb",
            "bold": "@bold", "italic": "@italic"
        }
        for key, attr in mapping.items():
            if key in formatting:
                font[attr] = str(formatting[key])
                changed += 1

    if "background_color" in formatting:
        background = style.get("background")
        if not isinstance(background, dict):
            background = {}
            style["background"] = background
        color = background.get("color")
        if not isinstance(color, dict):
            color = {}
            background["color"] = color
        color["@rgb"] = str(formatting["background_color"])
        changed += 1

    if "alignment" in formatting:
        alignment = style.get("alignment")
        if not isinstance(alignment, dict):
            alignment = {}
            style["alignment"] = alignment
        alignment["@horizontal"] = str(formatting["alignment"])
        changed += 1

    if "border_color" in formatting or "border_thickness" in formatting:
        border = style.get("border")
        if not isinstance(border, dict):
            border = {}
            style["border"] = border
        for edge in ("top", "bottom", "left", "right"):
            edge_style = border.get(edge)
            if not isinstance(edge_style, dict):
                edge_style = {}
                border[edge] = edge_style
            if "border_thickness" in formatting:
                edge_style["@thickness"] = str(formatting["border_thickness"])
                changed += 1
            if "border_color" in formatting:
                edge_style["@rgb"] = str(formatting["border_color"])
                edge_style.setdefault("@style", "plain")
                changed += 1

    return 1, changed


def _backup_webi_document_before_format(base_url, creds, doc_id, doc_name):
    """Save a binary .wid copy before any live formatting changes; fail closed."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_dir = os.path.join(BACKUP_ROOT, "Formatting_PreChange", stamp)
    os.makedirs(backup_dir, exist_ok=True)
    filename = f"{sanitize_filename(doc_name)}_{doc_id}.wid"
    path = os.path.join(backup_dir, filename)
    response = bo_request(
        "GET", f"{base_url}/infostore/folder/{doc_id}/file", base_url, creds,
        headers={"Accept": "application/octet-stream"}, timeout=120
    )
    if response.status_code != 200 or not response.content:
        raise RuntimeError(f"Pre-change backup failed (HTTP {response.status_code}); formatting was not attempted")
    content_type = response.headers.get("Content-Type", "").lower()
    if "json" in content_type or "xml" in content_type:
        raise RuntimeError("Pre-change backup endpoint returned metadata, not a .wid file; formatting was not attempted")
    with open(path, "wb") as backup_file:
        backup_file.write(response.content)
    return path, len(response.content)


def _process_single_format_doc(base_url, creds, doc_id, doc_name, formatting, dry_run):
    pending = []
    try:
        report_res = bo_request("GET", f"{base_url}/raylight/v1/documents/{doc_id}/reports", base_url, creds, timeout=45)
        report_res.raise_for_status()
        reports = report_res.json().get("reports", {}).get("report", [])
        if isinstance(reports, dict):
            reports = [reports]

        for report in reports:
            report_id = report.get("id")
            elements_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{report_id}/elements?allInfo=true"
            elements_res = bo_request("GET", elements_url, base_url, creds, timeout=60)
            elements_res.raise_for_status()
            elements = elements_res.json().get("elements", {}).get("element", [])
            if isinstance(elements, dict):
                elements = [elements]

            for element in elements:
                element_id = element.get("id")
                if element_id is None:
                    continue
                element_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{report_id}/elements/{element_id}"
                # Type may be present in the list response or the detailed response.
                element_type = _get_webi_element_type(element)
                if isinstance(element.get("style"), dict):
                    detail = element
                else:
                    detail_res = bo_request("GET", element_url, base_url, creds, timeout=45)
                    detail_res.raise_for_status()
                    detail = detail_res.json().get("element", {})
                element_type = _get_webi_element_type(detail, element) or element_type
                original = copy.deepcopy(detail)
                style_count, property_count = _apply_webi_formatting(
                    detail, formatting, element_type=element_type
                )
                if property_count:
                    pending.append({"url": element_url, "detail": detail, "original": original,
                                    "element_id": element_id, "element_type": element_type,
                                    "style_count": style_count, "property_count": property_count})

        if not pending:
            return [doc_id, doc_name, "SKIPPED",
                    "No supported table/cell element styles found (report/page/section backgrounds are excluded)"]

        properties_changed = sum(item["property_count"] for item in pending)
        styles_touched = sum(item["style_count"] for item in pending)
        type_summary = ", ".join(sorted({item["element_type"] for item in pending}))
        if dry_run:
            return [doc_id, doc_name, "PREVIEW MATCH",
                    f"TABLE/CELL ONLY: would format {len(pending)} table/cell element(s) ({type_summary}), "
                    f"{styles_touched} root style block(s), {properties_changed} style attribute(s); "
                    "report/page/section styles excluded; no changes saved"]

        backup_path, backup_size = _backup_webi_document_before_format(base_url, creds, doc_id, doc_name)
        applied = []
        try:
            for item in pending:
                put_res = bo_request("PUT", item["url"], base_url, creds,
                                     json={"element": item["detail"]}, timeout=45)
                put_res.raise_for_status()
                applied.append(item)
            save_res = bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}",
                                  base_url, creds, data="", timeout=60)
            save_res.raise_for_status()
        except Exception as update_error:
            rollback_errors = []
            for item in reversed(applied):
                try:
                    rollback_res = bo_request("PUT", item["url"], base_url, creds,
                                              json={"element": item["original"]}, timeout=45)
                    rollback_res.raise_for_status()
                except Exception as rollback_error:
                    rollback_errors.append(str(rollback_error)[:120])
            if applied:
                try:
                    bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}",
                               base_url, creds, data="", timeout=60).raise_for_status()
                except Exception as rollback_save_error:
                    rollback_errors.append(str(rollback_save_error)[:120])
            rollback_note = "Rollback completed for changed elements." if not rollback_errors else "Rollback incomplete: " + " | ".join(rollback_errors)
            raise RuntimeError(f"Formatting update failed: {update_error}; {rollback_note}; pre-change backup: {backup_path}")

        return [doc_id, doc_name, "UPDATED",
                f"TABLE/CELL ONLY: formatted {len(pending)} element(s) ({type_summary}), "
                f"{styles_touched} root style block(s), {properties_changed} style attribute(s); "
                f"report/page/section styles excluded; backup: {backup_path} ({backup_size} bytes)"]
    except Exception as e:
        err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
        return [doc_id, doc_name, "FAILED", f"Error: {err_msg[:500]}"]
    finally:
        try:
            bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", base_url, creds, timeout=15)
        except Exception:
            pass


def run_report_formatting(base_url, creds, folder_id, include_subfolders, formatting, dry_run):
    reports = get_webi_reports(base_url, creds, folder_id, include_subfolders)
    if not reports:
        return []
    results = [None] * len(reports)
    # Keep formatting concurrency lower than read-only inventory to reduce CMS load.
    with ThreadPoolExecutor(max_workers=2) as pool:
        future_map = {
            pool.submit(_process_single_format_doc, base_url, creds,
                        entry.get("SI_ID"), entry.get("SI_NAME"), formatting, dry_run): idx
            for idx, entry in enumerate(reports)
        }
        for future in as_completed(future_map):
            results[future_map[future]] = future.result()
    return results

def run_logo_updater(base_url, creds, folder_id, include_subfolders, new_logo, dry_run):
    reports_list = get_webi_reports(base_url, creds, folder_id, include_subfolders)
    if not reports_list:
        return []

    ordered_results = [None] * len(reports_list)
    with ThreadPoolExecutor(max_workers=4) as pool:
        future_map = {
            pool.submit(_process_single_logo_doc, base_url, creds, entry.get("SI_ID"), entry.get("SI_NAME"), new_logo, dry_run): idx
            for idx, entry in enumerate(reports_list)
        }
        for fut in as_completed(future_map):
            ordered_results[future_map[fut]] = fut.result()

    return ordered_results


# ==============================================================================
# MODULE 2: FOLDER BACKUP (.WID) & RECURRING SCHEDULER (POOLED TLS)
# ==============================================================================
def run_folder_backup(base_url, creds, folder_id, include_subfolders, run_label="Manual"):
    if folder_id in (None, "", "ALL"):
        folder_name = "Full_Repository"
    else:
        folder_id = int(folder_id)
        folder_info = cms_query(base_url, creds, f"SELECT SI_ID, SI_NAME FROM CI_INFOOBJECTS WHERE SI_ID = {folder_id}")
        folder_name = sanitize_filename(folder_info[0].get("SI_NAME")) if folder_info else f"Folder_{folder_id}"

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    scope_label = f"{folder_name}_{folder_id}" if folder_id not in (None, "", "ALL") else "Full_Repository"
    target_dir = os.path.join(BACKUP_ROOT, scope_label, f"{timestamp}_{run_label}")
    os.makedirs(target_dir, exist_ok=True)

    reports_list = get_webi_reports(base_url, creds, folder_id, include_subfolders)
    rows = []

    for entry in reports_list:
        doc_id = entry.get("SI_ID")
        doc_name = entry.get("SI_NAME")
        safe_doc = sanitize_filename(doc_name)
        file_path = os.path.join(target_dir, f"{safe_doc}_{doc_id}.wid")

        try:
            dl_headers = {"Accept": "application/octet-stream"}
            dl_res = bo_request("GET", f"{base_url}/infostore/folder/{doc_id}/file", base_url, creds, headers=dl_headers, timeout=120)
            if dl_res.status_code != 200:
                dl_res = bo_request("GET", f"{base_url}/raylight/v1/documents/{doc_id}", base_url, creds, headers=dl_headers, timeout=120)

            content_type = dl_res.headers.get("Content-Type", "").lower()
            if dl_res.status_code == 200 and len(dl_res.content) > 0 and "json" not in content_type and "xml" not in content_type:
                with open(file_path, "wb") as f:
                    f.write(dl_res.content)
                size_kb = round(len(dl_res.content) / 1024, 1)
                rows.append([doc_id, doc_name, "BACKED UP", f"Saved {safe_doc}_{doc_id}.wid ({size_kb} KB)"])
            else:
                rows.append([doc_id, doc_name, "FAILED", f"HTTP {dl_res.status_code}: {dl_res.text[:200]}"])
        except Exception as e:
            rows.append([doc_id, doc_name, "FAILED", f"Exception: {str(e)}"])
        finally:
            try:
                bo_request("PUT", f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", base_url, creds, timeout=15)
            except Exception:
                pass

    # Save a per-backup manifest alongside the .wid files for easy verification.
    manifest_path = os.path.join(target_dir, "backup_manifest.csv")
    with open(manifest_path, "w", newline="", encoding="utf-8-sig") as mf:
        writer = csv.writer(mf)
        writer.writerow(["Report ID", "Report Name", "Status", "Details"])
        writer.writerows(rows)
    return rows, target_dir


def load_schedules():
    with SCHEDULE_LOCK:
        if not os.path.exists(SCHEDULE_FILE):
            return []
        try:
            with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []


def save_schedules(schedules):
    with SCHEDULE_LOCK:
        os.makedirs(os.path.dirname(SCHEDULE_FILE), exist_ok=True)
        with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
            json.dump(schedules, f, indent=2)


def execute_schedule_item(sched):
    base_url = f"{sched['bo_server'].rstrip('/')}/biprws"
    creds = (sched["username"], sched["password"], sched["auth_type"])
    started = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    t0 = time.perf_counter()
    rows, target_dir = [], ""
    try:
        rows, target_dir = run_folder_backup(
            base_url, creds, sched["folder_id"], sched.get("include_subfolders", True),
            run_label=sched["frequency"]
        )
        ok_count = sum(1 for r in rows if r[2] == "BACKED UP")
        msg = f"Success ({ok_count}/{len(rows)} files) -> {target_dir}"
        store_task_audit(
            "SCHEDULED_REPORT_BACKUP", rows, started_at=started,
            duration_seconds=round(time.perf_counter() - t0, 2),
            bo_server=sched["bo_server"], username=sched["username"],
            auth_type=sched["auth_type"], folder_id=sched["folder_id"],
            include_subfolders=sched.get("include_subfolders", True),
            execution_mode=f"SCHEDULED_{sched.get('frequency', 'Recurring').upper()}",
            summary=msg, backup_directory=target_dir
        )
        return msg
    except Exception as e:
        msg = f"Failed: {str(e)}"
        try:
            store_task_audit(
                "SCHEDULED_REPORT_BACKUP", rows, started_at=started,
                duration_seconds=round(time.perf_counter() - t0, 2),
                bo_server=sched.get("bo_server", ""), username=sched.get("username", ""),
                auth_type=sched.get("auth_type", ""), folder_id=sched.get("folder_id", ""),
                include_subfolders=sched.get("include_subfolders", True),
                execution_mode=f"SCHEDULED_{sched.get('frequency', 'Recurring').upper()}",
                summary=msg, overall_status="FAILED"
            )
        except Exception as audit_error:
            print(f"[AUDIT CSV ERROR] {audit_error}")
        return msg


def scheduler_worker():
    global LAST_HEARTBEAT
    while True:
        try:
            now = datetime.datetime.now()
            LAST_HEARTBEAT = now.strftime("%H:%M:%S")
            schedules = load_schedules()
            updated = False

            for s in schedules:
                if not s.get("enabled", True):
                    continue

                sched_hour, sched_min = map(int, s.get("run_time", "02:00").split(":"))
                target_dt = now.replace(hour=sched_hour, minute=sched_min, second=0, microsecond=0)
                if now < target_dt:
                    continue

                freq = s.get("frequency", "Daily")
                last_run_date = s.get("last_run_date", "")
                today_str = now.strftime("%Y-%m-%d")

                due = False
                if freq == "Daily" and last_run_date != today_str:
                    due = True
                elif freq == "Weekly" and now.strftime("%A") == s.get("day_of_week", "Monday") and last_run_date != today_str:
                    due = True
                elif freq == "Monthly" and now.day == int(s.get("day_of_month", 1)) and last_run_date != today_str:
                    due = True

                if due:
                    status_msg = execute_schedule_item(s)
                    s["last_run_date"] = today_str
                    s["last_status"] = f"{now.strftime('%Y-%m-%d %H:%M')} - {status_msg}"
                    updated = True

            if updated:
                save_schedules(schedules)
        except Exception as e:
            print(f"[SCHEDULER ERROR] {e}")

        time.sleep(15)


# ==============================================================================
# MODULE 3: USER / GROUP PERMISSION AUDIT (POOLED TLS)
# ==============================================================================
def search_principals(base_url, creds, search_term):
    safe_term = search_term.replace("'", "''").strip()
    where_clause = f"AND SI_NAME LIKE '%{safe_term}%'" if safe_term else ""
    entries = cms_query(
        base_url, creds,
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_KIND FROM CI_SYSTEMOBJECTS "
        f"WHERE SI_KIND IN ('User', 'UserGroup') {where_clause} ORDER BY SI_NAME ASC"
    )
    return [{"id": e.get("SI_ID"), "label": f"[{e.get('SI_KIND')}] {e.get('SI_NAME')} (ID: {e.get('SI_ID')})"} for e in entries]


def get_effective_principal_ids(base_url, creds, principal_id):
    principal_map = {}
    queue = [int(principal_id)]
    visited = set()

    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)

        entries = cms_query(
            base_url, creds,
            f"SELECT SI_ID, SI_NAME, SI_KIND, SI_USERGROUPS FROM CI_SYSTEMOBJECTS WHERE SI_ID = {curr}"
        )
        if not entries:
            continue
        obj = entries[0]
        principal_map[curr] = f"{obj.get('SI_NAME')} ({obj.get('SI_KIND')})"

        groups_bag = obj.get("SI_USERGROUPS", {})
        if isinstance(groups_bag, dict):
            for k, v in groups_bag.items():
                if k.isdigit() and isinstance(v, int):
                    queue.append(v)

    return principal_map


def run_permission_audit(base_url, creds, principal_id, include_inherited):
    principal_map = get_effective_principal_ids(base_url, creds, principal_id)
    folders = cms_query(
        base_url, creds,
        "SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_KIND = 'Folder' ORDER BY SI_ID ASC"
    )
    path_cache = {}
    rows = []

    for fld in folders:
        fid = fld.get("SI_ID")
        if fld.get("SI_NAME") == "Root Folder":
            continue

        try:
            rights_res = bo_request("GET", f"{base_url}/infostore/{fid}/rights", base_url, creds, timeout=30)
            if rights_res.status_code != 200:
                continue
            principals_list = rights_res.json().get("rights", {}).get("principal", [])
            if isinstance(principals_list, dict):
                principals_list = [principals_list]

            for p in principals_list:
                pid = int(p.get("id", 0))
                if pid not in principal_map:
                    continue

                roles = p.get("role", [])
                if isinstance(roles, dict):
                    roles = [roles]

                matched_roles = []
                for role in roles:
                    is_inherited = str(role.get("@inherited", "false")).lower() == "true"
                    if is_inherited and not include_inherited:
                        continue
                    rname = role.get("name", "Custom Access")
                    tag = "Inherited" if is_inherited else "Explicit"
                    matched_roles.append(f"{rname} ({tag})")

                if matched_roles:
                    full_path = resolve_folder_full_path(base_url, creds, fid, path_cache)
                    rows.append([fid, full_path, principal_map[pid], ", ".join(matched_roles)])
        except Exception:
            continue

    return rows


# ==============================================================================
# MODULE 4: BULK SENDER EMAIL UPDATER IN RECURRING INSTANCES (POOLED TLS)
# ==============================================================================
def run_sender_email_update(base_url, creds, folder_id, include_subfolders, old_sender_filter, new_sender_email, dry_run):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    instances = cms_query(
        base_url, creds,
        f"SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
        f"WHERE SI_INSTANCE = 1 AND SI_RECURRING = 1 AND {relation}"
    )

    filter_val = old_sender_filter.strip().lower()
    rows = []

    for inst in instances:
        inst_id = inst.get("SI_ID")
        inst_name = inst.get("SI_NAME")
        parent_doc_id = inst.get("SI_PARENTID")

        try:
            sched_url = f"{base_url}/raylight/v1/documents/{parent_doc_id}/schedules/{inst_id}"
            s_res = bo_request("GET", sched_url, base_url, creds, timeout=30)

            if s_res.status_code == 200:
                schedule_obj = s_res.json().get("schedule", {})
                current_from = schedule_obj.get("destination", {}).get("smtp", {}).get("from", "")

                if not current_from:
                    rows.append([inst_id, inst_name, "SKIPPED", "No SMTP sender address configured"])
                    continue

                curr_lower = current_from.lower()
                if "@" in filter_val and not filter_val.startswith("@"):
                    is_match = (curr_lower == filter_val)
                else:
                    domain_suffix = filter_val if filter_val.startswith("@") else f"@{filter_val}"
                    is_match = curr_lower.endswith(domain_suffix)

                if not is_match:
                    rows.append([inst_id, inst_name, "SKIPPED", f"Sender '{current_from}' did not match filter"])
                    continue

                if dry_run:
                    rows.append([inst_id, inst_name, "PREVIEW MATCH", f"{current_from}  -->  {new_sender_email}"])
                else:
                    schedule_obj["destination"]["smtp"]["from"] = new_sender_email
                    bo_request("PUT", sched_url, base_url, creds, json={"schedule": schedule_obj}, timeout=30).raise_for_status()
                    rows.append([inst_id, inst_name, "UPDATED", f"Changed '{current_from}' -> '{new_sender_email}'"])
            else:
                rows.append([inst_id, inst_name, "FAILED", f"HTTP {s_res.status_code}: {s_res.text[:180]}"])
        except Exception as e:
            err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            rows.append([inst_id, inst_name, "FAILED", f"Error: {err_msg[:200]}"])

    return rows


# ==============================================================================
# COMPACT NEXT-GEN UI TEMPLATE (SAFE __TOKEN__ SUBSTITUTION)
# ==============================================================================
PORTAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SAP BO Nexus — Admin Automation Suite</title>
<style>
    :root {
        --bg: #0b0f19;
        --panel: rgba(20, 27, 45, 0.92);
        --panel-border: rgba(99, 125, 175, 0.22);
        --input-bg: #111827;
        --accent: #38bdf8;
        --accent-glow: rgba(56, 189, 248, 0.25);
        --accent-hover: #0ea5e9;
        --text: #f1f5f9;
        --muted: #94a3b8;
        --success: #10b981;
        --danger: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
        margin: 0; font-family: "Inter", "Segoe UI", system-ui, sans-serif;
        background: radial-gradient(circle at top right, #16223b 0%, var(--bg) 55%);
        color: var(--text); font-size: 13px; min-height: 100vh;
    }
    .topbar {
        position: sticky; top: 0; z-index: 50;
        background: rgba(11, 15, 25, 0.88); backdrop-filter: blur(12px);
        border-bottom: 1px solid var(--panel-border);
        padding: 10px 22px; display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 15px; letter-spacing: 0.4px; }
    .brand-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 10px var(--accent); }
    .nav-pills { display: flex; gap: 6px; background: #111827; padding: 4px; border-radius: 8px; border: 1px solid var(--panel-border); flex-wrap: wrap; }
    .nav-pills a {
        color: var(--muted); text-decoration: none; padding: 6px 13px; border-radius: 6px;
        font-size: 12.5px; font-weight: 600; transition: 0.15s;
    }
    .nav-pills a:hover { color: #fff; background: rgba(255,255,255,0.05); }
    .nav-pills a.active { background: linear-gradient(135deg, #0284c7, #38bdf8); color: #051324; font-weight: 700; }
    .telemetry { display: flex; gap: 10px; font-size: 11.5px; color: var(--muted); }
    .chip { background: rgba(30, 41, 59, 0.8); border: 1px solid var(--panel-border); padding: 4px 10px; border-radius: 999px; }
    .chip b { color: var(--accent); }
    .wrap { max-width: 1180px; margin: 16px auto; padding: 0 18px; }
    .panel {
        background: var(--panel); border: 1px solid var(--panel-border);
        border-radius: 10px; padding: 14px 18px; margin-bottom: 12px;
        box-shadow: 0 8px 24px rgba(0,0,0,0.28);
    }
    .panel-title {
        font-size: 11.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px;
        color: var(--accent); margin: 0 0 10px 0; display: flex; justify-content: space-between;
    }
    .grid-4 { display: grid; grid-template-columns: 1.4fr 1fr 1fr 0.9fr; gap: 10px; }
    .connected-bar { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
    .connected-copy { color:var(--success); font-weight:700; overflow-wrap:anywhere; }
    .connection-form { margin-bottom:12px; }
    @media (max-width:760px) { .grid-4 { grid-template-columns:1fr; } }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 10px; }
    .row-inline { display: flex; gap: 8px; align-items: flex-end; }
    .row-inline > div { flex: 1; }
    label { display: block; font-size: 11.5px; color: var(--muted); margin-bottom: 4px; font-weight: 600; }
    input[type=text], input[type=password], input[type=number], input[type=time], select {
        width: 100%; height: 33px; padding: 0 10px; border-radius: 6px;
        border: 1px solid var(--panel-border); background: var(--input-bg); color: var(--text);
        font-size: 12.5px; outline: none; transition: 0.15s;
    }
    input:focus, select:focus { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-glow); }
    .toolbar {
        display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
        margin-top: 10px; padding-top: 10px; border-top: 1px solid rgba(255,255,255,0.06);
    }
    .chk { display: inline-flex; align-items: center; gap: 6px; color: var(--text); font-size: 12.5px; cursor: pointer; margin: 0; }
    .btn {
        height: 33px; padding: 0 16px; border-radius: 6px; border: none; cursor: pointer;
        font-size: 12.5px; font-weight: 700; display: inline-flex; align-items: center; gap: 6px;
        text-decoration: none; transition: 0.15s;
    }
    .btn-primary { background: linear-gradient(135deg, #0284c7, #38bdf8); color: #041222; }
    .btn-primary:hover { filter: brightness(1.08); }
    .btn-ghost { background: #1e293b; color: #e2e8f0; border: 1px solid var(--panel-border); }
    .btn-ghost:hover { background: #273549; }
    .btn-success { background: var(--success); color: #041b11; }
    .btn-danger { background: rgba(239,68,68,0.18); color: #fca5a5; border: 1px solid rgba(239,68,68,0.4); height: 26px; padding: 0 9px; font-size: 11px; }
    .btn-xs { height: 26px; padding: 0 9px; font-size: 11px; }
    .kpi-strip { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 12px; }
    .kpi { background: #111827; border: 1px solid var(--panel-border); border-radius: 8px; padding: 10px 14px; display: flex; justify-content: space-between; align-items: center; }
    .kpi span { color: var(--muted); font-size: 11.5px; font-weight: 600; }
    .kpi strong { font-size: 18px; color: var(--accent); }
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td { padding: 8px 10px; border-bottom: 1px solid rgba(255,255,255,0.06); text-align: left; }
    th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; background: rgba(15,23,42,0.7); }
    tr:hover td { background: rgba(56,189,248,0.04); }
    .pill { padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
    .pill-UPDATED, .pill-BACKED, .pill-PREVIEW, .pill-ACCESS { background: rgba(16,185,129,0.18); color: #34d399; }
    .pill-SKIPPED { background: rgba(148,163,184,0.15); color: #cbd5e1; }
    .pill-FAILED { background: rgba(239,68,68,0.2); color: #fca5a5; }
    .banner { padding: 9px 14px; border-radius: 7px; margin-bottom: 12px; font-size: 12.5px; }
    .banner-info { background: rgba(56,189,248,0.12); border: 1px solid rgba(56,189,248,0.35); color: #bae6fd; }
    .banner-err { background: rgba(239,68,68,0.14); border: 1px solid rgba(239,68,68,0.4); color: #fecaca; }
    #loader {
        display: none; position: fixed; inset: 0; background: rgba(11,15,25,0.78); backdrop-filter: blur(4px);
        z-index: 999; align-items: center; justify-content: center; flex-direction: column; gap: 10px;
    }
    .spinner { width: 32px; height: 32px; border: 3px solid rgba(56,189,248,0.25); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.7s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
</style>
<script>
    function showLoader() { document.getElementById("loader").style.display = "flex"; }
    function filterTable() {
        var q = document.getElementById("tblFilter").value.toLowerCase();
        document.querySelectorAll("#auditTable tbody tr").forEach(function(tr) {
            tr.style.display = tr.innerText.toLowerCase().indexOf(q) > -1 ? "" : "none";
        });
    }
</script>
</head>
<body>
<div id="loader"><div class="spinner"></div><div>Executing SAP BO Automation...</div></div>

<header class="topbar">
    <div class="brand"><span class="brand-dot"></span> SAP BO NEXUS</div>
    <nav class="nav-pills">
        <a href="/?tab=logo" class="__NAV_LOGO__">1. Logo &amp; Report Formatting</a>
        <a href="/?tab=inventory" class="__NAV_INVENTORY__">2. Repository Inventory</a>
        <a href="/?tab=backup" class="__NAV_BACKUP__">3. Bulk Backup &amp; Scheduler</a>
        <a href="/?tab=audit" class="__NAV_AUDIT__">4. Permission Audit</a>
        <a href="/?tab=email" class="__NAV_EMAIL__">5. Sender Email</a>
    </nav>
    <div class="telemetry">
        <span class="chip">LAN: <b>__NETWORK_URL__</b></span>
        <span class="chip">TLS Pool: <b>Active</b> | Cron: <b>__HEARTBEAT__</b></span>
    </div>
</header>

<main class="wrap">
    __BANNER_HTML__

    __CONNECTION_HTML__
    <form method="POST" action="/?tab=__ACTIVE_TAB__" onsubmit="showLoader()">
        <input type="hidden" name="active_tab" value="__ACTIVE_TAB__">
        __MODULE_BODY__
    </form>

    __RESULTS_HTML__
</main>
</body>
</html>"""

LATEST_CSV = ""
CACHED_FOLDERS = []
CACHED_PRINCIPALS = []


def get_recent_audit_runs(limit=30):
    init_audit_csv()
    grouped = {}
    with AUDIT_CSV_LOCK:
        with open(AUDIT_CSV_PATH, "r", newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                rid = row.get("run_id", "")
                if not rid:
                    continue
                if rid not in grouped:
                    grouped[rid] = row
    recent = sorted(grouped.values(), key=lambda r: r.get("completed_at", ""), reverse=True)[:int(limit)]
    return [(r.get("run_id"), r.get("completed_at"), r.get("task_type"), r.get("bo_username"),
             r.get("folder_id"), r.get("execution_mode"), r.get("run_status"),
             r.get("total_items"), r.get("success_items"), r.get("skipped_items"),
             r.get("failed_items"), r.get("summary")) for r in recent]


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def render_template(template_str, replacements):
    out = template_str
    for k, v in replacements.items():
        out = out.replace(k, str(v))
    return out


def build_results_table(headers_list, rows_list, summary_label):
    global LATEST_CSV
    buf = io.StringIO()
    csv.writer(buf).writerow(headers_list)
    csv.writer(buf).writerows(rows_list)
    LATEST_CSV = buf.getvalue()

    total = len(rows_list)
    ok_cnt = sum(1 for r in rows_list if any(k in str(r) for k in ("UPDATED", "BACKED UP", "PREVIEW MATCH", "Access")))
    skip_cnt = sum(1 for r in rows_list if "SKIPPED" in str(r))
    fail_cnt = sum(1 for r in rows_list if "FAILED" in str(r))

    ths = "".join(f"<th>{html.escape(h)}</th>" for h in headers_list)
    trs = ""
    for r in rows_list:
        tds = ""
        for idx, cell in enumerate(r):
            val = html.escape(str(cell))
            if idx == 2 and any(k in val for k in ("UPDATED", "BACKED", "PREVIEW", "SKIPPED", "FAILED")):
                cls = val.split()[0]
                tds += f"<td><span class='pill pill-{cls}'>{val}</span></td>"
            else:
                tds += f"<td>{val}</td>"
        trs += f"<tr>{tds}</tr>"

    return f"""
    <section class="panel">
        <div class="panel-title"><span>Execution Telemetry</span><span>{html.escape(summary_label)}</span></div>
        <div class="kpi-strip">
            <div class="kpi"><span>Total</span><strong>{total}</strong></div>
            <div class="kpi"><span>Succeeded</span><strong style="color:var(--success);">{ok_cnt}</strong></div>
            <div class="kpi"><span>Skipped</span><strong style="color:var(--muted);">{skip_cnt}</strong></div>
            <div class="kpi"><span>Failed</span><strong style="color:var(--danger);">{fail_cnt}</strong></div>
        </div>
        <div class="row-inline" style="margin-bottom:10px;">
            <div><input type="text" id="tblFilter" onkeyup="filterTable()" placeholder="Quick filter by name, folder path, or status..."></div>
            <div style="flex:0;"><a class="btn btn-success" href="/download.csv">Export CSV</a></div>
        </div>
        <table id="auditTable">
            <thead><tr>{ths}</tr></thead>
            <tbody>{trs}</tbody>
        </table>
    </section>
    """


def render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders):
    options_html = '<option value="">-- Search folders to populate full repository paths --</option>'
    for f in CACHED_FOLDERS:
        sel = "selected" if str(f["id"]) == str(selected_folder_id) else ""
        options_html += f'<option value="{f["id"]}" {sel}>{html.escape(f["label"])}</option>'

    return f"""
    <section class="panel">
        <div class="panel-title"><span>Repository Scope</span><span>Folder Lookup</span></div>
        <div class="grid-3">
            <div>
                <label>Search Folder by Name</label>
                <div class="row-inline">
                    <div><input type="text" name="folder_search" value="{html.escape(folder_search)}" placeholder="e.g. Finance or Original"></div>
                    <div style="flex:0;"><button type="submit" name="action" value="search_folders" class="btn btn-ghost">Search</button></div>
                </div>
            </div>
            <div>
                <label>Select Matched Folder Path</label>
                <select name="selected_folder_id">{options_html}</select>
            </div>
            <div>
                <label>Or Direct Folder SI_ID</label>
                <input type="number" name="manual_folder_id" value="{html.escape(str(manual_folder_id))}" placeholder="e.g. 56056">
            </div>
        </div>
        <div class="toolbar">
            <label class="chk"><input type="checkbox" name="include_subfolders" {"checked" if include_subfolders else ""}> Include Subfolders Recursively</label>
        </div>
    </section>
    """


class PortalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/download.csv":
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="sap_bo_latest_results.csv"')
            self.end_headers()
            self.wfile.write(LATEST_CSV.encode("utf-8"))
            return
        if parsed.path == "/audit.csv":
            init_audit_csv()
            try:
                with open(AUDIT_CSV_PATH, "rb") as f:
                    payload = f.read()
            except OSError:
                payload = b""
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="sap_bo_audit.csv"')
            self.end_headers()
            self.wfile.write(payload)
            return

        qs = urllib.parse.parse_qs(parsed.query)
        tab = qs.get("tab", ["logo"])[0]
        session_id, session = self.get_browser_session()
        self.render_page(tab=tab, session=session)

    def get_browser_session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE_NAME)
        session_id = morsel.value if morsel else ""
        now = time.time()
        with ACTIVE_SESSION_LOCK:
            session = ACTIVE_SESSION.get(session_id) if session_id else None
            if session and now - session.get("last_seen", now) > SESSION_TTL_SECONDS:
                ACTIVE_SESSION.pop(session_id, None)
                session = None
            if session:
                session["last_seen"] = now
        return session_id, session

    def set_session_cookie(self, session_id):
        self.send_header(
            "Set-Cookie",
            f"{SESSION_COOKIE_NAME}={session_id}; Path=/; Max-Age={SESSION_TTL_SECONDS}; HttpOnly; SameSite=Lax"
        )

    def do_POST(self):
        global CACHED_FOLDERS, CACHED_PRINCIPALS
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", 0))
        post = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        tab = post.get("active_tab", qs.get("tab", ["logo"]))[0]
        action = post.get("action", [""])[0]
        session_id, session = self.get_browser_session()
        banner_html = ""
        results_html = ""
        audit_started_at = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        audit_clock = time.perf_counter()
        audit_task_type = ""
        audit_rows = []
        audit_folder_id = ""
        audit_mode = "LIVE"
        audit_summary = ""

        if action == "connect":
            bo_server = post.get("bo_server", [""])[0].strip().rstrip("/")
            username = post.get("username", [""])[0].strip()
            password = post.get("password", [""])[0]
            auth_type = post.get("auth_type", ["secEnterprise"])[0]
            if not bo_server or not username or not password:
                banner_html = '<div class="banner banner-err">Enter the BO Server URL, username, and password.</div>'
            else:
                base_url = f"{bo_server}/biprws"
                try:
                    # Validate credentials before marking this browser connected.
                    get_pooled_headers(base_url, username, password, auth_type, force_refresh=True)
                    session_id = secrets.token_urlsafe(32)
                    session = {
                        "bo_server": bo_server, "username": username,
                        "password": password, "auth_type": auth_type,
                        "last_seen": time.time()
                    }
                    with ACTIVE_SESSION_LOCK:
                        ACTIVE_SESSION[session_id] = session
                    self.send_response(303)
                    self.send_header("Location", f"/?tab={urllib.parse.quote(tab)}")
                    self.set_session_cookie(session_id)
                    self.end_headers()
                    return
                except Exception as e:
                    detail = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
                    banner_html = f'<div class="banner banner-err"><strong>Connection failed:</strong> {html.escape(detail[:500])}</div>'
        elif action == "disconnect":
            if session_id:
                with ACTIVE_SESSION_LOCK:
                    ACTIVE_SESSION.pop(session_id, None)
            self.send_response(303)
            self.send_header("Location", f"/?tab={urllib.parse.quote(tab)}")
            self.send_header("Set-Cookie", f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
            self.end_headers()
            return

        if action not in ("connect",) and not session:
            banner_html = '<div class="banner banner-err">Not connected. Enter your BO connection details above to connect.</div>'

        bo_server = session.get("bo_server", "") if session else ""
        username = session.get("username", "") if session else ""
        password = session.get("password", "") if session else ""
        auth_type = session.get("auth_type", "secEnterprise") if session else "secEnterprise"

        folder_search = post.get("folder_search", [""])[0]
        selected_folder_id = post.get("selected_folder_id", [""])[0]
        manual_folder_id = post.get("manual_folder_id", [""])[0]
        include_subfolders = "include_subfolders" in post
        # Folder scope is the default. Full repository is used only when the
        # user explicitly checks the full_repository option on the form.
        full_repository = ("full_repository" in post)
        active_folder_id = manual_folder_id.strip() or selected_folder_id.strip()

        new_logo = post.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        dry_run = "dry_run" in post
        formatting = {}
        if "fmt_font_family_enabled" in post:
            formatting["font_family"] = post.get("fmt_font_family", [""])[0].strip()
        if "fmt_font_size_enabled" in post:
            formatting["font_size"] = post.get("fmt_font_size", [""])[0].strip()
        if "fmt_font_color_enabled" in post:
            formatting["font_color"] = post.get("fmt_font_color", ["#000000"])[0].strip()
        if "fmt_background_color_enabled" in post:
            formatting["background_color"] = post.get("fmt_background_color", ["#ffffff"])[0].strip()
        if "fmt_alignment_enabled" in post:
            formatting["alignment"] = post.get("fmt_alignment", ["left"])[0].strip().lower()
        if "fmt_bold_enabled" in post:
            formatting["bold"] = post.get("fmt_bold", ["true"])[0].strip().lower()
        if "fmt_italic_enabled" in post:
            formatting["italic"] = post.get("fmt_italic", ["false"])[0].strip().lower()
        if "fmt_border_enabled" in post:
            formatting["border_color"] = post.get("fmt_border_color", ["#000000"])[0].strip()
            formatting["border_thickness"] = post.get("fmt_border_thickness", ["thin"])[0].strip().lower()

        principal_search = post.get("principal_search", [""])[0]
        selected_principal_id = post.get("selected_principal_id", [""])[0]
        include_inherited = "include_inherited" in post

        old_sender_filter = post.get("old_sender_filter", [""])[0].strip()
        new_sender_email = post.get("new_sender_email", [""])[0].strip()

        base_url = f"{bo_server}/biprws" if bo_server else ""
        creds = (username, password, auth_type)
        t0 = time.perf_counter()

        try:
            if action == "connect":
                pass
            elif not session:
                pass
            elif action.startswith("sched_"):
                schedules = load_schedules()
                target_sid = post.get("sched_id", [""])[0]
                if action == "sched_delete":
                    schedules = [s for s in schedules if s["id"] != target_sid]
                    save_schedules(schedules)
                    banner_html = '<div class="banner banner-info">Schedule deleted.</div>'
                elif action == "sched_toggle":
                    for s in schedules:
                        if s["id"] == target_sid:
                            s["enabled"] = not s.get("enabled", True)
                    save_schedules(schedules)
                    banner_html = '<div class="banner banner-info">Schedule state updated.</div>'
                elif action == "sched_run_now":
                    for s in schedules:
                        if s["id"] == target_sid:
                            msg = execute_schedule_item(s)
                            s["last_status"] = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')} (Manual) - {msg}"
                            banner_html = f'<div class="banner banner-info">{html.escape(s["last_status"])}</div>'
                    save_schedules(schedules)
            else:
                if action == "search_folders":
                    CACHED_FOLDERS = search_folders_with_paths(base_url, creds, folder_search)
                    elapsed = round(time.perf_counter() - t0, 2)
                    banner_html = f'<div class="banner banner-info">Found {len(CACHED_FOLDERS)} folder(s) in {elapsed}s.</div>'

                elif action == "run_logo":
                    audit_task_type = "LOGO_REPLACEMENT"
                    audit_folder_id = active_folder_id
                    audit_mode = "DRY_RUN" if dry_run else "LIVE"
                    if not active_folder_id:
                        raise ValueError("Select or enter a Target Folder ID first.")
                    rows = run_logo_updater(base_url, creds, active_folder_id, include_subfolders, new_logo, dry_run)
                    audit_rows = rows
                    elapsed = round(time.perf_counter() - t0, 2)
                    audit_summary = f"{len(rows)} WebI report(s) processed; logo target: {new_logo}"
                    mode = "DRY RUN" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} | Folder {active_folder_id} | Completed in {elapsed}s"
                    )

                elif action == "run_format":
                    audit_task_type = "REPORT_FORMATTING"
                    audit_folder_id = active_folder_id
                    audit_mode = "DRY_RUN" if dry_run else "LIVE"
                    if not active_folder_id:
                        raise ValueError("Select or enter a Target Folder ID first.")
                    if not formatting:
                        raise ValueError("Select at least one formatting property to apply.")
                    if "font_family" in formatting and (not formatting["font_family"] or len(formatting["font_family"]) > 80):
                        raise ValueError("Enter a font family (maximum 80 characters) or untick its Apply checkbox.")
                    if "font_size" in formatting:
                        try:
                            size = int(formatting["font_size"])
                        except ValueError:
                            raise ValueError("Font size must be a whole number between 1 and 72 pt.")
                        if not 1 <= size <= 72:
                            raise ValueError("Font size must be between 1 and 72 pt.")
                        formatting["font_size"] = str(size)
                    for color_key in ("font_color", "background_color", "border_color"):
                        if color_key in formatting and not __import__("re").fullmatch(r"#[0-9a-fA-F]{6}", formatting[color_key]):
                            raise ValueError(f"{color_key.replace('_', ' ').title()} must be a six-digit HEX color, e.g. #1A2B3C.")
                    if formatting.get("alignment") not in (None, "left", "center", "right"):
                        raise ValueError("Alignment must be left, center, or right.")
                    if formatting.get("border_thickness") not in (None, "thin", "medium", "thick"):
                        raise ValueError("Border thickness must be thin, medium, or thick.")
                    for bool_key in ("bold", "italic"):
                        if bool_key in formatting and formatting[bool_key] not in ("true", "false"):
                            raise ValueError(f"{bool_key.title()} must be Yes or No.")
                    rows = run_report_formatting(base_url, creds, active_folder_id, include_subfolders, formatting, dry_run)
                    audit_rows = rows
                    elapsed = round(time.perf_counter() - t0, 2)
                    audit_summary = f"Formatting properties: {', '.join(formatting.keys())}; {len(rows)} WebI report(s) processed"
                    mode = "DRY RUN" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} | All report elements | Folder {active_folder_id} | Completed in {elapsed}s"
                    )

                elif action == "run_inventory":
                    audit_task_type = "REPOSITORY_INVENTORY"
                    audit_folder_id = "ALL" if full_repository else active_folder_id
                    audit_mode = "LIVE_READ_ONLY"
                    if not full_repository and not active_folder_id:
                        raise ValueError("Choose Full Repository or select/enter a target Folder ID.")
                    rows = run_repository_inventory(base_url, creds, None if full_repository else active_folder_id, include_subfolders)
                    audit_rows = rows
                    elapsed = round(time.perf_counter() - t0, 2)
                    audit_summary = f"Inventory: {len(rows)} folders/documents; scope={'entire repository' if full_repository else 'folder ' + str(active_folder_id)}"
                    results_html = build_results_table(
                        ["Object ID", "Object Name", "Status", "Object Type / Folder Path"], rows,
                        f"{len(rows)} repository objects inventoried | Scope: {'ENTIRE ACCESSIBLE REPOSITORY' if full_repository else 'FOLDER ' + str(active_folder_id)} | Subfolders: {'Yes' if include_subfolders else 'No'} | {elapsed}s"
                    )

                elif action == "run_backup_now":
                    audit_task_type = "REPORT_BACKUP"
                    audit_folder_id = "ALL" if full_repository else active_folder_id
                    audit_mode = "LIVE"
                    if not full_repository and not active_folder_id:
                        raise ValueError("Choose Full Repository or select/enter a target Folder ID first.")
                    rows, saved_dir = run_folder_backup(base_url, creds, None if full_repository else active_folder_id, include_subfolders, "Manual")
                    audit_rows = rows
                    audit_summary = f"Backup completed to {saved_dir}"
                    elapsed = round(time.perf_counter() - t0, 2)
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"Saved to {saved_dir} ({elapsed}s)"
                    )

                elif action == "add_schedule":
                    if not active_folder_id:
                        raise ValueError("Select or enter a Target Folder ID first.")
                    schedules = load_schedules()
                    schedules.append({
                        "id": str(int(time.time() * 1000)),
                        "bo_server": bo_server,
                        "username": username,
                        "password": password,
                        "auth_type": auth_type,
                        "folder_id": active_folder_id,
                        "include_subfolders": include_subfolders,
                        "frequency": post.get("frequency", ["Daily"])[0],
                        "run_time": post.get("run_time", ["02:00"])[0],
                        "day_of_week": post.get("day_of_week", ["Monday"])[0],
                        "day_of_month": post.get("day_of_month", ["1"])[0],
                        "enabled": True,
                        "last_run_date": "",
                        "last_status": "Pending first run"
                    })
                    save_schedules(schedules)
                    banner_html = f'<div class="banner banner-info">Recurring schedule saved for Folder ID {html.escape(active_folder_id)}.</div>'

                elif action == "search_principals":
                    CACHED_PRINCIPALS = search_principals(base_url, creds, principal_search)
                    elapsed = round(time.perf_counter() - t0, 2)
                    banner_html = f'<div class="banner banner-info">Found {len(CACHED_PRINCIPALS)} user(s)/group(s) in {elapsed}s.</div>'

                elif action == "run_audit":
                    audit_task_type = "PERMISSION_AUDIT"
                    audit_folder_id = selected_principal_id
                    audit_mode = "LIVE_READ_ONLY"
                    if not selected_principal_id:
                        raise ValueError("Search and select a User or User Group first.")
                    rows = run_permission_audit(base_url, creds, selected_principal_id, include_inherited)
                    audit_rows = rows
                    audit_summary = f"Permission audit for principal {selected_principal_id}; inherited={include_inherited}"
                    elapsed = round(time.perf_counter() - t0, 2)
                    results_html = build_results_table(
                        ["Folder ID", "Full Folder Path", "Granted Via", "Access Levels"], rows,
                        f"{len(rows)} accessible folder(s) found in {elapsed}s"
                    )

                elif action == "run_email_update":
                    audit_task_type = "SENDER_EMAIL_UPDATE"
                    audit_folder_id = active_folder_id
                    audit_mode = "DRY_RUN" if dry_run else "LIVE"
                    if not active_folder_id:
                        raise ValueError("Select or enter a Target Folder ID first.")
                    if not old_sender_filter or not new_sender_email:
                        raise ValueError("Provide both Old Sender Email/Domain and New Sender Email.")
                    rows = run_sender_email_update(
                        base_url, creds, active_folder_id, include_subfolders,
                        old_sender_filter, new_sender_email, dry_run
                    )
                    audit_rows = rows
                    elapsed = round(time.perf_counter() - t0, 2)
                    audit_summary = f"Sender filter: {old_sender_filter}; replacement sender: {new_sender_email}"
                    mode = "DRY RUN" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Instance ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} | Recurring schedules in Folder {active_folder_id} ({elapsed}s)"
                    )

            if audit_task_type:
                store_task_audit(
                    audit_task_type, audit_rows, started_at=audit_started_at,
                    duration_seconds=round(time.perf_counter() - audit_clock, 2),
                    bo_server=bo_server, username=username, auth_type=auth_type,
                    folder_id=audit_folder_id, include_subfolders=include_subfolders,
                    execution_mode=audit_mode, summary=audit_summary,
                    backup_directory=locals().get("saved_dir", "")
                )
        except Exception as e:
            err_detail = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            if audit_task_type:
                try:
                    store_task_audit(
                        audit_task_type, audit_rows, started_at=audit_started_at,
                        duration_seconds=round(time.perf_counter() - audit_clock, 2),
                        bo_server=bo_server, username=username, auth_type=auth_type,
                        folder_id=audit_folder_id, include_subfolders=include_subfolders,
                        execution_mode=audit_mode, summary=f"Execution error: {err_detail[:1000]}",
                        overall_status="FAILED"
                    )
                except Exception as audit_error:
                    print(f"[AUDIT CSV ERROR] {audit_error}")
            banner_html = f'<div class="banner banner-err"><strong>Error:</strong> {html.escape(err_detail)}</div>'

        self.render_page(
            tab=tab, bo_server=bo_server, username=username, password=password, auth_type=auth_type,
            folder_search=folder_search, selected_folder_id=selected_folder_id,
            manual_folder_id=manual_folder_id, include_subfolders=include_subfolders,
            new_logo=new_logo, dry_run=dry_run, principal_search=principal_search,
            selected_principal_id=selected_principal_id, include_inherited=include_inherited,
            old_sender_filter=old_sender_filter, new_sender_email=new_sender_email,
            banner_html=banner_html, results_html=results_html, session=session
        )

    def render_connection_panel(self, session, tab):
        if session:
            safe_server = html.escape(session.get("bo_server", ""))
            safe_user = html.escape(session.get("username", ""))
            return f"""
            <section class="panel connected-bar">
                <div class="connected-copy">Connected to {safe_server} as {safe_user} | Pooled TLS &amp; Token Active</div>
                <form method="POST" action="/?tab={html.escape(tab)}" style="margin:0;">
                    <input type="hidden" name="active_tab" value="{html.escape(tab)}">
                    <button type="submit" name="action" value="disconnect" class="btn btn-danger">Disconnect</button>
                </form>
            </section>
            """
        return f"""
        <form class="panel connection-form" method="POST" action="/?tab={html.escape(tab)}" onsubmit="showLoader()">
            <input type="hidden" name="active_tab" value="{html.escape(tab)}">
            <div class="panel-title"><span>Connect to SAP BusinessObjects</span><span>Credentials are kept server-side for this browser session</span></div>
            <div class="grid-4">
                <div><label>BO Server URL</label><input type="text" name="bo_server" placeholder="https://your-bo-server" required></div>
                <div><label>Username</label><input type="text" name="username" autocomplete="username" placeholder="BO username" required></div>
                <div><label>Password</label><input type="password" name="password" autocomplete="current-password" placeholder="BO password" required></div>
                <div><label>Auth Type</label>
                    <select name="auth_type">
                        <option value="secEnterprise" selected>secEnterprise</option>
                        <option value="secLDAP">secLDAP</option>
                        <option value="secWinAD">secWinAD</option>
                    </select>
                </div>
            </div>
            <div class="toolbar"><button type="submit" name="action" value="connect" class="btn btn-primary">Connect</button></div>
        </form>
        """

    def render_page(
        self, tab="logo", bo_server="", username="",
        password="", auth_type="secEnterprise", folder_search="", selected_folder_id="",
        manual_folder_id="", include_subfolders=True, new_logo="boimg://new_logo.png", dry_run=True,
        principal_search="", selected_principal_id="", include_inherited=True,
        old_sender_filter="", new_sender_email="", banner_html="", results_html="", session=None
    ):
        if tab == "logo":
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <section class="panel">
                <div class="panel-title"><span>Logo Replacement Configuration</span><span>Parallel Engine (4 Workers)</span></div>
                <div class="row-inline">
                    <div>
                        <label>New Server Image Reference (boimg://)</label>
                        <input type="text" name="new_logo" value="{html.escape(new_logo)}">
                    </div>
                    <div style="flex:0;">
                        <button type="submit" name="action" value="run_logo" class="btn btn-primary">Execute Logo Scan / Update</button>
                    </div>
                </div>
                <div class="toolbar">
                    <label class="chk"><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Only — applies to logo and formatting)</label>
                </div>
            </section>
            <section class="panel">
                <div class="panel-title"><span>Table Formatting Configuration</span><span>Table elements only · report background protected</span></div>
                <p style="color:var(--muted);margin:0 0 12px;">Formatting is restricted to WebI table elements (VTable, HTable, XTable, Form) and standalone Cell elements. Only each element's own top-level style is changed. Report/page/section backgrounds and nested styles are never modified. Unselected properties are preserved.</p>
                <div class="grid-3">
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_font_family_enabled"> Apply font family</label>
                        <input type="text" name="fmt_font_family" placeholder="Arial">
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_font_size_enabled"> Apply font size (pt)</label>
                        <input type="number" name="fmt_font_size" min="1" max="72" placeholder="10">
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_font_color_enabled"> Apply font color</label>
                        <input type="color" name="fmt_font_color" value="#000000" style="width:100%;height:33px;background:var(--input-bg);border:1px solid var(--panel-border);border-radius:6px;">
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_background_color_enabled"> Apply background color</label>
                        <input type="color" name="fmt_background_color" value="#ffffff" style="width:100%;height:33px;background:var(--input-bg);border:1px solid var(--panel-border);border-radius:6px;">
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_alignment_enabled"> Apply horizontal alignment</label>
                        <select name="fmt_alignment"><option value="left">Left</option><option value="center">Center</option><option value="right">Right</option></select>
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_bold_enabled"> Apply bold</label>
                        <select name="fmt_bold"><option value="true">Yes</option><option value="false">No</option></select>
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_italic_enabled"> Apply italic</label>
                        <select name="fmt_italic"><option value="true">Yes</option><option value="false">No</option></select>
                    </div>
                    <div>
                        <label class="chk"><input type="checkbox" name="fmt_border_enabled"> Apply border to all four sides</label>
                        <select name="fmt_border_thickness"><option value="thin">Thin</option><option value="medium">Medium</option><option value="thick">Thick</option></select>
                    </div>
                    <div>
                        <label>Border color (when Apply border is selected)</label>
                        <input type="color" name="fmt_border_color" value="#000000" style="width:100%;height:33px;background:var(--input-bg);border:1px solid var(--panel-border);border-radius:6px;">
                    </div>
                </div>
                <div class="toolbar">
                    <span style="color:var(--muted);font-size:12px;">Table/cell element formatting only. Live changes first save a .wid backup; failed writes trigger an element rollback attempt.</span>
                    <button type="submit" name="action" value="run_format" class="btn btn-primary">Preview / Apply Formatting</button>
                </div>
                <div class="toolbar"><span style="color:var(--muted);font-size:12px;">Formatting uses the shared Dry Run checkbox in the Logo Replacement panel above. Uncheck it there only when you are ready for live changes.</span></div>
            </section>
            """

        elif tab == "inventory":
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <section class="panel">
                <div class="panel-title"><span>Repository Inventory</span><span>Read-only CMS query · Folders + WebI documents</span></div>
                <div class="toolbar">
                    <label class="chk"><input type="checkbox" name="full_repository"> Scan the entire accessible repository (overrides the selected folder)</label>
                    <button type="submit" name="action" value="run_inventory" class="btn btn-primary">Scan Repository</button>
                </div>
                <div class="toolbar"><span style="color:var(--muted);font-size:12px;">Inventory results can be exported using the Export CSV link below the results.</span></div>
            </section>
            """

        elif tab == "backup":
            schedules = load_schedules()
            sched_rows = ""
            for s in schedules:
                state_lbl = "Active" if s.get("enabled", True) else "Paused"
                sched_rows += f"""
                <tr>
                    <td>{html.escape(str(s['folder_id']))}</td>
                    <td>{html.escape(s['frequency'])} @ {html.escape(s['run_time'])}</td>
                    <td>{state_lbl}</td>
                    <td>{html.escape(s.get('last_status', ''))}</td>
                    <td>
                        <form method="POST" action="/?tab=backup" style="display:inline;">
                            <input type="hidden" name="active_tab" value="backup">
                            <input type="hidden" name="sched_id" value="{s['id']}">
                            <button type="submit" name="action" value="sched_run_now" class="btn btn-primary btn-xs">Run Now</button>
                            <button type="submit" name="action" value="sched_toggle" class="btn btn-ghost btn-xs">Pause/Resume</button>
                            <button type="submit" name="action" value="sched_delete" class="btn btn-danger">Delete</button>
                        </form>
                    </td>
                </tr>
                """

            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <section class="panel">
                <div class="panel-title"><span>.WID Backup &amp; Recurring Scheduler</span><span>Target: {html.escape(BACKUP_ROOT)}</span></div>
                <div class="toolbar">
                    <label class="chk"><input type="checkbox" name="full_repository"> Back up all WebI reports in the accessible repository (ignore selected folder)</label>
                </div>
                <div class="grid-4">
                    <div>
                        <label>Frequency</label>
                        <select name="frequency">
                            <option value="Daily">Daily</option>
                            <option value="Weekly">Weekly</option>
                            <option value="Monthly">Monthly</option>
                        </select>
                    </div>
                    <div>
                        <label>Run Time (24h)</label>
                        <input type="time" name="run_time" value="02:00">
                    </div>
                    <div>
                        <label>Day of Week</label>
                        <select name="day_of_week">
                            <option value="Monday">Monday</option>
                            <option value="Tuesday">Tuesday</option>
                            <option value="Wednesday">Wednesday</option>
                            <option value="Thursday">Thursday</option>
                            <option value="Friday">Friday</option>
                            <option value="Saturday">Saturday</option>
                            <option value="Sunday">Sunday</option>
                        </select>
                    </div>
                    <div style="display:flex; align-items:flex-end; gap:8px;">
                        <button type="submit" name="action" value="add_schedule" class="btn btn-ghost">Save Schedule</button>
                        <button type="submit" name="action" value="run_backup_now" class="btn btn-success">Backup Now</button>
                    </div>
                </div>
            </section>
            <section class="panel">
                <div class="panel-title"><span>Active Schedules</span><span>Background Cron</span></div>
                <table>
                    <thead><tr><th>Folder ID</th><th>Schedule</th><th>State</th><th>Last Run Status</th><th>Actions</th></tr></thead>
                    <tbody>{sched_rows or '<tr><td colspan="5" style="color:var(--muted);">No recurring schedules configured yet.</td></tr>'}</tbody>
                </table>
            </section>
            """

        elif tab == "audit":
            p_opts = '<option value="">-- Search User or Group to populate --</option>'
            for p in CACHED_PRINCIPALS:
                sel = "selected" if str(p["id"]) == str(selected_principal_id) else ""
                p_opts += f'<option value="{p["id"]}" {sel}>{html.escape(p["label"])}</option>'

            history_rows = ""
            for item in get_recent_audit_runs(30):
                (run_id, completed_at, task_type, actor, folder_id, mode, status,
                 total, success, skipped, failed, summary) = item
                history_rows += f"<tr><td>{run_id}</td><td>{html.escape(str(completed_at))}</td><td>{html.escape(str(task_type))}</td><td>{html.escape(str(actor or ''))}</td><td>{html.escape(str(folder_id or ''))}</td><td>{html.escape(str(mode or ''))}</td><td>{html.escape(str(status))}</td><td>{total} / {success} / {skipped} / {failed}</td><td>{html.escape(str(summary or ''))}</td></tr>"

            module_body = f"""
            <section class="panel">
                <div class="panel-title"><span>Principal Permission Audit</span><span>Direct + Nested Groups</span></div>
                <div class="grid-2">
                    <div>
                        <label>Search User or Group Name</label>
                        <div class="row-inline">
                            <div><input type="text" name="principal_search" value="{html.escape(principal_search)}" placeholder="e.g. Finance or Administrator"></div>
                            <div style="flex:0;"><button type="submit" name="action" value="search_principals" class="btn btn-ghost">Search</button></div>
                        </div>
                    </div>
                    <div>
                        <label>Select User or User Group</label>
                        <div class="row-inline">
                            <div><select name="selected_principal_id">{p_opts}</select></div>
                            <div style="flex:0;"><button type="submit" name="action" value="run_audit" class="btn btn-primary">Run Audit</button></div>
                        </div>
                    </div>
                </div>
                <div class="toolbar">
                    <label class="chk"><input type="checkbox" name="include_inherited" {"checked" if include_inherited else ""}> Include Inherited &amp; Parent Group Rights</label>
                </div>
            </section>
            """ + f"""
            <section class="panel">
                <div class="panel-title"><span>Task Execution Audit History</span><span>CSV audit log · latest 30 executions</span></div>
                <div class="toolbar"><a class="btn btn-ghost" href="/audit.csv">Download Full Audit CSV</a></div>
                <div style="overflow-x:auto;">
                    <table>
                        <thead><tr><th>Run ID</th><th>Completed</th><th>Task</th><th>BO User</th><th>Folder / Principal</th><th>Mode</th><th>Status</th><th>Total / Success / Skipped / Failed</th><th>Summary</th></tr></thead>
                        <tbody>{history_rows or '<tr><td colspan="9">No task executions recorded yet.</td></tr>'}</tbody>
                    </table>
                </div>
            </section>
            """

        else:
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <section class="panel">
                <div class="panel-title"><span>Recurring Schedule SMTP Sender Update</span><span>Exact Email or Domain Match</span></div>
                <div class="grid-3">
                    <div>
                        <label>Old Sender Email or Domain</label>
                        <input type="text" name="old_sender_filter" value="{html.escape(old_sender_filter)}" placeholder="e.g. old@company.com or company.com">
                    </div>
                    <div>
                        <label>New Sender Email Address</label>
                        <input type="text" name="new_sender_email" value="{html.escape(new_sender_email)}" placeholder="e.g. noreply@newdomain.com">
                    </div>
                    <div style="display:flex; align-items:flex-end;">
                        <button type="submit" name="action" value="run_email_update" class="btn btn-primary">Scan / Update Schedules</button>
                    </div>
                </div>
                <div class="toolbar">
                    <label class="chk"><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Matching Schedules Only)</label>
                </div>
            </section>
            """

        local_ip = get_local_ip()
        rendered = render_template(PORTAL_HTML, {
            "__NAV_LOGO__": "active" if tab == "logo" else "",
            "__NAV_INVENTORY__": "active" if tab == "inventory" else "",
            "__NAV_BACKUP__": "active" if tab == "backup" else "",
            "__NAV_AUDIT__": "active" if tab == "audit" else "",
            "__NAV_EMAIL__": "active" if tab == "email" else "",
            "__NETWORK_URL__": f"http://{local_ip}:{PORT}",
            "__HEARTBEAT__": LAST_HEARTBEAT,
            "__BANNER_HTML__": banner_html,
            "__ACTIVE_TAB__": tab,
            "__CONNECTION_HTML__": self.render_connection_panel(session, tab),
            "__MODULE_BODY__": module_body,
            "__RESULTS_HTML__": results_html
        })

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(rendered.encode("utf-8"))


if __name__ == "__main__":
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    init_audit_csv()
    t = threading.Thread(target=scheduler_worker, daemon=True)
    t.start()

    ip_addr = get_local_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), PortalHandler)
    print("==========================================================")
    print("SAP BO NEXUS Portal is LIVE (Pooled TLS + Token Cache)")
    print(f"Local URL   : http://localhost:{PORT}")
    print(f"Network URL : http://{ip_addr}:{PORT}")
    print("==========================================================")
    server.serve_forever()
