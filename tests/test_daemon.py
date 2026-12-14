# -*- coding: utf-8 -*-

import asyncio
import ipaddress
import os
import tempfile
import unittest

import yaml

from src.hl7_parser import HL7Parser, MLLP_START, MLLP_END
from src.lis_daemon import LisDaemon
from src.odoo_client import OdooUnavailableError
from src.spool import MessageSpool

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BC780_MESSAGE = open(os.path.join(PROJECT_DIR, "tests", "fixtures", "bc780_cbc.hl7"), encoding="utf-8").read()
TEST_PORT = 15002


def load_project_config():
    with open(os.path.join(PROJECT_DIR, "config", "daemon.yml"), encoding="utf-8") as config_file:
        return yaml.safe_load(config_file)


class FakeOdooClient:

    def __init__(self):
        self.reachable = True
        self.sent_results = []
        self.error_logs = []
        self.statuses = []
        self.host_queries = []
        self.host_query_orders = {}
        self.machines = [
            {"id": 2, "name": "Mindray BC-780", "machine_type": "hematology",
             "ip_address": "192.9.101.72", "port_receive": TEST_PORT},
        ]

    def _ensure_reachable(self):
        if not self.reachable:
            raise OdooUnavailableError("simulated outage")

    def authenticate(self):
        self._ensure_reachable()
        return 1

    def load_machines(self):
        self._ensure_reachable()
        return list(self.machines)

    def send_result(self, **values):
        self._ensure_reachable()
        self.sent_results.append(values)
        return {"status": "unmatched", "log_id": len(self.sent_results)}

    def create_error_log(self, **values):
        self._ensure_reachable()
        self.error_logs.append(values)

    def save_images(self, log_id, images):
        self._ensure_reachable()

    def set_machine_status(self, machine_id, status, last_seen=None):
        self.statuses.append((machine_id, status))

    def get_host_query_order(self, machine_id, sample_barcode):
        self._ensure_reachable()
        self.host_queries.append((machine_id, sample_barcode))
        return self.host_query_orders.get(sample_barcode, {"found": False})


class HL7ParserTest(unittest.TestCase):

    def test_bc780_metadata_and_suspicion_flags_are_dropped(self):
        parser = HL7Parser(load_project_config()["hl7"])
        parsed = parser.parse_message(BC780_MESSAGE)
        codes = [result["test_code"] for result in parsed["results"]]

        self.assertEqual(parsed["sample_barcode"], "16")
        self.assertIn("WBC", codes)
        self.assertIn("HGB", codes)
        self.assertIn("PLT", codes)
        self.assertFalse([code for code in codes if "Histogram" in code or "Scattergram" in code])
        self.assertFalse([code for code in codes if code.endswith("-IM")])

    def test_without_markers_metadata_is_kept(self):
        parsed = HL7Parser({}).parse_message(BC780_MESSAGE)
        self.assertTrue([r for r in parsed["results"] if "Histogram" in r["test_code"]])

    def test_mindray_no_result_value_is_dropped(self):
        message = "\r".join([
            "MSH|^~\\&|Mindray|BS-240Pro|||20261201114828||ORU^R01|7|P|2.3.1",
            "OBR|1|LS100|7",
            "OBX|1|NM|1^UREA^||-268435455.000000|g/L|-|N|||F",
            "OBX|2|NM|2^GLU-BIO^||-268435455|g/L|-|N|||F",
            "OBX|3|NM|3^CREAT^||12,5|mg/L|-|N|||F",
            "OBX|4|NM|4^CRP-IP^||****|mg/L|-|N|||F",
        ])
        parsed = HL7Parser({}).parse_message(message)
        self.assertEqual(
            [(result["test_code"], result["value"]) for result in parsed["results"]],
            [("CREAT", "12.5")],
        )


class MessageSpoolTest(unittest.TestCase):

    def test_save_load_update_remove(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = MessageSpool(directory)
            path = spool.save("MSH|...", "192.9.101.72", 5002, 2)
            self.assertEqual(spool.pending_paths(), [path])

            entry = spool.load(path)
            entry["next_result_index"] = 3
            spool.update(path, entry)
            self.assertEqual(spool.load(path)["next_result_index"], 3)

            spool.remove(path)
            self.assertEqual(spool.pending_paths(), [])

    def test_unfinished_write_is_discarded_on_start(self):
        with tempfile.TemporaryDirectory() as directory:
            open(os.path.join(directory, "half.json.tmp"), "w").close()
            MessageSpool(directory)
            self.assertEqual(os.listdir(directory), [])


class RunningDaemonTestCase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.spool_directory = tempfile.TemporaryDirectory()
        config = load_project_config()
        daemon_config = dict(config["daemon"])
        daemon_config.update({
            "listen_ports": [TEST_PORT],
            "allowed_networks": ["127.0.0.0/8"],
            "forward_retry_interval": 0.2,
        })
        self.odoo = FakeOdooClient()
        self.parser = HL7Parser(config["hl7"])
        self.daemon = LisDaemon(self.odoo, self.parser, daemon_config, MessageSpool(self.spool_directory.name))
        await self.daemon.start()

    async def asyncTearDown(self):
        await self.daemon.stop()
        self.spool_directory.cleanup()

    async def send_message(self, raw_text):
        reader, writer = await asyncio.open_connection("127.0.0.1", TEST_PORT)
        writer.write(MLLP_START + raw_text.encode("utf-8") + MLLP_END)
        await writer.drain()
        ack = await asyncio.wait_for(reader.readuntil(MLLP_END), timeout=2)
        writer.close()
        await writer.wait_closed()
        return ack

    async def wait_until(self, condition, timeout=3):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() > deadline:
                self.fail("condition not reached in time")
            await asyncio.sleep(0.05)


class DaemonEndToEndTest(RunningDaemonTestCase):

    def expected_result_count(self):
        return len(self.parser.parse_message(BC780_MESSAGE)["results"])

    async def test_message_is_acknowledged_and_forwarded_with_machine_from_port(self):
        ack = await self.send_message(BC780_MESSAGE)

        self.assertIn(b"MSA|AA|535", ack)
        await self.wait_until(lambda: len(self.odoo.sent_results) == self.expected_result_count())
        self.assertEqual({r["machine_id"] for r in self.odoo.sent_results}, {2})
        await self.wait_until(lambda: not os.listdir(self.spool_directory.name))

    async def test_message_survives_odoo_outage(self):
        self.odoo.reachable = False
        ack = await self.send_message(BC780_MESSAGE)

        self.assertIn(b"MSA|AA|535", ack)
        await asyncio.sleep(0.5)
        self.assertEqual(self.odoo.sent_results, [])
        self.assertEqual(len(os.listdir(self.spool_directory.name)), 1)

        self.odoo.reachable = True
        await self.wait_until(lambda: len(self.odoo.sent_results) == self.expected_result_count())
        await self.wait_until(lambda: not os.listdir(self.spool_directory.name))

    async def test_unidentified_machine_message_becomes_error_log(self):
        self.odoo.machines = []
        self.daemon.machines = [{"id": 9, "name": "Other", "machine_type": "x",
                                 "ip_address": "10.0.0.1", "port_receive": 5009}]
        await self.send_message(BC780_MESSAGE)

        await self.wait_until(lambda: len(self.odoo.error_logs) == 1)
        self.assertIn("Unidentified machine", self.odoo.error_logs[0]["error_message"])
        self.assertEqual(self.odoo.sent_results, [])

    async def test_connection_from_outside_allowed_networks_is_refused(self):
        self.daemon.allowed_networks = [ipaddress.ip_network("192.9.101.0/24")]
        reader, writer = await asyncio.open_connection("127.0.0.1", TEST_PORT)
        self.assertEqual(await asyncio.wait_for(reader.read(), timeout=2), b"")
        writer.close()


if __name__ == "__main__":
    unittest.main()
