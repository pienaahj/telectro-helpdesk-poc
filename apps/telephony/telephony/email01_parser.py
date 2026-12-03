"""Parse the current sender's EMAIL-01 submission from decoded MIME text."""

import re
from dataclasses import dataclass, field
from enum import StrEnum
from html.parser import HTMLParser
from types import MappingProxyType

MAX_BODY_LENGTH = 64 * 1024
MAX_BODY_LINES = 1000

LABELS = {
    "Request Type": "request_type",
    "Customer": "customer",
    "Site / Location": "location",
    "Service Area": "service_area",
    "Affected Equipment / Service": "equipment",
    "Description of Fault or Service Required": "description",
    "Business Impact": "business_impact",
    "Required By (if applicable)": "required_by",
    "Contact Person": "contact_person",
    "Contact Number": "contact_number",
    "Additional Information": "additional_information",
}
_LABEL_KEYS = {label.casefold(): key for label, key in LABELS.items()}
_NARRATIVE = {"description", "business_impact", "additional_information"}
_DASHES = str.maketrans("‐‑‒–—−", "------")
_FORWARDED_SUBJECT = re.compile(r"^\s*(?:fw|fwd)\s*:", re.IGNORECASE)
_SUBJECT = re.compile(r"^\s*EMAIL-01\s*(?:\||$)", re.IGNORECASE)
_MARKER = re.compile(r"(begin|end)\s+email[\s-]*0?1", re.IGNORECASE)
_MARKERS = {"--- begin email-01 ---": "begin", "--- end email-01 ---": "end"}
_QUOTE_INTRO = re.compile(r"^On\s+.+\bwrote:\s*$", re.IGNORECASE)
_FORWARD_INTRO = re.compile(
    r"^-*\s*(?:(?:begin\s+)?forwarded message|original message)\s*:?[\s-]*$",
    re.IGNORECASE,
)
_FORWARD_HEADER = re.compile(r"^(from|sent|date|to|cc|subject):", re.IGNORECASE)

# Published identifiers are assigned explicitly. Future additions must not
# reuse a published identifier, including one removed from a later guide.
SERVICE_AREA_IDS = MappingProxyType({
    "1": "PABX",
    "2": "Internet Connection",
    "3": "CCTV",
    "4": "SIM",
    "5": "Data Request",
    "6": None,
})
CANONICAL_SERVICE_AREAS = frozenset({
    "PABX", "Internet Connection", "CCTV", "SIM", "Data Request",
    "Routing", "Faults", "Quotes & Site Surveys", "Other",
})
_AREA_NAMES = {
    **{name.casefold(): name for name in CANONICAL_SERVICE_AREAS},
    "pabx / telephone systems": "PABX",
    "internet connection / connectivity": "Internet Connection",
    "cctv / security cameras": "CCTV",
    "sim / mobile connectivity": "SIM",
    "telephone": "PABX",
    "telephone systems": "PABX",
    "internet": "Internet Connection",
    "fibre": "Internet Connection",
    "fiber": "Internet Connection",
    "security cameras": "CCTV",
    "mobile connectivity": "SIM",
    "sim card": "SIM",
    "not sure": None,
    "unresolved / not sure": None,
}
REQUEST_TYPES = MappingProxyType({"fault report": "Faults", "service request": "Service Request"})


class FindingStatus(StrEnum):
    MISSING = "missing"
    INVALID = "invalid"
    CONFLICTING = "conflicting"


@dataclass(frozen=True)
class Finding:
    field: str
    code: str
    status: FindingStatus
    suggestion: str | None = None
    private_triage: bool = False


@dataclass(frozen=True)
class ParsedSubmission:
    recognized: bool = False
    values: dict[str, str] = field(default_factory=dict)
    findings: tuple[Finding, ...] = ()


def normalized_text(value: str) -> str:
    return " ".join(value.translate(_DASHES).split()).casefold()


def _selection_text(value: str) -> str:
    return re.sub(r"\s*/\s*", " / ", normalized_text(value))


def select_service_area(value: str) -> tuple[str | None, Finding | None]:
    """Return a canonical area, or an unresolved value and any selection issue."""
    selection = _selection_text(value)
    if not selection:
        return None, None
    if selection in SERVICE_AREA_IDS:
        return SERVICE_AREA_IDS[selection], None
    if selection in _AREA_NAMES:
        return _AREA_NAMES[selection], None

    pair = re.fullmatch(r"([0-9]+)\s*-\s*(.+)", selection)
    if pair and pair[1] in SERVICE_AREA_IDS and pair[2] in _AREA_NAMES:
        if SERVICE_AREA_IDS[pair[1]] == _AREA_NAMES[pair[2]]:
            return SERVICE_AREA_IDS[pair[1]], None
        return None, Finding("service_area", "service_area_selection_conflict", FindingStatus.CONFLICTING)

    return None, Finding("service_area", "invalid_service_area_selection", FindingStatus.INVALID)


def select_ticket_type(value: str) -> tuple[str | None, Finding | None]:
    selection = _selection_text(value)
    if selection in ("", "fault report / service request", "service request / fault report"):
        return None, None
    if selection in REQUEST_TYPES:
        return REQUEST_TYPES[selection], None
    return None, Finding("request_type", "invalid_request_type", FindingStatus.INVALID)


class _EmailHTML(HTMLParser):
    _BLOCKS = frozenset({
        "address", "article", "body", "br", "dd", "div", "dl", "dt", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "ol", "p",
        "pre", "section", "table", "tbody", "tr", "ul",
    })
    _VOID = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    })
    _EXCLUDED = frozenset({"blockquote", "head", "script", "style", "template"})
    _EXCLUDED_CLASSES = frozenset({
        "gmail_quote", "gmail_signature", "moz-signature", "yahoo_quoted",
    })

    def __init__(self):
        super().__init__()
        self.text = []
        self._excluded_tags = []
        self._past_forward_header = False
        self._preformatted = False

    def _line_break(self):
        if self.text and not self.text[-1].endswith("\n"):
            self.text.append("\n")

    def handle_starttag(self, tag, attrs):
        if self._past_forward_header:
            return
        if self._excluded_tags:
            if tag not in self._VOID:
                self._excluded_tags.append(tag)
            return
        attrs = dict(attrs)
        if (attrs.get("id") or "").casefold() == "divrplyfwdmsg":
            self._past_forward_header = True
            return
        classes = set((attrs.get("class") or "").casefold().split())
        style = re.sub(r"\s+", "", (attrs.get("style") or "").casefold())
        if tag in self._EXCLUDED or classes & self._EXCLUDED_CLASSES or "hidden" in attrs or "display:none" in style:
            self._line_break()
            if tag not in self._VOID:
                self._excluded_tags.append(tag)
        elif tag in self._BLOCKS:
            self._line_break()
            if tag == "pre":
                self._preformatted = True
        elif tag in {"td", "th"}:
            self.text.append(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self._past_forward_header:
            return
        if self._excluded_tags:
            if tag == self._excluded_tags[-1]:
                self._excluded_tags.pop()
            return
        if tag in self._BLOCKS:
            self._line_break()
            if tag == "pre":
                self._preformatted = False

    def handle_data(self, data):
        if not (self._past_forward_header or self._excluded_tags):
            self.text.append(data if self._preformatted else re.sub(r"\s+", " ", data))


def _current_lines(text: str) -> list[str]:
    lines = text.splitlines()
    current = []
    for index, line in enumerate(lines):
        line = line.strip()
        if line.startswith(">"):
            continue
        if line == "--" or _FORWARD_INTRO.fullmatch(line) or _QUOTE_INTRO.fullmatch(line):
            break
        if line.casefold().startswith("on "):
            intro = " ".join(item.strip() for item in lines[index:index + 3] if item.strip())
            if _QUOTE_INTRO.fullmatch(intro):
                break
        if line.casefold().startswith("from:"):
            headers = {
                match[1].casefold() for item in lines[index:index + 8]
                if (match := _FORWARD_HEADER.match(item.strip()))
            }
            if "subject" in headers and headers & {"sent", "date", "to"}:
                break
        current.append(line)
    return current


def _field_key(line: str) -> str | None:
    label, colon, _ = line.partition(":")
    if colon:
        return _LABEL_KEYS.get(_selection_text(label))


def _read_fields(lines: list[str]) -> ParsedSubmission:
    values = {}
    findings = []
    seen = set()
    active = None
    has_unexpected_content = False
    for line in lines:
        key = _field_key(line)
        if key:
            active = None
            if key in seen:
                if key in values:
                    findings.append(Finding(key, "duplicate_field", FindingStatus.CONFLICTING))
                    values.pop(key)
                continue
            seen.add(key)
            active = key
            values[key] = line.partition(":")[2].strip()
        elif active in _NARRATIVE:
            values[active] += "\n" + line
        elif line:
            has_unexpected_content = True
    if has_unexpected_content:
        findings.append(Finding("submission", "unexpected_content_in_block", FindingStatus.INVALID))
    values = {key: value.strip() for key, value in values.items()}
    for key, selector in (("request_type", select_ticket_type), ("service_area", select_service_area)):
        if key in values:
            _, issue = selector(values[key])
            if issue:
                findings.append(issue)
    return ParsedSubmission(True, values, tuple(findings))


def _read_part(text: str, *, is_html: bool, partial: bool, subject_signal: bool) -> ParsedSubmission:
    if len(text) > MAX_BODY_LENGTH:
        # An oversized part with a managed signal must be held. An oversized
        # companion is also unusable when the other part is managed.
        relevant = subject_signal or bool(_MARKER.search(text, 0, MAX_BODY_LENGTH))
        return ParsedSubmission(relevant, findings=(
            Finding("submission", "submission_body_limit", FindingStatus.INVALID, private_triage=True),
        ))
    if is_html:
        parser = _EmailHTML()
        parser.feed(text)
        parser.close()
        text = "".join(parser.text)
    lines = _current_lines(text)
    markers = [
        (index, _MARKERS.get(normalized_text(line)))
        for index, line in enumerate(lines)
        if _MARKER.fullmatch(normalized_text(line).strip(" -[]=:_()"))
    ]
    if len(lines) > MAX_BODY_LINES:
        relevant = bool(markers) or subject_signal
        return ParsedSubmission(relevant, findings=(
            Finding("submission", "submission_body_limit", FindingStatus.INVALID, private_triage=True),
        ))
    if markers:
        if [kind for _, kind in markers] == ["begin", "end"]:
            return _read_fields(lines[markers[0][0] + 1:markers[1][0]])
        code = "missing_submission_boundary" if len(markers) == 1 and markers[0][1] else "invalid_submission_boundaries"
        status = FindingStatus.MISSING if code == "missing_submission_boundary" else FindingStatus.INVALID
        return ParsedSubmission(True, findings=(Finding("submission", code, status),))

    known_fields = {_field_key(line) for line in lines} - {None}
    if partial and known_fields:
        return _read_fields(lines)
    if "request_type" in known_fields and known_fields & {"service_area", "description"}:
        return ParsedSubmission(True, findings=(
            Finding("submission", "missing_submission_boundary", FindingStatus.MISSING),
        ))
    return ParsedSubmission()


def _normalized_values(values: dict[str, str]) -> dict[str, str]:
    result = {}
    for key, value in values.items():
        if not value:
            continue
        if key in {"request_type", "service_area"}:
            selector = select_ticket_type if key == "request_type" else select_service_area
            selection, issue = selector(value)
            if issue is None:
                if selection:
                    result[key] = selection
                continue
        # Preserve case in submitted prose. Ignore whitespace-only differences
        # between the MIME representations, including HTML line wrapping.
        result[key] = " ".join(value.split())
    return result


def parse_email01(
    *, subject: str = "", plain_text: str = "", html: str = "", partial: bool = False,
) -> ParsedSubmission:
    """Parse decoded text/plain and text/html parts without application access."""
    subject_head = subject[:256].translate(_DASHES)
    subject_signal = bool(_SUBJECT.match(subject_head))
    parts = [
        _read_part(text, is_html=is_html, partial=partial, subject_signal=subject_signal)
        for text, is_html in ((plain_text, False), (html, True)) if text
    ]
    managed = [part for part in parts if part.recognized]
    recognized = bool(managed or subject_signal)
    limits = tuple(dict.fromkeys(
        finding for part in parts for finding in part.findings if finding.code == "submission_body_limit"
    ))
    if limits:
        return ParsedSubmission(recognized, findings=limits)
    if not recognized:
        return ParsedSubmission()
    if _FORWARDED_SUBJECT.match(subject_head):
        return ParsedSubmission(True, findings=(
            Finding("submission", "forwarded_submission_unverified", FindingStatus.INVALID, private_triage=True),
        ))
    if not managed:
        return ParsedSubmission(True, findings=(
            Finding("submission", "missing_submission_boundary", FindingStatus.MISSING),
        ))
    if len(managed) == 1:
        return managed[0]

    first, second = managed
    first_values, second_values = (_normalized_values(part.values) for part in managed)
    if first_values == second_values and first.findings == second.findings:
        return first

    retained = {
        key: value for key, value in first.values.items()
        if key in first_values and first_values[key] == second_values.get(key)
    }
    findings = tuple(dict.fromkeys((*first.findings, *second.findings)))
    return ParsedSubmission(True, retained, (*findings, Finding(
        "submission", "mime_representations_conflict", FindingStatus.CONFLICTING,
    )))


def merge_submission_fields(previous: ParsedSubmission, reply: ParsedSubmission) -> ParsedSubmission:
    """Merge a parsed partial reply after the caller establishes thread authority."""
    if not reply.recognized and not reply.findings:
        return previous
    updates = {key: value for key, value in reply.values.items() if value}
    return ParsedSubmission(True, previous.values | updates, tuple(dict.fromkeys((
        *(finding for finding in previous.findings if finding.field not in updates),
        *reply.findings,
    ))))
