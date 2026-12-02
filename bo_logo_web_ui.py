import csv
import html
import io
import json
import os
import re
import socket
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

PORT = 8888
BACKUP_ROOT = r"C:\Development\BO SDK\Backup"
SCHEDULES_FILE = r"C:\Development\BO SDK\backup_schedules.json"

LATEST_CSV = ""
LATEST_CSV_NAME = "bo_audit_log.csv"
CACHED_FOLDERS = []
SCHEDULE_LOCK = threading.Lock()


# --- HELPER: SAFE FILENAME ---
def sanitize_filename(name):
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", str(name)).strip()
    return cleaned or "Unnamed"


# --- HELPER: RESOLVE FULL FOLDER PATHS ---
def search_folders_with_paths(base_url, headers, keyword):
    safe_kw = keyword.replace("'", "''").strip()
    where_clause = f"AND SI_NAME LIKE '%{safe_kw}%'" if safe_kw else ""
    cms_query = (
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Folder' {where_clause} ORDER BY SI_NAME ASC"
    )
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": cms_query})
    res.raise_for_status()
    matches = res.json().get("entries", [])
    if not matches:
        return []

    folder_cache = {}
    to_fetch = set()
    for m in matches:
        fid = m.get("SI_ID")
        pid = m.get("SI_PARENTID")
        folder_cache[fid] = {"name": m.get("SI_NAME", f"Folder_{fid}"), "parent": pid}
        if pid and pid not in folder_cache:
            to_fetch.add(pid)

    for _ in range(10):
        if not to_fetch:
            break
        ids_str = ",".join(str(i) for i in to_fetch)
        p_query = f"SELECT SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_ID IN ({ids_str})"
        p_res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": p_query})
        p_res.raise_for_status()
        next_fetch = set()
        for entry in p_res.json().get("entries", []):
            eid = entry.get("SI_ID")
            epid = entry.get("SI_PARENTID")
            folder_cache[eid] = {"name": entry.get("SI_NAME", f"Folder_{eid}"), "parent": epid}
            if epid and epid not in folder_cache and epid > 0:
                next_fetch.add(epid)
        to_fetch = next_fetch

    results = []
    for m in matches:
        fid = m.get("SI_ID")
        parts = []
        curr = fid
        visited = set()
        while curr and curr in folder_cache and curr not in visited:
            visited.add(curr)
            parts.append(folder_cache[curr]["name"])
            curr = folder_cache[curr]["parent"]
        full_path = " / ".join(reversed(parts))
        results.append({"id": fid, "name": m.get("SI_NAME"), "path": full_path})

    results.sort(key=lambda x: x["path"].lower())
    return results


# --- CORE SAP BO QUERY ---
def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    cms_query = (
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": cms_query})
    res.raise_for_status()
    return res.json().get("entries", [])


def get_folder_name(base_url, headers, folder_id):
    try:
        res = requests.post(
            f"{base_url}/v1/cmsquery",
            headers=headers,
            json={"query": f"SELECT SI_NAME FROM CI_INFOOBJECTS WHERE SI_ID = {folder_id}"}
        )
        res.raise_for_status()
        entries = res.json().get("entries", [])
        if entries:
            return entries[0].get("SI_NAME", f"Folder_{folder_id}")
    except Exception:
        pass
    return f"Folder_{folder_id}"


# --- TASK 1: LOGO UPDATER ---
def process_single_report_logo(base_url, headers, doc_id, new_logo, dry_run):
    matches_found = 0
    try:
        res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports", headers=headers)
        res.raise_for_status()
        reports = res.json().get("reports", {}).get("report", [])
        if isinstance(reports, dict):
            reports = [reports]

        for r in reports:
            rep_id = r.get("id")
            el_res = requests.get(
                f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements",
                headers=headers
            )
            el_res.raise_for_status()
            elements = el_res.json().get("elements", {}).get("element", [])
            if isinstance(elements, dict):
                elements = [elements]

            for el in elements:
                el_id = el.get("id")
                el_url = f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements/{el_id}"
                detail = requests.get(el_url, headers=headers).json().get("element", {})

                img = detail.get("style", {}).get("background", {}).get("image", {})
                current_src = img.get("@src", "")
                display_mode = img.get("@display", "")

                if current_src.lower().startswith("bores://") and display_mode.lower() == "stretch":
                    matches_found += 1
                    if not dry_run:
                        detail["style"]["background"]["image"]["@src"] = new_logo
                        requests.put(el_url, headers=headers, json={"element": detail}).raise_for_status()

        if matches_found > 0:
            if dry_run:
                return "PREVIEW MATCH", f"Found {matches_found} logo(s) ready to update"
            else:
                requests.put(f"{base_url}/raylight/v1/documents/{doc_id}", headers=headers, data="").raise_for_status()
                return "UPDATED", f"Updated {matches_found} logo(s) to {new_logo}"
        else:
            return "SKIPPED", "No matching bores:// + Stretch logo found"

    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else ""
        err = e.response.text if e.response is not None else str(e)
        return "FAILED", f"HTTP {code}: {err}"
    finally:
        requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers)


# --- TASK 7: WID FILE BACKUP ENGINE ---
def export_single_report_wid(base_url, headers, doc_id, doc_name, target_dir):
    safe_name = sanitize_filename(doc_name)
    out_path = os.path.join(target_dir, f"{safe_name}_{doc_id}.wid")
    token = headers.get("X-SAP-LogonToken", "")

    # Try standard InfoStore binary download first, then Raylight fallback
    endpoints = [
        (f"{base_url}/infostore/folder/{doc_id}/file", {"X-SAP-LogonToken": token, "Accept": "application/octet-stream"}),
        (f"{base_url}/raylight/v1/documents/{doc_id}", {"X-SAP-LogonToken": token, "Accept": "application/octet-stream"}),
    ]

    last_error = ""
    try:
        for url, dl_headers in endpoints:
            res = requests.get(url, headers=dl_headers, stream=True)
            if res.status_code == 200:
                total_bytes = 0
                with open(out_path, "wb") as f:
                    for chunk in res.iter_content(chunk_size=65536):
                        if chunk:
                            f.write(chunk)
                            total_bytes += len(chunk)
                size_kb = round(total_bytes / 1024, 1)
                return "BACKED UP", f"Saved {safe_name}_{doc_id}.wid ({size_kb} KB)"
            else:
                body_txt = res.text[:250].strip() if res.text else res.reason
                last_error = f"HTTP {res.status_code} ({url.split('/biprws')[-1]}): {body_txt}"

        return "FAILED", last_error or "Unknown export error"
    except Exception as e:
        return "FAILED", f"Error: {str(e)}"
    finally:
        requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers)


def execute_folder_backup(bo_server, username, password, auth_type, folder_id, include_subfolders, backup_root, run_label="Manual"):
    base_url = f"{bo_server.rstrip('/')}/biprws"
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    token = None
    results = []

    try:
        logon_res = requests.post(
            f"{base_url}/logon/long",
            headers=headers,
            json={"userName": username, "password": password, "auth": auth_type}
        )
        logon_res.raise_for_status()
        token = logon_res.headers.get("X-SAP-LogonToken")
        headers["X-SAP-LogonToken"] = token

        folder_name = sanitize_filename(get_folder_name(base_url, headers, folder_id))
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        target_dir = os.path.join(backup_root, f"{folder_name}_{folder_id}", f"{timestamp}_{run_label}")
        os.makedirs(target_dir, exist_ok=True)

        reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)
        for entry in reports_list:
            doc_id = entry.get("SI_ID")
            doc_name = entry.get("SI_NAME")
            status, details = export_single_report_wid(base_url, headers, doc_id, doc_name, target_dir)
            results.append({"id": doc_id, "name": doc_name, "status": status, "details": details})

        return True, target_dir, results, ""
    except Exception as e:
        return False, "", results, str(e)
    finally:
        if token:
            try:
                requests.post(f"{base_url}/logoff", headers=headers)
            except Exception:
                pass


# --- SCHEDULER PERSISTENCE & BACKGROUND WORKER ---
def load_schedules():
    if not os.path.exists(SCHEDULES_FILE):
        return []
    try:
        with open(SCHEDULES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_schedules(schedules):
    os.makedirs(os.path.dirname(SCHEDULES_FILE), exist_ok=True)
    with open(SCHEDULES_FILE, "w", encoding="utf-8") as f:
        json.dump(schedules, f, indent=2)


def is_schedule_due(sched, now):
    if not sched.get("enabled", True):
        return False
    run_time = sched.get("run_time", "02:00")
    if now.strftime("%H:%M") != run_time:
        return False

    today_str = now.strftime("%Y-%m-%d")
    if sched.get("last_run_date") == today_str:
        return False

    freq = sched.get("frequency", "Daily")
    if freq == "Daily":
        return True
    elif freq == "Weekly":
        return now.strftime("%A") == sched.get("day_of_week", "Sunday")
    elif freq == "Monthly":
        return now.day == int(sched.get("day_of_month", 1))
    return False


def scheduler_loop():
    while True:
        try:
            now = datetime.now()
            with SCHEDULE_LOCK:
                schedules = load_schedules()
                updated = False
                for sched in schedules:
                    if is_schedule_due(sched, now):
                        print(f"[SCHEDULER] Running {sched['frequency']} backup for Folder ID {sched['folder_id']}...")
                        ok, target_dir, results, err = execute_folder_backup(
                            sched["bo_server"],
                            sched["username"],
                            sched["password"],
                            sched["auth_type"],
                            sched["folder_id"],
                            sched.get("include_subfolders", True),
                            sched.get("backup_root", BACKUP_ROOT),
                            run_label=sched["frequency"]
                        )
                        sched["last_run_date"] = now.strftime("%Y-%m-%d")
                        sched["last_run_timestamp"] = now.strftime("%Y-%m-%d %H:%M:%S")
                        if ok:
                            backed = sum(1 for r in results if r["status"] == "BACKED UP")
                            sched["last_status"] = f"OK ({backed}/{len(results)} exported) -> {target_dir}"
                        else:
                            sched["last_status"] = f"FAILED: {err}"
                        updated = True
                if updated:
                    save_schedules(schedules)
        except Exception as e:
            print(f"[SCHEDULER ERROR] {e}")
        time.sleep(20)


# --- WEB FRONTEND TEMPLATE ---
HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>SAP BO Admin Automation Portal</title>
    <style>
        body { font-family: Segoe UI, Arial, sans-serif; background: #f4f6f9; margin: 0; padding: 25px; color: #333; }
        .container { max-width: 1020px; margin: auto; background: #fff; padding: 26px 34px; border-radius: 8px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); }
        h2 { margin-top: 0; color: #0056b3; margin-bottom: 14px; }
        .tabs { display: flex; gap: 10px; border-bottom: 2px solid #dee2e6; margin-bottom: 22px; }
        .tab-btn { padding: 10px 20px; text-decoration: none; font-weight: 600; color: #495057; border-radius: 6px 6px 0 0; background: #e9ecef; border: 1px solid transparent; }
        .tab-btn.active { background: #0056b3; color: #fff; }
        .section-box { background: #f8fafc; border: 1px solid #e2e8f0; padding: 16px; border-radius: 6px; margin-bottom: 18px; }
        .section-title { font-weight: bold; color: #0056b3; margin-bottom: 12px; font-size: 14px; text-transform: uppercase; letter-spacing: 0.4px; }
        .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
        .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 14px; }
        .search-row { display: flex; gap: 10px; align-items: flex-end; margin-bottom: 12px; }
        .search-row div { flex: 1; }
        label { display: block; font-weight: 600; margin-bottom: 5px; font-size: 13px; color: #444; }
        input[type=text], input[type=password], input[type=number], input[type=time], select { width: 100%; padding: 8px 10px; border: 1px solid #ccc; border-radius: 4px; box-sizing: border-box; font-size: 14px; }
        .checkbox-group { margin: 14px 0; display: flex; gap: 25px; }
        .checkbox-group label { margin: 0; cursor: pointer; font-weight: 500; }
        button { background: #0056b3; color: #fff; border: none; padding: 11px 22px; font-size: 14px; border-radius: 4px; cursor: pointer; font-weight: bold; }
        button:hover { background: #004494; }
        .btn-secondary { background: #495057; }
        .btn-secondary:hover { background: #343a40; }
        .btn-success { background: #28a745; }
        .btn-success:hover { background: #218838; }
        .btn-danger { background: #dc3545; padding: 6px 12px; font-size: 12px; }
        .btn-toggle { background: #6c757d; padding: 6px 12px; font-size: 12px; }
        .btn-csv { background: #28a745; margin-top: 14px; display: inline-block; text-decoration: none; color: #fff; padding: 9px 16px; border-radius: 4px; font-weight: bold; font-size: 13px; }
        table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 13px; }
        th, td { border: 1px solid #ddd; padding: 9px 11px; text-align: left; }
        th { background: #f0f4f8; color: #222; }
        .status-UPDATED, .status-PREVIEW, .status-BACKED { color: #155724; font-weight: bold; }
        .status-SKIPPED { color: #6c757d; }
        .status-FAILED { color: #721c24; font-weight: bold; }
        .alert { padding: 13px; border-radius: 4px; margin-top: 18px; background: #e8f4fd; border-left: 4px solid #0056b3; font-size: 14px; }
        .error { background: #f8d7da; color: #721c24; border-left: 4px solid #dc3545; }
    </style>
</head>
<body>
<div class="container">
    <h2>SAP BusinessObjects Admin Automation Portal</h2>
    <div class="tabs">
        <a class="tab-btn __TAB1_CLASS__" href="/?tab=logo">1. Bulk Logo Updater</a>
        <a class="tab-btn __TAB2_CLASS__" href="/?tab=backup">2. Folder Backup &amp; Scheduler (.wid)</a>
    </div>

    <form method="POST">
        <input type="hidden" name="active_tab" value="__ACTIVE_TAB__">

        <div class="section-box">
            <div class="section-title">Step 1: SAP BO Connection</div>
            <div class="grid">
                <div>
                    <label>BO Server URL</label>
                    <input type="text" name="bo_server" value="__BO_SERVER__" required>
                </div>
                <div>
                    <label>Authentication Type</label>
                    <select name="auth_type">
                        <option value="secEnterprise" __SEL_ENT__>secEnterprise</option>
                        <option value="secLDAP" __SEL_LDAP__>secLDAP</option>
                        <option value="secWinAD" __SEL_AD__>secWinAD</option>
                    </select>
                </div>
                <div>
                    <label>Username</label>
                    <input type="text" name="username" value="__USERNAME__" required>
                </div>
                <div>
                    <label>Password</label>
                    <input type="password" name="password" value="__PASSWORD__" placeholder="Enter SAP BO password" required>
                </div>
            </div>
        </div>

        <div class="section-box">
            <div class="section-title">Step 2: Search &amp; Select Target Folder</div>
            <div class="search-row">
                <div>
                    <label>Search Folder by Name (Leave blank for top 100 folders)</label>
                    <input type="text" name="folder_search" value="__FOLDER_SEARCH__" placeholder="e.g. Finance or Monthly">
                </div>
                <button type="submit" name="action" value="search_folders" class="btn-secondary">Search Folders</button>
            </div>
            <div class="grid">
                <div>
                    <label>Select Matching Folder (Full Repository Path)</label>
                    <select name="selected_folder_id">
                        __FOLDER_OPTIONS__
                    </select>
                </div>
                <div>
                    <label>Or Enter Folder SI_ID Directly (Overrides Dropdown)</label>
                    <input type="text" name="manual_folder_id" value="__MANUAL_FOLDER_ID__" placeholder="e.g. 56056">
                </div>
            </div>
            <div class="checkbox-group">
                <label><input type="checkbox" name="include_subfolders" __CHK_SUB__> Include Subfolders</label>
            </div>
        </div>

        __TAB_SPECIFIC_CONTENT__
    </form>

    __RESULT_BLOCK__
</div>
</body>
</html>"""


def build_tab_specific_html(active_tab, new_logo, dry_run, backup_root, freq, day_week, day_month, run_time, schedules):
    if active_tab == "logo":
        chk_dry = "checked" if dry_run else ""
        return f"""
        <div class="section-box">
            <div class="section-title">Step 3: Logo Replacement Settings</div>
            <div class="grid">
                <div>
                    <label>New Logo Reference</label>
                    <input type="text" name="new_logo" value="{html.escape(new_logo)}">
                </div>
                <div style="display:flex; align-items:flex-end;">
                    <label style="margin-bottom:8px;"><input type="checkbox" name="dry_run" {chk_dry}> Dry Run Mode (Preview Only - Safe)</label>
                </div>
            </div>
        </div>
        <button type="submit" name="action" value="run_logo">Run Logo Scan / Update</button>
        """
    else:
        sel_d = "selected" if freq == "Daily" else ""
        sel_w = "selected" if freq == "Weekly" else ""
        sel_m = "selected" if freq == "Monthly" else ""

        days_opts = ""
        for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]:
            s = "selected" if day_week == d else ""
            days_opts += f'<option value="{d}" {s}>{d}</option>'

        sched_rows = ""
        for sc in schedules:
            sid = html.escape(str(sc.get("id", "")))
            state_txt = "Active" if sc.get("enabled", True) else "Paused"
            sched_detail = sc.get("frequency", "Daily")
            if sched_detail == "Weekly":
                sched_detail += f" ({sc.get('day_of_week', 'Sunday')})"
            elif sched_detail == "Monthly":
                sched_detail += f" (Day {sc.get('day_of_month', 1)})"
            sched_detail += f" @ {sc.get('run_time', '02:00')}"

            sched_rows += f"""
            <tr>
                <td>{html.escape(str(sc.get('folder_label', sc.get('folder_id'))))}</td>
                <td>{html.escape(sched_detail)}</td>
                <td>{html.escape(state_txt)}</td>
                <td>{html.escape(str(sc.get('last_status', 'Pending first run')))}</td>
                <td>
                    <button type="submit" name="toggle_sched" value="{sid}" class="btn-toggle" formnovalidate>Pause/Resume</button>
                    <button type="submit" name="delete_sched" value="{sid}" class="btn-danger" formnovalidate>Delete</button>
                </td>
            </tr>
            """

        if not sched_rows:
            sched_rows = '<tr><td colspan="5" style="text-align:center; color:#6c757d;">No recurring backup schedules configured yet.</td></tr>'

        return f"""
        <div class="section-box">
            <div class="section-title">Step 3: On-Demand Backup (.wid)</div>
            <div>
                <label>Local Backup Directory Path</label>
                <input type="text" name="backup_root" value="{html.escape(backup_root)}">
            </div>
            <div style="margin-top:14px;">
                <button type="submit" name="action" value="run_backup_now" class="btn-success">Run Backup Now (.wid)</button>
            </div>
        </div>

        <div class="section-box">
            <div class="section-title">Step 4: Schedule Recurring Backup (Daily / Weekly / Monthly)</div>
            <div class="grid-3">
                <div>
                    <label>Frequency</label>
                    <select name="frequency">
                        <option value="Daily" {sel_d}>Daily</option>
                        <option value="Weekly" {sel_w}>Weekly</option>
                        <option value="Monthly" {sel_m}>Monthly</option>
                    </select>
                </div>
                <div>
                    <label>Day of Week (For Weekly)</label>
                    <select name="day_of_week">{days_opts}</select>
                </div>
                <div>
                    <label>Day of Month 1-28 (For Monthly)</label>
                    <input type="number" name="day_of_month" min="1" max="28" value="{html.escape(str(day_month))}">
                </div>
            </div>
            <div class="grid" style="margin-top:12px;">
                <div>
                    <label>Run Time (24-Hour Format)</label>
                    <input type="time" name="run_time" value="{html.escape(run_time)}">
                </div>
                <div style="display:flex; align-items:flex-end;">
                    <button type="submit" name="action" value="add_schedule">Save Recurring Schedule</button>
                </div>
            </div>

            <table>
                <thead>
                    <tr>
                        <th>Target Folder</th>
                        <th>Schedule</th>
                        <th>State</th>
                        <th>Last Run Status</th>
                        <th>Actions</th>
                    </tr>
                </thead>
                <tbody>{sched_rows}</tbody>
            </table>
        </div>
        """


def build_folder_options(folders, selected_id):
    if not folders:
        return '<option value="">-- Click "Search Folders" above or enter Folder SI_ID on the right --</option>'
    opts = ""
    for f in folders:
        fid = str(f["id"])
        sel = "selected" if fid == str(selected_id) else ""
        label = f"{f['path']} (ID: {fid})"
        opts += f'<option value="{html.escape(fid)}" {sel}>{html.escape(label)}</option>'
    return opts


def render_page(
    active_tab="logo",
    bo_server="https://reportsdev.tripstax.com",
    username="Administrator",
    password="",
    auth_type="secEnterprise",
    folder_search="",
    selected_folder_id="",
    manual_folder_id="",
    include_subfolders=True,
    new_logo="boimg://new_logo.png",
    dry_run=True,
    backup_root=BACKUP_ROOT,
    freq="Daily",
    day_week="Sunday",
    day_month="1",
    run_time="02:00",
    result_block=""
):
    schedules = load_schedules()
    tab_html = build_tab_specific_html(
        active_tab, new_logo, dry_run, backup_root, freq, day_week, day_month, run_time, schedules
    )
    page = HTML_TEMPLATE
    replacements = {
        "__TAB1_CLASS__": "active" if active_tab == "logo" else "",
        "__TAB2_CLASS__": "active" if active_tab == "backup" else "",
        "__ACTIVE_TAB__": active_tab,
        "__BO_SERVER__": html.escape(bo_server),
        "__USERNAME__": html.escape(username),
        "__PASSWORD__": html.escape(password),
        "__SEL_ENT__": "selected" if auth_type == "secEnterprise" else "",
        "__SEL_LDAP__": "selected" if auth_type == "secLDAP" else "",
        "__SEL_AD__": "selected" if auth_type == "secWinAD" else "",
        "__FOLDER_SEARCH__": html.escape(folder_search),
        "__FOLDER_OPTIONS__": build_folder_options(CACHED_FOLDERS, selected_folder_id),
        "__MANUAL_FOLDER_ID__": html.escape(manual_folder_id),
        "__CHK_SUB__": "checked" if include_subfolders else "",
        "__TAB_SPECIFIC_CONTENT__": tab_html,
        "__RESULT_BLOCK__": result_block,
    }
    for k, v in replacements.items():
        page = page.replace(k, v)
    return page


class BOAdminHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/download.csv":
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{LATEST_CSV_NAME}"')
            self.end_headers()
            self.wfile.write(LATEST_CSV.encode("utf-8"))
            return

        qs = urllib.parse.parse_qs(parsed.query)
        active_tab = qs.get("tab", ["logo"])[0]
        if active_tab not in ("logo", "backup"):
            active_tab = "logo"

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render_page(active_tab=active_tab).encode("utf-8"))

    def do_POST(self):
        global LATEST_CSV, LATEST_CSV_NAME, CACHED_FOLDERS
        length = int(self.headers.get("Content-Length", 0))
        post_data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        active_tab = post_data.get("active_tab", ["logo"])[0]
        action = post_data.get("action", [""])[0]
        toggle_sched = post_data.get("toggle_sched", [""])[0]
        delete_sched = post_data.get("delete_sched", [""])[0]

        bo_server = post_data.get("bo_server", ["https://reportsdev.tripstax.com"])[0].strip().rstrip("/")
        username = post_data.get("username", [""])[0].strip()
        password = post_data.get("password", [""])[0]
        auth_type = post_data.get("auth_type", ["secEnterprise"])[0]
        folder_search = post_data.get("folder_search", [""])[0].strip()
        selected_folder_id = post_data.get("selected_folder_id", [""])[0].strip()
        manual_folder_id = post_data.get("manual_folder_id", [""])[0].strip()
        include_subfolders = "include_subfolders" in post_data

        new_logo = post_data.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        dry_run = "dry_run" in post_data
        backup_root = post_data.get("backup_root", [BACKUP_ROOT])[0].strip() or BACKUP_ROOT
        freq = post_data.get("frequency", ["Daily"])[0]
        day_week = post_data.get("day_of_week", ["Sunday"])[0]
        day_month = post_data.get("day_of_month", ["1"])[0]
        run_time = post_data.get("run_time", ["02:00"])[0]

        target_folder_id = manual_folder_id if manual_folder_id else selected_folder_id
        result_block = ""

        # Handle schedule pause/resume or delete without requiring BO login
        if toggle_sched:
            with SCHEDULE_LOCK:
                schedules = load_schedules()
                for sc in schedules:
                    if str(sc.get("id")) == toggle_sched:
                        sc["enabled"] = not sc.get("enabled", True)
                save_schedules(schedules)
            result_block = '<div class="alert">Schedule status updated.</div>'
        elif delete_sched:
            with SCHEDULE_LOCK:
                schedules = [sc for sc in load_schedules() if str(sc.get("id")) != delete_sched]
                save_schedules(schedules)
            result_block = '<div class="alert">Schedule deleted.</div>'
        elif action == "search_folders":
            base_url = f"{bo_server}/biprws"
            headers = {"Accept": "application/json", "Content-Type": "application/json"}
            token = None
            try:
                logon_res = requests.post(
                    f"{base_url}/logon/long",
                    headers=headers,
                    json={"userName": username, "password": password, "auth": auth_type}
                )
                logon_res.raise_for_status()
                token = logon_res.headers.get("X-SAP-LogonToken")
                headers["X-SAP-LogonToken"] = token

                CACHED_FOLDERS = search_folders_with_paths(base_url, headers, folder_search)
                if CACHED_FOLDERS:
                    selected_folder_id = str(CACHED_FOLDERS[0]["id"])
                    result_block = f'<div class="alert">Found <strong>{len(CACHED_FOLDERS)}</strong> matching folder(s). Select one from the dropdown above.</div>'
                else:
                    result_block = '<div class="alert error">No folders matched your search keyword.</div>'
            except Exception as e:
                result_block = f'<div class="alert error"><strong>Folder Search Error:</strong> {html.escape(str(e))}</div>'
            finally:
                if token:
                    requests.post(f"{base_url}/logoff", headers=headers)

        elif action == "run_logo":
            if not target_folder_id:
                result_block = '<div class="alert error">Please search/select a folder or enter a Folder SI_ID first.</div>'
            else:
                base_url = f"{bo_server}/biprws"
                headers = {"Accept": "application/json", "Content-Type": "application/json"}
                token = None
                rows_html = ""
                csv_rows = [["Report ID", "Report Name", "Status", "Details"]]
                try:
                    logon_res = requests.post(
                        f"{base_url}/logon/long",
                        headers=headers,
                        json={"userName": username, "password": password, "auth": auth_type}
                    )
                    logon_res.raise_for_status()
                    token = logon_res.headers.get("X-SAP-LogonToken")
                    headers["X-SAP-LogonToken"] = token

                    reports_list = get_webi_reports(base_url, headers, target_folder_id, include_subfolders)
                    for entry in reports_list:
                        doc_id = entry.get("SI_ID")
                        doc_name = entry.get("SI_NAME")
                        status, details = process_single_report_logo(base_url, headers, doc_id, new_logo, dry_run)
                        css_cls = status.split()[0]
                        rows_html += (
                            f"<tr><td>{html.escape(str(doc_id))}</td>"
                            f"<td>{html.escape(str(doc_name))}</td>"
                            f"<td class='status-{css_cls}'>{html.escape(status)}</td>"
                            f"<td>{html.escape(details)}</td></tr>"
                        )
                        csv_rows.append([doc_id, doc_name, status, details])

                    buf = io.StringIO()
                    csv.writer(buf).writerows(csv_rows)
                    LATEST_CSV = buf.getvalue()
                    LATEST_CSV_NAME = f"bo_logo_update_folder_{target_folder_id}.csv"

                    mode_lbl = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    result_block = f"""
                    <div class="alert"><strong>{mode_lbl} Complete:</strong> Scanned {len(reports_list)} WebI report(s) in Folder ID {html.escape(target_folder_id)}.</div>
                    <a class="btn-csv" href="/download.csv">Download Audit Log (CSV)</a>
                    <table>
                        <thead><tr><th>Report ID</th><th>Report Name</th><th>Status</th><th>Details</th></tr></thead>
                        <tbody>{rows_html}</tbody>
                    </table>
                    """
                except Exception as e:
                    result_block = f'<div class="alert error"><strong>Error:</strong> {html.escape(str(e))}</div>'
                finally:
                    if token:
                        requests.post(f"{base_url}/logoff", headers=headers)

        elif action == "run_backup_now":
            if not target_folder_id:
                result_block = '<div class="alert error">Please search/select a folder or enter a Folder SI_ID first.</div>'
            else:
                ok, target_dir, results, err = execute_folder_backup(
                    bo_server, username, password, auth_type, target_folder_id, include_subfolders, backup_root, "Manual"
                )
                if ok:
                    rows_html = ""
                    csv_rows = [["Report ID", "Report Name", "Status", "Details"]]
                    backed_count = 0
                    for r in results:
                        if r["status"] == "BACKED UP":
                            backed_count += 1
                        css_cls = r["status"].split()[0]
                        rows_html += (
                            f"<tr><td>{html.escape(str(r['id']))}</td>"
                            f"<td>{html.escape(str(r['name']))}</td>"
                            f"<td class='status-{css_cls}'>{html.escape(r['status'])}</td>"
                            f"<td>{html.escape(r['details'])}</td></tr>"
                        )
                        csv_rows.append([r["id"], r["name"], r["status"], r["details"]])

                    buf = io.StringIO()
                    csv.writer(buf).writerows(csv_rows)
                    LATEST_CSV = buf.getvalue()
                    LATEST_CSV_NAME = f"bo_backup_manifest_{target_folder_id}.csv"

                    result_block = f"""
                    <div class="alert">
                        <strong>Backup Complete:</strong> Exported <strong>{backed_count} of {len(results)}</strong> WebI report(s) as <code>.wid</code>.<br>
                        <strong>Saved Location:</strong> <code>{html.escape(target_dir)}</code>
                    </div>
                    <a class="btn-csv" href="/download.csv">Download Backup Manifest (CSV)</a>
                    <table>
                        <thead><tr><th>Report ID</th><th>Report Name</th><th>Status</th><th>Details</th></tr></thead>
                        <tbody>{rows_html}</tbody>
                    </table>
                    """
                else:
                    result_block = f'<div class="alert error"><strong>Backup Error:</strong> {html.escape(err)}</div>'

        elif action == "add_schedule":
            if not target_folder_id:
                result_block = '<div class="alert error">Please search/select a folder or enter a Folder SI_ID before saving a schedule.</div>'
            else:
                folder_label = f"Folder ID {target_folder_id}"
                for f in CACHED_FOLDERS:
                    if str(f["id"]) == str(target_folder_id):
                        folder_label = f"{f['path']} (ID: {target_folder_id})"
                        break

                new_sched = {
                    "id": str(int(time.time() * 1000)),
                    "bo_server": bo_server,
                    "username": username,
                    "password": password,
                    "auth_type": auth_type,
                    "folder_id": target_folder_id,
                    "folder_label": folder_label,
                    "include_subfolders": include_subfolders,
                    "backup_root": backup_root,
                    "frequency": freq,
                    "day_of_week": day_week,
                    "day_of_month": day_month,
                    "run_time": run_time,
                    "enabled": True,
                    "last_run_date": "",
                    "last_status": "Scheduled"
                }
                with SCHEDULE_LOCK:
                    schedules = load_schedules()
                    schedules.append(new_sched)
                    save_schedules(schedules)
                result_block = f'<div class="alert"><strong>Schedule Saved:</strong> {html.escape(freq)} backup at {html.escape(run_time)} for <strong>{html.escape(folder_label)}</strong>.</div>'

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        html_out = render_page(
            active_tab=active_tab,
            bo_server=bo_server,
            username=username,
            password=password,
            auth_type=auth_type,
            folder_search=folder_search,
            selected_folder_id=selected_folder_id,
            manual_folder_id=manual_folder_id,
            include_subfolders=include_subfolders,
            new_logo=new_logo,
            dry_run=dry_run,
            backup_root=backup_root,
            freq=freq,
            day_week=day_week,
            day_month=day_month,
            run_time=run_time,
            result_block=result_block
        )
        self.wfile.write(html_out.encode("utf-8"))


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    os.makedirs(BACKUP_ROOT, exist_ok=True)
    t = threading.Thread(target=scheduler_loop, daemon=True)
    t.start()

    local_ip = get_local_ip()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), BOAdminHandler)
    print("==========================================================")
    print(f"SAP BO Web UI running locally : http://localhost:{PORT}")
    print(f"Share with teammates on LAN   : http://{local_ip}:{PORT}")
    print(f"Default Backup Folder         : {BACKUP_ROOT}")
    print("==========================================================")
    server.serve_forever()
