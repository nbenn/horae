"""Plain JSON files: data/drafts/<monday>.json and data/feedback/<monday>.json."""

import json
import os

from ..config import data_dir
from . import Store


class JsonFiles(Store):
    def _path(self, kind, monday):
        return data_dir(kind, f"{monday}.json")

    def read(self, monday):
        p = self._path("drafts", monday)
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)

    def write(self, monday, draft):
        p = self._path("drafts", monday)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "w") as f:
            json.dump(draft, f, indent=1)
        os.replace(p + ".tmp", p)

    def write_feedback(self, monday, record):
        p = self._path("feedback", monday)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(record, f, indent=1)
