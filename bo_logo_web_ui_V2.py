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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

PORT = 8888
BACKUP_ROOT = r"C:\Development\BO SDK\Backup"
SCHEDULE_FILE = r"C:\Development\BO SDK\backup_schedules.json"
SCHEDULE_LOCK = threading.Lock()
LAST_HEARTBEAT = "Initializing..."


# ==============================================================================
# SHARED SAP BO HELPER FUNCTIONS
# ==============================================================================
def bo_login(base_url, username, password, auth_type):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    res = requests.post(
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
            requests.post(f"{base_url}/logoff", headers=headers, timeout=15)
        except Exception:
            pass


def cms_query(base_url, headers, query_str):
    res = requests.post(
        f"{base_url}/v1/cmsquery",
        headers=headers,
        json={"query": query_str},
        timeout=45
    )
    res.raise_for_status()
    return res.json().get("entries", [])


def resolve_folder_full_path(base_url, headers, folder_id, cache):
    """Walks up SI_PARENTID chain to build full repository path."""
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
# MODULE 1: BULK LOGO UPDATER
# ==============================================================================
def run_logo_updater(base_url, headers, folder_id, include_subfolders, new_logo, dry_run):
    reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)
    rows = []

    for entry in reports_list:
        doc_id = entry.get("SI_ID")
        doc_name = entry.get("SI_NAME")
        matches_found = 0
        try:
            res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports", headers=headers, timeout=45)
            res.raise_for_status()
            tabs = res.json().get("reports", {}).get("report", [])
            if isinstance(tabs, dict):
                tabs = [tabs]

            for r in tabs:
                rep_id = r.get("id")
                el_res = requests.get(
                    f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements",
                    headers=headers, timeout=45
                )
                el_res.raise_for_status()
                elements = el_res.json().get("elements", {}).get("element", [])
                if isinstance(elements, dict):
                    elements = [elements]

                for el in elements:
                    el_id = el.get("id")
                    el_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements/{el_id}"
                    detail = requests.get(el_url, headers=headers, timeout=30).json().get("element", {})
                    img = detail.get("style", {}).get("background", {}).get("image", {})
                    src = img.get("@src", "")
                    disp = img.get("@display", "")

                    if src.lower().startswith("bores://") and disp.lower() == "stretch":
                        matches_found += 1
                        if not dry_run:
                            detail["style"]["background"]["image"]["@src"] = new_logo
                            requests.put(el_url, headers=headers, json={"element": detail}, timeout=30).raise_for_status()

            if matches_found > 0:
                if dry_run:
                    rows.append([doc_id, doc_name, "PREVIEW MATCH", f"Found {matches_found} logo(s) ready to replace"])
                else:
                    requests.put(f"{base_url}/raylight/v1/documents/{doc_id}", headers=headers, data="", timeout=45).raise_for_status()
                    rows.append([doc_id, doc_name, "UPDATED", f"Updated {matches_found} logo(s) to {new_logo}"])
            else:
                rows.append([doc_id, doc_name, "SKIPPED", "No matching bores:// + Stretch logo found"])

        except Exception as e:
            err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            rows.append([doc_id, doc_name, "FAILED", f"Error: {err_msg}"])
        finally:
            try:
                requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
            except Exception:
                pass

    return rows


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
            dl_res = requests.get(f"{base_url}/infostore/folder/{doc_id}/file", headers=dl_headers, timeout=120)
            if dl_res.status_code != 200:
                dl_res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}", headers=dl_headers, timeout=120)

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
                requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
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
            LAST_HEARTBEAT = now.strftime("%Y-%m-%d %H:%M:%S")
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
    """Finds the principal ID plus all parent user groups (recursively)."""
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
            rights_res = requests.get(f"{base_url}/infostore/{fid}/rights", headers=headers, timeout=30)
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
            s_res = requests.get(sched_url, headers=headers, timeout=30)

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
                    put_res = requests.put(sched_url, headers=headers, json={"schedule": schedule_obj}, timeout=30)
                    put_res.raise_for_status()
                    rows.append([inst_id, inst_name, "UPDATED", f"Changed '{current_from}' -> '{new_sender_email}'"])
            else:
                rows.append([inst_id, inst_name, "FAILED", f"HTTP {s_res.status_code}: {s_res.text[:180]}"])
        except Exception as e:
            err_msg = e.response.text if hasattr(e, "response") and e.response is not None else str(e)
            rows.append([inst_id, inst_name, "FAILED", f"Error: {err_msg[:200]}"])

    return rows


# ==============================================================================
# WEB FRONTEND (USES SAFE PLACEHOLDER TOKENS TO PREVENT CSS CURLY BRACE ERRORS)
# ==============================================================================
PORTAL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>SAP BusinessObjects Admin Automation Portal</title>
<style>
    :root {
        --primary: #0a6ed1;
        --primary-dark: #0854a0;
        --sidebar-bg: #1b2638;
        --sidebar-hover: #26354d;
        --bg: #f3f5f8;
        --card: #ffffff;
        --border: #dce2ea;
        --text: #1d2d3e;
        --muted: #5b738b;
        --success: #107e3e;
        --warn: #df6e0c;
        --danger: #bb0000;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: "Segoe UI", Roboto, Arial, sans-serif; background: var(--bg); color: var(--text); display: flex; min-height: 100vh; }
    .sidebar { width: 275px; background: var(--sidebar-bg); color: #fff; display: flex; flex-direction: column; flex-shrink: 0; }
    .brand { padding: 22px 20px; border-bottom: 1px solid rgba(255,255,255,0.1); }
    .brand h1 { font-size: 17px; margin: 0 0 4px 0; letter-spacing: 0.3px; }
    .brand span { font-size: 12px; color: #9fb3c8; }
    .nav { padding: 14px 10px; flex: 1; }
    .nav a { display: block; color: #d9e2ec; text-decoration: none; padding: 12px 14px; border-radius: 6px; margin-bottom: 6px; font-size: 14px; font-weight: 500; transition: 0.15s; }
    .nav a:hover { background: var(--sidebar-hover); color: #fff; }
    .nav a.active { background: var(--primary); color: #fff; font-weight: 600; }
    .sidebar-footer { padding: 16px 20px; border-top: 1px solid rgba(255,255,255,0.1); font-size: 12px; color: #9fb3c8; line-height: 1.6; }
    .main { flex: 1; padding: 28px 34px; max-width: 1200px; }
    .header-bar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 22px; }
    .header-bar h2 { margin: 0; font-size: 22px; color: var(--text); }
    .badge-net { background: #e5f2ff; color: var(--primary-dark); padding: 6px 12px; border-radius: 20px; font-size: 12px; font-weight: 600; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 22px 24px; margin-bottom: 20px; box-shadow: 0 1px 4px rgba(0,0,0,0.04); }
    .card h3 { margin: 0 0 16px 0; font-size: 15px; color: var(--primary-dark); text-transform: uppercase; letter-spacing: 0.5px; border-bottom: 1px solid #eef1f5; padding-bottom: 10px; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 16px; }
    label { display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; color: #334e68; }
    input[type=text], input[type=password], input[type=number], input[type=time], select {
        width: 100%; padding: 9px 11px; border: 1px solid #bcccdc; border-radius: 5px; font-size: 14px; background: #fff;
    }
    input:focus, select:focus { outline: none; border-color: var(--primary); box-shadow: 0 0 0 2px rgba(10,110,209,0.15); }
    .inline-row { display: flex; gap: 10px; align-items: flex-end; }
    .inline-row > div { flex: 1; }
    .checks { display: flex; gap: 24px; margin: 14px 0; padding: 11px 14px; background: #f8fafc; border-radius: 6px; border: 1px solid #e4e9f0; }
    .checks label { margin: 0; font-weight: 500; cursor: pointer; display: flex; align-items: center; gap: 7px; }
    .btn { background: var(--primary); color: #fff; border: none; padding: 10px 20px; border-radius: 5px; font-size: 14px; font-weight: 600; cursor: pointer; text-decoration: none; display: inline-block; }
    .btn:hover { background: var(--primary-dark); }
    .btn-secondary { background: #486581; }
    .btn-secondary:hover { background: #334e68; }
    .btn-success { background: var(--success); }
    .btn-danger { background: var(--danger); padding: 6px 12px; font-size: 12px; }
    .btn-sm { padding: 6px 12px; font-size: 12px; }
    .metrics { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 18px; }
    .metric-box { background: #f8fafc; border: 1px solid var(--border); border-radius: 6px; padding: 14px; text-align: center; }
    .metric-box .num { font-size: 24px; font-weight: 700; color: var(--primary-dark); }
    .metric-box .lbl { font-size: 12px; color: var(--muted); margin-top: 4px; }
    table { width: 100%; border-collapse: collapse; margin-top: 14px; font-size: 13.5px; }
    th, td { border: 1px solid var(--border); padding: 10px 12px; text-align: left; }
    th { background: #f0f4f8; font-weight: 600; color: #243b53; }
    .pill { padding: 3px 9px; border-radius: 12px; font-size: 12px; font-weight: 700; display: inline-block; }
    .pill-UPDATED, .pill-BACKED, .pill-PREVIEW, .pill-ACCESS { background: #e3fcef; color: var(--success); }
    .pill-SKIPPED { background: #f0f4f8; color: #627d98; }
    .pill-FAILED { background: #ffe3e3; color: var(--danger); }
    .alert { padding: 13px 16px; border-radius: 6px; margin-bottom: 16px; font-size: 14px; }
    .alert-info { background: #e6f2ff; border-left: 4px solid var(--primary); color: #08427a; }
    .alert-err { background: #ffe3e3; border-left: 4px solid var(--danger); color: #8a0000; }
    #overlay { display: none; position: fixed; inset: 0; background: rgba(27,38,56,0.65); z-index: 999; align-items: center; justify-content: center; color: #fff; font-size: 18px; font-weight: 600; }
</style>
<script>
    function showLoading() { document.getElementById("overlay").style.display = "flex"; }
    function filterTable() {
        var q = document.getElementById("tblFilter").value.toLowerCase();
        var trs = document.querySelectorAll("#auditTable tbody tr");
        trs.forEach(function(tr) {
            tr.style.display = tr.innerText.toLowerCase().indexOf(q) > -1 ? "" : "none";
        });
    }
</script>
</head>
<body>
<div id="overlay">Processing SAP BusinessObjects Request... Please wait.</div>

<div class="sidebar">
    <div class="brand">
        <h1>SAP BO Admin Portal</h1>
        <span>Automation &amp; Governance Suite</span>
    </div>
    <div class="nav">
        <a href="/?tab=logo" class="__NAV_LOGO__">1. Bulk Logo Updater</a>
        <a href="/?tab=backup" class="__NAV_BACKUP__">2. Folder Backup &amp; Scheduler</a>
        <a href="/?tab=audit" class="__NAV_AUDIT__">3. User / Group Permission Audit</a>
        <a href="/?tab=email" class="__NAV_EMAIL__">4. Bulk Sender Email Updater</a>
    </div>
    <div class="sidebar-footer">
        <div><strong>Network URL:</strong><br>__NETWORK_URL__</div>
        <div style="margin-top:8px;"><strong>Scheduler Heartbeat:</strong><br>__HEARTBEAT__</div>
    </div>
</div>

<div class="main">
    <div class="header-bar">
        <h2>__PAGE_TITLE__</h2>
        <span class="badge-net">REST SDK Connected Mode</span>
    </div>

    __BANNER_HTML__

    <form method="POST" action="/?tab=__ACTIVE_TAB__" onsubmit="showLoading()">
        <input type="hidden" name="active_tab" value="__ACTIVE_TAB__">

        <div class="card">
            <h3>Step 1: SAP BusinessObjects Connection</h3>
            <div class="grid-3">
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
            </div>
            <div style="margin-top:12px; max-width:300px;">
                <label>Authentication Type</label>
                <select name="auth_type">
                    <option value="secEnterprise" __SEL_ENT__>secEnterprise</option>
                    <option value="secLDAP" __SEL_LDAP__>secLDAP</option>
                    <option value="secWinAD" __SEL_AD__>secWinAD</option>
                </select>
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


def render_template(template_str, replacements):
    """Safely substitutes __TOKEN__ placeholders without touching CSS/JS curly braces."""
    out = template_str
    for key, val in replacements.items():
        out = out.replace(key, str(val))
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
    <div class="card">
        <h3>Execution Results &amp; Audit Log</h3>
        <div class="alert alert-info">{html.escape(summary_label)}</div>
        <div class="metrics">
            <div class="metric-box"><div class="num">{total}</div><div class="lbl">Total Processed</div></div>
            <div class="metric-box"><div class="num" style="color:var(--success);">{ok_cnt}</div><div class="lbl">Matched / Succeeded</div></div>
            <div class="metric-box"><div class="num" style="color:var(--muted);">{skip_cnt}</div><div class="lbl">Skipped</div></div>
            <div class="metric-box"><div class="num" style="color:var(--danger);">{fail_cnt}</div><div class="lbl">Failed</div></div>
        </div>
        <div class="inline-row" style="margin-bottom:12px;">
            <div><input type="text" id="tblFilter" onkeyup="filterTable()" placeholder="Filter results by report name, folder path, or status..."></div>
            <div style="flex:0;"><a class="btn btn-success" href="/download.csv">Download CSV Log</a></div>
        </div>
        <table id="auditTable">
            <thead><tr>{ths}</tr></thead>
            <tbody>{trs}</tbody>
        </table>
    </div>
    """


def render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders):
    options_html = '<option value="">-- Search folders above to populate full paths --</option>'
    for f in CACHED_FOLDERS:
        sel = "selected" if str(f["id"]) == str(selected_folder_id) else ""
        options_html += f'<option value="{f["id"]}" {sel}>{html.escape(f["label"])}</option>'

    return f"""
    <div class="card">
        <h3>Step 2: Target Repository Folder</h3>
        <div class="inline-row">
            <div>
                <label>Search Folder by Name</label>
                <input type="text" name="folder_search" value="{html.escape(folder_search)}" placeholder="e.g. Finance or Original Reports">
            </div>
            <div style="flex:0;">
                <button type="submit" name="action" value="search_folders" class="btn btn-secondary">Search Folders</button>
            </div>
        </div>
        <div class="grid-2" style="margin-top:14px;">
            <div>
                <label>Select Folder (Full Repository Path)</label>
                <select name="selected_folder_id">{options_html}</select>
            </div>
            <div>
                <label>Or Enter Folder SI_ID Directly</label>
                <input type="number" name="manual_folder_id" value="{html.escape(str(manual_folder_id))}" placeholder="e.g. 56056">
            </div>
        </div>
        <div class="checks">
            <label><input type="checkbox" name="include_subfolders" {"checked" if include_subfolders else ""}> Include Subfolders Recursively</label>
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
                    banner_html = '<div class="alert alert-info">Schedule deleted.</div>'
                elif action == "sched_toggle":
                    for s in schedules:
                        if s["id"] == target_sid:
                            s["enabled"] = not s.get("enabled", True)
                    save_schedules(schedules)
                    banner_html = '<div class="alert alert-info">Schedule status updated.</div>'
                elif action == "sched_run_now":
                    for s in schedules:
                        if s["id"] == target_sid:
                            msg = execute_schedule_item(s)
                            s["last_status"] = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')} (Manual Trigger) - {msg}"
                            banner_html = f'<div class="alert alert-info">{html.escape(s["last_status"])}</div>'
                    save_schedules(schedules)
            else:
                headers = bo_login(base_url, username, password, auth_type)

                if action == "search_folders":
                    CACHED_FOLDERS = search_folders_with_paths(base_url, headers, folder_search)
                    banner_html = f'<div class="alert alert-info">Found {len(CACHED_FOLDERS)} matching folder(s). Select one from the dropdown below.</div>'

                elif action == "run_logo":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    rows = run_logo_updater(base_url, headers, active_folder_id, include_subfolders, new_logo, dry_run)
                    mode = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} complete for Folder ID {active_folder_id}."
                    )

                elif action == "run_backup_now":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    rows, saved_dir = run_folder_backup(base_url, headers, active_folder_id, include_subfolders, "Manual")
                    results_html = build_results_table(
                        ["Report ID", "Report Name", "Status", "Details"], rows,
                        f"Backup complete! Files saved to: {saved_dir}"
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
                    banner_html = f'<div class="alert alert-info">Recurring backup schedule saved for Folder ID {html.escape(active_folder_id)}.</div>'

                elif action == "search_principals":
                    CACHED_PRINCIPALS = search_principals(base_url, headers, principal_search)
                    banner_html = f'<div class="alert alert-info">Found {len(CACHED_PRINCIPALS)} matching user(s)/group(s).</div>'

                elif action == "run_audit":
                    if not selected_principal_id:
                        raise ValueError("Please search and select a User or User Group first.")
                    rows = run_permission_audit(base_url, headers, selected_principal_id, include_inherited)
                    results_html = build_results_table(
                        ["Folder ID", "Full Folder Path", "Granted Via (User / Group)", "Access Levels"], rows,
                        f"Permission audit complete. Found {len(rows)} accessible folder(s)."
                    )

                elif action == "run_email_update":
                    if not active_folder_id:
                        raise ValueError("Please select or enter a Target Folder ID.")
                    if not old_sender_filter or not new_sender_email:
                        raise ValueError("Please provide both the Old Sender Email/Domain filter and the New Sender Email.")
                    rows = run_sender_email_update(
                        base_url, headers, active_folder_id, include_subfolders,
                        old_sender_filter, new_sender_email, dry_run
                    )
                    mode = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    results_html = build_results_table(
                        ["Instance ID", "Report Name", "Status", "Details"], rows,
                        f"{mode} complete for recurring schedules in Folder ID {active_folder_id}."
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
            "logo": "Module 1: Bulk Logo Updater (Web Intelligence)",
            "backup": "Module 2: Folder Backup (.wid) & Recurring Scheduler",
            "audit": "Module 3: User / Group Permission Audit",
            "email": "Module 4: Bulk Sender Email Updater (Recurring Schedules)"
        }

        if tab == "logo":
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <h3>Step 3: Logo Replacement Settings</h3>
                <div style="max-width:450px;">
                    <label>New Server Image Reference (boimg://)</label>
                    <input type="text" name="new_logo" value="{html.escape(new_logo)}">
                </div>
                <div class="checks">
                    <label><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Only - No Changes Saved)</label>
                </div>
                <button type="submit" name="action" value="run_logo" class="btn">Run Logo Scan / Update</button>
            </div>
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
                            <button type="submit" name="action" value="sched_run_now" class="btn btn-sm">Run Now</button>
                            <button type="submit" name="action" value="sched_toggle" class="btn btn-secondary btn-sm">Pause/Resume</button>
                            <button type="submit" name="action" value="sched_delete" class="btn btn-danger">Delete</button>
                        </form>
                    </td>
                </tr>
                """

            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <h3>Step 3: On-Demand Backup &amp; Recurring Schedule</h3>
                <p style="font-size:13px; color:var(--muted); margin-top:0;">Target Backup Directory: <code>{html.escape(BACKUP_ROOT)}</code></p>
                <button type="submit" name="action" value="run_backup_now" class="btn btn-success">Run Backup Now (.wid)</button>
                <hr style="border:0; border-top:1px solid #eef1f5; margin:20px 0;">
                <div class="grid-3">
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
                        <label>Day (Weekly / Monthly)</label>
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
                <div style="margin-top:14px;">
                    <button type="submit" name="action" value="add_schedule" class="btn">Save Recurring Schedule</button>
                </div>
            </div>
            <div class="card">
                <h3>Saved Backup Schedules</h3>
                <table>
                    <thead><tr><th>Folder ID</th><th>Schedule</th><th>State</th><th>Last Run Status</th><th>Actions</th></tr></thead>
                    <tbody>{sched_rows or '<tr><td colspan="5">No recurring backup schedules saved yet.</td></tr>'}</tbody>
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
                <h3>Step 2: Select User or User Group to Audit</h3>
                <div class="inline-row">
                    <div>
                        <label>Search User or Group Name</label>
                        <input type="text" name="principal_search" value="{html.escape(principal_search)}" placeholder="e.g. Finance Analysts or John">
                    </div>
                    <div style="flex:0;">
                        <button type="submit" name="action" value="search_principals" class="btn btn-secondary">Search Users / Groups</button>
                    </div>
                </div>
                <div style="margin-top:14px;">
                    <label>Select Principal (User or UserGroup)</label>
                    <select name="selected_principal_id">{p_opts}</select>
                </div>
                <div class="checks">
                    <label><input type="checkbox" name="include_inherited" {"checked" if include_inherited else ""}> Include Inherited &amp; Parent Group Permissions</label>
                </div>
                <button type="submit" name="action" value="run_audit" class="btn">Audit Accessible Folders</button>
            </div>
            """

        else:
            module_body = render_folder_selector(folder_search, selected_folder_id, manual_folder_id, include_subfolders) + f"""
            <div class="card">
                <h3>Step 3: Sender Email Replacement Rules</h3>
                <div class="grid-2">
                    <div>
                        <label>Old Sender Email or Domain Filter</label>
                        <input type="text" name="old_sender_filter" value="{html.escape(old_sender_filter)}" placeholder="e.g. old@company.com or company.com">
                    </div>
                    <div>
                        <label>New Sender Email Address</label>
                        <input type="text" name="new_sender_email" value="{html.escape(new_sender_email)}" placeholder="e.g. reports@newdomain.com">
                    </div>
                </div>
                <div class="checks">
                    <label><input type="checkbox" name="dry_run" {"checked" if dry_run else ""}> Dry Run Mode (Preview Matching Schedules Only)</label>
                </div>
                <button type="submit" name="action" value="run_email_update" class="btn">Scan / Update Recurring Schedules</button>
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
    print("SAP BusinessObjects Admin Automation Portal is LIVE!")
    print(f"Local URL   : http://localhost:{PORT}")
    print(f"Network URL : http://{ip_addr}:{PORT}")
    print("==========================================================")
    server.serve_forever()
