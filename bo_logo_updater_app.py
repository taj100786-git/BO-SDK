import streamlit as st
import requests
import pandas as pd

# --- PAGE CONFIGURATION ---
st.set_page_config(page_title="SAP BO Bulk Logo Updater", page_icon="🔄", layout="wide")
st.title("🔄 SAP BusinessObjects Bulk Logo Updater")
st.markdown("Update embedded logos (`bores://%` + `Stretch`) across all Web Intelligence reports in a folder.")

# --- SIDEBAR: CONNECTION & SETTINGS ---
with st.sidebar:
    st.header("1. SAP BO Connection")
    bo_server = st.text_input("BO Server URL", value="https://reportsdev.tripstax.com")
    username = st.text_input("Username", value="Administrator")
    password = st.text_input("Password", type="Tripstax_@tpi@2026")
    auth_type = st.selectbox("Authentication Type", ["secEnterprise", "secLDAP", "secWinAD"])

    st.header("2. Target & Logo Settings")
    folder_id = st.number_input("Target Folder ID (SI_ID)", min_value=1, step=1, value=12345)
    include_subfolders = st.checkbox("Include Subfolders", value=True)
    new_logo = st.text_input("New Logo Reference", value="boimg://new_logo.png")
    dry_run = st.checkbox("Dry Run Mode (Preview Only - No Changes Saved)", value=True)

# --- HELPER FUNCTIONS ---
def get_webi_reports(base_url, headers, folder_id, include_subfolders):
    relation = f"SI_ANCESTOR = {folder_id}" if include_subfolders else f"SI_PARENTID = {folder_id}"
    cms_query = (
        f"SELECT TOP 1000 SI_ID, SI_NAME FROM CI_INFOOBJECTS "
        f"WHERE SI_KIND = 'Webi' AND SI_INSTANCE = 0 AND {relation}"
    )
    res = requests.post(f"{base_url}/v1/cmsquery", headers=headers, json={"query": cms_query})
    res.raise_for_status()
    return res.json().get("entries", [])

def process_single_report(base_url, headers, doc_id, doc_name, new_logo, dry_run):
    matches_found = 0
    try:
        res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports", headers=headers)
        res.raise_for_status()
        reports = res.json().get("reports", {}).get("report", [])
        if isinstance(reports, dict):
            reports = [reports]

        for r in reports:
            rep_id = r.get("id")
            el_res = requests.get(f"{base_url}/raylight/v1/documents/{doc_id}/reports/{rep_id}/elements", headers=headers)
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

# --- MAIN EXECUTION AREA ---
if dry_run:
    st.info("🛡️ **Dry Run Mode is ON.** The tool will scan reports and show what would change without modifying anything.")
else:
    st.warning("⚠️ **Live Update Mode is ON.** Matching reports will be overwritten in SAP BO. Ensure you have an `.lcmbiar` backup!")

run_btn = st.button("🚀 Run Logo Scan / Update", type="primary")

if run_btn:
    if not password:
        st.error("Please enter your SAP BO password in the sidebar.")
    else:
        base_url = f"{bo_server.rstrip('/')}/biprws"
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        token = None
        results_log = []

        try:
            with st.spinner("Authenticating and fetching folder contents..."):
                logon_res = requests.post(f"{base_url}/logon/long", headers=headers, json={
                    "userName": username, "password": password, "auth": auth_type
                })
                logon_res.raise_for_status()
                token = logon_res.headers.get("X-SAP-LogonToken")
                headers["X-SAP-LogonToken"] = token

                reports_list = get_webi_reports(base_url, headers, folder_id, include_subfolders)

            if not reports_list:
                st.warning(f"No Web Intelligence reports found in Folder ID {folder_id}.")
            else:
                st.success(f"Found {len(reports_list)} WebI report(s). Processing...")
                progress_bar = st.progress(0)
                status_text = st.empty()

                for idx, entry in enumerate(reports_list):
                    doc_id = entry.get("SI_ID")
                    doc_name = entry.get("SI_NAME")
                    status_text.text(f"Processing ({idx + 1}/{len(reports_list)}): {doc_name} (ID: {doc_id})")

                    status, details = process_single_report(base_url, headers, doc_id, doc_name, new_logo, dry_run)
                    results_log.append({
                        "Report ID": doc_id,
                        "Report Name": doc_name,
                        "Status": status,
                        "Details": details
                    })
                    progress_bar.progress((idx + 1) / len(reports_list))

                status_text.text("✅ Processing complete!")

                # Display Summary Metrics
                df = pd.DataFrame(results_log)
                col1, col2, col3 = st.columns(3)
                col1.metric("Updated / Matched", len(df[df["Status"].isin(["UPDATED", "PREVIEW MATCH"])]))
                col2.metric("Skipped", len(df[df["Status"] == "SKIPPED"]))
                col3.metric("Failed", len(df[df["Status"] == "FAILED"]))

                # Display Results Table & Download Button
                st.dataframe(df, use_container_width=True)
                csv = df.to_csv(index=False).encode("utf-8")
                st.download_button(
                    label="📥 Download Audit Log (CSV)",
                    data=csv,
                    file_name=f"bo_logo_update_folder_{folder_id}.csv",
                    mime="text/csv"
                )

        except requests.exceptions.HTTPError as e:
            st.error(f"Connection or Authentication Error: {e}")
            if e.response is not None:
                st.code(e.response.text)
        finally:
            if token:
                requests.post(f"{base_url}/logoff", headers=headers)
