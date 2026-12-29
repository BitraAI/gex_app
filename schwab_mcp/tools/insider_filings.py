"""get_insider_filings — recent SEC Form 4 insider filings with parsed transactions."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta

import requests

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from schwab_mcp.core import _err, _ok, server  # noqa: E402

SEC_HEADERS = {"User-Agent": "Mozilla/5.0"}
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/"

TRANSACTION_CODES = {
    "P": "Open-market or private purchase",
    "S": "Open-market or private sale",
    "A": "Grant, award, or other acquisition",
    "D": "Disposition to the issuer",
    "F": "Payment of exercise price or tax liability by delivering or withholding securities",
    "G": "Bona fide gift",
    "I": "Discretionary transaction",
    "J": "Other acquisition or disposition",
    "L": "Small acquisition",
    "M": "Exercise or conversion of a derivative security",
    "C": "Conversion of a derivative security",
    "E": "Expiration of a short derivative position",
    "H": "Expiration or cancellation of a long derivative position with value received",
    "O": "Exercise of an out-of-the-money derivative security",
    "X": "Exercise of an in-the-money or at-the-money derivative security",
    "W": "Acquisition or disposition by will or laws of descent",
    "Z": "Deposit or withdrawal from a voting trust",
}


def get_cik_and_name(ticker: str) -> tuple[str, str]:
    """Look up a ticker's padded CIK and company name from the SEC."""
    resp = requests.get(TICKERS_URL, headers=SEC_HEADERS, timeout=30)
    resp.raise_for_status()
    for entry in resp.json().values():
        if entry.get("ticker", "").upper() == ticker.upper():
            cik = str(entry["cik_str"]).zfill(10)
            return cik, entry["title"]
    raise ValueError(f"Could not find CIK/name for ticker {ticker}")


def get_submissions(cik: str) -> dict:
    """Fetch SEC filing metadata for a padded CIK."""
    url = SUBMISSIONS_URL.format(cik=cik)
    resp = requests.get(url, headers=SEC_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _node_text(parent: ET.Element | None, path: str) -> str | None:
    if parent is None:
        return None
    node = parent.find(path)
    if node is None:
        return None
    value_node = node.find("value")
    text = value_node.text if value_node is not None else node.text
    text = (text or "").strip()
    return text or None


def _node_bool(parent: ET.Element | None, path: str) -> bool:
    value = _node_text(parent, path)
    return str(value).lower() in ("true", "1", "yes")


def _number(value: str | None) -> int | float | None:
    if value is None:
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _transaction_row(txn: ET.Element, table: str) -> dict:
    code = _node_text(txn, "transactionCoding/transactionCode")
    row = {
        "table": table,
        "security": _node_text(txn, "securityTitle"),
        "date": _node_text(txn, "transactionDate"),
        "code": code,
        "code_description": TRANSACTION_CODES.get(code or ""),
        "shares": _number(_node_text(txn, "transactionAmounts/transactionShares")),
        "price": _number(_node_text(txn, "transactionAmounts/transactionPricePerShare")),
        "acquired_disposed": _node_text(
            txn, "transactionAmounts/transactionAcquiredDisposedCode"
        ),
        "shares_owned_after": _number(
            _node_text(txn, "postTransactionAmounts/sharesOwnedFollowingTransaction")
        ),
        "ownership": _node_text(txn, "ownershipNature/directOrIndirectOwnership"),
        "nature_of_ownership": _node_text(txn, "ownershipNature/natureOfOwnership"),
    }

    if table == "derivative":
        row.update({
            "exercise_price": _number(_node_text(txn, "exercisePricePerShare")),
            "expiration_date": _node_text(txn, "expirationDate"),
            "underlying_security": _node_text(
                txn, "underlyingSecurity/underlyingSecurityTitle"
            ),
            "underlying_shares": _number(
                _node_text(txn, "underlyingSecurity/underlyingSecurityShares")
            ),
        })

    return row


def parse_form4_xml(xml_text: str | bytes) -> dict:
    """Parse a raw SEC Form 4 ownership XML document."""
    root = ET.fromstring(xml_text)

    issuer_el = root.find("issuer")
    issuer = {
        "cik": _node_text(issuer_el, "issuerCik"),
        "name": _node_text(issuer_el, "issuerName"),
        "ticker": _node_text(issuer_el, "issuerTradingSymbol"),
    }

    owners = []
    for owner in root.findall("reportingOwner"):
        ident = owner.find("reportingOwnerId")
        rel = owner.find("reportingOwnerRelationship")
        owners.append({
            "cik": _node_text(ident, "rptOwnerCik"),
            "name": _node_text(ident, "rptOwnerName"),
            "is_director": _node_bool(rel, "isDirector"),
            "is_officer": _node_bool(rel, "isOfficer"),
            "is_ten_percent_owner": _node_bool(rel, "isTenPercentOwner"),
            "is_other": _node_bool(rel, "isOther"),
            "officer_title": _node_text(rel, "officerTitle"),
            "other_text": _node_text(rel, "otherText"),
        })

    transactions = []
    for txn in root.findall(".//nonDerivativeTransaction"):
        transactions.append(_transaction_row(txn, "non_derivative"))
    for txn in root.findall(".//derivativeTransaction"):
        transactions.append(_transaction_row(txn, "derivative"))

    footnotes = {}
    for footnote in root.findall(".//footnotes/footnote"):
        footnote_id = footnote.attrib.get("id")
        if footnote_id:
            footnotes[footnote_id] = " ".join((footnote.text or "").split())

    return {
        "document_type": _node_text(root, "documentType"),
        "period_of_report": _node_text(root, "periodOfReport"),
        "issuer": issuer,
        "reporting_owners": owners,
        "aff10b5_1": _node_bool(root, "aff10b5One"),
        "transactions": transactions,
        "footnotes": footnotes,
    }


def _raw_document_name(primary_document: str) -> str:
    """Return the raw XML path from an SEC rendered XSL primary document path."""
    primary = (primary_document or "").strip()
    if primary.startswith("xsl") and "/" in primary:
        return primary.split("/", 1)[1]
    return primary


def _fetch_form4_xml(base_url: str, primary_document: str) -> tuple[str, str]:
    """Fetch the raw Form 4 XML, falling back to the filing index JSON."""
    candidates = []
    raw_name = _raw_document_name(primary_document)
    if raw_name and raw_name.lower().endswith(".xml"):
        candidates.append((base_url + raw_name, raw_name))

    for url, name in candidates:
        try:
            resp = requests.get(url, headers=SEC_HEADERS, timeout=30)
            if resp.ok and resp.text.lstrip().startswith("<"):
                return name, resp.text
        except requests.RequestException:
            pass

    index_resp = requests.get(base_url + "index.json", headers=SEC_HEADERS, timeout=30)
    index_resp.raise_for_status()
    for item in index_resp.json().get("directory", {}).get("item", []):
        name = item.get("name", "")
        if name.lower().endswith(".xml") and not name.lower().startswith("xsl"):
            resp = requests.get(base_url + name, headers=SEC_HEADERS, timeout=30)
            if resp.ok and resp.text.lstrip().startswith("<"):
                return name, resp.text

    raise ValueError("no raw Form 4 XML found in filing")


def build_insider_filings(
    symbol: str,
    limit: int = 10,
    days: int = 90,
    include_amendments: bool = True,
) -> dict:
    """Fetch recent Form 4 filings and parse their ownership transactions."""
    ticker = symbol.strip().upper()
    if not ticker:
        raise ValueError("symbol is required")

    filing_limit = max(1, min(int(limit), 50))
    day_limit = max(0, int(days))
    cik, company_name = get_cik_and_name(ticker)
    submissions = get_submissions(cik)
    recent = submissions.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    if not forms:
        return {
            "symbol": ticker,
            "name": company_name,
            "cik": cik,
            "days": day_limit,
            "count": 0,
            "filings": [],
        }

    cutoff = (
        (date.today() - timedelta(days=day_limit)).isoformat()
        if day_limit > 0
        else None
    )
    cik_number = int(cik)
    filings = []

    for i in range(len(forms)):
        form = forms[i]
        if form != "4" and not (include_amendments and form == "4/A"):
            continue

        filed = recent["filingDate"][i]
        if cutoff and filed < cutoff:
            continue

        accession = recent["accessionNumber"][i]
        accession_dir = accession.replace("-", "")
        primary = recent.get("primaryDocument", [""])[i]
        base_url = ARCHIVE_URL.format(cik=cik_number, accession=accession_dir)
        filing_url = base_url + primary if primary else base_url

        filing = {
            "symbol": ticker,
            "issuer_name": company_name,
            "filed": filed,
            "period": recent.get("reportDate", [""])[i],
            "form": form,
            "accession": accession,
            "filing_url": filing_url,
            "xml_url": None,
            "reporting_owners": [],
            "owner_names": [],
            "aff10b5_1": False,
            "transactions": [],
            "footnotes": {},
        }

        try:
            xml_name, xml_text = _fetch_form4_xml(base_url, primary)
            parsed = parse_form4_xml(xml_text)
            filing["xml_url"] = base_url + xml_name
            filing["issuer_name"] = parsed["issuer"].get("name") or company_name
            filing["period"] = parsed["period_of_report"] or filing["period"]
            filing["reporting_owners"] = parsed["reporting_owners"]
            filing["owner_names"] = [
                owner["name"] for owner in parsed["reporting_owners"] if owner.get("name")
            ]
            filing["aff10b5_1"] = parsed["aff10b5_1"]
            filing["transactions"] = parsed["transactions"]
            filing["footnotes"] = parsed["footnotes"]
        except Exception as exc:
            filing["error"] = f"{type(exc).__name__}: {exc}"

        filings.append(filing)
        if len(filings) >= filing_limit:
            break
        if len(forms) > 1:
            time.sleep(0.12)

    return {
        "symbol": ticker,
        "name": company_name,
        "cik": cik,
        "days": day_limit,
        "count": len(filings),
        "filings": filings,
    }


@server.tool()
async def get_insider_filings(
    symbol: str,
    limit: int = 10,
    days: int = 90,
    include_amendments: bool = True,
) -> str:
    """Recent SEC Form 4 insider filings with parsed transactions and owners.

    symbol: stock ticker, e.g. AAPL. limit: 1-50 most recent filings (default 10).
    days: lookback window in days (default 90; 0 = no date cutoff).
    include_amendments: include Form 4/A amendments (default true).
    """
    try:
        data = build_insider_filings(
            symbol,
            limit=limit,
            days=days,
            include_amendments=include_amendments,
        )
        return _ok(data)
    except Exception as exc:
        return _err(f"get_insider_filings failed: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch recent SEC Form 4 insider filings for a ticker."
    )
    parser.add_argument("symbol")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--no-amendments", action="store_true")
    args = parser.parse_args(argv)

    try:
        data = build_insider_filings(
            args.symbol,
            limit=args.limit,
            days=args.days,
            include_amendments=not args.no_amendments,
        )
    except Exception as exc:
        print(f"insider_filings: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(data, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
