"""Read-only IMAP selection, bounded capture, and ordered receive recovery."""

import re
from dataclasses import dataclass

import frappe

from telephony.email_intake_receipts import _positive_imap
from telephony.managed_imap_capture import (
    MAX_MIME_BYTES,
    ManagedIMAPError,
    TransportIdentity,
    can_retry_fetch,
    capture,
    known_uids,
    load,
    outstanding,
    record_fetch_exception,
    valid_scope,
)

MAX_MANAGED_MAILS = 25
_MAX_SEARCH_BYTES = 1_000_000
_UID_PAGE_SIZE = 500
_UID = re.compile(rb"(?:^|[ (])UID ([0-9]+)(?=[ )]|$)", re.I)
_SIZE = re.compile(rb"(?:^|[ (])RFC822\.SIZE ([0-9]+)(?=[ )]|$)", re.I)
_BODY = re.compile(rb" BODY\[\]<0> \{([0-9]+)\}$", re.I)


@dataclass(frozen=True)
class ReceiveResult:
    attempted: int = 0
    completed: int = 0
    exceptional: int = 0


class _MessageFetchError(ManagedIMAPError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def selected_folder(account, receiving, enrollment):
    if receiving != (enrollment.account, enrollment.folder) or not valid_scope(*receiving):
        raise ManagedIMAPError("Managed IMAP enrolment requires an exact account and folder.")
    if not account.use_imap or account.service == "Frappe Mail":
        raise ManagedIMAPError("Managed intake requires an IMAP account.")
    matches = [row for row in account.imap_folder if row.folder_name == receiving[1]]
    if len(matches) != 1 or matches[0].append_to != "HD Ticket":
        raise ManagedIMAPError("Managed intake requires one configured exact Ticket folder.")
    if receiving[1].upper() == "INBOX" and any(
        row is not matches[0] and (row.folder_name or "").upper() == "INBOX" for row in account.imap_folder
    ):
        raise ManagedIMAPError("Multiple configured names resolve to the managed IMAP inbox.")
    return matches[0]


def _number(token):
    if not isinstance(token, bytes) or not _positive_imap(token.decode("ascii", errors="replace")):
        raise ManagedIMAPError("Managed IMAP server returned an invalid transport number.")
    return int(token)


def _select(client, folder):
    # Frappe's configured folder is the IMAP wire name. Fail closed if it
    # cannot be represented without substituting a different selected name.
    try:
        wire_name = folder.encode("ascii")
    except UnicodeEncodeError:
        raise ManagedIMAPError("Managed IMAP requires a configured ASCII wire folder name.") from None
    quoted = b'"' + wire_name.replace(b"\\", b"\\\\").replace(b'"', b'\\"') + b'"'
    status, _ = client.select(quoted, readonly=True)
    if status != "OK":
        raise ManagedIMAPError("Managed IMAP folder could not be examined.")
    _, epoch = client.response("UIDVALIDITY")
    if len(epoch) != 1:
        raise ManagedIMAPError("Managed IMAP server did not report one selected UIDVALIDITY.")
    return _number(epoch[0])


def _check_epoch(client, epoch):
    _, reported = client.response("UIDVALIDITY")
    if reported != [None] and (len(reported) != 1 or _number(reported[0]) != epoch):
        raise ManagedIMAPError("Managed IMAP UIDVALIDITY changed during the pass.")


def _fetch(client, uid, epoch):
    status, parts = client.uid("FETCH", str(uid), f"(UID RFC822.SIZE BODY.PEEK[]<0.{MAX_MIME_BYTES + 1}>)")
    _check_epoch(client, epoch)
    # A single FETCH literal with optional attributes before its closing
    # parenthesis. Reject unsolicited or ambiguous responses instead of
    # attaching bytes from a different UID to this envelope.
    if (
        status != "OK" or len(parts) != 2 or not isinstance(parts[0], tuple)
        or len(parts[0]) != 2 or not isinstance(parts[1], bytes) or not parts[1].endswith(b")")
    ):
        raise ManagedIMAPError("Managed IMAP message disappeared or fetch was indeterminate.")
    metadata, mime = parts[0]
    if not isinstance(metadata, bytes) or type(mime) is not bytes:
        raise ManagedIMAPError("Managed IMAP fetch did not return a binary MIME literal.")
    literal = _BODY.search(metadata)
    headers = metadata + b" " + parts[1]
    reported_uids = _UID.findall(headers)
    sizes = _SIZE.findall(headers)
    if not literal or reported_uids != [str(uid).encode("ascii")] or len(sizes) != 1:
        raise ManagedIMAPError("Managed IMAP fetch did not verify the requested UID and MIME size.")
    if any(len(value) > 10 for value in (literal[1], sizes[0])):
        raise _MessageFetchError("oversized_mime")
    if len(mime) > MAX_MIME_BYTES or int(sizes[0]) > MAX_MIME_BYTES:
        raise _MessageFetchError("oversized_mime")
    if len(mime) != int(literal[1]):
        raise ManagedIMAPError("Managed IMAP fetch literal length is inconsistent.")
    if not mime or len(mime) != int(sizes[0]):
        raise _MessageFetchError("incomplete_mime")
    return mime


def _new_uids(client, account, folder, epoch, limit):
    # ALL deliberately includes mail marked Seen by another reader. SEARCH
    # returns only UID metadata. MIME literals are fetched singly, up to the cap.
    status, parts = client.uid("SEARCH", None, "ALL")
    _check_epoch(client, epoch)
    if status != "OK" or len(parts) != 1 or not isinstance(parts[0], bytes) or len(parts[0]) > _MAX_SEARCH_BYTES:
        raise ManagedIMAPError("Managed IMAP UID search failed.")
    uids = sorted({_number(value) for value in parts[0].split()})
    remaining = limit
    for offset in range(0, len(uids), _UID_PAGE_SIZE):
        page = uids[offset:offset + _UID_PAGE_SIZE]
        known = known_uids(account, folder, epoch, page)
        pending = [uid for uid in page if uid not in known][:remaining]
        yield from pending
        remaining -= len(pending)
        if not remaining:
            break


def receive_captured(account, folder, *, limit, open_client, process, clean_transaction, retry=None):
    """The receiving owner commits capture and business processing separately."""
    from telephony.structured_email_intake import _require_receiving_scope

    scope = _require_receiving_scope()
    if (
        scope.receiving != (account.name, folder)
        or (scope.enrollment.account, scope.enrollment.folder) != scope.receiving
        or not callable(open_client) or open_client != scope.open_imap_fixture
    ):
        raise ManagedIMAPError("Managed IMAP requires the exact active receiving scope.")
    selected = account._managed_imap_folder(scope) if account.enable_incoming else None
    if selected is None or selected.folder_name != folder:
        raise ManagedIMAPError("Managed IMAP requires its reserved receiving folder.")
    if type(limit) is not int or not 0 < limit <= MAX_MANAGED_MAILS:
        raise ManagedIMAPError("Managed IMAP processing cap is invalid.")
    if frappe.session.user != "Administrator" or not clean_transaction():
        raise ManagedIMAPError("Managed IMAP requires a clean privileged receiving transaction.")
    try:
        if retry is not None:
            return _retry_fetch(account.name, folder, retry, open_client, process)
        return _receive_batch(account.name, folder, limit, open_client, process)
    except ManagedIMAPError as exc:
        message = str(exc)
    except Exception:
        message = "Managed IMAP receive failed; mailbox state was preserved."
    # Raise outside the internal traceback. Scheduler diagnostics may include
    # frame locals, and fetch, parse and persistence can contain raw MIME.
    frappe.db.rollback()
    raise ManagedIMAPError(message)


def _receive_batch(account, folder, limit, open_client, process):
    completed = 0
    for key in outstanding(account, folder, limit):
        _process(load(key), account, folder, process)
        completed += 1
    if completed == limit:
        return ReceiveResult(completed, completed)

    exceptional = 0
    with open_client() as client:
        epoch = _select(client, folder)
        for uid in _new_uids(client, account, folder, epoch, limit - completed):
            identity = TransportIdentity(account, folder, epoch, uid)
            if _capture_uid(client, identity, process):
                completed += 1
            else:
                exceptional += 1
    return ReceiveResult(completed + exceptional, completed, exceptional)


def _retry_fetch(account, folder, identity, open_client, process):
    if type(identity) is not TransportIdentity or (identity.account, identity.folder) != (account, folder):
        raise ManagedIMAPError("Managed IMAP recovery requires the exact enrolled identity.")
    with open_client() as client:
        if _select(client, folder) != identity.uidvalidity:
            raise ManagedIMAPError("Managed IMAP recovery cannot fetch a prior UIDVALIDITY epoch.")
        if not can_retry_fetch(identity):
            raise ManagedIMAPError("Managed IMAP identity has no outstanding transport exception.")
        completed = int(_capture_uid(client, identity, process))
    return ReceiveResult(1, completed, 1 - completed)


def _capture_uid(client, identity, process):
    try:
        mime = _fetch(client, identity.uid, identity.uidvalidity)
    except _MessageFetchError as exc:
        record_fetch_exception(identity, exc.code)
        frappe.db.commit()
        return False
    saved = capture(identity, mime)
    frappe.db.commit()
    _process(saved, identity.account, identity.folder, process)
    return True


def _process(saved, account, folder, process):
    if (saved.identity.account, saved.identity.folder) != (account, folder):
        raise ManagedIMAPError("Managed IMAP capture does not belong to the enrolled scope.")
    if not saved.receipt:
        process(saved)
        frappe.db.commit()
