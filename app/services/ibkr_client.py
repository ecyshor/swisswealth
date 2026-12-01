"""Interactive Brokers Flex Web Service v3 client."""

from __future__ import annotations

import time
from datetime import date, timedelta

import httpx
from lxml import etree

BASE = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
USER_AGENT = "swisswealth/1.0"
# "statement generation in progress" / transient server-busy codes
IN_PROGRESS = {"1001", "1004", "1005", "1006", "1007", "1008", "1009", "1019", "1021"}


class IbkrError(RuntimeError):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(f"IBKR Flex error{f' {code}' if code else ''}: {message}")
        self.code = code


def _error(root: etree._Element) -> tuple[str | None, str]:
    code = (root.findtext("ErrorCode") or "").strip() or None
    return code, (root.findtext("ErrorMessage") or "unknown error").strip()


def _parse(content: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    try:
        return etree.fromstring(content, parser)
    except etree.XMLSyntaxError as e:
        raise IbkrError(f"unparseable response ({e})") from e


def fetch_statement(
    token: str,
    query_id: str,
    from_date: date | None = None,
    to_date: date | None = None,
    *,
    client: httpx.Client | None = None,
    max_wait: float = 60.0,
    sleep=time.sleep,
) -> bytes:
    """Request a Flex statement and poll until ready. Returns the raw FlexQueryResponse XML."""
    # If exactly one of from_date/to_date is given, fill the other
    # IBKR requires both or neither
    if from_date is None and to_date is not None:
        from_date = to_date - timedelta(days=365)
    elif from_date is not None and to_date is None:
        to_date = date.today() - timedelta(days=1)

    own = client is None
    http = client or httpx.Client(timeout=30.0)
    headers = {"User-Agent": USER_AGENT}
    try:
        params = {"t": token, "q": query_id, "v": "3"}
        if from_date is not None and to_date is not None:
            params["fd"] = from_date.strftime("%Y%m%d")
            params["td"] = to_date.strftime("%Y%m%d")
        r = http.get(f"{BASE}/SendRequest", params=params, headers=headers)
        r.raise_for_status()
        root = _parse(r.content)
        if (root.findtext("Status") or "").strip() != "Success":
            code, msg = _error(root)
            raise IbkrError(msg, code)
        ref = (root.findtext("ReferenceCode") or "").strip()
        if not ref:
            raise IbkrError("no ReferenceCode in response")
        url = (root.findtext("Url") or "").strip() or f"{BASE}/GetStatement"

        waited, delay = 0.0, 1.0
        while True:
            r = http.get(url, params={"t": token, "q": ref, "v": "3"}, headers=headers)
            r.raise_for_status()
            root = _parse(r.content)
            if root.tag == "FlexQueryResponse":
                return r.content
            code, msg = _error(root)
            if code in IN_PROGRESS and waited < max_wait:
                sleep(delay)
                waited += delay
                delay = min(delay * 2, 10.0)
                continue
            raise IbkrError(msg, code)
    finally:
        if own:
            http.close()
