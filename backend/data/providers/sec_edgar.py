"""SEC EDGAR: company filings (no API key).

EDGAR's fair-access policy requires every client to send a User-Agent naming
the operator and a contact e-mail address, and to stay under 10 requests per
second. The client refuses to start without ``SEC_EDGAR_USER_AGENT`` and is rate
limited (``ai.sec_edgar.requests_per_second``, default 5).

Endpoints used:

* ``www.sec.gov/files/company_tickers.json``: ticker -> CIK;
* ``data.sec.gov/submissions/CIK##########.json``: the company's recent filings
  (EDGAR lists about the last 1,000 filings or year here; older pages are not
  read);
* ``www.sec.gov/Archives/edgar/data/<cik>/<accession>/<document>``: a filing's
  primary document (fetched only for sentiment scoring, size-capped).

Point in time: a filing is public from its EDGAR acceptance time.
``acceptanceDateTime`` is written like UTC ("...Z") but EDGAR's filing indexes
show the same clock time as US/Eastern; it is read as Eastern, which is never
earlier than the true time under either reading.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from typing import Any

import httpx

from backend.core.calendar import NY
from backend.core.errors import ConfigurationError, ProviderError
from backend.data.providers.http import ProviderHTTPClient

PROVIDER = "sec_edgar"
_ACCESSION = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_DOCUMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
_DOCUMENT_PATH = re.compile(
    r"^/Archives/edgar/data/\d{1,10}/\d{18}/[A-Za-z0-9][A-Za-z0-9._-]{0,200}$"
)
USER_AGENT_HELP = (
    "SEC EDGAR requires SEC_EDGAR_USER_AGENT: your organisation or name and a contact "
    "e-mail address, e.g. SEC_EDGAR_USER_AGENT='Example Corp ops@example.com'. "
    "No API key is needed. See docs/SETUP.md."
)


@dataclass(frozen=True)
class FilingRecord:
    cik: str
    accession_number: str
    form: str
    filing_date: date
    report_date: date | None
    accepted_at: datetime  # UTC
    items: tuple[str, ...]
    primary_document: str | None
    description: str | None

    @property
    def available_at(self) -> datetime:
        return self.accepted_at

    def document_path(self) -> str | None:
        return document_path(self.cik, self.accession_number, self.primary_document)


def document_path(cik: str, accession_number: str, primary_document: str | None) -> str | None:
    if not primary_document:
        return None
    return f"/Archives/edgar/data/{int(cik)}/{accession_number.replace('-', '')}/{primary_document}"


def parse_acceptance(value: str) -> datetime:
    """EDGAR acceptance time, read as US/Eastern (see the module docstring), in UTC."""
    raw = value.strip().removesuffix("Z")
    raw = raw.split(".")[0]
    local = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=NY)
    return local.astimezone(UTC)


def _date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_submissions(payload: dict[str, Any], forms: set[str] | None = None) -> list[FilingRecord]:
    """Filings from a submissions document, optionally only the given forms."""
    cik = str(payload.get("cik", "")).zfill(10)
    recent = (payload.get("filings") or {}).get("recent") or {}
    accessions = recent.get("accessionNumber") or []
    out = []
    for i, accession in enumerate(accessions):

        def col(name: str, i: int = i) -> Any:
            values = recent.get(name) or []
            return values[i] if i < len(values) else None

        form = str(col("form") or "").strip()
        if forms is not None and form not in forms and form.removesuffix("/A") not in forms:
            continue
        filed = _date(col("filingDate"))
        accepted_raw = col("acceptanceDateTime")
        if not _ACCESSION.match(str(accession)) or filed is None or not accepted_raw:
            continue
        try:
            accepted = parse_acceptance(str(accepted_raw))
        except ValueError:
            continue
        document = str(col("primaryDocument") or "").strip() or None
        if document is not None and not _DOCUMENT.match(document):
            document = None
        items = tuple(i.strip() for i in str(col("items") or "").split(",") if i.strip())
        out.append(
            FilingRecord(
                cik=cik,
                accession_number=str(accession),
                form=form,
                filing_date=filed,
                report_date=_date(col("reportDate")),
                accepted_at=accepted,
                items=items,
                primary_document=document,
                description=(str(col("primaryDocDescription") or "").strip() or None),
            )
        )
    return out


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "head", "title"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIP:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(document: str) -> str:
    if "<" not in document:
        return re.sub(r"\s+", " ", document).strip()
    parser = _TextExtractor()
    parser.feed(document)
    parser.close()
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


class SecEdgarClient:
    name = PROVIDER

    def __init__(
        self,
        user_agent: str | None,
        *,
        base_url: str = "https://www.sec.gov",
        data_url: str = "https://data.sec.gov",
        requests_per_second: float = 5.0,
        timeout: float = 30.0,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        if not user_agent:
            raise ConfigurationError(USER_AGENT_HELP)
        kwargs: dict[str, Any] = {
            "headers": {"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            # One budget per host; together they stay under SEC's 10 requests/second.
            "rate_per_minute": requests_per_second * 60 / 2,
            "timeout": timeout,
            "max_retries": max_retries,
            "transport": transport,
        }
        if sleep is not None:
            kwargs["sleep"] = sleep
        self.base_url = base_url
        self._www = ProviderHTTPClient(PROVIDER, base_url, **kwargs)
        self._data = ProviderHTTPClient(PROVIDER, data_url, **kwargs)
        self._tickers: dict[str, str] | None = None

    def close(self) -> None:
        self._www.close()
        self._data.close()

    def __enter__(self) -> SecEdgarClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def company_tickers(self) -> dict[str, str]:
        """Ticker -> 10-digit CIK (EDGAR writes class shares as BRK-B; both forms map)."""
        if self._tickers is None:
            payload = self._www.get_json("/files/company_tickers.json")
            if not isinstance(payload, dict):
                raise ProviderError(PROVIDER, "unexpected company_tickers.json format")
            out: dict[str, str] = {}
            for row in payload.values():
                try:
                    ticker = str(row["ticker"]).upper()
                    cik = str(int(row["cik_str"])).zfill(10)
                except (KeyError, TypeError, ValueError):
                    continue
                out.setdefault(ticker, cik)
                out.setdefault(ticker.replace("-", "."), cik)
            self._tickers = out
        return self._tickers

    def cik_for(self, symbol: str) -> str | None:
        return self.company_tickers().get(symbol.upper())

    def recent_filings(self, cik: str, forms: set[str] | None = None) -> list[FilingRecord]:
        if not re.fullmatch(r"\d{1,10}", cik):
            raise ValueError(f"invalid CIK {cik!r}")
        payload = self._data.get_json(f"/submissions/CIK{cik.zfill(10)}.json")
        if not isinstance(payload, dict):
            raise ProviderError(PROVIDER, "unexpected submissions format")
        return parse_submissions(payload, forms)

    def document_text(self, path: str, max_bytes: int) -> tuple[str, bool]:
        """Plain text of a filing document (at most ``max_bytes`` downloaded)."""
        if not _DOCUMENT_PATH.match(path):
            raise ValueError("not an EDGAR archive document path")
        body, truncated = self._www.get_text(path, max_bytes=max_bytes)
        return html_to_text(body), truncated


def document_url(base_url: str, filing: FilingRecord) -> str | None:
    path = filing.document_path()
    return None if path is None else base_url.rstrip("/") + path
