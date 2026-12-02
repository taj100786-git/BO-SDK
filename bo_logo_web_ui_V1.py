import csv
import html
import io
import socket
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests

HOST = "0.0.0.0"
PORT = 8888


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def cms_query(base_url, headers, sql):
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": sql})
    res.raise_for_status()
    return res.json().get("entries", [])


def resolve_full_folder_paths(base_url, headers, search_term=""):
    term = search_term.strip().replace("'", "''")
    if term:
        sql = (
            f"SELECT TOP 200 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
            f"WHERE SI_KIND = 'Folder' AND SI_NAME LIKE '%{term}%' ORDER BY SI_NAME ASC"
        )
    else:
        sql = (
            "SELECT TOP 100 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
            "WHERE SI_KIND = 'Folder' ORDER BY SI_NAME ASC"
        )

    matched_folders = cms_query(base_url, headers, sql)
    if not matched_folders:
        return []

    folder_cache = {}
    for f in matched_folders:
        fid = f.get("SI_ID")
        if fid is not None:
            folder_cache[int(fid)] = {
                "name": f.get("SI_NAME", f"Folder {fid}"),
                "parent": f.get("SI_PARENTID")
            }

    # Walk up parent hierarchy in batches to build full paths
    for _ in range(15):
        missing_ids = set()
        for info in folder_cache.values():
            pid = info.get("parent")
            if pid is not None and int(pid) > 0 and int(pid) not in folder_cache:
                missing_ids.add(int(pid))
        if not missing_ids:
            break
        id_list = ",".join(str(i) for i in missing_ids)
        parent_sql = f"SELECT SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS WHERE SI_ID IN ({id_list})"
        parents = cms_query(base_url, headers, parent_sql)
        if not parents:
            break
        for p in parents:
            pid = int(p.get("SI_ID"))
            folder_cache[pid] = {
                "name": p.get("SI_NAME", f"Folder {pid}"),
                "parent": p.get("SI_PARENTID")
            }

    results = []
    for f in matched_folders:
        fid = int(f.get("SI_ID"))
        parts = []
        curr = fid
        visited = set()
        while curr and curr in folder_cache and curr not in visited:
            visited.add(curr)
            node = folder_cache[curr]
            parts.append(node["name"])
            parent = node.get("parent")
            curr = int(parent) if parent is not None else 0
        parts.reverse()
        full_path = " / ".join(parts)
        results.append((str(fid), f"{full_path} (ID: {fid})"))

    results.sort(key=lambda x: x[1].lower())
    return results


def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    sql = (
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )
    return cms_query(base_url, headers, sql)


def process_single_report(base_url, headers, doc_id, new_logo, dry_run):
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
        err = e.response.text if e.response is not None else str(e)
        return "FAILED", f"HTTP Error: {err}"
    finally:
        requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers)


HTML_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>SAP BO Bulk Logo Updater</title>
    <style>
        body { font-family: Segoe UI, Arial, sans-serif; background: #f4f6f9; margin: 0; padding: 30px; color: #333; }
        .container { max-width: 980px; margin: auto; background: #fff; padding: 28px 36px; border-radius: 8px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); }
        h2 { margin-top: 0; color: #0056b3; border-bottom: 2px solid #eef2f7; padding-bottom: 12px; }
        .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
        label { display: block; font-weight: 600; margin-bottom: 6px; font-size: 13px; color: #444; }
        input[type=text], input[type=password], select { width: 100%; padding: 9px 10px; border: 1px solid #ccc; border-radius: 4px; box-sizing: border-box; font-size: 14px; }
        .search-box { background: #f8fafc; border: 1px solid #d8e2ef; padding: 14px; border-radius: 6px; margin-top: 16px; }
        .inline-row { display: flex; gap: 10px; align-items: center; }
        .inline-row input, .inline-row select { flex: 1; }
        .checkbox-group { margin: 18px 0; display: flex; gap: 28px; background: #f8fafc; padding: 12px 15px; border-radius: 5px; border: 1px solid #e2e8f0; }
        .checkbox-group label { margin: 0; cursor: pointer; font-weight: 500; }
        button { background: #0056b3; color: #fff; border: none; padding: 11px 22px; font-size: 14px; border-radius: 4px; cursor: pointer; font-weight: bold; }
        button:hover { background: #004494; }
        .btn-secondary { background: #4a607a; white-space: nowrap; }
        .btn-secondary:hover { background: #37495e; }
        .btn-csv { background: #28a745; margin-top: 15px; display: inline-block; text-decoration: none; color: #fff; padding: 10px 18px; border-radius: 4px; font-weight: bold; font-size: 14px; }
        .btn-csv:hover { background: #218838; }
        table { width: 100%; border-collapse: collapse; margin-top: 18px; font-size: 14px; }
        th, td { border: 1px solid #ddd; padding: 10px 12px; text-align: left; }
        th { background: #f0f4f8; color: #222; }
        .status-UPDATED, .status-PREVIEW { color: #155724; font-weight: bold; }
        .status-SKIPPED { color: #6c757d; }
        .status-FAILED { color: #721c24; font-weight: bold; }
        .alert { padding: 14px; border-radius: 4px; margin-top: 20px; background: #e8f4fd; border-left: 4px solid #0056b3; }
        .error { background: #f8d7da; color: #721c24; border-left: 4px solid #dc3545; }
        .hint { font-size: 12px; color: #666; margin-top: 4px; }
    </style>
</head>
<body>
<div class="container">
    <h2>SAP BusinessObjects Bulk Logo Updater</h2>
    <form method="POST">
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
                <input type="password" name="password" value="__PASSWORD__" required>
            </div>
        </div>

        <div class="search-box">
            <label>1. Search Folder by Name</label>
            <div class="inline-row">
                <input type="text" name="search_term" value="__SEARCH_TERM__" placeholder="Type folder name (e.g., Finance, Sales, Monthly)...">
                <button type="submit" name="action" value="search_folders" class="btn-secondary">Search Folders</button>
            </div>
            <div class="hint">Enter part of a folder name and click Search Folders to display matching full paths.</div>

            <div style="margin-top: 14px;">
                <label>2. Select Target Folder (Full Path)</label>
                <select name="folder_dropdown">
                    __FOLDER_OPTIONS__
                </select>
            </div>

            <div style="margin-top: 12px;">
                <label>Or Enter Folder ID (SI_ID) Manually</label>
                <input type="text" name="manual_folder_id" value="__MANUAL_FOLDER_ID__" placeholder="Optional: overrides dropdown if entered">
            </div>
        </div>

        <div style="margin-top: 16px;">
            <label>New Logo Reference</label>
            <input type="text" name="new_logo" value="__NEW_LOGO__" required>
        </div>

        <div class="checkbox-group">
            <label><input type="checkbox" name="include_subfolders" __CHK_SUB__> Include Subfolders</label>
            <label><input type="checkbox" name="dry_run" __CHK_DRY__> Dry Run Mode (Preview Only - No Changes Saved)</label>
        </div>
        <button type="submit" name="action" value="run_update">Run Logo Scan / Update</button>
    </form>
    __RESULT_BLOCK__
</div>
</body>
</html>"""

LATEST_CSV = ""


def render_page(
    bo_server="https://reportsdev.tripstax.com",
    username="Administrator",
    password="",
    auth_type="secEnterprise",
    search_term="",
    folder_list=None,
    selected_folder="",
    manual_folder_id="",
    new_logo="boimg://new_logo.png",
    include_subfolders=True,
    dry_run=True,
    result_block=""
):
    if folder_list:
        options_html = ""
        for fid, full_label in folder_list:
            sel = "selected" if str(fid) == str(selected_folder) else ""
            options_html += f'<option value="{html.escape(str(fid))}" {sel}>{html.escape(full_label)}</option>'
    else:
        options_html = '<option value="">-- Enter credentials & click Search Folders above --</option>'

    page = HTML_TEMPLATE
    replacements = {
        "__BO_SERVER__": html.escape(bo_server),
        "__USERNAME__": html.escape(username),
        "__PASSWORD__": html.escape(password),
        "__SEL_ENT__": "selected" if auth_type == "secEnterprise" else "",
        "__SEL_LDAP__": "selected" if auth_type == "secLDAP" else "",
        "__SEL_AD__": "selected" if auth_type == "secWinAD" else "",
        "__SEARCH_TERM__": html.escape(search_term),
        "__FOLDER_OPTIONS__": options_html,
        "__MANUAL_FOLDER_ID__": html.escape(manual_folder_id),
        "__NEW_LOGO__": html.escape(new_logo),
        "__CHK_SUB__": "checked" if include_subfolders else "",
        "__CHK_DRY__": "checked" if dry_run else "",
        "__RESULT_BLOCK__": result_block
    }
    for key, val in replacements.items():
        page = page.replace(key, val)
    return page


class BOLogoHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/download.csv":
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="bo_logo_audit_log.csv"')
            self.end_headers()
            self.wfile.write(LATEST_CSV.encode("utf-8"))
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(render_page().encode("utf-8"))

    def do_POST(self):
        global LATEST_CSV
        length = int(self.headers.get("Content-Length", 0))
        post_data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        action = post_data.get("action", ["run_update"])[0]
        bo_server = post_data.get("bo_server", [""])[0].strip().rstrip("/")
        username = post_data.get("username", [""])[0].strip()
        password = post_data.get("password", [""])[0]
        auth_type = post_data.get("auth_type", ["secEnterprise"])[0]
        search_term = post_data.get("search_term", [""])[0]
        folder_dropdown = post_data.get("folder_dropdown", [""])[0].strip()
        manual_folder_id = post_data.get("manual_folder_id", [""])[0].strip()
        new_logo = post_data.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        include_subfolders = "include_subfolders" in post_data
        dry_run = "dry_run" in post_data

        base_url = f"{bo_server}/biprws"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        token = None
        result_block = ""
        folder_list = []

        try:
            logon_res = requests.post(
                f"{base_url}/logon/long",
                headers=headers,
                json={"userName": username, "password": password, "auth": auth_type}
            )
            logon_res.raise_for_status()
            token = logon_res.headers.get("X-SAP-LogonToken")
            headers["X-SAP-LogonToken"] = token

            folder_list = resolve_full_folder_paths(base_url, headers, search_term)

            if action == "search_folders":
                if folder_list:
                    result_block = f'<div class="alert">Found <strong>{len(folder_list)}</strong> matching folder(s) with full paths. Select one from the dropdown above.</div>'
                else:
                    result_block = f'<div class="alert error">No folders found matching "{html.escape(search_term)}". Try a shorter keyword or enter the Folder ID manually.</div>'
            else:
                target_folder_id = manual_folder_id if manual_folder_id else folder_dropdown
                if not target_folder_id:
                    result_block = '<div class="alert error"><strong>Error:</strong> Please search and select a folder from the dropdown, or enter a Folder ID manually.</div>'
                else:
                    reports_list = get_webi_reports(base_url, headers, target_folder_id, include_subfolders)
                    rows_html = ""
                    csv_rows = [["Report ID", "Report Name", "Status", "Details"]]

                    for entry in reports_list:
                        doc_id = entry.get("SI_ID")
                        doc_name = entry.get("SI_NAME")
                        status, details = process_single_report(base_url, headers, doc_id, new_logo, dry_run)
                        css_cls = status.split()[0]
                        rows_html += (
                            f"<tr>"
                            f"<td>{html.escape(str(doc_id))}</td>"
                            f"<td>{html.escape(str(doc_name))}</td>"
                            f"<td class='status-{css_cls}'>{html.escape(status)}</td>"
                            f"<td>{html.escape(details)}</td>"
                            f"</tr>"
                        )
                        csv_rows.append([doc_id, doc_name, status, details])

                    buf = io.StringIO()
                    csv.writer(buf).writerows(csv_rows)
                    LATEST_CSV = buf.getvalue()

                    mode_label = "DRY RUN PREVIEW" if dry_run else "LIVE UPDATE"
                    result_block = f"""
                    <div class="alert"><strong>{mode_label} Complete:</strong> Scanned {len(reports_list)} report(s) in Folder ID {html.escape(target_folder_id)}.</div>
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

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        page = render_page(
            bo_server=bo_server,
            username=username,
            password=password,
            auth_type=auth_type,
            search_term=search_term,
            folder_list=folder_list,
            selected_folder=folder_dropdown,
            manual_folder_id=manual_folder_id,
            new_logo=new_logo,
            include_subfolders=include_subfolders,
            dry_run=dry_run,
            result_block=result_block
        )
        self.wfile.write(page.encode("utf-8"))


if __name__ == "__main__":
    local_ip = get_local_ip()
    server = ThreadingHTTPServer((HOST, PORT), BOLogoHandler)
    print("============================================================")
    print("SAP BO Bulk Logo Updater Web UI is LIVE (Network Enabled)!")
    print(f"  -> Local access   : http://localhost:{PORT}")
    print(f"  -> Teammate URL   : http://{local_ip}:{PORT}")
    print("============================================================")
    server.serve_forever()
