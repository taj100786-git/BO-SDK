import csv
import datetime
import html
import io
import json
import os
import socket
import threading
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
LAST_HEARTBEAT = "Initializing..."

# Reusable connection-pooled HTTP session for fast keep-alive TCP/TLS reuse
HTTP = requests.Session()
adapter = HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=1)
HTTP.mount("http://", adapter)
HTTP.mount("https://", adapter)


# ==============================================================================
# SHARED SAP BO HELPER FUNCTIONS
# ==============================================================================
def bo_login(base_url, username, password, auth_type):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    res = HTTP.post(
        f"{base_url}/logon/long",
        headers=headers,
        json={"userName": username, "password": password, "auth": auth_type},
        timeout=30
    )
    res.raise_for_status()
    token = res.headers.get("X-SAP-LogonToken")
    headers["X-SAP-LogonToken"] = token
    return headers


def bo_logoff(base_url, headers):
    if headers and headers.get("X-SAP-LogonToken"):
        try:
            HTTP.post(f"{base_url}/logoff", headers=headers, timeout=15)
        except Exception:
            pass


def cms_query(base_url, headers, query_str):
    res = HTTP.post(
        f"{base_url}/v1/cmsquery",
        headers=headers,
        json={"query": query_str},
        timeout=45
    )
    res.raise_for_status()
    return res.json().get("entries", [])


def resolve_folder_full_path(base_url, headers, folder_id, cache):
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
            base_url, headers,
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


def search_folders_with_paths(base_url, headers, search_term):
    safe_term = search_term.replace("'", "''").strip()
    where_clause = f"AND SI_NAME LIKE '%{safe_term}%'" if safe_term else ""
    entries = cms_query(
        base_url, headers,
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Folder' {where_clause} ORDER BY SI_NAME ASC"
    )
    cache = {}
    results = []
    for e in entries:
        fid = e.get("SI_ID")
        full_path = resolve_folder_full_path(base_url, headers, fid, cache)
        results.append({"id": fid, "label": f"{full_path} (ID: {fid})"})
    results.sort(key=lambda x: x["label"].lower())
    return results


def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    return cms_query(
        base_url, headers,
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )


def sanitize_filename(name):
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if c in invalid else c for c in str(name)).strip()
    return cleaned or "Unnamed"


# ==============================================================================
# MODULE 1: HIGH-SPEED BULK LOGO UPDATER (BATCHED + CONCURRENT)
# ==============================================================================
def _process_single_doc_logo(base_url, headers, doc_id, doc_name, new_logo, dry_run):
    matches_found = 0
    try:
        res = HTTP.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports", headers=headers, timeout=45)
        res.raise_for_status()
        tabs = res.json().get("reports", {}).get("report", [])
        if isinstance(tabs, dict):
            tabs = [tabs]

        for r in tabs:
            rep_id = r.get("id")
            # Fetch full element details in ONE call using ?allInfo=true (avoids N+1 per-cell GETs)
            el_res = HTTP.get(
                f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements?allInfo=true",
                headers=headers, timeout=45
            )
            el_res.raise_for_status()
            elements = el_res.json().get("elements", {}).get("element", [])
            if isinstance(elements, dict):
                elements = [elements]

            for el in elements:
                el_id = el.get("id")
                el_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements/{el_id}"

                # Fallback single GET only if server ignored allInfo=true and omitted style
                if "style" not in el:
                    detail = HTTP.get(el_url, headers=headers, timeout=30).json().get("element", {})
                else:
                    detail = el

                img = detail.get("style", {}).get("background", {}).get("image", {})
                src = img.get("@src", "")
                disp = img.get("@display", "")

                if src.lower().startswith("bores://") and disp.lower() == "stretch":
                    matches_found += 1
                    if not dry_run:
                        detail["style"]["background"]["image"]["@src"] = new_logo
                        HTTP.put(el_url, headers=headers, json={"element": detail}, timeout=30).raise_for_status()

        if matches_found > 0:
            if dry_run:
                return [doc_id, doc_name, "PREVIEW MATCH", f"Found {matches_found} logo(s) ready to replace"]
            else:
                HTTP.put(f"{base_url}/raylight/v1/documents/{doc_id}", headers=headers, data="", timeout=45).raise_for_status()
                return [doc_id, doc_name, "UPDATED", f"Updated {matches_found} logo(s) to {new_logo}"]
        else:
            return [doc_id, doc_name, "SKIPPED", "No matching bores:// + Stretch logo found"]

    except Exception as e:
        err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
        return [doc_id, doc_name, "FAILED", f"Error: {err_msg}"]
    finally:
        try:
            HTTP.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
        except Exception:
            pass


def run_logo_updater(base_url, headers, folder_id, include_subfolders, new_logo, dry_run):
    reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)
    if not reports_list:
        return []

    rows_by_idx = [None] * len(reports_list)
    # Process up to 4 reports concurrently while preserving original folder order
    with ThreadPoolExecutor(max_workers=4) as pool:
        future_map = {
            pool.submit(
                _process_single_doc_logo,
                base_url, headers, entry.get("SI_ID"), entry.get("SI_NAME"), new_logo, dry_run
            ): idx
            for idx, entry in enumerate(reports_list)
        }
        for fut in as_completed(future_map):
            idx = future_map[fut]
            rows_by_idx[idx] = fut.result()

    return rows_by_idx


# ==============================================================================
# MODULE 2: FOLDER BACKUP (.WID) & RECURRING SCHEDULER
# ==============================================================================
def run_folder_backup(base_url, headers, folder_id, include_subfolders, run_label="Manual"):
    folder_info = cms_query(base_url, headers, f"SELECT SI_ID, SI_NAME FROM CI_INFOOBJECTS WHERE SI_ID = {folder_id}")
    folder_name = sanitize_filename(folder_info[0].get("SI_NAME")) if folder_info else f"Folder_{folder_id}"

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target_dir = os.path.join(BACKUP_ROOT, f"{folder_name}_{folder_id}", f"{timestamp}_{run_label}")
    os.makedirs(target_dir, exist_ok=True)

    reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)
    rows = []

    for entry in reports_list:
        doc_id = entry.get("SI_ID")
        doc_name = entry.get("SI_NAME")
        safe_doc = sanitize_filename(doc_name)
        file_path = os.path.join(target_dir, f"{safe_doc}_{doc_id}.wid")

        try:
            dl_headers = {
                "X-SAP-LogonToken": headers["X-SAP-LogonToken"],
                "Accept": "application/octet-stream"
            }
            dl_res = HTTP.get(f"{base_url}/infostore/folder/{doc_id}/file", headers=dl_headers, timeout=120)
            if dl_res.status_code != 200:
                dl_res = HTTP.get(f"{base_url}/raylight/v1/documents/{doc_id}", headers=dl_headers, timeout=120)

            if dl_res.status_code == 200 and len(dl_res.content) > 0:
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
                HTTP.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
            except Exception:
                pass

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
    headers = None
    try:
        headers = bo_login(base_url, sched["username"], sched["password"], sched["auth_type"])
        rows, target_dir = run_folder_backup(
            base_url, headers, sched["folder_id"], sched.get("include_subfolders", True),
            run_label=sched["frequency"]
        )
        ok_count = sum(1 for r in rows if r[2] == "BACKED UP")
        return f"Success ({ok_count}/{len(rows)} files) -> {target_dir}"
    except Exception as e:
        return f"Failed: {str(e)}"
    finally:
        bo_logoff(base_url, headers)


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
                    print(f"[SCHEDULER] Running {freq} backup for Folder ID {s['folder_id']}...")
                    status_msg = execute_schedule_item(s)
                    s["last_run_date"] = today_str
                    s["last_status"] = f"{now.strftime('%Y-%m-%d %H:%M')} - {status_msg}"
                    updated = True
                    print(f"[SCHEDULER] Completed: {s['last_status']}")

            if updated:
                save_schedules(schedules)
        except Exception as e:
            print(f"[SCHEDULER ERROR] {e}")

        time.sleep(15)


# ==============================================================================
# MODULE 3: USER / GROUP PERMISSION AUDIT
# ==============================================================================
def search_principals(base_url, headers, search_term):
    safe_term = search_term.replace("'", "''").strip()
    where_clause = f"AND SI_NAME LIKE '%{safe_term}%'" if safe_term else ""
    entries = cms_query(
        base_url, headers,
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_KIND FROM CI_SYSTEMOBJECTS "
        f"WHERE SI_KIND IN ('User', 'UserGroup') {where_clause} ORDER BY SI_NAME ASC"
    )
    results = []
    for e in entries:
        pid = e.get("SI_ID")
        pname = e.get("SI_NAME")
        pkind = e.get("SI_KIND")
        results.append({"id": pid, "label": f"[{pkind}] {pname} (ID: {pid})"})
    return results


def get_effective_principal_ids(base_url, headers, principal_id):
    principal_map = {}
    queue = [int(principal_id)]
    visited = set()

    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)

        entries = cms_query(
            base_url, headers,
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


def run_permission_audit(base_url, headers, principal_id, include_inherited):
    principal_map = get_effective_principal_ids(base_url, headers, principal_id)
    folders = cms_query(
        base_url, headers,
        "SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_KIND = 'Folder' ORDER BY SI_ID ASC"
    )
    path_cache = {}
    rows = []

    for fld in folders:
        fid = fld.get("SI_ID")
        fname = fld.get("SI_NAME")
        if fname == "Root Folder":
            continue

        try:
            rights_res = HTTP.get(f"{base_url}/infostore/{fid}/rights", headers=headers, timeout=30)
            if rights_res.status_code != 200:
                continue
            data = rights_res.json()
            principals_list = data.get("rights", {}).get("principal", [])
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
                    full_path = resolve_folder_full_path(base_url, headers, fid, path_cache)
                    rows.append([
                        fid,
                        full_path,
                        principal_map[pid],
                        ", ".join(matched_roles)
                    ])
        except Exception:
            continue

    return rows


# ==============================================================================
# MODULE 4: BULK SENDER EMAIL UPDATER IN RECURRING INSTANCES
# ==============================================================================
def run_sender_email_update(base_url, headers, folder_id, include_subfolders, old_sender_filter, new_sender_email, dry_run):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    instances = cms_query(
        base_url, headers,
        f"SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID, SI_SCHEDULEINFO FROM CI_INFOOBJECTS "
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
            s_res = HTTP.get(sched_url, headers=headers, timeout=30)

            if s_res.status_code == 200:
                s_json = s_res.json()
                schedule_obj = s_json.get("schedule", {})
                dest = schedule_obj.get("destination", {})
                smtp = dest.get("smtp", {})
                current_from = smtp.get("from", "")

                if not current_from:
                    rows.append([inst_id, inst_name, "SKIPPED", "No SMTP sender address configured"])
                    continue

                curr_lower = current_from.lower()
                is_match = False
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
                    put_res = HTTP.put(sched_url, headers=headers, json={"schedule": schedule_obj}, timeout=30)
                    put_res.raise_for_status()
                    rows.append([inst_id, inst_name, "UPDATED", f"Changed '{current_from}' -> '{new_sender_email}'"])
            else:
                rows.append([inst_id, inst_name, "FAILED", f"HTTP {s_res.status_code}: {s_res.text[:180]}"])
        except Exception as e:
            err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            rows.append([inst_id, inst_name, "FAILED", f"Error: {err_msg[:200]}"])

    return rows


# ==============================================================================
# COMPACT NEXT-GEN PORTAL UI (SAFE __TOKEN__ TEMPLATE RENDERING)
# ==============================================================================
PORTAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SAP BO Nexus // Admin Automation</title>
<style>
    :root {
        --bg: #0b0f19;
        --panel: #111827;
        --panel-2: #161f33;
        --border: #1f2d45;
        --accent: #38bdf8;
        --accent-glow: rgba(56, 189, 248, 0.18);
        --indigo: #6366f1;
        --text: #f1f5f9;
        --muted: #94a3b8;
        --ok: #10b981;
        --warn: #f59e0b;
        --err: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
        margin: 0; font-family: "Inter", "Segoe UI", system-ui, sans-serif;
        background: radial-gradient(circle at top right, #131c31, var(--bg) 55%);
        color: var(--text); font-size: 13px; min-height: 100vh;
    }
    .topbar {
        position: sticky; top: 0; z-index: 50;
        background: rgba(11, 15, 25, 0.85); backdrop-filter: blur(12px);
        border-bottom: 1px solid var(--border);
        padding: 10px 22px; display: flex; align-items: center; justify-content: space-between; gap: 14px;
    }
    .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 14px; letter-spacing: 0.4px; }
    .brand-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 10px var(--accent); }
    .nav-pills { display: flex; gap: 6px; background: var(--panel); padding: 4px; border-radius: 8px; border: 1px solid var(--border); }
    .nav-pills a {
        color: var(--muted); text-decoration: none; padding: 6px 12px; border-radius: 6px;
        font-size: 12.5px; font-weight: 600; transition: 0.15s;
    }
    .nav-pills a:hover { color: var(--text); background: var(--panel-2); }
    .nav-pills a.active { background: linear-gradient(135deg, var(--indigo), #2563eb); color: #fff; box-shadow: 0 2px 8px rgba(37,99,235,0.4); }
    .telemetry { display: flex; gap: 10px; font-size: 11.5px; color: var(--muted); }
    .chip { background: var(--panel); border: 1px solid var(--border); padding: 4px 10px; border-radius: 99px; }
    .chip b { color: var(--accent); font-weight: 600; }

    .wrap { max-width: 1180px; margin: 16px auto; padding: 0 18px; }
    .card {
        background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
        padding: 14px 18px; margin-bottom: 12px; box-shadow: 0 4px 20px rgba(0,0,0,0.25);
    }
    .card-hdr {
        display: flex; justify-content: space-between; align-items: center;
        font-size: 11.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.8px;
        color: var(--accent); margin-bottom: 10px; padding-bottom: 6px; border-bottom: 1px solid var(--border);
    }
    .grid-4 { display: grid; grid-template-columns: 1.5fr 1fr 1fr 0.9fr; gap: 10px; }
    .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 10px; }
    .grid-2 { display: grid; grid-template-columns: 1.4fr 0.8fr; gap: 10px; }
    .inline { display: flex; gap: 8px; align-items: flex-end; }
    .inline > div { flex: 1; }
    label { display: block; font-size: 11.5px; font-weight: 600; color: var(--muted); margin-bottom: 4px; }
    input[type=text], input[type=password], input[type=number], input[type=time], select {
        width: 100%; height: 33px; padding: 0 10px; border-radius: 6px; font-size: 12.5px;
        background: var(--panel-2); border: 1px solid var(--border); color: var(--text);
    }
    input:focus, select:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-glow); }

    .bar-actions {
        display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;
        margin-top: 10px; padding-top: 10px; border-top: 1px solid var(--border);
    }
    .chk-row { display: flex; gap: 18px; align-items: center; }
    .chk-row label { margin: 0; color: var(--text); font-weight: 500; cursor: pointer; display: flex; align-items: center; gap: 6px; font-size: 12.5px; }
    input[type=checkbox] { accent-color: var(--accent); width: 14px; height: 14px; }

    .btn {
        height: 33px; padding: 0 16px; border-radius: 6px; border: none; font-size: 12.5px; font-weight: 600;
        cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
        background: linear-gradient(135deg, var(--indigo), #2563eb); color: #fff; transition: 0.15s;
    }
    .btn:hover { filter: brightness(1.12); }
    .btn-sec { background: var(--panel-2); border: 1px solid var(--border); color: var(--text); }
    .btn-sec:hover { border-color: var(--accent); }
    .btn-ok { background: linear-gradient(135deg, #059669, #10b981); }
    .btn-err { background: #dc2626; height: 26px; padding: 0 10px; font-size: 11.5px; }
    .btn-xs { height: 26px; padding: 0 10px; font-size: 11.5px; }

    .kpi-strip { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 12px; }
    .kpi { background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px; display: flex; justify-content: space-between; align-items: center; }
    .kpi span { font-size: 11.5px; color: var(--muted); font-weight: 600; }
    .kpi strong { font-size: 18px; font-weight: 700; }

    table { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 8px; }
    th, td { border-bottom: 1px solid var(--border); padding: 8px 10px; text-align: left; }
    th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; background: var(--panel-2); }
    tr:hover td { background: rgba(56, 189, 248, 0.04); }
    .pill { padding: 2px 8px; border-radius: 99px; font-size: 11px; font-weight: 700; }
    .pill-UPDATED, .pill-BACKED, .pill-PREVIEW { background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); }
    .pill-SKIPPED { background: rgba(148, 163, 184, 0.12); color: var(--muted); border: 1px solid rgba(148, 163, 184, 0.25); }
    .pill-FAILED { background: rgba(239, 68, 68, 0.15); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.3); }

    .alert { padding: 9px 14px; border-radius: 7px; margin-bottom: 12px; font-size: 12.5px; display: flex; align-items: center; justify-content: space-between; }
    .alert-info { background: rgba(56, 189, 248, 0.1); border: 1px solid rgba(56, 189, 248, 0.3); color: #7dd3fc; }
    .alert-err { background: rgba(239, 68, 68, 0.12); border: 1px solid rgba(239, 68, 68, 0.35); color: #fca5a5; }

    #overlay {
        display: none; position: fixed; inset: 0; background: rgba(11, 15, 25, 0.8); backdrop-filter: blur(6px);
        z-index: 999; align-items: center; justify-content: center; flex-direction: column; gap: 12px;
        color: var(--accent); font-size: 15px; font-weight: 600;
    }
    .spinner { width: 32px; height: 32px; border: 3px solid var(--border); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.8s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
</style>
<script>
    function showLoading() { document.getElementById("overlay").style.display = "flex"; }
    function filterTable() {
        var q = document.getElementById("tblFilter").value.toLowerCase();
        document.querySelectorAll("#auditTable tbody tr").forEach(function(tr) {
            tr.style.display = tr.innerText.toLowerCase().indexOf(q) > -1 ? "" : "none";
        });
    }
</script>
</head>
<body>
<div id="overlay"><div class="spinner"></div><div>Executing SAP BusinessObjects REST Task...</div></div>

<div class="topbar">
    <div class="brand"><div class="brand-dot"></div>SAP BO NEXUS</div>
    <div class="nav-pills">
        <a href="/?tab=logo" class="__NAV_LOGO__">1. Logo Updater</a>
        <a href="/?tab=backup" class="__NAV_BACKUP__">2. Backup &amp; Scheduler</a>
        <a href="/?tab=audit" class="__NAV_AUDIT__">3. Permission Audit</a>
        <a href="/?tab=email" class="__NAV_EMAIL__">4. Sender Email</a>
    </div>
    <div class="telemetry">
        <div class="chip">LAN: <b>__NETWORK_URL__</b></div>
        <div class="chip">Cron: <b>__HEARTBEAT__</b></div>
    </div>
</div>

<div class="wrap">
    __BANNER_HTML__

    <form method="POST" action="/?tab=__ACTIVE_TAB__" onsubmit="showLoading()">
        <input type="hidden" name="active_tab" value="__ACTIVE_TAB__">

        <div class="card">
            <div class="card-hdr"><span>01 // SAP BO Connection</span><span>__PAGE_TITLE__</span></div>
            <div class="grid-4">
                <div>
                    <label>BO Server URL</label>
                    <input type="text" name="bo_server" value="__BO_SERVER__" required>
                </div>
                <div>
                    <label>Username</label>
                    <input type="text" name="username" value="__USERNAME__" required>
                </div>
                <div>
                    <label>Password</label>
                    <input type="password" name="password" value="__PASSWORD__" required>
                </div>
                <div>
                    <label>Auth Type</label>
                    <select name="auth_type">
                        <option value="secEnterprise" __SEL_ENT__>secEnterprise</option>
                        <option value="secLDAP" __SEL_LDAP__>secLDAP</option>
                        <option value="secWinAD" __SEL_AD__>secWinAD</option>
                    </select>
                </div>
            </div>
        </div>

        __MODULE_BODY__
    </form>

    __RESULTS_HTML__
</div>
</body>
</html>"""

LATEST_CSV = ""
CACHED_FOLDERS = []
CACHED_PRINCIPALS = []


def render_template(template_str, mapping):
    out = template_str
    for k, v in mapping.items():
        out = out.replace(k, str(v))
    return out


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def build_results_table(headers_list, rows_list, summary_label):
    global LATEST_CSV
    buf = io.StringIO()
    csv.writer(buf).writerow(headers_list)
    csv.writer(buf).writerows(rows_list)
    LATEST_CSV = buf.getvalue()

    total = len(rows_list)
    ok_cnt = sum(1 for r in rows_list if any(k in str(r) for k in ("UPDATED", "BACKED UP", "PREVIEW MATCH", "Explicit", "Inherited")))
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
    <div class="card">
        <div class="card-hdr"><span>Execution Telemetry &amp; Audit Log</span><span>{html.escape(summary_label)}</span></div>
        <div class="kpi-strip">
            <div class="kpi"><span>TOTAL SCANNED</span><strong>{total}</strong></div>
            <div class="kpi"><span>MATCHED / OK</span><strong style="color:var(--ok);">{ok_cnt}</strong></div>
            <div class="kpi"><span>SKIPPED</span><strong style="color:var(--muted);">{skip_cnt}</strong></div>
            <div class="kpi"><span>FAILED</span><strong style="color:var(--err);">{fail_cnt}</strong></div>
        </div>
        <div class="inline" style="margin-bottom:8px;">
            <div><input type="text" id="tblFilter" onkeyup="filterTable()" placeholder="Quick filter table rows..."></div>
            <div style="flex:0;"><a class="btn btn-ok" href="/download.csv">Export CSV</a></div>
        </div>
        <table id="auditTable">
            <thead><tr>{ths}</tr></thead>
            <tbody>{trs}</tbody>
        </table>
    </div>
    """


def render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders):
    options_html = '<option value="">-- Search folder name &amp; pick full path --</option>'
    for f in CACHED_FOLDERS:
        sel = "selected" if str(f["id"]) == str(selected_folder_id) else ""
        options_html += f'<option value="{f["id"]}" {sel}>{html.escape(f["label"])}</option>'

    return f"""
    <div class="card">
        <div class="card-hdr"><span>02 // Target Repository Folder</span><span>Full Hierarchy Resolver</span></div>
        <div class="grid-2">
            <div class="inline">
                <div>
                    <label>Search Folder Name</label>
                    <input type="text" name="folder_search" value="{html.escape(folder_search)}" placeholder="e.g. Original Reports or Finance">
                </div>
                <div style="flex:0;">
                    <button type="submit" name="action" value="search_folders" class="btn btn-sec">Search</button>
                </div>
            </div>
            <div>
                <label>Direct Folder SI_ID Override</label>
                <input type="number" name="manual_folder_id" value="{html.escape(str(manual_folder_id))}" placeholder="e.g. 56056">
            </div>
        </div>
        <div style="margin-top:10px;">
            <label>Matched Folder Full Path</label>
            <select name="selected_folder_id">{options_html}</select>
        </div>
        <div class="bar-actions">
            <div class="chk-row">
                <label><input type="checkbox" name="include_subfolders" {"checked" if include_subfolders else ""}> Include Subfolders Recursively</label>
            </div>
        </div>
    </div>
    """


class PortalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/download.csv":
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="sap_bo_audit_log.csv"')
            self.end_headers()
            self.wfile.write(LATEST_CSV.encode("utf-8"))
            return

        qs = urllib.parse.parse_qs(parsed.query)
        tab = qs.get("tab", ["logo"])[0]
        self.render_page(tab=tab)

    def do_POST(self):
        global CACHED_FOLDERS, CACHED_PRINCIPALS
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", 0))
        post = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        tab = post.get("active_tab", qs.get("tab", ["logo"]))[0]
        action = post.get("action", [""])[0]

        bo_server = post.get("bo_server", ["https://reportsdev.tripstax.com"])[0].strip().rstrip("/")
        username = post.get("username", ["Administrator"])[0].strip()
        password = post.get("password", [""])[0]
        auth_type = post.get("auth_type", ["secEnterprise"])[0]

        folder_search = post.get("folder_search", [""])[0]
        selected_folder_id = post.get("selected_folder_id", [""])[0]
        manual_folder_id = post.get("manual_folder_id", [""])[0]
        include_subfolders = "include_subfolders" in post
        active_folder_id = manual_folder_id.strip() or selected_folder_id.strip()

        new_logo = post.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        dry_run = "dry_run" in post

        principal_search = post.get("principal_search", [""])[0]
        selected_principal_id = post.get("selected_principal_id", [""])[0]
        include_inherited = "include_inherited" in post

        old_sender_filter = post.get("old_sender_filter", [""])[0].strip()
        new_sender_email = post.get("new_sender_email", [""])[0].strip()

        banner_html = ""
        results_html = ""
        base_url = f"{bo_server}/biprws"
        headers = None

        try:
            if action.startswith("sched_"):
                schedules = load_schedules()
                target_sid = post.get("sched_id", [""])[0]
                if action == "sched_delete":
                    schedules = [s for s in schedules if s["id"] != target_sid]
                    save_schedules(schedules)
                    banner_html = '<div class="alert alert-info">Schedule removed.</div>'
                elif action == "sched_toggle":
                    for s in schedules:
                        if s["id"] == target_sid:
                            s["enabled"] = not s.get("enabled", True)
                    save_schedules(schedules)
                    banner_html = '<div class="alert alert-info">Schedule state toggled.</div>'
                elif action == "sched_run_now":
                    for s in schedules:
                        if s["id"] == target_sid:
                            msg = execute_schedule_item(s)
                            s["last_status"] = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')} (Manual) - {msg}"
                            banner_html = f'<div class="alert alert-info">{html.escape(s["last_status"])}</div>'
                    save_schedules(schedules)
            else:
                headers = bo_login(base_url, username, password, auth_type)

                if action == "search_folders":
                    CACHED_FOLDERS = search_folders_with_paths(base_url, headers, folder_search)
                    banner_html = f'<div class="alert alert-info">Loaded {len(CACHED_FOLDERS)} matching folder path(s).</div>'

                elif action == "run_logo":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    t0 = time.time()
                    rows = run_logo_updater(base_url, headers, active_folder_id, include_subfolders, new_logo, dry_run)
                    elapsed = round(time.time() - t0, 2)
                    mode = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} // Folder {active_folder_id} ({elapsed}s)"
                    )

                elif action == "run_backup_now":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    rows, saved_dir = run_folder_backup(base_url, headers, active_folder_id, include_subfolders, "Manual")
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"Saved to {saved_dir}"
                    )

                elif action == "add_schedule":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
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
                    banner_html = f'<div class="alert alert-info">Recurring schedule saved for Folder ID {html.escape(active_folder_id)}.</div>'

                elif action == "search_principals":
                    CACHED_PRINCIPALS = search_principals(base_url, headers, principal_search)
                    banner_html = f'<div class="alert alert-info">Loaded {len(CACHED_PRINCIPALS)} matching principal(s).</div>'

                elif action == "run_audit":
                    if not selected_principal_id:
                        raise ValueError("Please search and select a User or User Group first.")
                    rows = run_permission_audit(base_url, headers, selected_principal_id, include_inherited)
                    results_html = build_results_table(
                        ["Folder ID", "Full Folder Path", "Granted Via", "Access Levels"], rows,
                        f"Audit Complete // {len(rows)} Accessible Folder(s)"
                    )

                elif action == "run_email_update":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    if not old_sender_filter or not new_sender_email:
                        raise ValueError("Provide both Old Sender Email/Domain and New Sender Email.")
                    rows = run_sender_email_update(
                        base_url, headers, active_folder_id, include_subfolders,
                        old_sender_filter, new_sender_email, dry_run
                    )
                    mode = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Instance ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} // Folder {active_folder_id}"
                    )

        except Exception as e:
            err_detail = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            banner_html = f'<div class="alert alert-err"><strong>Error:</strong> {html.escape(err_detail)}</div>'
        finally:
            bo_logoff(base_url, headers)

        self.render_page(
            tab=tab, bo_server=bo_server, username=username, password=password, auth_type=auth_type,
            folder_search=folder_search, selected_folder_id=selected_folder_id,
            manual_folder_id=manual_folder_id, include_subfolders=include_subfolders,
            new_logo=new_logo, dry_run=dry_run, principal_search=principal_search,
            selected_principal_id=selected_principal_id, include_inherited=include_inherited,
            old_sender_filter=old_sender_filter, new_sender_email=new_sender_email,
            banner_html=banner_html, results_html=results_html
        )

    def render_page(
        self, tab="logo", bo_server="https://reportsdev.tripstax.com", username="Administrator",
        password="", auth_type="secEnterprise", folder_search="", selected_folder_id="",
        manual_folder_id="", include_subfolders=True, new_logo="boimg://new_logo.png", dry_run=True,
        principal_search="", selected_principal_id="", include_inherited=True,
        old_sender_filter="", new_sender_email="", banner_html="", results_html=""
    ):
        titles = {
            "logo": "Bulk Logo Updater (Batched + Parallel)",
            "backup": "Folder Backup (.wid) & Scheduler",
            "audit": "User / Group Permission Audit",
            "email": "Bulk Sender Email Updater"
        }

        if tab == "logo":
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <div class="card-hdr"><span>03 // Logo Replacement Parameters</span><span>Target: bores://% + Stretch</span></div>
                <div style="max-width:460px;">
                    <label>New Server Image Reference</label>
                    <input type="text" name="new_logo" value="{html.escape(new_logo)}">
                </div>
                <div class="bar-actions">
                    <div class="chk-row">
                        <label><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Only)</label>
                    </div>
                    <button type="submit" name="action" value="run_logo" class="btn">Execute Logo Scan / Update</button>
                </div>
            </div>
            """

        elif tab == "backup":
            schedules = load_schedules()
            sched_rows = ""
            for s in schedules:
                state_lbl = "ACTIVE" if s.get("enabled", True) else "PAUSED"
                sched_rows += f"""
                <tr>
                    <td>{html.escape(str(s['folder_id']))}</td>
                    <td>{html.escape(s['frequency'])} @ {html.escape(s['run_time'])}</td>
                    <td><span class="pill {'pill-UPDATED' if state_lbl == 'ACTIVE' else 'pill-SKIPPED'}">{state_lbl}</span></td>
                    <td>{html.escape(s.get('last_status', ''))}</td>
                    <td>
                        <form method="POST" action="/?tab=backup" style="display:inline-flex; gap:5px;">
                            <input type="hidden" name="active_tab" value="backup">
                            <input type="hidden" name="sched_id" value="{s['id']}">
                            <button type="submit" name="action" value="sched_run_now" class="btn btn-xs">Run Now</button>
                            <button type="submit" name="action" value="sched_toggle" class="btn btn-sec btn-xs">Toggle</button>
                            <button type="submit" name="action" value="sched_delete" class="btn btn-err">Del</button>
                        </form>
                    </td>
                </tr>
                """

            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <div class="card-hdr"><span>03 // On-Demand &amp; Scheduled .wid Backup</span><span>Dir: {html.escape(BACKUP_ROOT)}</span></div>
                <div class="grid-3">
                    <div>
                        <label>Schedule Frequency</label>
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
                        <label>Weekday (for Weekly)</label>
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
                </div>
                <div class="bar-actions">
                    <button type="submit" name="action" value="run_backup_now" class="btn btn-ok">Run Instant Backup (.wid)</button>
                    <button type="submit" name="action" value="add_schedule" class="btn">Save Recurring Schedule</button>
                </div>
            </div>
            <div class="card">
                <div class="card-hdr"><span>04 // Active Cron Backup Jobs</span><span>Auto-Recovery Enabled</span></div>
                <table>
                    <thead><tr><th>Folder ID</th><th>Schedule</th><th>State</th><th>Last Execution</th><th>Actions</th></tr></thead>
                    <tbody>{sched_rows or '<tr><td colspan="5" style="color:var(--muted);">No recurring backup schedules saved yet.</td></tr>'}</tbody>
                </table>
            </div>
            """

        elif tab == "audit":
            p_opts = '<option value="">-- Search User or User Group above --</option>'
            for p in CACHED_PRINCIPALS:
                sel = "selected" if str(p["id"]) == str(selected_principal_id) else ""
                p_opts += f'<option value="{p["id"]}" {sel}>{html.escape(p["label"])}</option>'

            module_body = f"""
            <div class="card">
                <div class="card-hdr"><span>02 // Principal Selection</span><span>Direct + Nested Group Resolution</span></div>
                <div class="inline">
                    <div>
                        <label>Search User or Group Name</label>
                        <input type="text" name="principal_search" value="{html.escape(principal_search)}" placeholder="e.g. Finance or John">
                    </div>
                    <div style="flex:0;">
                        <button type="submit" name="action" value="search_principals" class="btn btn-sec">Search</button>
                    </div>
                </div>
                <div style="margin-top:10px;">
                    <label>Select User or User Group</label>
                    <select name="selected_principal_id">{p_opts}</select>
                </div>
                <div class="bar-actions">
                    <div class="chk-row">
                        <label><input type="checkbox" name="include_inherited" {"checked" if include_inherited else ""}> Include Inherited &amp; Parent Group Rights</label>
                    </div>
                    <button type="submit" name="action" value="run_audit" class="btn">Audit Accessible Folders</button>
                </div>
            </div>
            """

        else:
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <div class="card-hdr"><span>03 // Recurring Instance SMTP Sender Rules</span><span>Exact Email or Domain Match</span></div>
                <div class="grid-2" style="grid-template-columns: 1fr 1fr;">
                    <div>
                        <label>Old Sender Email or Domain Filter</label>
                        <input type="text" name="old_sender_filter" value="{html.escape(old_sender_filter)}" placeholder="e.g. old@company.com or company.com">
                    </div>
                    <div>
                        <label>New Sender Email Address</label>
                        <input type="text" name="new_sender_email" value="{html.escape(new_sender_email)}" placeholder="e.g. reports@newdomain.com">
                    </div>
                </div>
                <div class="bar-actions">
                    <div class="chk-row">
                        <label><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Only)</label>
                    </div>
                    <button type="submit" name="action" value="run_email_update" class="btn">Scan / Update Schedules</button>
                </div>
            </div>
            """

        local_ip = get_local_ip()
        rendered = render_template(PORTAL_HTML, {
            "__NAV_LOGO__": "active" if tab == "logo" else "",
            "__NAV_BACKUP__": "active" if tab == "backup" else "",
            "__NAV_AUDIT__": "active" if tab == "audit" else "",
            "__NAV_EMAIL__": "active" if tab == "email" else "",
            "__NETWORK_URL__": f"http://{local_ip}:{PORT}",
            "__HEARTBEAT__": LAST_HEARTBEAT,
            "__PAGE_TITLE__": titles.get(tab, titles["logo"]),
            "__BANNER_HTML__": banner_html,
            "__ACTIVE_TAB__": tab,
            "__BO_SERVER__": html.escape(bo_server),
            "__USERNAME__": html.escape(username),
            "__PASSWORD__": html.escape(password),
            "__SEL_ENT__": "selected" if auth_type == "secEnterprise" else "",
            "__SEL_LDAP__": "selected" if auth_type == "secLDAP" else "",
            "__SEL_AD__": "selected" if auth_type == "secWinAD" else "",
            "__MODULE_BODY__": module_body,
            "__RESULTS_HTML__": results_html
        })

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(rendered.encode("utf-8"))


if __name__ == "__main__":
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    t = threading.Thread(target=scheduler_worker, daemon=True)
    t.start()

    ip_addr = get_local_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), PortalHandler)
    print("==========================================================")
    print("SAP BO NEXUS // Admin Automation Portal is LIVE!")
    print(f"Local URL   : http://localhost:{PORT}")
    print(f"Network URL : http://{ip_addr}:{PORT}")
    print("==========================================================")
    server.serve_forever()
