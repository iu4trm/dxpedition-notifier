import os
import xml.etree.ElementTree as ET

import requests

from locators import normalize_locator

QRZ_XML_URL = "https://xmldata.qrz.com/xml/current/"
QRZ_USER_AGENT = "DXpedition-Notifier/0.5"
QRZ_TIMEOUT_SECONDS = 10

_SESSION_KEY: str | None = None
_LOCATOR_CACHE: dict[str, str] = {}


class QRZLookupError(RuntimeError):
    pass


def _child(parent: ET.Element | None, name: str) -> ET.Element | None:
    if parent is None:
        return None
    return next(
        (
            element
            for element in parent
            if element.tag.rsplit("}", 1)[-1] == name
        ),
        None,
    )


def _text(parent: ET.Element | None, name: str) -> str:
    element = _child(parent, name)
    return (element.text or "").strip() if element is not None else ""


def _post_xml(data: dict[str, str]) -> ET.Element:
    try:
        response = requests.post(
            QRZ_XML_URL,
            data=data,
            headers={"User-Agent": QRZ_USER_AGENT},
            timeout=QRZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as err:
        raise QRZLookupError("QRZ API request failed.") from err

    try:
        return ET.fromstring(response.content)
    except ET.ParseError as err:
        raise QRZLookupError("QRZ API returned invalid XML.") from err


def _login() -> str:
    username = os.getenv("QRZ_USERNAME", "").strip()
    password = os.getenv("QRZ_PASSWORD", "")
    if not username or not password:
        return ""

    root = _post_xml({
        "username": username,
        "password": password,
        "agent": QRZ_USER_AGENT,
    })
    session = _child(root, "Session")
    key = _text(session, "Key")
    if key:
        return key

    error = _text(session, "Error") or _text(session, "Message")
    if error:
        raise QRZLookupError(f"QRZ login failed: {error}")
    raise QRZLookupError("QRZ login response did not contain a session key.")


def resolve_qrz_locator(callsign: str) -> str:
    global _SESSION_KEY

    call = callsign.strip().upper()
    if not call:
        return ""
    if call in _LOCATOR_CACHE:
        return _LOCATOR_CACHE[call]
    if not os.getenv("QRZ_USERNAME", "").strip() or not os.getenv("QRZ_PASSWORD", ""):
        return ""

    for attempt in range(2):
        if not _SESSION_KEY:
            _SESSION_KEY = _login()
        if not _SESSION_KEY:
            return ""

        root = _post_xml({"s": _SESSION_KEY, "callsign": call})
        session = _child(root, "Session")
        error = _text(session, "Error")
        if error:
            if attempt == 0 and "session" in error.lower():
                _SESSION_KEY = None
                continue
            raise QRZLookupError(f"QRZ callsign lookup failed: {error}")

        record = _child(root, "Callsign")
        locator = normalize_locator(_text(record, "grid"))
        result = locator or ""
        _LOCATOR_CACHE[call] = result
        return result

    raise QRZLookupError("QRZ session could not be renewed.")
