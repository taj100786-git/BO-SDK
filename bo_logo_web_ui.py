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
DEFAULT_BACKUP_DIR = r"C:\Development\BO SDK\Backup"
SCHEDULES_FILE = r"C:\Development\BO SDK\backup_schedules.json"
SCHEDULER_HEARTBEAT = "Starting..."
SCHEDULER_LOCK = threading.Lock()


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def sanitize_name(name):
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if c in invalid else c for c in str(name))
    return cleaned.strip() or "Unnamed"


# --- SAP BO REST API HELPERS ---
def bo_login(base_url, username, password, auth_type):
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    res = requests.post(
        f"{base_url}/logon/long",
        headers=headers,
        json={"userName": username, "password": password, "auth": auth_type},
        timeout=30
    )
    res.raise_for_status()
    headers["X-SAP-LogonToken"] = res.headers.get("X-SAP-LogonToken")
    return headers


def bo_logoff(base_url, headers):
    try:
        requests.post(f"{base_url}/logoff", headers=headers, timeout=15)
    except Exception:
        pass


def cms_query_all(base_url, headers, query):
    res = requests.post(
        f"{base_url}/v1/cmsquery",
        headers=headers,
        json={"query": query},
        timeout=30
    )
    res.raise_for_status()
    return res.json().get("entries", [])


def resolve_folder_path(base_url, headers, folder_id, cache):
    parts = []
    curr_id = str(folder_id)
    visited = set()
    while curr_id and curr_id != "0" and curr_id not in visited:
        visited.add(curr_id)
        if curr_id in cache:
            name, parent_id = cache[curr_id]
        else:
            entries = cms_query_all(
                base_url, headers,
                f"SELECT SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_ID = {curr_id}"
            )
            if not entries:
                break
            name = entries[0].get("SI_NAME", f"Folder_{curr_id}")
            parent_id = str(entries[0].get("SI_PARENTID", "0"))
            cache[curr_id] = (name, parent_id)
        if curr_id == "23":
            parts.append("Public Folders")
            break
        parts.append(name)
        curr_id = parent_id
    return " / ".join(reversed(parts)) if parts else f"Folder ({folder_id})"


def search_folders_with_paths(base_url, headers, keyword):
    safe_kw = keyword.replace("'", "''")
    query = (
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Folder' AND SI_NAME LIKE '%{safe_kw}%' ORDER BY SI_NAME ASC"
    )
    entries = cms_query_all(base_url, headers, query)
    cache = {}
    for e in entries:
        cache[str(e.get("SI_ID"))] = (e.get("SI_NAME", ""), str(e.get("SI_PARENTID", "0")))
    results = []
    for e in entries:
        fid = str(e.get("SI_ID"))
        full_path = resolve_folder_path(base_url, headers, fid, cache)
        results.append({"id": fid, "path": full_path})
    results.sort(key=lambda x: x["path"].lower())
    return results


def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    query = (
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )
    return cms_query_all(base_url, headers, query)


# --- MODULE 1: BULK LOGO UPDATER ---
def process_single_logo_report(base_url, headers, doc_id, new_logo, dry_run):
    matches_found = 0
    try:
        res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports", headers=headers, timeout=30)
        res.raise_for_status()
        reports = res.json().get("reports", {}).get("report", [])
        if isinstance(reports, dict):
            reports = [reports]

        for r in reports:
            rep_id = r.get("id")
            el_res = requests.get(
                f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements",
                headers=headers, timeout=30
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
                current_src = img.get("@src", "")
                display_mode = img.get("@display", "")

                if current_src.lower().startswith("bores://") and display_mode.lower() == "stretch":
                    matches_found += 1
                    if not dry_run:
                        detail["style"]["background"]["image"]["@src"] = new_logo
                        requests.put(el_url, headers=headers, json={"element": detail}, timeout=30).raise_for_status()

        if matches_found > 0:
            if dry_run:
                return "PREVIEW", f"Found {matches_found} logo(s) matching bores:// + Stretch"
            requests.put(f"{base_url}/raylight/v1/documents/{doc_id}", headers=headers, data="", timeout=30).raise_for_status()
            return "SUCCESS", f"Updated {matches_found} logo(s) to {new_logo}"
        return "SKIPPED", "No matching bores:// + Stretch logo found"

    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else "ERR"
        body = e.response.text[:180] if e.response is not None else str(e)
        return "FAILED", f"HTTP {code}: {body}"
    except Exception as e:
        return "FAILED", str(e)
    finally:
        try:
            requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
        except Exception:
            pass


# --- MODULE 2: FOLDER BACKUP (.WID) & SCHEDULER ---
def run_folder_backup(bo_server, username, password, auth_type, folder_id, include_subfolders, backup_root, trigger_label="Manual"):
    base_url = f"{bo_server.rstrip('/')}/biprws"
    headers = bo_login(base_url, username, password, auth_type)
    rows = []
    saved_dir = ""
    try:
        folder_entries = cms_query_all(
            base_url, headers,
            f"SELECT SI_ID, SI_NAME FROM CI_INFOOBJECTS WHERE SI_ID = {folder_id}"
        )
        folder_name = sanitize_name(folder_entries[0].get("SI_NAME", "Folder")) if folder_entries else "Folder"
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        saved_dir = os.path.join(backup_root, f"{folder_name}_{folder_id}", f"{timestamp}_{trigger_label}")
        os.makedirs(saved_dir, exist_ok=True)

        reports = get_webi_reports(base_url, headers, folder_id, include_subfolders)
        for rep in reports:
            doc_id = rep.get("SI_ID")
            doc_name = rep.get("SI_NAME", f"Report_{doc_id}")
            safe_file = f"{sanitize_name(doc_name)}_{doc_id}.wid"
            target_path = os.path.join(saved_dir, safe_file)

            dl_headers = {
                "X-SAP-LogonToken": headers["X-SAP-LogonToken"],
                "Accept": "application/octet-stream"
            }
            try:
                r = requests.get(f"{base_url}/infostore/folder/{doc_id}/file", headers=dl_headers, timeout=60)
                if r.status_code != 200:
                    r = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}", headers=dl_headers, timeout=60)
                r.raise_for_status()
                with open(target_path, "wb") as f:
                    f.write(r.content)
                size_kb = round(len(r.content) / 1024, 1)
                rows.append((doc_id, doc_name, "SUCCESS", f"Saved {safe_file} ({size_kb} KB)"))
            except requests.exceptions.HTTPError as e:
                code = e.response.status_code if e.response is not None else "ERR"
                body = e.response.text[:160] if e.response is not None else str(e)
                rows.append((doc_id, doc_name, "FAILED", f"HTTP {code}: {body}"))
            except Exception as e:
                rows.append((doc_id, doc_name, "FAILED", str(e)))
            finally:
                try:
                    requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers, timeout=15)
                except Exception:
                    pass
    finally:
        bo_logoff(base_url, headers)
    return saved_dir, rows


def load_schedules():
    if not os.path.exists(SCHEDULES_FILE):
        return []
    try:
        with open(SCHEDULES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def save_schedules(items):
    os.makedirs(os.path.dirname(SCHEDULES_FILE), exist_ok=True)
    with open(SCHEDULES_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)


def execute_schedule_item(sched):
    try:
        saved_dir, rows = run_folder_backup(
            sched["bo_server"], sched["username"], sched["password"], sched["auth_type"],
            sched["folder_id"], sched.get("include_subfolders", True),
            sched.get("backup_root", DEFAULT_BACKUP_DIR),
            trigger_label=sched.get("frequency", "Scheduled")
        )
        ok = sum(1 for r in rows if r[2] == "SUCCESS")
        sched["last_status"] = f"OK ({ok}/{len(rows)} files)"
    except Exception as e:
        sched["last_status"] = f"ERROR: {str(e)[:80]}"
    sched["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def scheduler_worker():
    global SCHEDULER_HEARTBEAT
    while True:
        now = datetime.datetime.now()
        SCHEDULER_HEARTBEAT = now.strftime("%Y-%m-%d %H:%M:%S")
        with SCHEDULER_LOCK:
            schedules = load_schedules()
            changed = False
            for s in schedules:
                if not s.get("enabled", True):
                    continue
                freq = s.get("frequency", "Daily")
                hh, mm = map(int, s.get("run_time", "02:00").split(":"))
                target_today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                last_run_str = s.get("last_run", "")
                last_run_dt = None
                if last_run_str:
                    try:
                        last_run_dt = datetime.datetime.strptime(last_run_str, "%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass

                due = False
                if now >= target_today:
                    if freq == "Daily":
                        if not last_run_dt or last_run_dt.date() < now.date():
                            due = True
                    elif freq == "Weekly":
                        target_dow = int(s.get("day_of_week", 0))
                        if now.weekday() == target_dow and (not last_run_dt or last_run_dt.date() < now.date()):
                            due = True
                    elif freq == "Monthly":
                        target_dom = int(s.get("day_of_month", 1))
                        if now.day == target_dom and (not last_run_dt or last_run_dt.date() < now.date()):
                            due = True

                if due:
                    print(f"[SCHEDULER] Running {freq} backup for Folder {s.get('folder_id')}...")
                    execute_schedule_item(s)
                    changed = True
            if changed:
                save_schedules(schedules)
        time.sleep(15)


# --- MODULE 3: USER / GROUP PERMISSION AUDITING ---
def search_principals(base_url, headers, keyword):
    safe_kw = keyword.replace("'", "''")
    query = (
        f"SELECT TOP 100 SI_ID, SI_NAME, SI_KIND, SI_USERFULLNAME FROM CI_SYSTEMOBJECTS "
        f"WHERE SI_KIND IN ('User', 'UserGroup') AND SI_NAME LIKE '%{safe_kw}%' ORDER BY SI_NAME ASC"
    )
    entries = cms_query_all(base_url, headers, query)
    results = []
    for e in entries:
        kind = e.get("SI_KIND", "User")
        full = e.get("SI_USERFULLNAME", "")
        label = f"[{kind}] {e.get('SI_NAME')} (ID: {e.get('SI_ID')})"
        if full:
            label += f" - {full}"
        results.append({"id": str(e.get("SI_ID")), "name": e.get("SI_NAME"), "kind": kind, "label": label})
    return results


def get_effective_principals(base_url, headers, principal_id):
    """Returns dict of {principal_id: principal_name} including parent UserGroups recursively."""
    principals = {}
    queue = [str(principal_id)]
    visited = set()

    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)
        entries = cms_query_all(
            base_url, headers,
            f"SELECT SI_ID, SI_NAME, SI_KIND, SI_USERGROUPS, SI_GROUP_MEMBERS FROM CI_SYSTEMOBJECTS WHERE SI_ID = {curr}"
        )
        if not entries:
            continue
        item = entries[0]
        kind = item.get("SI_KIND", "")
        principals[curr] = f"{item.get('SI_NAME', curr)} ({kind})"

        ug = item.get("SI_USERGROUPS", {})
        if isinstance(ug, dict):
            for k, v in ug.items():
                if k.isdigit():
                    gid = str(v)
                    if gid not in visited:
                        queue.append(gid)
    return principals


def extract_rights_from_object(obj_json, effective_principals, include_inherited):
    matches = []

    def walk(node):
        if isinstance(node, dict):
            pid = str(node.get("id", node.get("principalId", node.get("SI_ID", ""))))
            if pid in effective_principals:
                role = (
                    node.get("role", {})
                    if isinstance(node.get("role"), str)
                    else node.get("role", {}).get("name", "")
                )
                if not role:
                    levels = node.get("levels", node.get("accessLevels", []))
                    if isinstance(levels, list) and levels:
                        role = ", ".join(
                            x.get("name", str(x)) if isinstance(x, dict) else str(x) for x in levels
                        )
                if not role:
                    role = node.get("right", node.get("access", "Assigned Access"))
                inherited = bool(node.get("inherited", node.get("isInherited", False)))
                if include_inherited or not inherited:
                    matches.append((effective_principals[pid], role, "Inherited" if inherited else "Explicit"))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(obj_json)
    # Deduplicate preserving order
    seen = set()
    unique = []
    for m in matches:
        if m not in seen:
            seen.add(m)
            unique.append(m)
    return unique


def run_principal_folder_audit(base_url, headers, principal_id, root_folder_id, include_inherited):
    effective_principals = get_effective_principals(base_url, headers, principal_id)
    if root_folder_id and str(root_folder_id).isdigit() and str(root_folder_id) != "0":
        folder_query = (
            f"SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
            f"WHERE SI_KIND = 'Folder' AND (SI_ID = {root_folder_id} OR SI_ANCESTOR = {root_folder_id})"
        )
    else:
        folder_query = "SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_KIND = 'Folder'"

    folders = cms_query_all(base_url, headers, folder_query)
    path_cache = {str(f.get("SI_ID")): (f.get("SI_NAME", ""), str(f.get("SI_PARENTID", "0"))) for f in folders}
    audit_rows = []

    for f in folders:
        fid = str(f.get("SI_ID"))
        full_path = resolve_folder_path(base_url, headers, fid, path_cache)
        rights_found = []

        for endpoint in (f"{base_url}/infostore/{fid}/rights", f"{base_url}/infostore/{fid}"):
            try:
                r = requests.get(endpoint, headers=headers, timeout=20)
                if r.status_code == 200:
                    rights_found = extract_rights_from_object(r.json(), effective_principals, include_inherited)
                    if rights_found:
                        break
            except Exception:
                pass

        for granted_via, access_level, scope in rights_found:
            audit_rows.append((fid, full_path, granted_via, access_level, scope))

    audit_rows.sort(key=lambda x: x[1].lower())
    return effective_principals, len(folders), audit_rows


# --- HTML PORTAL UI ---
LATEST_CSV = ""
LATEST_CSV_NAME = "bo_admin_audit.csv"


def render_page(state):
    tab = state.get("tab", "logo")
    bo_server = html.escape(state.get("bo_server", "https://reportsdev.tripstax.com"))
    username = html.escape(state.get("username", "Administrator"))
    password = html.escape(state.get("password", ""))
    auth_type = state.get("auth_type", "secEnterprise")

    folder_kw = html.escape(state.get("folder_kw", ""))
    folders = state.get("folders", [])
    sel_folder = str(state.get("folder_id", ""))
    include_sub = "checked" if state.get("include_subfolders", True) else ""

    new_logo = html.escape(state.get("new_logo", "boimg://new_logo.png"))
    dry_run = "checked" if state.get("dry_run", True) else ""
    backup_root = html.escape(state.get("backup_root", DEFAULT_BACKUP_DIR))

    principal_kw = html.escape(state.get("principal_kw", ""))
    principals = state.get("principals", [])
    sel_principal = str(state.get("principal_id", ""))
    audit_root_id = html.escape(str(state.get("audit_root_id", "")))
    include_inherited = "checked" if state.get("include_inherited", True) else ""

    alert_html = state.get("alert_html", "")
    results_html = state.get("results_html", "")

    folder_opts = '<option value="">-- Search folders above or enter ID below --</option>'
    for f in folders:
        sel = "selected" if str(f["id"]) == sel_folder else ""
        folder_opts += f'<option value="{html.escape(str(f["id"]))}" {sel}>{html.escape(f["path"])} (ID: {html.escape(str(f["id"]))})</option>'

    principal_opts = '<option value="">-- Search User or User Group above --</option>'
    for p in principals:
        sel = "selected" if str(p["id"]) == sel_principal else ""
        principal_opts += f'<option value="{html.escape(str(p["id"]))}" {sel}>{html.escape(p["label"])}</option>'

    # Build schedules table for Tab 2
    schedules = load_schedules()
    sched_rows = ""
    days_map = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    for s in schedules:
        sid = html.escape(s["id"])
        freq = s.get("frequency", "Daily")
        timing = f"{freq} at {s.get('run_time', '02:00')}"
        if freq == "Weekly":
            timing += f" ({days_map[int(s.get('day_of_week', 0))]})"
        elif freq == "Monthly":
            timing += f" (Day {s.get('day_of_month', 1)})"
        status_badge = '<span class="pill pill-success">Active</span>' if s.get("enabled", True) else '<span class="pill pill-skip">Paused</span>'
        sched_rows += f"""
        <tr>
            <td><strong>{html.escape(s.get('folder_label', str(s.get('folder_id'))))}</strong></td>
            <td>{html.escape(timing)}</td>
            <td>{status_badge}</td>
            <td>{html.escape(s.get('last_run', 'Never'))}<br><small>{html.escape(s.get('last_status', ''))}</small></td>
            <td style="white-space:nowrap;">
                <button type="submit" name="action" value="run_sched_{sid}" class="btn-sm btn-primary">Run Now</button>
                <button type="submit" name="action" value="toggle_sched_{sid}" class="btn-sm btn-secondary">{'Pause' if s.get('enabled', True) else 'Resume'}</button>
                <button type="submit" name="action" value="del_sched_{sid}" class="btn-sm btn-danger">Delete</button>
            </td>
        </tr>"""
    if not sched_rows:
        sched_rows = '<tr><td colspan="5" style="text-align:center;color:#64748b;">No recurring backup schedules configured yet.</td></tr>'

    # Module-specific content
    if tab == "logo":
        module_title = "Module 1: Bulk Logo Updater"
        module_desc = "Replace embedded Webi logos matching <code>bores://%</code> + <code>Stretch</code> across an entire folder."
        module_body = f"""
        <div class="card">
            <h3>Step 2: Select Target Folder</h3>
            <div class="grid-2">
                <div>
                    <label>Search Folder by Name</label>
                    <div class="inline-row">
                        <input type="text" name="folder_kw" value="{folder_kw}" placeholder="e.g. Finance or Original Reports">
                        <button type="submit" name="action" value="search_folders" class="btn-secondary">Search</button>
                    </div>
                </div>
                <div>
                    <label>Or Enter Folder SI_ID Directly</label>
                    <input type="text" name="folder_id_manual" value="{html.escape(sel_folder)}" placeholder="e.g. 56056">
                </div>
            </div>
            <div style="margin-top:12px;">
                <label>Matched Repository Folders (Full Path)</label>
                <select name="folder_id_select">{folder_opts}</select>
            </div>
            <div class="check-row">
                <label><input type="checkbox" name="include_subfolders" {include_sub}> Include Subfolders</label>
            </div>
        </div>

        <div class="card">
            <h3>Step 3: Logo Replacement Settings</h3>
            <div class="grid-2">
                <div>
                    <label>New Server Image Reference (<code>boimg://</code>)</label>
                    <input type="text" name="new_logo" value="{new_logo}">
                </div>
                <div style="display:flex;align-items:flex-end;">
                    <label class="safe-box"><input type="checkbox" name="dry_run" {dry_run}> Dry Run Mode (Preview Only — No Changes Saved)</label>
                </div>
            </div>
            <div style="margin-top:18px;">
                <button type="submit" name="action" value="run_logo" class="btn-primary">Run Logo Scan / Update</button>
            </div>
        </div>
        """
    elif tab == "backup":
        module_title = "Module 2: Folder Backup & Recurring Scheduler (.wid)"
        module_desc = "Export raw Web Intelligence <code>.wid</code> files via REST API and schedule Daily, Weekly, or Monthly backups."
        module_body = f"""
        <div class="card">
            <h3>Step 2: Select Folder & Backup Destination</h3>
            <div class="grid-2">
                <div>
                    <label>Search Folder by Name</label>
                    <div class="inline-row">
                        <input type="text" name="folder_kw" value="{folder_kw}" placeholder="e.g. Monthly Reports">
                        <button type="submit" name="action" value="search_folders" class="btn-secondary">Search</button>
                    </div>
                </div>
                <div>
                    <label>Or Enter Folder SI_ID Directly</label>
                    <input type="text" name="folder_id_manual" value="{html.escape(sel_folder)}" placeholder="e.g. 56056">
                </div>
            </div>
            <div style="margin-top:12px;">
                <label>Matched Repository Folders (Full Path)</label>
                <select name="folder_id_select">{folder_opts}</select>
            </div>
            <div class="grid-2" style="margin-top:12px;">
                <div>
                    <label>Local Backup Directory</label>
                    <input type="text" name="backup_root" value="{backup_root}">
                </div>
                <div style="display:flex;align-items:flex-end;">
                    <label><input type="checkbox" name="include_subfolders" {include_sub}> Include Subfolders</label>
                </div>
            </div>
            <div style="margin-top:18px;">
                <button type="submit" name="action" value="run_backup_now" class="btn-primary">Run Backup Now (.wid)</button>
            </div>
        </div>

        <div class="card">
            <h3>Step 3: Configure Recurring Backup Schedule</h3>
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
                    <label>Day of Week (Weekly)</label>
                    <select name="day_of_week">
                        <option value="0">Monday</option>
                        <option value="1">Tuesday</option>
                        <option value="2">Wednesday</option>
                        <option value="3">Thursday</option>
                        <option value="4">Friday</option>
                        <option value="5">Saturday</option>
                        <option value="6">Sunday</option>
                    </select>
                </div>
                <div>
                    <label>Day of Month (Monthly)</label>
                    <input type="number" name="day_of_month" min="1" max="28" value="1">
                </div>
            </div>
            <div style="margin-top:14px;">
                <button type="submit" name="action" value="add_schedule" class="btn-success">Save Recurring Schedule</button>
            </div>

            <h4 style="margin-top:22px;margin-bottom:8px;">Saved Backup Schedules</h4>
            <table>
                <thead><tr><th>Target Folder</th><th>Schedule</th><th>Status</th><th>Last Run</th><th>Actions</th></tr></thead>
                <tbody>{sched_rows}</tbody>
            </table>
        </div>
        """
    else:
        module_title = "Module 3: User / Group Permission Audit"
        module_desc = "Audit all repository folders accessible by a specific User or User Group (including nested group memberships)."
        module_body = f"""
        <div class="card">
            <h3>Step 2: Search & Select User or User Group</h3>
            <div class="grid-2">
                <div>
                    <label>Search User or User Group Name</label>
                    <div class="inline-row">
                        <input type="text" name="principal_kw" value="{principal_kw}" placeholder="e.g. Finance_Analysts or jsmith">
                        <button type="submit" name="action" value="search_principals" class="btn-secondary">Search User / Group</button>
                    </div>
                </div>
                <div>
                    <label>Or Enter User / Group SI_ID Directly</label>
                    <input type="text" name="principal_id_manual" value="{html.escape(sel_principal)}" placeholder="e.g. 1234">
                </div>
            </div>
            <div style="margin-top:12px;">
                <label>Matched Users & User Groups</label>
                <select name="principal_id_select">{principal_opts}</select>
            </div>
            <div class="grid-2" style="margin-top:12px;">
                <div>
                    <label>Optional: Limit Scan to Root Folder SI_ID (Blank = All Folders)</label>
                    <input type="text" name="audit_root_id" value="{audit_root_id}" placeholder="e.g. 23 for Public Folders">
                </div>
                <div style="display:flex;align-items:flex-end;">
                    <label><input type="checkbox" name="include_inherited" {include_inherited}> Include Inherited Folder Permissions</label>
                </div>
            </div>
            <div style="margin-top:18px;">
                <button type="submit" name="action" value="run_audit" class="btn-primary">Run Permission Audit</button>
            </div>
        </div>
        """

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    network_url = f"http://{get_local_ip()}:{PORT}"

    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>SAP BO Admin Automation Portal</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{ margin: 0; font-family: 'Segoe UI', Arial, sans-serif; background: #f1f5f9; color: #1e293b; display: flex; min-height: 100vh; }}
        .sidebar {{ width: 270px; background: #0f172a; color: #f8fafc; padding: 24px 18px; display: flex; flex-direction: column; justify-content: space-between; }}
        .brand {{ font-size: 18px; font-weight: 700; color: #38bdf8; margin-bottom: 6px; }}
        .subbrand {{ font-size: 12px; color: #94a3b8; margin-bottom: 24px; }}
        .nav-link {{ display: block; padding: 12px 14px; margin-bottom: 8px; border-radius: 6px; color: #cbd5e1; text-decoration: none; font-weight: 600; font-size: 14px; }}
        .nav-link:hover {{ background: #1e293b; color: #fff; }}
        .nav-active {{ background: #0284c7; color: #fff; }}
        .sys-box {{ background: #1e293b; padding: 12px; border-radius: 6px; font-size: 12px; color: #94a3b8; line-height: 1.6; }}
        .main {{ flex: 1; padding: 28px 36px; max-width: 1180px; }}
        .header {{ margin-bottom: 20px; }}
        .header h1 {{ margin: 0 0 6px 0; font-size: 24px; color: #0f172a; }}
        .header p {{ margin: 0; color: #475569; font-size: 14px; }}
        .card {{ background: #fff; border-radius: 8px; padding: 20px 24px; margin-bottom: 20px; box-shadow: 0 1px 4px rgba(0,0,0,0.06); border: 1px solid #e2e8f0; }}
        .card h3 {{ margin: 0 0 14px 0; font-size: 16px; color: #0284c7; border-bottom: 1px solid #f1f5f9; padding-bottom: 8px; }}
        .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
        .grid-4 {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }}
        .inline-row {{ display: flex; gap: 8px; }}
        label {{ display: block; font-size: 13px; font-weight: 600; margin-bottom: 5px; color: #334155; }}
        input[type=text], input[type=password], input[type=number], input[type=time], select {{ width: 100%; padding: 9px 11px; border: 1px solid #cbd5e1; border-radius: 5px; font-size: 14px; }}
        .check-row {{ margin-top: 12px; }}
        .safe-box {{ background: #f0f9ff; border: 1px solid #bae6fd; padding: 9px 12px; border-radius: 5px; width: 100%; }}
        button, .btn-csv {{ border: none; border-radius: 5px; padding: 10px 18px; font-size: 14px; font-weight: 600; cursor: pointer; text-decoration: none; display: inline-block; }}
        .btn-primary {{ background: #0284c7; color: #fff; }}
        .btn-primary:hover {{ background: #0369a1; }}
        .btn-secondary {{ background: #475569; color: #fff; white-space: nowrap; }}
        .btn-secondary:hover {{ background: #334155; }}
        .btn-success {{ background: #16a34a; color: #fff; }}
        .btn-danger {{ background: #dc2626; color: #fff; }}
        .btn-sm {{ padding: 6px 10px; font-size: 12px; }}
        .alert {{ padding: 14px 16px; border-radius: 6px; margin-bottom: 18px; font-size: 14px; }}
        .alert-info {{ background: #e0f2fe; border-left: 4px solid #0284c7; color: #0c4a6e; }}
        .alert-err {{ background: #fee2e2; border-left: 4px solid #dc2626; color: #7f1d1d; }}
        .metrics {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; margin-bottom: 16px; }}
        .metric {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 12px 16px; }}
        .metric .num {{ font-size: 22px; font-weight: 700; color: #0f172a; }}
        .metric .lbl {{ font-size: 12px; color: #64748b; text-transform: uppercase; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; }}
        th, td {{ border: 1px solid #e2e8f0; padding: 10px 12px; text-align: left; }}
        th {{ background: #f8fafc; color: #334155; }}
        .pill {{ padding: 3px 8px; border-radius: 12px; font-size: 11px; font-weight: 700; }}
        .pill-success {{ background: #dcfce7; color: #166534; }}
        .pill-skip {{ background: #f1f5f9; color: #475569; }}
        .pill-fail {{ background: #fee2e2; color: #991b1b; }}
        #overlay {{ display:none; position:fixed; inset:0; background:rgba(15,23,42,0.55); color:#fff; font-size:18px; font-weight:600; align-items:center; justify-content:center; z-index:999; }}
    </style>
    <script>
        function showLoading() {{ document.getElementById('overlay').style.display = 'flex'; }}
        function filterTable() {{
            var q = document.getElementById('tblFilter').value.toLowerCase();
            var rows = document.querySelectorAll('#resTable tbody tr');
            rows.forEach(function(r) {{
                r.style.display = r.innerText.toLowerCase().includes(q) ? '' : 'none';
            }});
        }}
    </script>
</head>
<body>
<div id="overlay">Processing SAP BusinessObjects Request... Please wait.</div>
<div class="sidebar">
    <div>
        <div class="brand">SAP BO Admin Portal</div>
        <div class="subbrand">RESTful SDK Automation Suite</div>
        <a class="nav-link {'nav-active' if tab == 'logo' else ''}" href="/?tab=logo">1. Bulk Logo Updater</a>
        <a class="nav-link {'nav-active' if tab == 'backup' else ''}" href="/?tab=backup">2. Folder Backup &amp; Scheduler</a>
        <a class="nav-link {'nav-active' if tab == 'audit' else ''}" href="/?tab=audit">3. User / Group Permission Audit</a>
    </div>
    <div class="sys-box">
        <div><strong>Server Clock:</strong> {now_str}</div>
        <div><strong>Scheduler Heartbeat:</strong> {html.escape(SCHEDULER_HEARTBEAT)}</div>
        <div><strong>Team Network URL:</strong><br>{html.escape(network_url)}</div>
    </div>
</div>

<div class="main">
    <div class="header">
        <h1>{module_title}</h1>
        <p>{module_desc}</p>
    </div>

    {alert_html}

    <form method="POST" action="/?tab={tab}" onsubmit="showLoading()">
        <input type="hidden" name="tab" value="{tab}">
        <div class="card">
            <h3>Step 1: SAP BusinessObjects Connection</h3>
            <div class="grid-4">
                <div>
                    <label>BO Server URL</label>
                    <input type="text" name="bo_server" value="{bo_server}" required>
                </div>
                <div>
                    <label>Authentication</label>
                    <select name="auth_type">
                        <option value="secEnterprise" {'selected' if auth_type == 'secEnterprise' else ''}>secEnterprise</option>
                        <option value="secLDAP" {'selected' if auth_type == 'secLDAP' else ''}>secLDAP</option>
                        <option value="secWinAD" {'selected' if auth_type == 'secWinAD' else ''}>secWinAD</option>
                    </select>
                </div>
                <div>
                    <label>Username</label>
                    <input type="text" name="username" value="{username}" required>
                </div>
                <div>
                    <label>Password</label>
                    <input type="password" name="password" value="{password}" required>
                </div>
            </div>
        </div>

        {module_body}
    </form>

    {results_html}
</div>
</body>
</html>"""


class BOPortalHandler(BaseHTTPRequestHandler):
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
        tab = qs.get("tab", ["logo"])[0]
        if tab not in ("logo", "backup", "audit"):
            tab = "logo"

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render_page({"tab": tab}).encode("utf-8"))

    def do_POST(self):
        global LATEST_CSV, LATEST_CSV_NAME
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", 0))
        post = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        tab = post.get("tab", qs.get("tab", ["logo"]))[0]
        action = post.get("action", [""])[0]
        bo_server = post.get("bo_server", ["https://reportsdev.tripstax.com"])[0].strip().rstrip("/")
        username = post.get("username", ["Administrator"])[0].strip()
        password = post.get("password", [""])[0]
        auth_type = post.get("auth_type", ["secEnterprise"])[0]

        folder_kw = post.get("folder_kw", [""])[0].strip()
        folder_id = post.get("folder_id_manual", [""])[0].strip() or post.get("folder_id_select", [""])[0].strip()
        include_sub = "include_subfolders" in post
        new_logo = post.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        dry_run = "dry_run" in post
        backup_root = post.get("backup_root", [DEFAULT_BACKUP_DIR])[0].strip() or DEFAULT_BACKUP_DIR

        principal_kw = post.get("principal_kw", [""])[0].strip()
        principal_id = post.get("principal_id_manual", [""])[0].strip() or post.get("principal_id_select", [""])[0].strip()
        audit_root_id = post.get("audit_root_id", [""])[0].strip()
        include_inherited = "include_inherited" in post

        state = {
            "tab": tab, "bo_server": bo_server, "username": username, "password": password,
            "auth_type": auth_type, "folder_kw": folder_kw, "folder_id": folder_id,
            "include_subfolders": include_sub, "new_logo": new_logo, "dry_run": dry_run,
            "backup_root": backup_root, "principal_kw": principal_kw, "principal_id": principal_id,
            "audit_root_id": audit_root_id, "include_inherited": include_inherited
        }

        base_url = f"{bo_server}/biprws"
        headers = None

        try:
            if action == "search_folders":
                headers = bo_login(base_url, username, password, auth_type)
                found = search_folders_with_paths(base_url, headers, folder_kw)
                state["folders"] = found
                if found and not folder_id:
                    state["folder_id"] = found[0]["id"]
                state["alert_html"] = f'<div class="alert alert-info">Found <strong>{len(found)}</strong> matching folder(s) in repository.</div>'

            elif action == "run_logo":
                if not folder_id:
                    raise ValueError("Please search and select a Folder or enter a Folder SI_ID.")
                headers = bo_login(base_url, username, password, auth_type)
                reports = get_webi_reports(base_url, headers, folder_id, include_sub)
                csv_rows = [["Report ID", "Report Name", "Status", "Details"]]
                tbody = ""
                ok_cnt = skip_cnt = fail_cnt = 0

                for rep in reports:
                    did = rep.get("SI_ID")
                    dname = rep.get("SI_NAME")
                    status, detail = process_single_logo_report(base_url, headers, did, new_logo, dry_run)
                    if status in ("SUCCESS", "PREVIEW"):
                        ok_cnt += 1
                        pill = f'<span class="pill pill-success">{status}</span>'
                    elif status == "SKIPPED":
                        skip_cnt += 1
                        pill = '<span class="pill pill-skip">SKIPPED</span>'
                    else:
                        fail_cnt += 1
                        pill = '<span class="pill pill-fail">FAILED</span>'
                    tbody += f"<tr><td>{did}</td><td>{html.escape(str(dname))}</td><td>{pill}</td><td>{html.escape(detail)}</td></tr>"
                    csv_rows.append([did, dname, status, detail])

                buf = io.StringIO()
                csv.writer(buf).writerows(csv_rows)
                LATEST_CSV = buf.getvalue()
                LATEST_CSV_NAME = f"bo_logo_audit_{folder_id}.csv"
                state["results_html"] = f"""
                <div class="card">
                    <h3>Audit Results ({'Dry Run Preview' if dry_run else 'Live Update'})</h3>
                    <div class="metrics">
                        <div class="metric"><div class="num">{len(reports)}</div><div class="lbl">Total Scanned</div></div>
                        <div class="metric"><div class="num">{ok_cnt}</div><div class="lbl">Matched / Updated</div></div>
                        <div class="metric"><div class="num">{skip_cnt}</div><div class="lbl">Skipped</div></div>
                        <div class="metric"><div class="num">{fail_cnt}</div><div class="lbl">Failed</div></div>
                    </div>
                    <div class="inline-row" style="justify-content:space-between;margin-bottom:10px;">
                        <a href="/download.csv" class="btn-csv btn-success">Download CSV Audit Log</a>
                        <input type="text" id="tblFilter" onkeyup="filterTable()" placeholder="Filter results..." style="max-width:260px;">
                    </div>
                    <table id="resTable">
                        <thead><tr><th>Report ID</th><th>Report Name</th><th>Status</th><th>Details</th></tr></thead>
                        <tbody>{tbody}</tbody>
                    </table>
                </div>"""

            elif action == "run_backup_now":
                if not folder_id:
                    raise ValueError("Please search and select a Folder or enter a Folder SI_ID.")
                saved_dir, rows = run_folder_backup(
                    bo_server, username, password, auth_type, folder_id, include_sub, backup_root, "Manual"
                )
                csv_rows = [["Report ID", "Report Name", "Status", "Details"]]
                tbody = ""
                ok_cnt = fail_cnt = 0
                for did, dname, status, detail in rows:
                    if status == "SUCCESS":
                        ok_cnt += 1
                        pill = '<span class="pill pill-success">SUCCESS</span>'
                    else:
                        fail_cnt += 1
                        pill = '<span class="pill pill-fail">FAILED</span>'
                    tbody += f"<tr><td>{did}</td><td>{html.escape(str(dname))}</td><td>{pill}</td><td>{html.escape(detail)}</td></tr>"
                    csv_rows.append([did, dname, status, detail])

                buf = io.StringIO()
                csv.writer(buf).writerows(csv_rows)
                LATEST_CSV = buf.getvalue()
                LATEST_CSV_NAME = f"bo_backup_manifest_{folder_id}.csv"
                state["alert_html"] = f'<div class="alert alert-info">Backup saved to: <code>{html.escape(saved_dir)}</code></div>'
                state["results_html"] = f"""
                <div class="card">
                    <h3>Backup Manifest (.wid Export)</h3>
                    <div class="metrics">
                        <div class="metric"><div class="num">{len(rows)}</div><div class="lbl">Total Reports</div></div>
                        <div class="metric"><div class="num">{ok_cnt}</div><div class="lbl">Exported</div></div>
                        <div class="metric"><div class="num">0</div><div class="lbl">Skipped</div></div>
                        <div class="metric"><div class="num">{fail_cnt}</div><div class="lbl">Failed</div></div>
                    </div>
                    <a href="/download.csv" class="btn-csv btn-success">Download Backup Manifest (CSV)</a>
                    <table id="resTable">
                        <thead><tr><th>Report ID</th><th>Report Name</th><th>Status</th><th>Details</th></tr></thead>
                        <tbody>{tbody}</tbody>
                    </table>
                </div>"""

            elif action == "add_schedule":
                if not folder_id:
                    raise ValueError("Please select a Folder or enter a Folder SI_ID before saving a schedule.")
                headers = bo_login(base_url, username, password, auth_type)
                folder_label = resolve_folder_path(base_url, headers, folder_id, {})
                with SCHEDULER_LOCK:
                    schedules = load_schedules()
                    schedules.append({
                        "id": str(int(time.time() * 1000)),
                        "bo_server": bo_server,
                        "username": username,
                        "password": password,
                        "auth_type": auth_type,
                        "folder_id": folder_id,
                        "folder_label": f"{folder_label} (ID: {folder_id})",
                        "include_subfolders": include_sub,
                        "backup_root": backup_root,
                        "frequency": post.get("frequency", ["Daily"])[0],
                        "run_time": post.get("run_time", ["02:00"])[0],
                        "day_of_week": post.get("day_of_week", ["0"])[0],
                        "day_of_month": post.get("day_of_month", ["1"])[0],
                        "enabled": True,
                        "last_run": "Never",
                        "last_status": "Scheduled"
                    })
                    save_schedules(schedules)
                state["alert_html"] = '<div class="alert alert-info">Recurring backup schedule saved successfully.</div>'

            elif action.startswith("run_sched_"):
                sid = action.replace("run_sched_", "")
                with SCHEDULER_LOCK:
                    schedules = load_schedules()
                    for s in schedules:
                        if s["id"] == sid:
                            execute_schedule_item(s)
                            state["alert_html"] = f'<div class="alert alert-info">Executed schedule for <strong>{html.escape(s.get("folder_label", ""))}</strong>: {html.escape(s.get("last_status", ""))}</div>'
                    save_schedules(schedules)

            elif action.startswith("toggle_sched_"):
                sid = action.replace("toggle_sched_", "")
                with SCHEDULER_LOCK:
                    schedules = load_schedules()
                    for s in schedules:
                        if s["id"] == sid:
                            s["enabled"] = not s.get("enabled", True)
                    save_schedules(schedules)

            elif action.startswith("del_sched_"):
                sid = action.replace("del_sched_", "")
                with SCHEDULER_LOCK:
                    schedules = [s for s in load_schedules() if s["id"] != sid]
                    save_schedules(schedules)

            elif action == "search_principals":
                headers = bo_login(base_url, username, password, auth_type)
                found = search_principals(base_url, headers, principal_kw)
                state["principals"] = found
                if found and not principal_id:
                    state["principal_id"] = found[0]["id"]
                state["alert_html"] = f'<div class="alert alert-info">Found <strong>{len(found)}</strong> matching User(s) / User Group(s).</div>'

            elif action == "run_audit":
                if not principal_id:
                    raise ValueError("Please search and select a User/Group or enter a Principal SI_ID.")
                headers = bo_login(base_url, username, password, auth_type)
                eff_principals, scanned_cnt, audit_rows = run_principal_folder_audit(
                    base_url, headers, principal_id, audit_root_id, include_inherited
                )
                csv_rows = [["Folder ID", "Full Folder Path", "Granted Via (User/Group)", "Access Level", "Permission Scope"]]
                tbody = ""
                for fid, fpath, granted_via, role, scope in audit_rows:
                    pill = '<span class="pill pill-success">Explicit</span>' if scope == "Explicit" else '<span class="pill pill-skip">Inherited</span>'
                    tbody += f"<tr><td>{fid}</td><td>{html.escape(fpath)}</td><td>{html.escape(granted_via)}</td><td><strong>{html.escape(role)}</strong></td><td>{pill}</td></tr>"
                    csv_rows.append([fid, fpath, granted_via, role, scope])

                buf = io.StringIO()
                csv.writer(buf).writerows(csv_rows)
                LATEST_CSV = buf.getvalue()
                LATEST_CSV_NAME = f"bo_permission_audit_{principal_id}.csv"

                chain_str = ", ".join(eff_principals.values())
                state["results_html"] = f"""
                <div class="card">
                    <h3>Folder Access Audit Results</h3>
                    <p style="font-size:13px;color:#475569;"><strong>Effective Identities Checked:</strong> {html.escape(chain_str)}</p>
                    <div class="metrics">
                        <div class="metric"><div class="num">{scanned_cnt}</div><div class="lbl">Folders Scanned</div></div>
                        <div class="metric"><div class="num">{len(audit_rows)}</div><div class="lbl">Accessible Entries</div></div>
                        <div class="metric"><div class="num">{len(eff_principals)}</div><div class="lbl">User + Group Chain</div></div>
                        <div class="metric"><div class="num">{sum(1 for r in audit_rows if r[4] == 'Explicit')}</div><div class="lbl">Explicit Grants</div></div>
                    </div>
                    <div class="inline-row" style="justify-content:space-between;margin-bottom:10px;">
                        <a href="/download.csv" class="btn-csv btn-success">Download Permission Audit (CSV)</a>
                        <input type="text" id="tblFilter" onkeyup="filterTable()" placeholder="Filter folder path or role..." style="max-width:280px;">
                    </div>
                    <table id="resTable">
                        <thead><tr><th>Folder ID</th><th>Full Folder Path</th><th>Granted Via</th><th>Access Level</th><th>Scope</th></tr></thead>
                        <tbody>{tbody if tbody else '<tr><td colspan="5" style="text-align:center;color:#64748b;">No matching folder permissions found for this user/group.</td></tr>'}</tbody>
                    </table>
                </div>"""

        except Exception as e:
            state["alert_html"] = f'<div class="alert alert-err"><strong>Error:</strong> {html.escape(str(e))}</div>'
        finally:
            if headers:
                bo_logoff(base_url, headers)

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render_page(state).encode("utf-8"))


if __name__ == "__main__":
    t = threading.Thread(target=scheduler_worker, daemon=True)
    t.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), BOPortalHandler)
    print("==========================================================")
    print("SAP BusinessObjects Admin Automation Portal is LIVE!")
    print(f"Local URL   : http://localhost:{PORT}")
    print(f"Network URL : http://{get_local_ip()}:{PORT}")
    print("==========================================================")
    server.serve_forever()
