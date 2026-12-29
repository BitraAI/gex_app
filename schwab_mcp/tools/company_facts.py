"""get_company_facts — SEC quarterly income statement, changes, and latest filings."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date

import pandas as pd
import requests

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from schwab_mcp.core import _err, _ok, server  # noqa: E402

SEC_HEADERS = {"User-Agent": "Mozilla/5.0"}
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
INSIDER_FORMS = {"3", "4", "5", "144"}

# Preferred us-gaap tags for each income-statement line item, in order.
INCOME_STATEMENT_TAGS = [
    ("Revenue", [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ]),
    ("Cost of revenue", [
        "CostOfGoodsAndServicesSold",
        "CostOfRevenue",
        "CostOfGoodsSold",
        "CostOfServices",
    ]),
    ("Gross profit", ["GrossProfit"]),
    ("Research and development", ["ResearchAndDevelopmentExpense"]),
    ("Selling, general and administrative", [
        "SellingGeneralAndAdministrativeExpense",
        "GeneralAndAdministrativeExpense",
    ]),
    ("Operating expenses", ["OperatingExpenses"]),
    ("Operating income", ["OperatingIncomeLoss"]),
    ("Interest expense", ["InterestExpense", "InterestExpenseDebt"]),
    ("Non-operating income (expense)", [
        "NonoperatingIncomeExpense",
        "OtherNonoperatingIncomeExpense",
    ]),
    ("Income before tax", [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
    ]),
    ("Income tax expense", ["IncomeTaxExpenseBenefit"]),
    ("Net income", ["NetIncomeLoss", "ProfitLoss"]),
    ("EPS - basic", ["EarningsPerShareBasic"]),
    ("EPS - diluted", ["EarningsPerShareDiluted"]),
    ("Weighted avg shares - diluted", ["WeightedAverageNumberOfDilutedSharesOutstanding"]),
]


def get_cik_and_name(ticker: str) -> tuple[str, str]:
    """Look up a ticker's padded CIK and company name from the SEC."""
    resp = requests.get(TICKERS_URL, headers=SEC_HEADERS, timeout=30)
    resp.raise_for_status()

    for entry in resp.json().values():
        if entry.get("ticker", "").upper() == ticker.upper():
            cik = str(entry["cik_str"]).zfill(10)
            return cik, entry["title"]

    raise ValueError(f"Could not find CIK/name for ticker {ticker}")


def fetch_company_facts(cik: str) -> dict:
    """Fetch all XBRL company facts for a padded CIK."""
    url = COMPANY_FACTS_URL.format(cik=cik)
    resp = requests.get(url, headers=SEC_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.json()


def get_submissions(cik: str) -> dict:
    """Fetch SEC filing metadata for a padded CIK."""
    url = SUBMISSIONS_URL.format(cik=cik)
    resp = requests.get(url, headers=SEC_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.json()


def build_filings_table(
    cik: str,
    limit: int = 10,
    include_insider: bool = False,
) -> pd.DataFrame:
    """Return a DataFrame of the latest SEC filings for a CIK."""
    submissions = get_submissions(cik)
    recent = submissions.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    if not forms:
        return pd.DataFrame()

    rows = []
    cik_number = int(cik)
    for i in range(len(forms)):
        form = forms[i]
        if not include_insider and form in INSIDER_FORMS:
            continue

        accession = recent["accessionNumber"][i].replace("-", "")
        primary = recent.get("primaryDocument", [""])[i]
        base_url = f"https://www.sec.gov/Archives/edgar/data/{cik_number}/{accession}/"
        rows.append({
            "Date": recent["filingDate"][i],
            "Form": form,
            "Period": recent.get("reportDate", [""])[i],
            "Description": recent.get("primaryDocDescription", [""])[i],
            "URL": base_url + primary if primary else base_url,
        })
        if len(rows) >= limit:
            break

    return pd.DataFrame(rows)


def _iter_tag_items(facts: dict, tag: str):
    us_gaap = facts.get("facts", facts).get("us-gaap", {})
    units = us_gaap.get(tag, {}).get("units", {})
    for unit, values in units.items():
        for item in values:
            yield unit, item


def _duration_days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def quarterly_duration_facts(facts: dict, tag: str) -> dict:
    """Return {end_date: (start_date, value, unit)} for each quarter.

    Direct values come from ~3-month duration facts. Q4 values that are not
    reported directly are derived as annual 10-K minus the 9-month YTD value.
    """
    direct: dict[str, tuple[str, float, str, str]] = {}
    annual: dict[str, tuple[str, float, str, str]] = {}
    ytd9: dict[str, tuple[str, float, str, str]] = {}

    for unit, item in _iter_tag_items(facts, tag):
        form = item.get("form", "")
        start = item.get("start")
        end = item.get("end")
        value = item.get("val")
        if not start or not end or value is None:
            continue

        days = _duration_days(start, end)
        filed = item.get("filed", "")

        if form.startswith("10-") and 80 <= days <= 100:
            previous = direct.get(end)
            if previous is None or filed > previous[3]:
                direct[end] = (start, value, unit, filed)

        if form.startswith("10-K") and item.get("fp") == "FY" and 340 <= days <= 380:
            previous = annual.get(end)
            if previous is None or filed > previous[3]:
                annual[end] = (start, value, unit, filed)

        if form.startswith("10-Q") and 250 <= days <= 300:
            previous = ytd9.get(end)
            if previous is None or filed > previous[3]:
                ytd9[end] = (start, value, unit, filed)

    # Derive Q4 from the annual 10-K and 9-month year-to-date values.
    # Most flow items are additive, but weighted-average share counts are
    # time-weighted averages, so use the weighted-average formula for those.
    is_weighted_average_shares = "WeightedAverage" in tag and "Shares" in tag

    for end, (start, value, unit, filed) in annual.items():
        if end in direct:
            continue

        best = None
        for y_end, (y_start, y_value, y_unit, _) in ytd9.items():
            if y_end >= end or y_unit != unit:
                continue
            if abs((date.fromisoformat(start) - date.fromisoformat(y_start)).days) > 7:
                continue
            gap = (date.fromisoformat(end) - date.fromisoformat(y_end)).days
            if 70 <= gap <= 110 and (best is None or y_end > best[0]):
                best = (y_end, y_value, y_start)

        if best is None:
            continue

        y_end, y_value, y_start = best
        if is_weighted_average_shares:
            total_days = _duration_days(start, end)
            ytd_days = _duration_days(y_start, y_end)
            q4_days = total_days - ytd_days
            if q4_days > 0:
                q4_value = (value * total_days - y_value * ytd_days) / q4_days
                direct[end] = (None, q4_value, unit, filed)
        else:
            direct[end] = (None, value - y_value, unit, filed)

    return {end: (start, value, unit) for end, (start, value, unit, _) in direct.items()}


def build_quarterly_income_statement(facts: dict, max_periods: int = 8) -> pd.DataFrame:
    """Build a quarterly income statement DataFrame from SEC XBRL company facts."""
    tag_data = {}
    for label, tags in INCOME_STATEMENT_TAGS:
        for tag in tags:
            data = quarterly_duration_facts(facts, tag)
            if data:
                tag_data[tag] = data

    all_ends = sorted({end for data in tag_data.values() for end in data}, reverse=True)
    if not all_ends:
        return pd.DataFrame()

    latest_end = all_ends[0]

    records = []
    for label, tags in INCOME_STATEMENT_TAGS:
        chosen_tag = next(
            (tag for tag in tags if latest_end in tag_data.get(tag, {})),
            None,
        )
        if chosen_tag is None:
            continue

        data = tag_data[chosen_tag]
        row = {"Line item": label, "Tag": chosen_tag}
        for end in all_ends[:max_periods]:
            entry = data.get(end)
            row[end] = entry[1] if entry else None
        records.append(row)

    if not records:
        return pd.DataFrame()

    df = pd.DataFrame(records)
    period_cols = [c for c in df.columns if c not in ("Line item", "Tag")]
    df = df[["Line item", *period_cols, "Tag"]]
    return df


def format_value(label: str, value: float | None) -> str:
    if value is None:
        return ""
    if "EPS" in label:
        return f"{value:.2f}"
    if "shares" in label:
        return f"{value / 1e9:,.2f}B"

    sign = "-" if value < 0 else ""
    absolute = abs(value)
    if absolute >= 1e9:
        return f"{sign}${absolute / 1e9:,.2f}B"
    if absolute >= 1e6:
        return f"{sign}${absolute / 1e6:,.2f}M"
    return f"{sign}${absolute:,.0f}"


def _table_value(df: pd.DataFrame, label: str, column: str | None) -> float | None:
    if column is None:
        return None
    row = df.loc[df["Line item"] == label]
    if row.empty:
        return None
    value = row.iloc[0].get(column)
    if pd.isna(value):
        return None
    return float(value)


def _pct_change(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None or previous == 0:
        return None
    return (current - previous) / abs(previous) * 100


def _year_ago_column(period_cols: list[str], latest_col: str) -> str | None:
    latest = date.fromisoformat(latest_col)
    best = None
    for col in period_cols[1:]:
        days_apart = (latest - date.fromisoformat(col)).days
        delta = abs(days_apart - 365)
        if delta <= 45 and (best is None or delta < best[0]):
            best = (delta, col)
    return best[1] if best else None


def _comparison_phrase(
    latest: float | None,
    previous: float | None,
    previous_label: str,
    item_label: str,
    include_latest: bool = True,
) -> str | None:
    if latest is None or previous is None:
        return None
    pct = _pct_change(latest, previous)
    if pct is None:
        return None
    if abs(pct) < 0.05:
        if include_latest:
            return (
                f"was flat at {format_value(item_label, latest)} "
                f"versus {format_value(item_label, previous)} {previous_label}"
            )
        return f"was flat from {format_value(item_label, previous)} {previous_label}"
    verb = "rose" if pct > 0 else "fell"
    target = f" to {format_value(item_label, latest)}" if include_latest else ""
    return (
        f"{verb} {abs(pct):.1f}%{target} "
        f"from {format_value(item_label, previous)} {previous_label}"
    )


def _margin_sentence(
    df: pd.DataFrame,
    latest_col: str,
    prior_col: str,
    yoy_col: str | None,
) -> str | None:
    revenue = _table_value(df, "Revenue", latest_col)
    gross = _table_value(df, "Gross profit", latest_col)
    if revenue is None or gross is None or revenue == 0:
        return None

    latest_margin = gross / revenue * 100
    parts = [f"Gross margin was {latest_margin:.1f}%"]
    comparisons = [
        (prior_col, "in the prior quarter"),
        (yoy_col, "a year earlier"),
    ]
    for col, timing in comparisons:
        if col is None:
            continue
        rev = _table_value(df, "Revenue", col)
        gp = _table_value(df, "Gross profit", col)
        if rev is None or gp is None or rev == 0:
            continue

        margin = gp / rev * 100
        change = latest_margin - margin
        if abs(change) < 0.05:
            parts.append(f"flat versus {timing}")
        else:
            direction = "up" if change > 0 else "down"
            parts.append(
                f"{direction} {abs(change):.1f} percentage points "
                f"from {margin:.1f}% {timing}"
            )

    if len(parts) == 1:
        return parts[0] + "."
    if len(parts) == 2:
        return f"{parts[0]}, {parts[1]}."
    return f"{parts[0]}, {parts[1]}, and {parts[2]}."


def build_change_sentences(income_statement: pd.DataFrame) -> list[str]:
    """Build plain-English comparisons for the latest quarter."""
    period_cols = [c for c in income_statement.columns if c not in ("Line item", "Tag")]
    if len(period_cols) < 2:
        return []

    latest_col = period_cols[0]
    prior_col = period_cols[1]
    yoy_col = _year_ago_column(period_cols, latest_col)

    labels = [
        "Revenue",
        "Cost of revenue",
        "Gross profit",
        "Operating expenses",
        "Operating income",
        "Net income",
        "EPS - diluted",
    ]

    sentences = []
    for label in labels:
        latest = _table_value(income_statement, label, latest_col)
        prior = _table_value(income_statement, label, prior_col)
        yoy = _table_value(income_statement, label, yoy_col)

        phrases = []
        qoq_phrase = _comparison_phrase(latest, prior, "in the prior quarter", label)
        if qoq_phrase:
            phrases.append(qoq_phrase)

        yoy_phrase = _comparison_phrase(
            latest, yoy, "a year earlier", label, include_latest=False
        )
        if yoy_phrase:
            phrases.append(yoy_phrase)

        if phrases:
            sentences.append(f"{label} {' and '.join(phrases)}.")

        if label == "Gross profit":
            margin = _margin_sentence(income_statement, latest_col, prior_col, yoy_col)
            if margin:
                sentences.append(margin)

    return sentences


@server.tool()
async def get_company_facts(
    symbol: str,
    quarters: int = 8,
    filings: int = 10,
    include_insider: bool = False,
) -> str:
    """Quarterly income statement, latest-quarter changes, and latest SEC filings.

    symbol: stock ticker, e.g. AAPL. quarters: 1-20 most recent quarters.
    filings: 1-50 latest SEC filings. include_insider: include Form 3/4/5/144
    insider filings.
    """
    try:
        ticker = symbol.strip().upper()
        if not ticker:
            return _err("symbol is required")

        quarter_limit = max(1, min(int(quarters), 20))
        filing_limit = max(1, min(int(filings), 50))

        cik, name = get_cik_and_name(ticker)
        facts = fetch_company_facts(cik)
        income_statement = build_quarterly_income_statement(
            facts, max_periods=quarter_limit
        )
        if income_statement.empty:
            return _err(f"no quarterly income statement facts found for {ticker}")

        periods = [
            col for col in income_statement.columns if col not in ("Line item", "Tag")
        ]

        rows = []
        for _, row in income_statement.iterrows():
            label = row["Line item"]
            values = {}
            display = {}
            for period in periods:
                value = row.get(period)
                value = None if pd.isna(value) else value
                values[period] = value
                display[period] = format_value(label, value)
            rows.append({
                "line_item": label,
                "tag": row.get("Tag"),
                "values": values,
                "display": display,
            })

        change_sentences = build_change_sentences(income_statement)

        filings_df = build_filings_table(
            cik, limit=filing_limit, include_insider=include_insider
        )
        latest_filings = []
        for _, row in filings_df.iterrows():
            latest_filings.append({
                "date": row["Date"],
                "form": row["Form"],
                "period": row["Period"],
                "description": row["Description"],
                "url": row["URL"],
            })

        return _ok({
            "symbol": ticker,
            "name": name,
            "cik": cik,
            "periods": periods,
            "income_statement": rows,
            "what_changed": change_sentences,
            "latest_filings": latest_filings,
        })
    except Exception as e:
        return _err(f"get_company_facts failed: {type(e).__name__}: {e}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Print quarterly income statement data from SEC XBRL company facts."
    )
    parser.add_argument("ticker", help="Stock ticker symbol, e.g. AAPL")
    parser.add_argument(
        "--quarters",
        type=int,
        default=8,
        help="Number of most recent quarters to show (default: 8)",
    )
    parser.add_argument(
        "--filings",
        type=int,
        default=10,
        help="Number of latest SEC filings to show (default: 10)",
    )
    parser.add_argument(
        "--include-insider",
        action="store_true",
        help="Include Form 3/4/5/144 insider filings",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    ticker = args.ticker.upper()
    cik, name = get_cik_and_name(ticker)
    print(f"{name} ({ticker}) - CIK {cik}")

    facts = fetch_company_facts(cik)
    income_statement = build_quarterly_income_statement(facts, max_periods=args.quarters)

    if income_statement.empty:
        print("No quarterly income statement facts found.")
        return

    display = income_statement.copy()
    for col in display.columns:
        if col in ("Line item", "Tag"):
            continue
        display[col] = [
            format_value(label, value)
            for label, value in zip(display["Line item"], income_statement[col])
        ]

    pd.set_option("display.max_columns", None)
    pd.set_option("display.width", 200)
    print(display.drop(columns=["Tag"]).to_string(index=False))

    print("\nWhat changed in the latest quarter:")
    changes = build_change_sentences(income_statement)
    if not changes:
        print("Not enough quarterly data to compare.")
    else:
        for sentence in changes:
            print(sentence)

    print("\nLatest filings:")
    filings = build_filings_table(
        cik,
        limit=args.filings,
        include_insider=args.include_insider,
    )
    if filings.empty:
        print("No filings found.")
    else:
        for row in filings.itertuples(index=False):
            description = row.Description or row.Form
            print(
                f"  {row.Date}  {row.Form:<8} {row.Period:<10} "
                f"{description:<26} {row.URL}"
            )


if __name__ == "__main__":
    main()
