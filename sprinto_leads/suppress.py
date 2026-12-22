"""The do-not-contact list: people who asked not to be emailed. Checked before every send, by code."""
import json
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .feedback import LOCK


class Suppression:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "suppressed.json"

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def add(self, email: str, lead_id: str = "", shared: bool = False):
        """Stop emailing this company. The address is blocked too, except a shared inbox (the Demo Day one, or an
        address the Growth Lead typed in place of the contact's): one opt-out there must not silence the others."""
        email = (email or "").strip().lower()
        if not email and not lead_id:
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with LOCK:
            d = self._load()
            if lead_id:
                d[f"lead:{lead_id}"] = {"email": email, "at": now}
            if email and not (lead_id and shared) and email != config.DEMO_RECIPIENT:
                d[email] = {"lead_id": lead_id, "at": now}
            self.path.write_text(json.dumps(d, indent=1))

    def has(self, email: str, lead_id: str = "") -> bool:
        d = self._load()
        return (bool(lead_id) and f"lead:{lead_id}" in d) or (email or "").strip().lower() in d

    def all(self) -> dict:
        return self._load()
