import requests


# ==============================================================================
# CONFIGURATION
# ==============================================================================
BO_SERVER = "https://reportsdev.tripstax.com"  # Replace with your BO server URL
BASE_URL = f"{BO_SERVER.rstrip('/')}/biprws"
USERNAME = "Administrator"
PASSWORD = "Tripstax_@tpi@2026"
AUTH_TYPE = "secEnterprise"  # Options: secEnterprise, secLDAP, secWinAD
DOCUMENT_ID = 56792          # Replace with your target Webi Document SI_ID

session = requests.Session()
headers = {
    "Accept": "application/json",
    "Content-Type": "application/json"
}


def extract_bg_color(style_obj):
    """Extracts custom background color details (RGB, alpha, or fill) from an element's style."""
    bg = style_obj.get("background", {})
    if not isinstance(bg, dict):
        return None

    # Standard Raylight background color format: {"@r": 255, "@g": 0, "@b": 0, "@alpha": 255} or string
    color = bg.get("color")
    if isinstance(color, dict) and any(k in color for k in ("@r", "@g", "@b", "@rgb")):
        r = color.get("@r", "?")
        g = color.get("@g", "?")
        b = color.get("@b", "?")
        alpha = color.get("@alpha", "255")
        hex_val = f"#{int(r):02X}{int(g):02X}{int(b):02X}" if all(str(x).isdigit() for x in (r, g, b)) else ""
        return f"RGB({r}, {g}, {b}) {hex_val} [Alpha: {alpha}]".strip()
    elif isinstance(color, str) and color.strip():
        return color.strip()

    # Check nested fill object if present in newer BI 4.3 / 2025 builds
    fill = bg.get("fill", {})
    if isinstance(fill, dict) and fill.get("color"):
        return str(fill.get("color"))

    return None


try:
    # 1. Logon and obtain X-SAP-LogonToken
    logon_res = session.post(
        f"{BASE_URL}/logon/long",
        headers=headers,
        json={"userName": USERNAME, "password": PASSWORD, "auth": AUTH_TYPE},
        timeout=30
    )
    logon_res.raise_for_status()
    headers["X-SAP-LogonToken"] = logon_res.headers.get("X-SAP-LogonToken")
    print("[+] Logged in successfully.")

    # 2. Get all report tabs inside the Webi document
    reports_res = session.get(
        f"{BASE_URL}/raylight/v1/documents/{DOCUMENT_ID}/reports",
        headers=headers,
        timeout=30
    )
    reports_res.raise_for_status()
    reports = reports_res.json().get("reports", {}).get("report", [])
    if isinstance(reports, dict):
        reports = [reports]

    # 3. Inspect elements in each report tab using ?allInfo=true
    for rep in reports:
        rep_id = rep.get("id")
        rep_name = rep.get("name")
        print(f"\n=== Report Tab: {rep_name} (ID: {rep_id}) ===")

        elements_res = session.get(
            f"{BASE_URL}/raylight/v1/documents/{DOCUMENT_ID}/reports/{rep_id}/elements?allInfo=true",
            headers=headers,
            timeout=45
        )
        elements_res.raise_for_status()
        elements = elements_res.json().get("elements", {}).get("element", [])
        if isinstance(elements, dict):
            elements = [elements]

        found_count = 0
        for el in elements:
            el_id = el.get("id")
            el_name = el.get("name")
            el_type = el.get("@type", "")

            # Fallback to single-element GET only if style wasn't returned in batch
            if "style" in el:
                detail = el
            else:
                detail = session.get(
                    f"{BASE_URL}/raylight/v1/documents/{DOCUMENT_ID}/reports/{rep_id}/elements/{el_id}",
                    headers=headers,
                    timeout=30
                ).json().get("element", {})

            bg_color = extract_bg_color(detail.get("style", {}))
            if bg_color:
                found_count += 1
                print(
                    f"  [MATCH] Element ID: {el_id} | Name: {el_name} | Type: {el_type} "
                    f"| Background Color: {bg_color}"
                )

        if found_count == 0:
            print("  No elements with a custom background color found on this tab.")

finally:
    # 4. Release document state and log off cleanly
    if "X-SAP-LogonToken" in headers:
        try:
            session.put(
                f"{BASE_URL}/raylight/v1/documents/{DOCUMENT_ID}?state=Unused",
                headers=headers,
                timeout=15
            )
            session.post(f"{BASE_URL}/logoff", headers=headers, timeout=15)
            print("\n[+] Logged off cleanly.")
        except Exception:
            pass
