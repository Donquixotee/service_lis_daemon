import unicodedata
from dataclasses import dataclass
from datetime import datetime

HOST_QUERY_MESSAGE_TYPE = "QRY^Q02"
ANALYZER_ACK_MESSAGE_TYPE_PREFIX = "ACK"
QRD_SAMPLE_BARCODE_FIELD = 8
MSH_MESSAGE_TYPE_FIELD = 8
MSH_CONTROL_ID_FIELD = 9
HL7_RESERVED_CHARACTERS = "|^~\\&\r\n"
DSP_FIRST_TEST_FIELD = 29
NOT_STAT_FLAG = "N"


@dataclass
class HostQuery:
    control_id: str
    sample_barcode: str
    qrd_segment: str
    qrf_segment: str


def message_type(raw_text):
    msh = _segment(raw_text, "MSH")
    fields = msh.split("|") if msh else []
    return fields[MSH_MESSAGE_TYPE_FIELD] if len(fields) > MSH_MESSAGE_TYPE_FIELD else ""


def is_host_query(raw_text):
    return message_type(raw_text) == HOST_QUERY_MESSAGE_TYPE


def is_analyzer_ack(raw_text):
    return message_type(raw_text).startswith(ANALYZER_ACK_MESSAGE_TYPE_PREFIX)


def parse_host_query(raw_text):
    msh_fields = _segment(raw_text, "MSH").split("|")
    qrd_segment = _segment(raw_text, "QRD")
    qrd_fields = qrd_segment.split("|")
    return HostQuery(
        control_id=msh_fields[MSH_CONTROL_ID_FIELD] if len(msh_fields) > MSH_CONTROL_ID_FIELD else "",
        sample_barcode=qrd_fields[QRD_SAMPLE_BARCODE_FIELD].strip() if len(qrd_fields) > QRD_SAMPLE_BARCODE_FIELD else "",
        qrd_segment=qrd_segment,
        qrf_segment=_segment(raw_text, "QRF"),
    )


def build_query_ack(query, order_found, now=None):
    query_status = "OK" if order_found else "NF"
    return _join_segments([
        _msh("QCK^Q02", query.control_id, now),
        "MSA|AA|%s|Message accepted|||0|" % query.control_id,
        "ERR|0|",
        "QAK|SR|%s|" % query_status,
    ])


def build_order_response(query, order, now=None):
    now = now or datetime.now()
    display_fields = {
        1: order.get("patient_code", ""),
        3: order.get("patient_name", ""),
        4: _hl7_datetime_from_date(order.get("birth_date", "")),
        5: order.get("sex", ""),
        21: query.sample_barcode,
        22: query.sample_barcode,
        23: now.strftime("%Y%m%d%H%M%S"),
        24: NOT_STAT_FLAG,
        26: order.get("sample_type", ""),
    }
    for offset, test_code in enumerate(order.get("test_codes", [])):
        display_fields[DSP_FIRST_TEST_FIELD + offset] = "%s^^^" % test_code

    last_field = max(display_fields)
    dsp_segments = [
        "DSP|%d||%s|||" % (position, _ascii_text(display_fields.get(position, "")))
        if position < DSP_FIRST_TEST_FIELD
        else "DSP|%d||%s|||" % (position, display_fields[position])
        for position in range(1, last_field + 1)
    ]
    return _join_segments([
        _msh("DSR^Q03", query.control_id, now),
        "MSA|AA|%s|Message accepted|||0|" % query.control_id,
        "ERR|0|",
        "QAK|SR|OK|",
        query.qrd_segment,
        query.qrf_segment,
        *dsp_segments,
        "DSC||",
    ])


def _msh(message_type_value, control_id, now):
    timestamp = (now or datetime.now()).strftime("%Y%m%d%H%M%S")
    return "MSH|^~\\&|||||%s||%s|%s|P|2.3.1||||||ASCII|||" % (timestamp, message_type_value, control_id)


def _segment(raw_text, segment_name):
    for line in raw_text.replace("\n", "\r").split("\r"):
        if line.startswith(segment_name + "|"):
            return line
    return ""


def _join_segments(segments):
    return "\r".join(segments) + "\r"


def _hl7_datetime_from_date(date_text):
    return date_text + "000000" if date_text else ""


def _ascii_text(value):
    ascii_value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return "".join(character for character in ascii_value if character not in HL7_RESERVED_CHARACTERS)
