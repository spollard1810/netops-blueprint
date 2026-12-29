"""Which port the Netdisco connector gives a device, against a real PostgreSQL: lab/netbox_checks.sh lab/netdisco_check.py

DSN: an EMPTY throwaway database. Two access switches are read; the core between them is not. All tables have only the
columns the connector may read (deploy/compose/netdisco/grants.sql).
"""

import os
from datetime import UTC, datetime, timedelta

import psycopg

from connectors.netdisco import connector
from netops_inventory import endpoints, netdisco
from netops_inventory.model import Device

TABLES = """
CREATE TABLE device (ip inet, name text, last_macsuck timestamp, serial text, last_discover timestamp);
CREATE TABLE device_ip (ip inet, alias inet);
CREATE TABLE device_port (ip inet, port text, remote_ip inet, mac macaddr, is_uplink boolean, slave_of text, up text, remote_id text,
                          remote_port text, type text);
CREATE TABLE device_port_properties (ip inet, port text, remote_is_phone boolean, remote_is_wap boolean);
CREATE TABLE node (mac macaddr, switch inet, port text, vlan text, active boolean, time_last timestamp);
CREATE TABLE node_ip (ip inet, mac macaddr, active boolean, time_last timestamp, dns text);
CREATE TABLE node_nbt (mac macaddr, nbname text, active boolean, time_last timestamp);
CREATE TABLE device_port_power (ip inet, port text, status text);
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
            "UPDATE device SET last_macsuck = last_macsuck - interval '10 seconds' WHERE ip != %s",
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
    expect(
        "a later MAC poll can confirm forwarding",
        connector.seen_after(SW1, "Gi1", "2000-01-01T00:00:00Z"),
        True,
    )
    expect(
        "old polls cannot clear a restart",
        connector.seen_after(SW1, "Gi1", "2999-01-01T00:00:00Z"),
        False,
    )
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

    cameras(dsn)

    def fresh():
        return {row["address"]: row["fresh"] for row in connector.discovered()["devices"]}

    expect("never discovered is not fresh", fresh(), {SW1: False, SW2: False, SW3: False})
    with psycopg.connect(dsn) as db:
        for address, age in ((SW1, "1 hour"), (SW2, "27 hours"), (SW3, "-1 hour")):
            db.execute(
                "UPDATE device SET last_discover = now() AT TIME ZONE 'UTC' - %s::interval WHERE ip = %s",
                (age, address),
            )
    expect(
        "only a recent discover is fresh, not an old one or one ahead of the clock",
        fresh(),
        {SW1: True, SW2: False, SW3: False},
    )
    answered = {row["address"]: row["answered"] for row in connector.answered()}
    age = {
        address: round((datetime.now(UTC) - when) / timedelta(hours=1))
        for address, when in answered.items()
    }
    other = "198.51.100.201"  # another address of a switch
    expect(
        "the last answer is the newer of discover and MAC poll",
        age,
        {SW1: 0, SW2: 0, SW3: -1, other: 0},
    )
    with psycopg.connect(dsn) as db:
        for ip, alias in ((SW1, SW2), (SW1, "192.0.2.110"), (SW1, "192.0.2.111"), (SW2, "192.0.2.111")):
            db.execute("INSERT INTO device_ip (ip, alias) VALUES (%s, %s)", (ip, alias))
    named = {row["address"]: row["answered"] for row in connector.answered()}
    expect(
        "also by another address of one switch, not by one that two have",
        named,
        answered | {"192.0.2.110": answered[SW1]},
    )
    with psycopg.connect(dsn) as db:
        db.execute(
            "DELETE FROM device_ip WHERE alias = ANY(%s::inet[])",
            ([SW2, "192.0.2.110", "192.0.2.111"],),
        )
    with psycopg.connect(dsn) as db:
        for address, name in ((SW1, "access.a.example.net"), (SW2, "access.b.example.net")):
            db.execute("UPDATE device SET name = %s WHERE ip = %s", (name, address))
        db.execute(
            "UPDATE device SET last_macsuck = last_macsuck - interval '2 days' WHERE ip = %s", (SW2,)
        )
        db.execute("UPDATE device SET last_macsuck = NULL WHERE ip = %s", (SW3,))
    expect(
        "namesakes keep full name and own freshness; an old or missing MAC poll is not fresh",
        connector.topology()["switches"],
        {
            SW1: {"name": "access.a.example.net", "fresh": True},
            SW2: {"name": "access.b.example.net", "fresh": False},
            SW3: {"name": SW3, "fresh": False},
        },
    )
    with psycopg.connect(dsn) as db:
        db.execute("ALTER TABLE node RENAME TO node_unreadable")
    try:
        connector.read(fields)
    except psycopg.Error:
        print("ok   a table that cannot be read is an error, not an empty network")
    else:
        raise SystemExit("FAIL a table that cannot be read gave an answer")
    print("NETDISCO PASSED")


def cameras(dsn):
    """What the camera jobs and `refresh` ask Netdisco for."""
    address, moved = "198.51.100.3", "00:00:00:00:00:0a"
    devices = [
        Device(name, ip, "ios", "lab", "access", "C9300-24T", None)
        for name, ip in (("sw1", SW1), ("sw2", SW2))
    ]

    def places(known):
        found = netdisco.sightings(known, devices, reader=connector)
        return {
            mac: (row and (row["device"], row["port"]), issues) for mac, (row, issues) in found.items()
        }

    expect(
        "a camera whose neighbor entry nobody can tell from a small switch stays in doubt",
        places({AXIS: None}),
        {AXIS: (("sw1", "Gi3"), [endpoints.NEIGHBOR])},
    )
    expect(
        "the recorder's address shows that the neighbor is the camera itself",
        places({AXIS: address}),
        {AXIS: (("sw1", "Gi3"), [])},
    )
    with psycopg.connect(dsn) as db:
        db.execute(
            "INSERT INTO node_ip VALUES (%s, %s, true, now() AT TIME ZONE 'UTC')", (address, AXIS)
        )
        db.execute(
            "INSERT INTO node_ip VALUES (%s, %s, true, now() AT TIME ZONE 'UTC' - interval '1 day')",
            ("198.51.100.4", CAMERA),
        )
        for port, days in (("Gi7", 9), ("Gi8", 2)):
            db.execute(
                "INSERT INTO node VALUES (%s, %s, %s, '10', false, now() AT TIME ZONE 'UTC' - make_interval(days => %s))",
                (moved, SW2, port, days),
            )
        db.execute("INSERT INTO device_port_power VALUES (%s, 'Gi3', 'deliveringPower')", (SW1,))
        db.execute("INSERT INTO device_ip VALUES (%s, '198.51.100.201')", (SW1,))
    expect(
        "so does the address Netdisco knows its MAC under",
        places({AXIS: None, CAMERA: None, FAR: None, moved: None}),
        {
            AXIS: (("sw1", "Gi3"), []),
            CAMERA: (("sw1", "Gi1"), []),
            FAR: (None, ["transit observation only", "no recent MAC observation"]),
            moved: (("sw2", "Gi8"), ["no recent MAC observation"]),
        },
    )
    expect(
        "only a recent address counts",
        netdisco.resolve_addresses({address, "198.51.100.4"}, reader=connector),
        {address: {AXIS}},
    )
    expect(
        "the power of a port",
        [(row["port"], row["status"]) for row in connector.power({(SW1, "Gi3"), (SW1, "Gi1")})],
        [("Gi3", "deliveringPower")],
    )
    expect("every address of a switch", connector.addresses()[SW1], {SW1, "198.51.100.201"})
    expect("read under any of them", 0 <= connector.last_read("198.51.100.201")[1] < 600, True)
    with psycopg.connect(dsn) as db:
        db.execute("INSERT INTO device_ip VALUES (%s, %s)", (SW2, SW1))
    expect("another switch may have its address too", 0 <= connector.last_read(SW1)[1] < 600, True)
    with psycopg.connect(dsn) as db:
        db.execute("DELETE FROM device_ip WHERE ip = %s AND alias = %s", (SW2, SW1))
    try:
        connector.last_read("198.51.100.250")
    except ValueError:
        print("ok   an address Netdisco does not know has no reading")
    else:
        raise SystemExit("FAIL a reading for an address Netdisco does not know")


if __name__ == "__main__":
    main(os.environ["LAB_NETDISCO_DSN"])
