import asyncio
import os
from datetime import datetime

import unittest

from src.hl7_parser import MLLP_END, MLLP_START
from src.host_query import (
    build_order_response,
    build_query_ack,
    is_analyzer_ack,
    is_host_query,
    parse_host_query,
)
from tests.test_daemon import TEST_PORT, RunningDaemonTestCase

BS240_HOST_QUERY = (
    "MSH|^~\\&|||||20261214194441||QRY^Q02|10|P|2.3.1||||||ASCII|||\r"
    "QRD|20261214194441|R|D|2|||RD|LS539|OTH|||T|\r"
    "QRF||||||RCT|COR|ALL||\r"
)
FIXED_NOW = datetime(2026, 12, 14, 19, 45, 0)
LS539_ORDER = {
    "found": True,
    "request_name": "LR3134",
    "patient_name": "DUPONT ÉLODIE",
    "patient_code": "HMS100",
    "birth_date": "20070301",
    "sex": "F",
    "sample_type": "Sang",
    "test_codes": ["CRP-IP", "CREAT"],
}


def segments(message_text):
    return [segment for segment in message_text.split("\r") if segment]


def dsp_value(message_text, position):
    for segment in segments(message_text):
        fields = segment.split("|")
        if fields[0] == "DSP" and fields[1] == str(position):
            return fields[3]
    return None


class HostQueryMessageTest(unittest.TestCase):

    def test_bs240_query_is_recognised_and_parsed(self):
        query = parse_host_query(BS240_HOST_QUERY)

        self.assertTrue(is_host_query(BS240_HOST_QUERY))
        self.assertFalse(is_analyzer_ack(BS240_HOST_QUERY))
        self.assertEqual(query.control_id, "10")
        self.assertEqual(query.sample_barcode, "LS539")

    def test_query_ack_reports_found_or_not_found(self):
        query = parse_host_query(BS240_HOST_QUERY)

        found_ack = segments(build_query_ack(query, True, FIXED_NOW))
        missing_ack = segments(build_query_ack(query, False, FIXED_NOW))

        self.assertEqual(found_ack[0], "MSH|^~\\&|||||20261214194500||QCK^Q02|10|P|2.3.1||||||ASCII|||")
        self.assertEqual(found_ack[1], "MSA|AA|10|Message accepted|||0|")
        self.assertEqual(found_ack[-1], "QAK|SR|OK|")
        self.assertEqual(missing_ack[-1], "QAK|SR|NF|")

    def test_order_response_carries_patient_sample_and_tests(self):
        query = parse_host_query(BS240_HOST_QUERY)
        response = build_order_response(query, LS539_ORDER, FIXED_NOW)
        response_segments = segments(response)

        self.assertIn("||DSR^Q03|10|", response_segments[0])
        self.assertEqual(response_segments[4], "QRD|20261214194441|R|D|2|||RD|LS539|OTH|||T|")
        self.assertEqual(response_segments[5], "QRF||||||RCT|COR|ALL||")
        self.assertEqual(dsp_value(response, 3), "DUPONT ELODIE")
        self.assertEqual(dsp_value(response, 4), "20070301000000")
        self.assertEqual(dsp_value(response, 5), "F")
        self.assertEqual(dsp_value(response, 21), "LS539")
        self.assertEqual(dsp_value(response, 24), "N")
        self.assertEqual(dsp_value(response, 26), "Sang")
        self.assertEqual(dsp_value(response, 29), "CRP-IP^^^")
        self.assertEqual(dsp_value(response, 30), "CREAT^^^")
        dsp_positions = [int(segment.split("|")[1]) for segment in response_segments if segment.startswith("DSP|")]
        self.assertEqual(dsp_positions, list(range(1, 31)))
        self.assertEqual(response_segments[-1], "DSC||")

    def test_reserved_characters_in_patient_name_are_removed(self):
        query = parse_host_query(BS240_HOST_QUERY)
        order = dict(LS539_ORDER, patient_name="A|B^C")

        self.assertEqual(dsp_value(build_order_response(query, order, FIXED_NOW), 3), "ABC")


class HostQueryEndToEndTest(RunningDaemonTestCase):

    async def exchange_host_query(self, expected_frames):
        reader, writer = await asyncio.open_connection("127.0.0.1", TEST_PORT)
        writer.write(MLLP_START + BS240_HOST_QUERY.encode("utf-8") + MLLP_END)
        await writer.drain()
        frames = [
            (await asyncio.wait_for(reader.readuntil(MLLP_END), timeout=2)).decode("utf-8")
            for _ in range(expected_frames)
        ]
        writer.close()
        await writer.wait_closed()
        return frames

    async def test_known_sample_gets_ack_then_order(self):
        self.odoo.host_query_orders["LS539"] = LS539_ORDER

        query_ack, order_response = await self.exchange_host_query(expected_frames=2)

        self.assertIn("QAK|SR|OK|", query_ack)
        self.assertIn("DSP|29||CRP-IP^^^|||", order_response)
        self.assertEqual(self.odoo.host_queries, [(2, "LS539")])
        await asyncio.sleep(0.3)
        self.assertEqual(self.odoo.sent_results, [])
        self.assertEqual(self.odoo.error_logs, [])
        self.assertEqual(os.listdir(self.spool_directory.name), [])

    async def test_unknown_sample_gets_not_found(self):
        (query_ack,) = await self.exchange_host_query(expected_frames=1)

        self.assertIn("QAK|SR|NF|", query_ack)
        self.assertEqual(self.odoo.error_logs, [])

    async def test_odoo_outage_answers_not_found_instead_of_hanging(self):
        self.odoo.reachable = False

        (query_ack,) = await self.exchange_host_query(expected_frames=1)

        self.assertIn("QAK|SR|NF|", query_ack)


if __name__ == "__main__":
    unittest.main()
