import csv
import html
import io
import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests

PORT = 8888

# --- CORE SAP BO LOGIC ---
def get_folders(base_url, headers):
    """Fetches all accessible folders from SAP BO CMS."""
    cms_query = (
        "SELECT TOP 1000 SI_ID, SI_NAME, SI_PARENTID FROM CI_INFOOBJECTS "
        "WHERE SI_KIND = 'Folder' AND SI_INSTANCE = 0 ORDER BY SI_NAME ASC"
    )
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": cms_query})
    res.raise_for_status()
    entries = res.json().get("entries", [])
    folders = []
    for e in entries:
        fid = str(e.get("SI_ID", ""))
        fname = str(e.get("SI_NAME", ""))
        if fid and fname:
            folders.append({"id": fid, "name": fname})
    return folders


def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    cms_query = (
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": cms_query})
    res.raise_for_status()
    return res.json().get("entries", [])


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

                # Match condition: @src starts with "bores://" AND @display == "Stretch"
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
        # Unload document from server memory without deleting it
        requests.put(f"{base_url}/raylight/v1/documents/{doc_id}?state=Unused", headers=headers)


# --- WEB FRONTEND HTML TEMPLATE (Uses __PLACEHOLDERS__ to avoid CSS brace conflicts) ---
HTML_PAGE = """<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>SAP BO Bulk Logo Updater</title>
    <style>
        body { font-family: Segoe UI, Arial, sans-serif; background: #f4f6f9; margin: 0; padding: 30px; color: #333; }
        .container { max-width: 960px; margin: auto; background: #fff; padding: 28px 36px; border-radius: 8px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); }
        h2 { margin-top: 0; color: #0056b3; border-bottom: 2px solid #eef2f7; padding-bottom: 12px; }
        .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
        label { display: block; font-weight: 600; margin-bottom: 6px; font-size: 13px; color: #444; }
        input[type=text], input[type=password], input[type=number], select { width: 100%; padding: 9px 10px; border: 1px solid #ccc; border-radius: 4px; box-sizing: border-box; font-size: 14px; }
        .folder-row { display: flex; gap: 8px; }
        .folder-row select, .folder-row input { flex: 1; }
        .btn-load { background: #17a2b8; color: #fff; border: none; padding: 9px 14px; border-radius: 4px; cursor: pointer; font-weight: 600; font-size: 13px; white-space: nowrap; }
        .btn-load:hover { background: #138496; }
        .checkbox-group { margin: 18px 0; display: flex; gap: 28px; background: #f8fafc; padding: 12px 15px; border-radius: 5px; border: 1px solid #e2e8f0; }
        .checkbox-group label { margin: 0; cursor: pointer; font-weight: 500; }
        .btn-run { background: #0056b3; color: #fff; border: none; padding: 12px 26px; font-size: 15px; border-radius: 4px; cursor: pointer; font-weight: bold; }
        .btn-run:hover { background: #004494; }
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
            <div>
                <label>Target Folder (Click "Load Folders" after entering credentials)</label>
                <div class="folder-row">
                    __FOLDER_INPUT__
                    <button type="submit" name="action" value="load_folders" class="btn-load" formnovalidate>Load Folders</button>
                </div>
            </div>
            <div>
                <label>New Logo Reference</label>
                <input type="text" name="new_logo" value="__NEW_LOGO__" required>
            </div>
        </div>
        <div class="checkbox-group">
            <label><input type="checkbox" name="include_subfolders" __CHK_SUB__> Include Subfolders</label>
            <label><input type="checkbox" name="dry_run" __CHK_DRY__> Dry Run Mode (Preview Only - No Changes Saved)</label>
        </div>
        <button type="submit" name="action" value="run_update" class="btn-run">Run Logo Scan / Update</button>
    </form>
    __RESULT_BLOCK__
</div>
</body>
</html>"""

LATEST_CSV = ""
CACHED_FOLDERS = []


def render_page(bo_server, username, password, auth_type, folder_id, new_logo, include_subfolders, dry_run, result_block=""):
    if CACHED_FOLDERS:
        options = []
        for f in CACHED_FOLDERS:
            sel = "selected" if str(f["id"]) == str(folder_id) else ""
            label = f"{f['name']} (ID: {f['id']})"
            options.append(f'<option value="{html.escape(f["id"])}" {sel}>{html.escape(label)}</option>')
        folder_input_html = f'<select name="folder_id" required>{"".join(options)}</select>'
    else:
        folder_input_html = f'<input type="number" name="folder_id" value="{html.escape(str(folder_id))}" placeholder="Enter Folder ID or click Load Folders" required>'

    page = HTML_PAGE
    replacements = {
        "__BO_SERVER__": html.escape(bo_server),
        "__USERNAME__": html.escape(username),
        "__PASSWORD__": html.escape(password),
        "__SEL_ENT__": "selected" if auth_type == "secEnterprise" else "",
        "__SEL_LDAP__": "selected" if auth_type == "secLDAP" else "",
        "__SEL_AD__": "selected" if auth_type == "secWinAD" else "",
        "__FOLDER_INPUT__": folder_input_html,
        "__NEW_LOGO__": html.escape(new_logo),
        "__CHK_SUB__": "checked" if include_subfolders else "",
        "__CHK_DRY__": "checked" if dry_run else "",
        "__RESULT_BLOCK__": result_block,
    }
    for key, val in replacements.items():
        page = page.replace(key, val)
    return page


class BOLogoHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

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
        page = render_page(
            bo_server="https://reportsdev.tripstax.com",
            username="Administrator",
            password="",
            auth_type="secEnterprise",
            folder_id="12345",
            new_logo="boimg://new_logo.png",
            include_subfolders=True,
            dry_run=True,
            result_block=""
        )
        self.wfile.write(page.encode("utf-8"))

    def do_POST(self):
        global LATEST_CSV, CACHED_FOLDERS
        length = int(self.headers.get("Content-Length", 0))
        post_data = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))

        action = post_data.get("action", ["run_update"])[0]
        bo_server = post_data.get("bo_server", [""])[0].strip().rstrip("/")
        username = post_data.get("username", [""])[0].strip()
        password = post_data.get("password", [""])[0]
        auth_type = post_data.get("auth_type", ["secEnterprise"])[0]
        folder_id = post_data.get("folder_id", ["0"])[0].strip()
        new_logo = post_data.get("new_logo", ["boimg://new_logo.png"])[0].strip()
        include_subfolders = "include_subfolders" in post_data
        dry_run = "dry_run" in post_data

        base_url = f"{bo_server}/biprws"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        token = None
        result_block = ""

        try:
            if not password:
                raise ValueError("Please enter your SAP BO password.")

            print(f"Logging into {bo_server} as {username}...")
            logon_res = requests.post(
                f"{base_url}/logon/long",
                headers=headers,
                json={"userName": username, "password": password, "auth": auth_type}
            )
            logon_res.raise_for_status()
            token = logon_res.headers.get("X-SAP-LogonToken")
            headers["X-SAP-LogonToken"] = token

            if action == "load_folders":
                print("Fetching folders from CMS...")
                CACHED_FOLDERS = get_folders(base_url, headers)
                if CACHED_FOLDERS:
                    folder_id = CACHED_FOLDERS[0]["id"]
                    result_block = f'<div class="alert"><strong>Loaded {len(CACHED_FOLDERS)} folder(s).</strong> Select your target folder from the dropdown above and click <strong>Run Logo Scan / Update</strong>.</div>'
                else:
                    result_block = '<div class="alert error">No folders found or insufficient permissions.</div>'

            else:
                print(f"Fetching reports in Folder ID {folder_id}...")
                reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)
                rows_html = ""
                csv_rows = [["Report ID", "Report Name", "Status", "Details"]]

                for entry in reports_list:
                    doc_id = entry.get("SI_ID")
                    doc_name = entry.get("SI_NAME")
                    print(f"Processing '{doc_name}' (ID: {doc_id})...")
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
                <div class="alert"><strong>{mode_label} Complete:</strong> Scanned {len(reports_list)} report(s) in Folder ID {html.escape(str(folder_id))}.</div>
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
                print("Session logged off.")

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        page = render_page(
            bo_server=bo_server,
            username=username,
            password=password,
            auth_type=auth_type,
            folder_id=folder_id,
            new_logo=new_logo,
            include_subfolders=include_subfolders,
            dry_run=dry_run,
            result_block=result_block
        )
        self.wfile.write(page.encode("utf-8"))


if __name__ == "__main__":
    server = HTTPServer(("127.0.0.1", PORT), BOLogoHandler)
    print(f"Web UI running! Open your browser and go to: http://localhost:{PORT}")
    server.serve_forever()
