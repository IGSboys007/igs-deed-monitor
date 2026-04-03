#!/usr/bin/env python3
"""
IGS Homes — NJ County Recorder Monitor v2
Pulls deed recordings + drills into each detail page to get:
  - Property address
  - Grantee mailing address
  - Absentee owner flag (mailing != property)

Counties: Essex + Union
Beats PropStream by 24-72 hours.
"""

import requests
from bs4 import BeautifulSoup
import csv, os, re, time, json
from datetime import datetime, timedelta

DELAY         = 1.5
OUTPUT_DIR    = "leads"
LOOKBACK_DAYS = 1

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Connection": "keep-alive",
}

LLC_KEYWORDS = ['LLC','L.L.C','INC','CORP','PROPERTIES','REALTY','CAPITAL',
                'INVESTMENTS','HOLDINGS','PARTNERS','ASSOCIATES','FUND','GROUP',
                'SOLUTIONS','EQUITY','EQUITIES','VENTURES','BUILDERS','DEVELOPMENT','ACQUISITIONS']
FORECLOSURE_GRANTORS = ['U S BANK','US BANK','FEDERAL NATIONAL','FANNIE MAE','FREDDIE MAC',
                         'SHERIFF','SELECT PORTFOLIO','BSI FINANCIAL','SELENE FINANCE',
                         'LOAN FUNDER','NATIONSTAR','OCWEN','PHH MORTGAGE','WELLS FARGO',
                         'BANK OF AMERICA','PENNYMAC','CARRINGTON','MR COOPER','SPECIALIZED LOAN']
ESTATE_KEYWORDS = ['ESTATE OF',' EXR',' ADMR','EXECUTOR','ADMINISTRATOR',' EXX',' TR,',' TR ','PERSONAL REP']

FIELD_MAP = {
    "property address":    "property_address",
    "property location":   "property_address",
    "premises":            "property_address",
    "location":            "property_address",
    "grantee address":     "grantee_mailing_address",
    "mailing address":     "grantee_mailing_address",
    "grantee mailing":     "grantee_mailing_address",
    "consideration":       "sale_price",
    "municipality":        "municipality",
    "town":                "municipality",
    "block":               "block",
    "lot":                 "lot",
}


def get_tokens(session, url):
    r = session.get(url, timeout=15)
    soup = BeautifulSoup(r.text, "lxml")
    vs  = soup.find("input", {"name": "__VIEWSTATE"})
    ev  = soup.find("input", {"name": "__EVENTVALIDATION"})
    vsg = soup.find("input", {"name": "__VIEWSTATEGENERATOR"})
    time.sleep(DELAY)
    return {
        "__VIEWSTATE":          vs["value"]  if vs  else "",
        "__EVENTVALIDATION":    ev["value"]  if ev  else "",
        "__VIEWSTATEGENERATOR": vsg["value"] if vsg else "",
    }


def parse_detail(session, url):
    """Fetch a detail page and extract address fields"""
    if not url:
        return {}
    try:
        r = session.get(url, timeout=15)
        time.sleep(DELAY)
        soup = BeautifulSoup(r.text, "lxml")
        extracted = {}
        for row in soup.find_all("tr"):
            cols = row.find_all("td")
            if len(cols) >= 2:
                key = cols[0].get_text(strip=True).lower()
                val = cols[1].get_text(strip=True)
                if key and val:
                    for match, standard in FIELD_MAP.items():
                        if match in key:
                            extracted[standard] = val
                            break
        return extracted
    except Exception as e:
        return {"detail_error": str(e)}


def normalize(addr):
    return re.sub(r"[^A-Z0-9]", "", addr.upper()) if addr else ""


def score_lead(record):
    grantee = record.get("grantee", "").upper()
    grantor = record.get("grantor", "").upper()
    prop    = record.get("property_address", "")
    mail    = record.get("grantee_mailing_address", "")

    if prop and mail:
        record["absentee_flag"] = "CONFIRMED_ABSENTEE" if normalize(prop) != normalize(mail) else "OWNER_OCCUPIED"
    else:
        record["absentee_flag"] = "NEEDS_REVIEW"

    is_foreclosure = any(k in grantor for k in FORECLOSURE_GRANTORS)
    is_estate      = any(k in grantor for k in ESTATE_KEYWORDS)
    is_investor    = any(k in grantee for k in LLC_KEYWORDS)

    if is_foreclosure:
        record["lead_type"] = "FORECLOSURE/REO"
        record["priority"]  = "1_HIGH"
    elif is_estate:
        record["lead_type"] = "PROBATE/ESTATE"
        record["priority"]  = "1_HIGH"
    elif record["absentee_flag"] == "CONFIRMED_ABSENTEE":
        record["lead_type"] = "CONFIRMED_ABSENTEE"
        record["priority"]  = "1_HIGH"
    elif is_investor:
        record["lead_type"] = "INVESTOR_BUYER"
        record["priority"]  = "2_MEDIUM"
    elif record["absentee_flag"] == "NEEDS_REVIEW":
        record["lead_type"] = "NEEDS_REVIEW"
        record["priority"]  = "2_MEDIUM"
    else:
        record["lead_type"] = "OWNER_OCCUPIED"
        record["priority"]  = "3_STANDARD"

    return record


# ── UNION COUNTY ─────────────────────────────────────────────────

def scrape_union(date_from, date_to):
    print(f"\n[Union] Searching {date_from} → {date_to}")
    BASE   = "https://clerk.ucnj.org/UCPA"
    INDEX  = "https://clerk.ucnj.org/UCPA/DocIndex"
    session = requests.Session()
    session.headers.update(HEADERS)
    results = []

    try:
        session.get(INDEX, timeout=15)
        time.sleep(DELAY)

        r = session.get(INDEX + "?s=date", timeout=15)
        tokens = get_tokens(session, INDEX + "?s=date")

        payload = {**tokens, "__EVENTTARGET": "", "__EVENTARGUMENT": "",
                   "s": "date", "DocType": "DEED",
                   "From": date_from, "To": date_to, "submit": "Search"}

        r = session.post(INDEX, data=payload, timeout=25)
        time.sleep(DELAY)

        soup = BeautifulSoup(r.text, "lxml")
        table = soup.find("table")
        if not table:
            print("  [Union] No results table found")
            return results

        headers = [th.get_text(strip=True).lower().replace(" ","_") for th in table.find_all("th")]

        for row in table.find_all("tr")[1:]:
            cols = row.find_all("td")
            if len(cols) < 3:
                continue
            rec = {"county": "Union"}
            for i, col in enumerate(cols):
                rec[headers[i] if i < len(headers) else f"col_{i}"] = col.get_text(strip=True)
            link = row.find("a", href=True)
            if link:
                href = link["href"]
                rec["detail_url"] = href if href.startswith("http") else BASE + "/" + href.lstrip("/")
            results.append(rec)

        print(f"  [Union] {len(results)} recordings. Fetching detail pages...")

        for i, rec in enumerate(results):
            detail = parse_detail(session, rec.get("detail_url",""))
            rec.update(detail)
            score_lead(rec)
            if (i+1) % 20 == 0:
                print(f"    {i+1}/{len(results)} done...")

    except requests.exceptions.ConnectionError:
        print("  [Union] Connection error — check internet")
    except Exception as e:
        print(f"  [Union] Error: {e}")

    return results


# ── ESSEX COUNTY ─────────────────────────────────────────────────

def scrape_essex(date_from, date_to):
    print(f"\n[Essex] Searching {date_from} → {date_to}")
    HOME   = "https://press.essexregister.com/prodpress/clerk/ClerkHome.aspx?op=basic"
    SEARCH = "https://press.essexregister.com/prodpress/clerk/ClerkSearch.aspx?op=basic"
    session = requests.Session()
    session.headers.update(HEADERS)
    results = []

    try:
        tokens = get_tokens(session, HOME)

        payload = {**tokens, "__EVENTTARGET": "", "__EVENTARGUMENT": "",
                   "ctl00$ContentPlaceHolder1$txtDateFrom": date_from,
                   "ctl00$ContentPlaceHolder1$txtDateTo":   date_to,
                   "ctl00$ContentPlaceHolder1$ddlDocType":  "DEED",
                   "ctl00$ContentPlaceHolder1$btnSearch":   "Search"}

        r = session.post(SEARCH, data=payload, timeout=25)
        time.sleep(DELAY)

        soup = BeautifulSoup(r.text, "lxml")
        table = None
        for t in soup.find_all("table"):
            if t.find("th") and len(t.find_all("th")) >= 3:
                table = t
                break

        if not table:
            print("  [Essex] No results table found")
            return results

        base = "https://press.essexregister.com/prodpress/clerk/"
        headers = [th.get_text(strip=True).lower().replace(" ","_") for th in table.find_all("th")]

        for row in table.find_all("tr")[1:]:
            cols = row.find_all("td")
            if not cols:
                continue
            rec = {"county": "Essex"}
            for i, col in enumerate(cols):
                rec[headers[i] if i < len(headers) else f"col_{i}"] = col.get_text(strip=True)
            link = row.find("a", href=True)
            if link:
                href = link["href"]
                rec["detail_url"] = href if href.startswith("http") else base + href
            results.append(rec)

        print(f"  [Essex] {len(results)} recordings. Fetching detail pages...")

        for i, rec in enumerate(results):
            detail = parse_detail(session, rec.get("detail_url",""))
            rec.update(detail)
            score_lead(rec)
            if (i+1) % 20 == 0:
                print(f"    {i+1}/{len(results)} done...")

    except requests.exceptions.ConnectionError:
        print("  [Essex] Connection error — check internet")
    except Exception as e:
        print(f"  [Essex] Error: {e}")

    return results


# ── MAIN ─────────────────────────────────────────────────────────

def run():
    today     = datetime.now()
    yesterday = today - timedelta(days=LOOKBACK_DAYS)
    date_from = yesterday.strftime("%m/%d/%Y")
    date_to   = today.strftime("%m/%d/%Y")
    file_date = today.strftime("%Y-%m-%d")

    print("\n" + "="*55)
    print("  IGS Homes — NJ Recorder Monitor v2")
    print(f"  {date_from} → {date_to} | Essex + Union")
    print("="*55)

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    all_records = []
    all_records.extend(scrape_union(date_from, date_to))
    all_records.extend(scrape_essex(date_from, date_to))

    all_records.sort(key=lambda x: x.get("priority","9"))

    high   = [r for r in all_records if r.get("priority") == "1_HIGH"]
    medium = [r for r in all_records if r.get("priority") == "2_MEDIUM"]

    print(f"\n{'='*55}")
    print(f"  Total recordings:      {len(all_records)}")
    print(f"  HIGH priority leads:   {len(high)}")
    print(f"  MEDIUM priority leads: {len(medium)}")

    priority_fields = ["priority","lead_type","absentee_flag","county","grantee",
                       "property_address","grantee_mailing_address","grantor",
                       "recorded_date","sale_price","municipality","block","lot",
                       "instrument_number","detail_url"]
    all_keys = list(dict.fromkeys(
        priority_fields + sorted(k for r in all_records for k in r if k not in priority_fields)
    ))

    output_path = os.path.join(OUTPUT_DIR, f"igs_leads_{file_date}.csv")
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=all_keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(all_records)

    print(f"\n  ✅ CSV saved: {output_path}")
    print(f"\n  NEXT STEPS:")
    print(f"  1. HIGH priority leads are at the top of the CSV")
    print(f"  2. CONFIRMED_ABSENTEE rows = call these first")
    print(f"  3. Upload to batchskiptracing.com (~$0.18/record)")
    print(f"  4. Import into REsimpli → outreach")
    print(f"  5. You are 24-72 hrs ahead of PropStream\n")

    with open(os.path.join(OUTPUT_DIR, f"summary_{file_date}.json"), "w") as f:
        json.dump({"date": file_date, "total": len(all_records),
                   "high": len(high), "medium": len(medium)}, f, indent=2)

    return len(high)


if __name__ == "__main__":
    run()
