"""Which port the Netdisco connector gives a device, against a real PostgreSQL: python -m lab.netdisco_check DSN

DSN: an EMPTY throwaway database. Two access switches are read; the core between them is not. All tables have only the
columns the connector may read (deploy/compose/netdisco/grants.sql).
"""

import os
import sys

import psycopg

from connectors.netdisco import connector
from netops_inventory import endpoints

TABLES = """
CREATE TABLE device (ip inet, name text, last_macsuck timestamp);
CREATE TABLE device_ip (ip inet, alias inet);
CREATE TABLE device_port (ip inet, port text, remote_ip inet, mac macaddr, is_uplink boolean, slave_of text, up text, remote_id text);
CREATE TABLE device_port_properties (ip inet, port text, remote_is_phone boolean, remote_is_wap boolean);
CREATE TABLE node (mac macaddr, switch inet, port text, vlan text, active boolean, time_last timestamp);
CREATE TABLE node_ip (ip inet, mac macaddr, active boolean, time_last timestamp, dns text);
CREATE TABLE node_nbt (mac macaddr, nbname text, active boolean, time_last timestamp);
"""
SW1, SW2, SW3, CORE = "192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.254"
CAMERA, PC, PHONE, AXIS, SERVER, FAR, DESK, WIFI = (f"00:00:00:00:00:0{n}" for n in range(1, 9))
USERS = [f"00:00:00:00:01:{n:02x}" for n in range(8)]


def expect(label, actual, wanted):
    if actual != wanted:
        raise SystemExit(f"FAIL {label}: {actual!r}, expected {wanted!r}")
    print("ok  ", label)


def main(dsn):
    with psycopg.connect(dsn) as db:
        db.execute(TABLES)
        for address in (SW1, SW2, SW3):
            db.execute(
                "INSERT INTO device VALUES (%s, %s, now() AT TIME ZONE 'UTC')", (address, address)
            )
        port = "INSERT INTO device_port (ip, port, remote_ip, mac, is_uplink, slave_of, up) VALUES (%s, %s, %s, NULL, %s, %s, 'up')"
        for switch in (SW1, SW2):
            db.execute(
                port, (switch, "Gi24", CORE, True, None)
            )  # the core announces itself, but is not read
            db.execute(port, (switch, "Gi1", None, None, None))
        db.execute(port, (SW1, "Gi2", "198.51.100.2", True, None))  # an IP phone with a PC behind it
        db.execute("INSERT INTO device_port_properties VALUES (%s, 'Gi2', true, false)", (SW1,))
        db.execute(port, (SW1, "Gi3", "198.51.100.3", True, None))  # a camera that speaks LLDP
        db.execute(port, (SW1, "Po1", None, True, None))  # Netdisco calls every port-channel an uplink
        db.execute(port, (SW1, "Gi4", None, None, "Po1"))
        db.execute(port, (SW2, "Gi23", SW3, True, "Po9"))  # a port-channel to a switch that is read
        db.execute(port, (SW2, "Po9", None, True, None))

        # A wireless bridge: SW1 Gi5 - AP ~ AP - Gi5 SW2. SW1 is read last, so its view of SW2's devices is the newest.
        for switch, address in ((SW1, "198.51.100.11"), (SW2, "198.51.100.12")):
            db.execute(port, (switch, "Gi5", address, True, None))
            db.execute("INSERT INTO device_port_properties VALUES (%s, 'Gi5', false, true)", (switch,))
        db.execute(
            "UPDATE device_port SET remote_id = CASE ip WHEN %s THEN 'ap1' ELSE 'ap2' END WHERE port = 'Gi5'",
            (SW1,),
        )
        db.execute(
            "UPDATE device SET last_macsuck = last_macsuck + interval '10 seconds' WHERE ip = %s",
            (SW1,),
        )

        def seen(mac, switch, port, active=True):
            db.execute(
                "INSERT INTO node VALUES (%s, %s, %s, '10', %s, (SELECT last_macsuck FROM device WHERE ip = %s))",
                (mac, switch, port, active, switch),
            )

        # Netdisco keeps one active row per MAC and VLAN: the last switch that was read, here through its uplink.
        seen(CAMERA, SW1, "Gi1", active=False)
        for mac in (CAMERA, *USERS):
            seen(mac, SW2, "Gi24")
        seen(PHONE, SW1, "Gi2")
        seen(PC, SW1, "Gi2")
        seen(AXIS, SW1, "Gi3")
        seen(SERVER, SW1, "Po1")
        seen(FAR, SW2, "Po9")
        seen(DESK, SW2, "Gi6")
        seen(DESK, SW1, "Gi5")
        seen(WIFI, SW1, "Gi5")
        seen(CAMERA, SW2, "Gi5", active=False)
    os.environ["NETDISCO_DSN"] = dsn
    fields = connector.load_mapping("none")
    topology = connector.topology()
    expect(
        "ports with a real or crowded neighbor are uplinks",
        topology["uplinks"],
        {(SW2, "Gi24"), (SW2, "Gi23"), (SW2, "Po9")},
    )
    expect(
        "one device that announces itself is not, nor is an access point",
        topology["doubtful"],
        {(SW1, "Gi3"), (SW1, "Gi24"), (SW1, "Gi5"), (SW2, "Gi5")},
    )
    found = endpoints.locate(
        connector.records(connector.read(fields)[0], fields),
        topology["uplinks"],
        topology["own"],
        topology["doubtful"],
    )
    where = {mac: (row["switch"], row["port"]) for mac, row in found.items()}
    expect(
        "everything is on its own port, although Netdisco marked it inactive or an uplink",
        where,
        {
            CAMERA: (SW1, "Gi1"),
            PHONE: (SW1, "Gi2"),
            PC: (SW1, "Gi2"),
            AXIS: (SW1, "Gi3"),
            SERVER: (SW1, "Po1"),
            DESK: (SW2, "Gi6"),  # not where the wireless bridge shows it
            WIFI: (SW1, "Gi5"),
        },
    )
    expect(
        "the wireless bridge is found from both MAC tables",
        connector.bridges(),
        [{"ends": ((SW1, "Gi5"), (SW2, "Gi5")), "names": ("ap1", "ap2"), "seen": (1, 1), "sure": True}],
    )
    print("NETDISCO PASSED")


if __name__ == "__main__":
    main(sys.argv[1])
