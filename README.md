# LIS Daemon — HL7 result receiver for Odoo HMS

Standalone service that receives lab results from Mindray analyzers over HL7 v2.3.1 / MLLP (TCP) and forwards them to Odoo (`dnd_lab_lis_connector`) over XML-RPC.

## Architecture

```
Analyzer ──HL7/MLLP (analyzer is the TCP client)──> lis-daemon ──XML-RPC──> Odoo
                                                       │
                                                  logs/spool/  (message kept until Odoo has it)
```

| Port | Analyzer |
|---|---|
| 5001 | BS-240Pro (biochemistry) |
| 5002 | BC-780 (hematology) |
| 5003 | CL-1200i (immunology) |

## Message flow

1. The analyzer connects to its port. Connections from outside `allowed_networks` are closed immediately.
2. The machine is identified by the **port** it connected to (`port_receive` on `dnd.lis.machine`), then by source IP, then by MSH-3.
3. Each MLLP frame is written to `logs/spool/` **before** the ACK is sent.
4. A single forwarder sends spooled messages to Odoo (`action_receive_result` per OBX result) and deletes the file once delivered. If Odoo is unreachable, the file stays and delivery is retried every `forward_retry_interval` seconds, resuming at the first result not yet delivered.
5. Messages from an unidentified machine, unparsable messages and messages without results are stored in Odoo as `error` result logs.

Connections stay open (`tcp.receive_timeout`, default 86400 s): the analyzers keep a permanent connection.

## Configuration

Environment (`.env`, see `.env.example`): `ODOO_URL`, `ODOO_DB`, `ODOO_USER_LOGIN`, `ODOO_API_KEY` or `ODOO_PASSWORD`, `LIS_LOG_LEVEL`, `DOCKER_NETWORK_EXTERNAL`, `DOCKER_NETWORK`.

`config/daemon.yml`:

| Key | Purpose |
|---|---|
| `daemon.listen_ports` | Ports to listen on |
| `daemon.allowed_networks` | Source networks allowed to connect (empty = all) |
| `daemon.spool_dir` | Spool directory (inside the mounted `logs/` volume) |
| `daemon.forward_retry_interval` | Seconds between delivery attempts while Odoo is down |
| `daemon.tcp.receive_timeout` | Idle seconds before a connection is closed |
| `hl7.obx.ignored_observation_markers` | OBX-3 markers of NM lines that are not results (BC-780 histogram/scattergram metadata, `-IM` suspicion flags) |

In Odoo, each `dnd.lis.machine` needs `port_receive` set to its port and `ip_address` set to the **analyzer's own IP** (the sender, not the server).

## Run

```bash
cp .env.example .env
docker compose up -d --build
docker compose logs -f lis-daemon
```

Source code is copied into the image: after a code change, rebuild with `docker compose up -d --build`. A change limited to `config/daemon.yml` only needs `docker compose restart lis-daemon`.

## Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t . -v
```

`tests/fixtures/bc780_cbc.hl7` is a real BC-780 message (no patient data).

## Troubleshooting

| Issue | Check |
|---|---|
| `Unidentified machine ... on port N` | `port_receive` of the machine record in Odoo |
| `Port N belongs to X but connection comes from IP` | The analyzer IP changed: update `ip_address` in Odoo |
| `Odoo unreachable, N message(s) waiting in spool` | Odoo container / `ODOO_URL`; messages are delivered automatically when Odoo is back |
| Results `unmatched` in Odoo | The sample ID on the analyzer is not an Odoo sample (`LS###`) |
| Analyzer shows "Impossible de connecter le serveur LIS" | Host IP/port in the analyzer LIS settings (server is 192.9.101.200) |
