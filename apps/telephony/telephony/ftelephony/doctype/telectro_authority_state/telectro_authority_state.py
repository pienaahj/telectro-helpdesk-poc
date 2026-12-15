"""Keep generic document operations outside the authority-state write boundary."""

from frappe.model.document import Document

from telephony.authority_state import _private


class TELECTROAuthorityState(Document):
    def load_from_db(self):
        _private()

    def db_insert(self, *args, **kwargs):
        _private()

    def db_update(self):
        _private()

    def db_set(self, *args, **kwargs):
        _private()

    def before_rename(self, *args, **kwargs):
        _private()

    def on_trash(self):
        _private()
