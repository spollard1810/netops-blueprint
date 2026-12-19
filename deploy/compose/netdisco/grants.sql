-- Columns the read-only `tracker` role (netops readers, postgres/databases) may read in Netdisco's tables.
-- Applied by nd-grants after every Netdisco schema update; edit here when a reader needs another column.
GRANT SELECT (mac, switch, port, vlan, active, time_last) ON node TO tracker;
GRANT SELECT (ip, port, remote_ip, remote_port) ON device_port TO tracker;
GRANT SELECT (ip, mac, active, time_last) ON node_ip TO tracker;
GRANT SELECT (ip, port, status) ON device_port_power TO tracker;
GRANT SELECT (ip, model, serial, os_ver, last_discover, last_macsuck, last_arpnip) ON device TO tracker;
