# -*- coding: utf-8 -*-

import json
import logging
import os
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

PENDING_SUFFIX = ".json"
WRITING_SUFFIX = ".tmp"


class MessageSpool:

    def __init__(self, directory):
        self.directory = directory
        os.makedirs(self.directory, exist_ok=True)
        self._discard_unfinished_writes()

    def save(self, raw_message, client_ip, local_port, machine_id):
        received_at = datetime.now(timezone.utc)
        entry = {
            "raw_message": raw_message,
            "client_ip": client_ip,
            "local_port": local_port,
            "machine_id": machine_id,
            "received_at": received_at.isoformat(),
            "next_result_index": 0,
            "first_log_id": None,
        }
        file_name = "%s_%05d_%s%s" % (
            received_at.strftime("%Y%m%dT%H%M%S%f"), local_port, uuid.uuid4().hex[:8], PENDING_SUFFIX,
        )
        path = os.path.join(self.directory, file_name)
        self._write_atomically(path, entry)
        return path

    def pending_paths(self):
        names = sorted(name for name in os.listdir(self.directory) if name.endswith(PENDING_SUFFIX))
        return [os.path.join(self.directory, name) for name in names]

    def load(self, path):
        with open(path, "r", encoding="utf-8") as spool_file:
            return json.load(spool_file)

    def update(self, path, entry):
        self._write_atomically(path, entry)

    def remove(self, path):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def _write_atomically(self, path, entry):
        writing_path = path + WRITING_SUFFIX
        with open(writing_path, "w", encoding="utf-8") as spool_file:
            json.dump(entry, spool_file, ensure_ascii=False)
            spool_file.flush()
            os.fsync(spool_file.fileno())
        os.replace(writing_path, path)

    def _discard_unfinished_writes(self):
        for name in os.listdir(self.directory):
            if name.endswith(WRITING_SUFFIX):
                logger.warning("Discarding unfinished spool write %s", name)
                os.remove(os.path.join(self.directory, name))
