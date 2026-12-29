"""Do the readable copies of a configuration really have no password in them? Runs when the Oxidized image is built.

Every line below goes through the filters (oxidized-sanitize) as the switch prints it, with `HUSH...` where a password is.
Afterwards none may be left, and the check before publishing (netops.observed.leftover_secrets) has nothing to complain about.
That check also has to stop on the untouched line, so that a filter that misses one stops the copy instead of leaking.
"""

import subprocess

from netops.observed import leftover_secrets

IOS = """enable secret 9 $9$HUSH
enable password HUSH
enable password level 5 7 0HUSH
username a privilege 15 secret 9 $9$HUSH
username a password 0 HUSH
ntp authentication-key 1 md5 0HUSH 7
ntp authentication-key 10 md5 HUSH
cts sxp default password HUSH
test username a password HUSH
tacacs-server key HUSH
tacacs-server host 10.0.0.1 key 7 0HUSH
radius-server key HUSH
radius-server host 10.0.0.1 auth-port 1812 acct-port 1813 key 7 0HUSH
snmp-server community HUSH RO
snmp-server host 10.0.0.1 version 2c HUSH
ip ftp password HUSH
ip http client password 7 0HUSH
mpls ldp neighbor 10.0.0.1 password HUSH
interface Vlan1
 ip ospf message-digest-key 1 md5 7 0HUSH
 ip ospf authentication-key HUSH
 ipv6 ospf authentication ipsec spi 500 md5 7 0HUSH
 standby 1 authentication text HUSH
 standby 1 authentication md5 key-string 7 0HUSH
 vrrp 1 authentication text HUSH
 isis password HUSH
 ip nhrp authentication HUSH
router ospf 1
 area 0 virtual-link 10.0.0.2 authentication-key HUSH
 area 0 virtual-link 10.0.0.2 message-digest-key 1 md5 7 0HUSH
router isis
 area-password HUSH
router bgp 1
 neighbor 10.0.0.1 password 7 0HUSH
key chain K
 key 7
  key-string 7 0HUSH
tacacs server A
 key 7 0HUSH
aaa server radius dynamic-author
 client 10.0.0.1 server-key 7 0HUSH
aaa group server radius G
 server-private 10.1.1.1 key HUSH
 server-private 10.1.1.2 auth-port 1812 acct-port 1813 key 7 0HUSH
archive
 path ftp://backup:HUSH@files.example.com/x
 authentication mode hmac-sha-256 7 0HUSH
 ospfv3 authentication ipsec spi 501 sha1 7 0HUSH
 ipv6 ospf encryption ipsec spi 500 esp aes-cbc 128 7 0HUSH sha1 7 0HUSH
line vty 0 4
 password 7 0HUSH
username b password 0 HUSH with blanks
crypto isakmp key HUSH address 10.0.0.1
kron policy-list P
 cli copy running-config scp://backup:HUSH@files.example.com/x
event manager applet A
 action 1.0 cli command "username x password HUSH"
app-hosting appid A
 app-resource docker
  run-opts 1 "-e TOKEN=HUSH"
"""
EOS = """enable password sha512 $6$HUSH
username a privilege 15 role network-admin secret sha512 $6$HUSH
ntp authentication-key 1 md5 7 0HUSH
tacacs-server key 7 0HUSH
tacacs-server host 10.0.0.1 key 8a $1c$HUSH==
radius-server host 10.0.0.1 key 7 0HUSH
snmp-server community HUSH ro
snmp-server host 10.0.0.1 version 2c HUSH
snmp-server user u g v3 localized HUSH auth sha HUSH priv aes HUSH
snmp-server user u g v3 localized HUSH auth sha key 7 0HUSH priv aes key 7 0HUSH
snmp-server user u g v3 auth sha key 7 0HUSH priv aes key 7 0HUSH
interface Ethernet1
   ip ospf authentication-key 7 0HUSH
   ip ospf message-digest-key 1 md5 7 0HUSH
   vrrp 1 peer authentication text HUSH
router bgp 1
   neighbor 10.0.0.1 password 7 0HUSH
ip security
   profile P
      shared-key 7 0HUSH
mac security
   profile M
      key abcd1234 8a HUSH fallback
interface Ethernet9
   ospfv3 authentication ipsec spi 500 sha1 passphrase 7 0HUSH
   ospfv3 encryption ipsec spi 500 esp aes-128-cbc sha1 passphrase 7 0HUSH
macsec
   passphrase 7 0HUSH
daemon TerminAttr
   exec /usr/bin/TerminAttr -cvaddr=10.0.0.9:9910 -cvauth=key,HUSH -taillogs
"""
NXOS = """username a password 5 $5$HUSH role network-admin
ntp authentication-key 1 md5 HUSH 7
tacacs-server host 10.0.0.1 key 7 "HUSH"
radius-server key 7 "HUSH"
snmp-server community HUSH group network-operator
snmp-server user u network-admin auth md5 0xHUSH priv aes-128 0xHUSH localizedkey
snmp-server user u network-operator auth sha 0xHUSH priv aes-128 0xHUSH localizedV2key
snmp-server user u network-operator auth sha-256 0xHUSH priv aes-128 0xHUSH localizedkey
key chain K
  key 1
    key-string 7 HUSH
    key-octet-string 7 HUSH
interface Vlan1
  ip ospf message-digest-key 1 md5 3 HUSH
  hsrp 1
    authentication text HUSH
    authentication md5 key-string 7 HUSH
router ospf 1
  area 0 virtual-link 10.0.0.2
    authentication-key 3 HUSH
"""
AOSCX = """user admin group administrators password ciphertext HUSH
ntp authentication-key 1 md5 ciphertext HUSH trusted
ntp authentication-key 2 sha1 ciphertext HUSH
tacacs-server host 10.0.0.1 key ciphertext HUSH vrf mgmt
tacacs-server host 10.0.0.2 key ciphertext HUSH
tacacs-server key ciphertext HUSH
radius-server host 10.0.0.1 key ciphertext HUSH
radius-server host 10.0.0.2 key ciphertext HUSH vrf mgmt
radius-server key ciphertext HUSH
radius dyn-authorization client 10.0.0.1 secret-key ciphertext HUSH
snmp-server community HUSH
snmpv3 user u auth sha auth-pass ciphertext HUSH priv aes priv-pass ciphertext HUSH
keychain K
    key 1
        key-string ciphertext HUSH
interface vlan 10
    ip ospf message-digest-key 1 md5 ciphertext HUSH
    ip ospf authentication-key ciphertext HUSH
    vrrp 1 address-family ipv4
        authentication text ciphertext HUSH
router bgp 65000
    neighbor 10.0.0.1 password ciphertext HUSH
"""
PROCURVE = """key-chain "K"
key-chain "K" key 1 key-string "HUSH"
key-chain "K" key 2 encrypted-key "HUSH"
radius-server host 10.0.0.1 key "HUSH"
tacacs-server host 10.0.0.1 key "HUSH"
snmp-server community "HUSH" unrestricted
snmpv3 user "u" auth sha "HUSH" priv aes "HUSH"
vlan 20
   ip ospf 10.20.0.1 authentication-key "HUSH"
   ip rip 10.20.0.1 authentication-key "HUSH"
   exit
"""
# Lines without a password: they come out as they went in.
PLAIN = """service password-encryption
password encryption aes
banner motd ^C
% Access denied without a password here
^C
aaa authentication login default group tacacs+ local
ntp server 10.0.0.1 key 5 prefer
ntp trusted-key 1
interface GigabitEthernet1/0/1
 description key 7 cabinet, secret santa party
 ip ospf authentication message-digest
vlan 20
 name password 7 desk
key chain K
 key 7
"""


def main():
    wrong = []
    for model, text in (
        ("ios", IOS),
        ("eos", EOS),
        ("nxos", NXOS),
        ("aoscx", AOSCX),
        ("procurve", PROCURVE),
    ):
        shown = subprocess.run(
            ["oxidized-sanitize", model], input=text + PLAIN, capture_output=True, text=True, check=True
        ).stdout
        wrong += [f"{model}: left in the copy: {line}" for line in shown.splitlines() if "HUSH" in line]
        wrong += [
            f"{model}: would stop the copy: {shown.splitlines()[n - 1]}"
            for n in leftover_secrets(shown)
        ]
        if not shown.endswith(PLAIN):
            wrong.append(f"{model}: changed a line without a password:\n{shown[-len(PLAIN) :]}")
        for line, copy in zip(text.splitlines(), shown.splitlines(), strict=False):
            if ("<" in copy) != ("HUSH" in line):
                wrong.append(f"{model}: hides something else: {copy}")
            if "HUSH" in line and not leftover_secrets(line):
                wrong.append(f"{model}: would be published if a filter missed it: {line}")
    if wrong:
        raise SystemExit("\n".join(wrong))
    print("No password is left in the readable copies.")


if __name__ == "__main__":
    main()
