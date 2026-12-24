-- Columns the read-only `tracker` role (netops readers, postgres/databases) may read in Netdisco's tables.
-- Applied by nd-grants after every Netdisco schema update; edit here when a reader needs another column.
GRANT SELECT (mac, switch, port, vlan, active, time_last) ON node TO tracker;
GRANT SELECT (ip, port, type, remote_ip, remote_port, remote_id, mac, is_uplink, slave_of, up) ON device_port TO tracker;
GRANT SELECT (ip, port, remote_is_phone, remote_is_wap) ON device_port_properties TO tracker;
GRANT SELECT (ip, mac, active, time_last, dns) ON node_ip TO tracker;
GRANT SELECT (ip, port, status) ON device_port_power TO tracker;
GRANT SELECT (mac, nbname, active, time_last) ON node_nbt TO tracker;
GRANT SELECT (ip, alias) ON device_ip TO tracker;
GRANT SELECT (ip, name, model, serial, os_ver, last_discover, last_macsuck, last_arpnip) ON device TO tracker;
