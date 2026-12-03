"""Read-only IMAP selection, bounded capture, and ordered receive recovery."""

import re

import frappe

from telephony.email_intake_receipts import _positive_imap
from telephony.managed_imap_capture import (
    MAX_MIME_BYTES,
    ManagedIMAPError,
    TransportIdentity,
    capture,
    captured_uids,
    load,
    outstanding,
    valid_scope,
)

MAX_MANAGED_MAILS = 25
_UID = re.compile(rb"(?:^|[ (])UID ([0-9]+)(?=[ )]|$)", re.I)
_SIZE = re.compile(rb"(?:^|[ (])RFC822\.SIZE ([0-9]+)(?=[ )]|$)", re.I)
_BODY = re.compile(rb" BODY\[\]<0> \{([0-9]+)\}$", re.I)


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


def _fetch(client, uid):
    status, parts = client.uid("FETCH", str(uid), f"(UID RFC822.SIZE BODY.PEEK[]<0.{MAX_MIME_BYTES + 1}>)")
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
        raise ManagedIMAPError("Managed IMAP MIME exceeds the capture limit.")
    if len(mime) > MAX_MIME_BYTES or int(sizes[0]) > MAX_MIME_BYTES:
        raise ManagedIMAPError("Managed IMAP MIME exceeds the capture limit.")
    if not mime or len(mime) != int(literal[1]) or len(mime) != int(sizes[0]):
        raise ManagedIMAPError("Managed IMAP returned incomplete MIME.")
    return mime


def _new_uids(client, account, folder, epoch, limit):
    # ALL deliberately includes mail marked Seen by another reader. SEARCH
    # returns only UID metadata. MIME literals are fetched singly, up to the cap.
    status, parts = client.uid("SEARCH", None, "ALL")
    if status != "OK" or len(parts) != 1 or not isinstance(parts[0], bytes):
        raise ManagedIMAPError("Managed IMAP UID search failed.")
    uids = sorted({_number(value) for value in parts[0].split()})
    remaining = limit
    for offset in range(0, len(uids), 100):
        page = uids[offset:offset + 100]
        known = captured_uids(account, folder, epoch, page)
        pending = [uid for uid in page if uid not in known][:remaining]
        yield from pending
        remaining -= len(pending)
        if not remaining:
            break


def receive_captured(account, folder, *, limit, open_client, process, clean_transaction):
    """The receiving owner commits capture and business processing separately."""
    if type(limit) is not int or not 0 < limit <= MAX_MANAGED_MAILS:
        raise ManagedIMAPError("Managed IMAP processing cap is invalid.")
    if frappe.session.user != "Administrator" or not clean_transaction():
        raise ManagedIMAPError("Managed IMAP requires a clean privileged receiving transaction.")
    try:
        return _receive_batch(account, folder, limit, open_client, process)
    except ManagedIMAPError as exc:
        message = str(exc)
    except Exception:
        message = "Managed IMAP receive failed; mailbox state was preserved."
    # Raise outside the internal traceback. Scheduler diagnostics may include
    # frame locals, and fetch, parse and persistence can contain raw MIME.
    frappe.db.rollback()
    raise ManagedIMAPError(message)


def _receive_batch(account, folder, limit, open_client, process):
    count = 0
    for key in outstanding(account, folder, limit):
        _process(load(key), account, folder, process)
        count += 1
    if count == limit:
        return count

    with open_client() as client:
        epoch = _select(client, folder)
        for uid in _new_uids(client, account, folder, epoch, limit - count):
            identity = TransportIdentity(account, folder, epoch, uid)
            saved = capture(identity, _fetch(client, uid))
            frappe.db.commit()
            _process(saved, account, folder, process)
            count += 1
    return count


def _process(saved, account, folder, process):
    if (saved.identity.account, saved.identity.folder) != (account, folder):
        raise ManagedIMAPError("Managed IMAP capture does not belong to the enrolled scope.")
    if not saved.receipt:
        process(saved)
        frappe.db.commit()
