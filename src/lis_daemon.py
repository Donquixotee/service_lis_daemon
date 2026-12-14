# -*- coding: utf-8 -*-

import asyncio
import ipaddress
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .hl7_parser import MLLP_START, MLLP_END
from .host_query import (
    build_order_response,
    build_query_ack,
    is_analyzer_ack,
    is_host_query,
    parse_host_query,
)
from .odoo_client import OdooUnavailableError

logger = logging.getLogger(__name__)
RECEIVED_PREVIEW_BYTES = 120

DEFAULT_LISTEN_PORTS = [5001, 5002, 5003]
DEFAULT_FORWARD_RETRY_INTERVAL = 30


class LisDaemon:

    def __init__(self, odoo_client, parser, config, spool):
        self.odoo_client = odoo_client
        self.parser = parser
        self.config = config
        self.spool = spool
        self.machines = []
        self.servers = []
        self.allowed_networks = [
            ipaddress.ip_network(network) for network in config.get("allowed_networks", [])
        ]
        self.forward_retry_interval = config.get("forward_retry_interval", DEFAULT_FORWARD_RETRY_INTERVAL)
        self._odoo_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="odoo")
        self._spool_has_new_message = asyncio.Event()
        self._background_tasks = set()
        self._running = False

    async def start(self):
        logger.info("Starting LIS daemon (HL7/MLLP)...")

        try:
            await self._call_odoo(self.odoo_client.authenticate)
        except OdooUnavailableError as e:
            logger.warning("Odoo unreachable at startup, messages will be spooled: %s", e)
        await self._load_machines()

        for port in self.config.get("listen_ports", DEFAULT_LISTEN_PORTS):
            server = await asyncio.start_server(self._handle_connection, "0.0.0.0", port)
            self.servers.append(server)
            logger.info("Listening on 0.0.0.0:%d", port)

        logger.info("%d machine(s) configured from Odoo", len(self.machines))
        logger.info(
            "Allowed networks: %s",
            ", ".join(str(network) for network in self.allowed_networks) or "all",
        )
        self._running = True

        self._run_in_background(self._refresh_loop())
        self._run_in_background(self._forward_loop())

    async def stop(self):
        self._running = False
        self._spool_has_new_message.set()
        for server in self.servers:
            server.close()
            await server.wait_closed()
        self._odoo_executor.shutdown(wait=False)
        logger.info("LIS daemon stopped")

    def _run_in_background(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _call_odoo(self, function, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._odoo_executor, function, *args)

    async def _load_machines(self):
        try:
            self.machines = await self._call_odoo(self.odoo_client.load_machines)
            for machine in self.machines:
                logger.info(
                    "  Machine: %s  id=%s  type=%s  port=%s  ip=%s",
                    machine["name"], machine["id"], machine["machine_type"],
                    machine.get("port_receive") or "not set",
                    machine.get("ip_address") or "not set",
                )
        except Exception as e:
            logger.error("Failed to load machines from Odoo: %s", e)

    async def _refresh_loop(self):
        interval = self.config.get("machine_refresh_interval", 300)
        while self._running:
            await asyncio.sleep(interval)
            await self._load_machines()

    def _is_allowed(self, client_ip):
        if not self.allowed_networks:
            return True
        try:
            address = ipaddress.ip_address(client_ip)
        except ValueError:
            return False
        return any(address in network for network in self.allowed_networks)

    def _find_machine(self, local_port, client_ip, sending_app=""):
        machines_on_port = [m for m in self.machines if m.get("port_receive") == local_port]
        if len(machines_on_port) == 1:
            machine = machines_on_port[0]
            configured_ip = (machine.get("ip_address") or "").strip()
            if configured_ip and configured_ip != client_ip:
                logger.warning(
                    "Port %d belongs to %s (configured IP %s) but connection comes from %s",
                    local_port, machine["name"], configured_ip, client_ip,
                )
            return machine

        for machine in self.machines:
            if (machine.get("ip_address") or "").strip() == client_ip:
                return machine

        if sending_app:
            sending_app_lower = sending_app.lower()
            for machine in self.machines:
                machine_name = machine.get("name", "").lower()
                if sending_app_lower in machine_name or machine_name in sending_app_lower:
                    logger.info("Machine identified by MSH-3 '%s' -> '%s'", sending_app, machine["name"])
                    return machine
        return None

    async def _handle_connection(self, reader, writer):
        peer = writer.get_extra_info("peername")
        local = writer.get_extra_info("sockname")
        client_ip = peer[0] if peer else "unknown"
        local_port = local[1] if local else 0

        if not self._is_allowed(client_ip):
            logger.debug("Rejected connection from %s on port %d (not an allowed network)", client_ip, local_port)
            writer.close()
            return

        machine = self._find_machine(local_port, client_ip)
        logger.info(
            "New connection from %s on port %d -> %s",
            client_ip, local_port, machine["name"] if machine else "unidentified",
        )
        if machine:
            self._report_status(machine, "online")

        timeout = self.config.get("tcp", {}).get("receive_timeout", 86400)
        buffer_size = self.config.get("tcp", {}).get("buffer_size", 65536)
        buffer = bytearray()
        in_message = False

        try:
            while True:
                try:
                    data = await asyncio.wait_for(reader.read(buffer_size), timeout=timeout)
                except asyncio.TimeoutError:
                    logger.warning("No data from %s for %ds, closing", client_ip, timeout)
                    break

                if not data:
                    logger.info("Connection closed by %s", client_ip)
                    break

                logger.info(
                    "Received %d bytes from %s on port %d (in frame: %s): %r",
                    len(data), client_ip, local_port, in_message, bytes(data[:RECEIVED_PREVIEW_BYTES]),
                )
                unframed_bytes = bytearray()
                for byte in data:
                    if byte == MLLP_START[0]:
                        buffer = bytearray()
                        in_message = True
                    elif not in_message:
                        unframed_bytes.append(byte)
                    else:
                        buffer.append(byte)
                        if buffer[-2:] == MLLP_END:
                            raw_text = buffer[:-2].decode("utf-8", errors="replace")
                            buffer = bytearray()
                            in_message = False
                            machine = self._identify_from_message(machine, raw_text, local_port, client_ip)
                            await self._dispatch_message(writer, raw_text, machine, local_port, client_ip)

                if unframed_bytes:
                    logger.warning(
                        "Ignored %d bytes outside an MLLP frame from %s on port %d: %r",
                        len(unframed_bytes), client_ip, local_port, bytes(unframed_bytes[:RECEIVED_PREVIEW_BYTES]),
                    )

        except Exception as e:
            logger.error("Error on connection from %s: %s", client_ip, e)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("Disconnected: %s (port %d)", client_ip, local_port)
            if machine:
                self._report_status(machine, "offline")

    def _identify_from_message(self, machine, raw_text, local_port, client_ip):
        if machine:
            return machine
        sending_app = self.parser.parse_message(raw_text).get("sending_app", "")
        machine = self._find_machine(local_port, client_ip, sending_app)
        if machine:
            self._report_status(machine, "online")
        else:
            logger.warning(
                "Unidentified machine %s on port %d (MSH-3=%s): message kept as error log",
                client_ip, local_port, sending_app,
            )
        return machine

    async def _dispatch_message(self, writer, raw_text, machine, local_port, client_ip):
        if is_analyzer_ack(raw_text):
            return
        if is_host_query(raw_text):
            await self._answer_host_query(writer, raw_text, machine)
            return
        await self._accept_message(writer, raw_text, machine, local_port, client_ip)

    async def _answer_host_query(self, writer, raw_text, machine):
        query = parse_host_query(raw_text)
        order = await self._lookup_host_query_order(machine, query.sample_barcode)
        order_found = bool(order.get("found"))
        await self._send_frame(writer, build_query_ack(query, order_found))
        if order_found:
            await self._send_frame(writer, build_order_response(query, order))
        logger.info(
            "Host query  machine id=%s  barcode=%s  found=%s  request=%s  tests=%s",
            machine["id"] if machine else None, query.sample_barcode, order_found,
            order.get("request_name"), order.get("test_codes"),
        )

    async def _lookup_host_query_order(self, machine, sample_barcode):
        if not machine or not sample_barcode:
            return {"found": False}
        try:
            return await self._call_odoo(self.odoo_client.get_host_query_order, machine["id"], sample_barcode)
        except Exception as e:
            logger.error("Host query lookup failed for barcode=%s: %s", sample_barcode, e)
            return {"found": False}

    async def _send_frame(self, writer, message_text):
        writer.write(MLLP_START + message_text.encode("utf-8") + MLLP_END)
        await writer.drain()

    async def _accept_message(self, writer, raw_text, machine, local_port, client_ip):
        self.spool.save(raw_text, client_ip, local_port, machine["id"] if machine else None)
        writer.write(MLLP_START + self._build_ack(raw_text).encode("utf-8") + MLLP_END)
        await writer.drain()
        self._spool_has_new_message.set()

    def _build_ack(self, raw_text):
        message_id = "UNKNOWN"
        sender = ""
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")

        for line in raw_text.replace("\n", "\r").split("\r"):
            if line.startswith("MSH"):
                fields = line.split("|")
                sender = fields[2] if len(fields) > 2 else ""
                message_id = fields[9] if len(fields) > 9 else "UNKNOWN"
                break

        return (
            f"MSH|^~\\&|LIS||{sender}||{timestamp}||ACK^R01|ACK{message_id}|P|2.3\r"
            f"MSA|AA|{message_id}\r"
        )

    async def _forward_loop(self):
        while self._running:
            self._spool_has_new_message.clear()
            if not self.machines:
                await self._load_machines()
            odoo_reachable = await self._forward_pending_messages()
            wait_seconds = None if odoo_reachable else self.forward_retry_interval
            try:
                await asyncio.wait_for(self._spool_has_new_message.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                pass

    async def _forward_pending_messages(self):
        for path in self.spool.pending_paths():
            try:
                await self._call_odoo(self._forward_spooled_message, path)
            except OdooUnavailableError as e:
                logger.warning(
                    "Odoo unreachable, %d message(s) waiting in spool, retry in %ds: %s",
                    len(self.spool.pending_paths()), self.forward_retry_interval, e,
                )
                return False
            except Exception as e:
                logger.error("Unexpected error forwarding %s, kept in spool: %s", path, e, exc_info=True)
                return False
        return True

    def _forward_spooled_message(self, path):
        entry = self.spool.load(path)
        raw_text = entry["raw_message"]
        machine_id = entry["machine_id"] or self._resolve_machine_id(entry)

        if not machine_id:
            self.odoo_client.create_error_log(
                raw_message=raw_text,
                error_message="Unidentified machine: %s on port %s" % (entry["client_ip"], entry["local_port"]),
            )
            self.spool.remove(path)
            return

        try:
            parsed = self.parser.parse_message(raw_text)
        except Exception as e:
            logger.error("HL7 parse error (machine id=%s): %s", machine_id, e, exc_info=True)
            self.odoo_client.create_error_log(
                raw_message=raw_text, error_message="HL7 parse error: %s" % e, machine_id=machine_id,
            )
            self.spool.remove(path)
            return

        if not parsed["results"]:
            logger.info(
                "No result in %s message from machine id=%s (barcode=%s)",
                parsed.get("message_type") or "HL7", machine_id, parsed.get("sample_barcode"),
            )
            self.odoo_client.create_error_log(
                raw_message=raw_text,
                error_message="No OBX result in %s message" % (parsed.get("message_type") or "HL7"),
                machine_id=machine_id,
                sample_barcode=parsed.get("sample_barcode") or None,
            )
            self.spool.remove(path)
            return

        results = parsed["results"]
        for index in range(entry["next_result_index"], len(results)):
            log_id = self._send_result(raw_text, machine_id, parsed, results[index])
            entry["next_result_index"] = index + 1
            if log_id and not entry["first_log_id"]:
                entry["first_log_id"] = log_id
            self.spool.update(path, entry)

        images = parsed.get("images", [])
        if images and entry["first_log_id"]:
            self.odoo_client.save_images(entry["first_log_id"], images)
        elif images:
            logger.warning("Got %d image(s) but no log_id to attach them to", len(images))

        self.spool.remove(path)

    def _resolve_machine_id(self, entry):
        if not self.machines:
            raise OdooUnavailableError("machine list not loaded from Odoo yet")
        sending_app = self.parser.parse_message(entry["raw_message"]).get("sending_app", "")
        machine = self._find_machine(entry["local_port"], entry["client_ip"], sending_app)
        return machine["id"] if machine else None

    def _send_result(self, raw_text, machine_id, parsed, result):
        barcode = result.get("sample_barcode") or parsed.get("sample_barcode", "")
        test_code = result.get("test_code", "")
        try:
            response = self.odoo_client.send_result(
                machine_id=machine_id,
                sample_barcode=barcode,
                test_code=test_code,
                value=result.get("value", ""),
                unit=result.get("unit") or None,
                flags=result.get("flags") or None,
                ref_range=result.get("ref_range") or None,
                raw_message=raw_text,
            )
        except OdooUnavailableError:
            raise
        except Exception as e:
            logger.error("Odoo rejected result (barcode=%s code=%s): %s", barcode, test_code, e)
            self.odoo_client.create_error_log(
                raw_message=raw_text,
                error_message="RPC error for %s: %s" % (test_code, e),
                machine_id=machine_id,
                sample_barcode=barcode or None,
            )
            return None

        logger.info(
            "Result  machine id=%s  barcode=%s  code=%s  value=%s  status=%s  log_id=%s",
            machine_id, barcode, test_code, result.get("value"), response.get("status"), response.get("log_id"),
        )
        return response.get("log_id")

    def _report_status(self, machine, status):
        self._run_in_background(self._write_status(machine, status))

    async def _write_status(self, machine, status):
        last_seen = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if status == "online" else None
        try:
            await self._call_odoo(self.odoo_client.set_machine_status, machine["id"], status, last_seen)
        except Exception as e:
            logger.warning("Could not mark %s %s: %s", machine["name"], status, e)
