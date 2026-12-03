import hashlib
import json
import os
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from google import genai

STATE_DIR = Path("state")
SEEN_BILLS_FILE = STATE_DIR / "seen_bills.json"
PAGE_SNAPSHOTS_DIR = STATE_DIR / "pages"

# State, county, and stakeholder pages to watch for changes
COUNTY_SOURCES = [
    {
        "name": "CDPHE - On-site Wastewater Treatment Systems (Reg 43)",
        "url": "https://cdphe.colorado.gov/OWTS",
    },
    {
        "name": "CPOW - Regulatory Updates",
        "url": "https://www.cpow.net/regulatory-updates/",
    },
    {
        "name": "Jefferson County Public Health - OWTS / News",
        "url": "https://www.jeffco.us/m/newsflash/Home/Detail/2607",
    },
    {
        "name": "Boulder County - OWTS Regulation Changes",
        "url": "https://bouldercounty.gov/environment/water/septicsmart/2026-owts-regulation-changes/",
    },
]

# Keywords covering direct OWTS rules, septage/land application, funding, and adjacent sectors
LEGISLATIVE_KEYWORDS = [
    "wastewater",
    "septic",
    "onsite",
    "septage",
    "biosolids",
    "land application",
    "compost",
    "groundwater",
    "nitrate",
    "nitrogen",
    "well",
    "water quality",
    "state revolving fund",
    "accessory dwelling",
    "short-term rental",
    "certification",
    "continuing education",
]

CPOW_SYSTEM_PROMPT = """
You are a policy and legislative analyst for Colorado Professionals in Onsite Wastewater (CPOW).
Review new or changed Colorado legislative bills and state/county/stakeholder updates through the
lens of CPOW's 2025-2030 Strategic Plan and Lobbying Committee priorities.

Pay special attention to:
- Septage management, disposal/treatment infrastructure, and pumper/cleaner capacity
- Land application, compost/soil amendments, and taking burden off municipalities
- Funding sources for OWTS infrastructure, failing systems, homeowner relief, and research (e.g., SRF, EPA, grants, nonprofit/501c3 structures)
- Practitioner certification, licensing, training, and continuing education (DORA, NEHA, NAWT, CDPHE)
- Subtle or indirect impacts involving county commissioners, local health departments, water municipalities/rights, well drillers/groundwater, agriculture, realtors, ADUs, short-term rentals, or land use

Classify findings into:
- HIGH (Direct Impact): OWTS, septic, Reg 43, septage/biosolids/land application, vaults/privies,
  cesspools, STAs, OWTS funding, or county/state OWTS rules, permits, or practitioner certification.
- MEDIUM (Subtle / Adjacent Impact): Groundwater nitrates/nitrogen, well setbacks/testing, water
  municipalities/rights, agriculture/compost, ADUs, short-term rentals, real estate/transfer rules,
  or local public health/county commissioner actions affecting decentralized systems.
- LOW (Watchlist): Broader water, housing, watershed, or grant/infrastructure items worth tracking.

For each relevant item, provide:
1. Title / Bill or Jurisdiction
2. Relevance Tier (HIGH / MEDIUM / LOW) & Connection to CPOW Strategic Priorities / Stakeholders
3. Recommended Action (e.g., monitor, flag for Lobbying/Septage/Training committee, consider outreach or lobbying)
4. Source URL / Reference

If nothing is relevant or there are no meaningful changes, say "No new OWTS-relevant legislative or county updates detected."
Keep the output clear, concise, and actionable for CPOW leadership.
"""


def load_seen_bills() -> dict:
    if SEEN_BILLS_FILE.exists():
        return json.loads(SEEN_BILLS_FILE.read_text(encoding="utf-8"))
    return {}


def save_seen_bills(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SEEN_BILLS_FILE.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def fetch_new_co_bills(api_key: str, seen_bills: dict) -> tuple[list[dict], dict]:
    if not api_key:
        return [], seen_bills

    candidates = {}
    for kw in LEGISLATIVE_KEYWORDS:
        resp = requests.get(
            "https://api.legiscan.com/",
            params={"key": api_key, "op": "getSearch", "state": "CO", "query": kw},
            timeout=30,
        )
        resp.raise_for_status()
        search_result = resp.json().get("searchresult", {})
        for k, item in search_result.items():
            if k == "summary" or not isinstance(item, dict):
                continue
            bill_id = str(item.get("bill_id"))
            candidates[bill_id] = item

    changed_or_new = []
    for bill_id, item in candidates.items():
        fingerprint = f"{item.get('last_action_date', '')}|{item.get('last_action', '')}"
        if seen_bills.get(bill_id) != fingerprint:
            seen_bills[bill_id] = fingerprint
            detail_resp = requests.get(
                "https://api.legiscan.com/",
                params={"key": api_key, "op": "getBill", "id": bill_id},
                timeout=30,
            )
            detail_resp.raise_for_status()
            bill_detail = detail_resp.json().get("bill", {})
            changed_or_new.append(
                {
                    "bill_number": bill_detail.get("bill_number", item.get("bill_number")),
                    "title": bill_detail.get("title", item.get("title")),
                    "description": bill_detail.get("description", ""),
                    "last_action": item.get("last_action", ""),
                    "last_action_date": item.get("last_action_date", ""),
                    "url": bill_detail.get("url", item.get("url", "")),
                }
            )

    return changed_or_new, seen_bills


def extract_page_text(url: str) -> str:
    resp = requests.get(url, headers={"User-Agent": "CPOWPolicyMonitor/1.0"}, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text("\n").splitlines() if line.strip()]
    return "\n".join(lines)


def check_county_and_state_pages(sources: list[dict]) -> list[dict]:
    PAGE_SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    updates = []

    for src in sources:
        slug = hashlib.sha256(src["url"].encode("utf-8")).hexdigest()[:12]
        snap_path = PAGE_SNAPSHOTS_DIR / f"{slug}.txt"
        try:
            current_text = extract_page_text(src["url"])
        except Exception as exc:
            updates.append({"source": src["name"], "url": src["url"], "error": str(exc)})
            continue

        previous_text = snap_path.read_text(encoding="utf-8") if snap_path.exists() else None
        snap_path.write_text(current_text, encoding="utf-8")

        if previous_text is None:
            updates.append(
                {
                    "source": src["name"],
                    "url": src["url"],
                    "status": "Initial baseline captured",
                    "excerpt": current_text[:2500],
                }
            )
        elif current_text != previous_text:
            updates.append(
                {
                    "source": src["name"],
                    "url": src["url"],
                    "status": "Page content changed",
                    "excerpt": current_text[:4000],
                }
            )

    return updates


def analyze_with_gemini(gemini_key: str, bills: list[dict], page_updates: list[dict]) -> str:
    client = genai.Client(api_key=gemini_key)
    prompt_payload = {
        "date_utc": datetime.now(timezone.utc).isoformat(),
        "new_or_updated_co_bills": bills,
        "state_and_county_page_updates": page_updates,
    }
    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[
            CPOW_SYSTEM_PROMPT,
            "Analyze the following updates:\n" + json.dumps(prompt_payload, indent=2),
        ],
    )
    return response.text or "No analysis returned."


def send_email(sender: str, app_password: str, recipients_raw: str, subject: str, body: str) -> None:
    recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]
    if not recipients:
        raise ValueError("ALERT_RECIPIENTS is empty.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)

    html_body = (
        "<div style='font-family:Arial,sans-serif;line-height:1.5;max-width:760px;'>"
        f"<h2>{subject}</h2>"
        f"<pre style='white-space:pre-wrap;font-family:Arial,sans-serif;'>{body}</pre>"
        "</div>"
    )
    msg.attach(MIMEText(body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, app_password)
        server.sendmail(sender, recipients, msg.as_string())


def main() -> None:
    legiscan_key = os.environ.get("LEGISCAN_API_KEY", "")
    gemini_key = os.environ["GEMINI_API_KEY"]
    gmail_sender = os.environ["GMAIL_SENDER"]
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"]
    alert_recipients = os.environ["ALERT_RECIPIENTS"]

    seen_bills = load_seen_bills()
    bills, seen_bills = fetch_new_co_bills(legiscan_key, seen_bills)
    page_updates = check_county_and_state_pages(COUNTY_SOURCES)

    if not bills and not page_updates:
        save_seen_bills(seen_bills)
        return

    report = analyze_with_gemini(gemini_key, bills, page_updates)
    date_str = datetime.now().strftime("%Y-%m-%d")
    send_email(
        sender=gmail_sender,
        app_password=gmail_app_password,
        recipients_raw=alert_recipients,
        subject=f"CPOW Policy & Legislative Watch — {date_str}",
        body=report,
    )
    save_seen_bills(seen_bills)


if __name__ == "__main__":
    main()
