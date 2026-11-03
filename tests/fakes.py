"""Test doubles."""

import itertools

from horae.backends.clickup import ClickUp


class FakeBackend(ClickUp):
    """ClickUp's history handling, without network or Keychain: writes are
    recorded in `created`."""

    def __init__(self, **opts):
        super().__init__(**opts)
        self.ids = itertools.count(1)
        self.created = []
        self.booked = []  # entries "already in the backend"

    def call(self, method, path, body=None):
        raise RuntimeError("no network in tests")

    def existing(self, lo, hi):
        return list(self.booked)

    def create_task(self, list_id, name):
        tid = f"new{next(self.ids)}"
        self.created.append(("task", list_id, name, tid))
        return tid

    def create_entry(self, start, end, task_id):
        eid = f"e{next(self.ids)}"
        self.created.append(("entry", start, end, task_id, eid))
        return eid
