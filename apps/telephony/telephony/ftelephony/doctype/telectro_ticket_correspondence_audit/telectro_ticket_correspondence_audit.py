import frappe

from telephony.ticket_correspondence import AUDIT, PrivateCorrespondenceDocument


_CONSTRAINT = "ucc_correspondence_revision"
_EXPECTED_INDEX = ((0, 1, "correspondence", None), (0, 2, "revision", None))


class TELECTROTicketCorrespondenceAudit(PrivateCorrespondenceDocument):
    pass


def _constraint_definition():
    return frappe.db.sql(
        """
        SELECT NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, SUB_PART
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s
        ORDER BY SEQ_IN_INDEX
        """,
        (f"tab{AUDIT}", _CONSTRAINT),
    )


def on_doctype_update():
    definition = _constraint_definition()
    if not definition:
        frappe.db.sql_ddl(
            f"ALTER TABLE `tab{AUDIT}` ADD UNIQUE INDEX `{_CONSTRAINT}` (`correspondence`, `revision`)"
        )
        definition = _constraint_definition()
    if tuple(definition) != _EXPECTED_INDEX:
        raise frappe.ValidationError(
            f"{AUDIT}: {_CONSTRAINT} must be a unique index on "
            "(correspondence, revision) in that order without column prefixes."
        )
