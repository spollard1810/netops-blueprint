#!/usr/bin/env python3
"""A small stateful emulator of the Cisco IOS-XE command line, for testing the platform without Cisco software.

Written from public documentation and the behaviour the open-source clients (cisco.ios, Oxidized) expect. It
contains no Cisco code, image or text dump, and it is not a switch: no ports, no traffic, no SNMP. What it does:

  * SSH login, prompts, abbreviations, `?`, paging, `| include|exclude|begin|section`
  * a running and a startup configuration that commands really change; unsaved changes are lost on restart
  * configuration applied line by line, so a rejected line leaves the lines before it in place (as on IOS)
  * IOS's own way of printing: defaults hidden, unnamed VLANs grouped (`vlan 20,30`), long trunk lists split over
    `switchport trunk allowed vlan add` lines, VLANs absent from the configuration unless VTP is transparent or off
  * `configure terminal revert timer`: without `configure confirm` in time, the configuration from before comes back
  * lines that differ between running and startup without anybody's change: `ntp clock-period`, and a certificate, which the
    startup configuration only names; both only when the configuration it starts with has them
  * firmware: files on flash that come over SCP, `boot system`, `reload`, and on a version with install mode `install add`,
    `activate` and `commit` with its own way back. An image is a text file that begins with `emulated VERSION`
  * read-only accounts whose configuration commands fail authorization (like TACACS+ command authorization)

A command that is not in the rules below is refused with IOS's error, never silently accepted: a test that passes
here only used commands somebody wrote down. ASSUMED marks output to compare with a real switch first.

`Switch` and `Shell` need only the standard library (tests/test_ios_emulator.py drives them directly);
`serve` needs asyncssh and is what the container runs.
"""

import copy
import hashlib
import hmac
import os
import re
import time
from pathlib import Path

VLAN_LINE = 60  # ASSUMED: longest VLAN list on one line before IOS continues with `add`
INTERFACES = (
    "AppGigabitEthernet",
    "FastEthernet",
    "FortyGigabitEthernet",
    "GigabitEthernet",
    "Loopback",
    "Port-channel",
    "TenGigabitEthernet",
    "TwentyFiveGigE",
    "Vlan",
)
VIRTUAL = ("Loopback", "Port-channel", "Vlan")
# Order in which the switch prints top-level lines and the lines of an interface (longest matching prefix).
GLOBAL_ORDER = (
    "version",
    "hostname",
    "boot system",
    "archive",
    "username",
    "aaa",
    "ip name-server",
    "vtp",
    "mac address-table",
    "dot1x",
    "spanning-tree",
    "interface",
    "ip access-list",
    "logging",
    "snmp-server",
    "tacacs server",
    "banner",
    "line",
    "ntp",
)
REBOOT = 20  # seconds without an answer
FREE = 4 * 10**9  # bytes free on flash
# ASSUMED: any certificate; only the form of the lines counts.
CERTIFICATE = [
    "  30820330 30820218 A0030201 02020101 300D0609 2A864886 F70D0101",
    "  0B0500",
    "  \tquit",
]
PORT_ORDER = (
    "description",
    "no switchport",
    "switchport access vlan",
    "switchport trunk native vlan",
    "switchport trunk allowed vlan",
    "switchport mode",
    "switchport nonegotiate",
    "switchport voice vlan",
    "no ip address",
    "ip address",
    "power inline",
    "shutdown",
    "authentication",
    "mab",
    "snmp trap",
    "dot1x",
    "spanning-tree",
)


class Rejected(Exception):
    """The switch refuses a command: `text` is printed; with `offset` a caret marks that column first."""

    def __init__(self, text, offset=None):
        super().__init__(text)
        self.text, self.offset = text, offset


def invalid(offset):
    return Rejected("% Invalid input detected at '^' marker.\n", offset)


def expand(text):
    """`10-12,20` -> {10, 11, 12, 20}; anything else raises ValueError."""
    found = set()
    for part in text.split(","):
        match = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        if not match:
            raise ValueError(text)
        low, high = int(match[1]), int(match[2] or match[1])
        if not 1 <= low <= high <= 4094:
            raise ValueError(text)
        found |= set(range(low, high + 1))
    return found


def compact(vids):
    """{10, 11, 12, 20} -> ['10-12', '20']; a run becomes a range from three VLANs on."""
    out, run = [], []
    for vid in [*sorted(vids), None]:
        if run and vid != run[-1] + 1:
            out += [f"{run[0]}-{run[-1]}"] if len(run) > 2 else [str(v) for v in run]
            run = []
        run.append(vid)
    return out


def rank(line, order):
    matches = [i for i, prefix in enumerate(order) if line.startswith(prefix)]
    return max(matches, key=lambda i: len(order[i])) if matches else None


class Switch:
    """One device: configuration, saved configuration and identity. `store` is where `write memory` goes."""

    def __init__(
        self,
        startup,
        *,
        model="C9300-24T",
        serial="EMU00000001",
        version="17.12.04",
        store=None,
        flash=None,
    ):
        self.flash = flash  # the folder with the files
        self.restarts = False  # it is on its way down
        self.trial = None  # (when, the version to go back to) until `install commit`
        self.model, self.serial, self.version, self.store = model, serial, version, store
        self.booted = time.time()
        self.changed = self.saved = None
        self.blocks = []  # [[first line, child lines (with their indentation)...], ...]
        self.vlans = {}  # vid -> name, or None for the default name
        self.revert = None  # (when, blocks, VLANs) while a change waits for `configure confirm`
        self.load(startup)
        self.startup = self.stored()

    # Configuration text ------------------------------------------------------------------------------------------
    def load(self, text):
        lines = iter(text.splitlines())
        for line in lines:
            line = line.rstrip()
            if not line or line.startswith("!") or line == "end":
                continue
            if line[0] == " ":
                self._load_child(line)
                continue
            vlan = re.fullmatch(r"vlan (\d[\d,-]*)", line)
            self._vlans = expand(vlan[1]) if vlan else None
            if vlan:
                self.vlans.update(dict.fromkeys(self._vlans))
                continue
            block = [line]
            self.blocks.append(block)
            if line.startswith("banner "):
                for body in lines:
                    block.append(body)
                    if body.strip() == "^C":
                        break

    def _load_child(self, line):
        if self._vlans is not None:
            if line.startswith(" name "):
                self.vlans.update(dict.fromkeys(self._vlans, line.split(None, 1)[1]))
            return
        block = self.blocks[-1]
        certificate = re.fullmatch(r"( certificate .+) nvram:\S+", line)
        if certificate:
            block += [certificate[1], *CERTIFICATE]
            return
        more = re.fullmatch(r" switchport trunk allowed vlan add (\S+)", line)
        if more:
            block[-1] += "," + more[1]
        else:
            block.append(line)

    @property
    def hostname(self):
        return self.find("hostname ")[0].split()[1]

    @property
    def vlans_in_config(self):
        return self.find("vtp mode transparent") is not None or self.find("vtp mode off") is not None

    def find(self, prefix):
        return next(
            (b for b in self.blocks if b[0] == prefix.rstrip() or b[0].startswith(prefix)), None
        )

    def exact(self, head):
        return next((b for b in self.blocks if b[0] == head), None)

    def insert(self, head):
        """Add a top-level line where IOS prints that kind of line."""
        new, position, last = rank(head, GLOBAL_ORDER), 0, -1
        for index, block in enumerate(self.blocks):
            last = max(last, rank(block[0], GLOBAL_ORDER) or 0)
            if new is None or last <= new:
                position = index + 1
        block = [head]
        self.blocks.insert(position, block)
        return block

    def text(self):
        out, previous = [], None
        body = [(b[0].split()[0], self._print(b)) for b in self.blocks]
        first_port = next((i for i, (kind, _) in enumerate(body) if kind == "interface"), len(body))
        body[first_port:first_port] = [("vlan-block", lines) for lines in self._print_vlans()]
        for kind, lines in body:
            if kind != previous or len(lines) > 1:
                out.append("!")
            out += lines
            previous = kind
        return "".join(line + "\n" for line in [*out[1:], "!", "end"])

    def stored(self):
        """What `write memory` writes: a certificate goes to a file of its own, and the configuration only names that."""
        return re.sub(
            r"(?m)^( certificate .+)\n(?:  .*\n)+", r"\1 nvram:IOS-Self-Sig#1.cer\n", self.text()
        )

    def same(self):
        """Whether nothing is unsaved."""

        def lines(text):
            return [one for one in text.splitlines() if not one.startswith(("!", "ntp clock-period"))]

        return lines(self.stored()) == lines(self.startup)

    def correct_clock(self):
        """An older Catalyst with a time server writes `ntp clock-period` into the running configuration by itself, every now
        and then with another number."""
        for block in self.blocks:
            if found := re.fullmatch(r"ntp clock-period (\d+)", block[0]):
                block[0] = f"ntp clock-period {int(found[1]) + 1}"

    def _print_vlans(self):
        """Named VLANs one by one; neighbouring VLANs with the default name share a line."""
        if not self.vlans_in_config:
            return
        group = []
        for vid, name in [*sorted(self.vlans.items()), (None, "")]:
            if name is None:
                group.append(vid)
                continue
            if group:
                yield ["vlan " + ",".join(compact(group))]
                group = []
            if vid is not None:
                yield [f"vlan {vid}", f" name {name}"]

    @staticmethod
    def _print(block):
        out = []
        for line in block:
            head = " switchport trunk allowed vlan "
            if not line.startswith(head) or len(line) - len(head) <= VLAN_LINE:
                out.append(line)
                continue
            row, prefix = "", head
            for item in line[len(head) :].split(","):
                if row and len(row) + 1 + len(item) > VLAN_LINE:
                    out.append(prefix + row)
                    row, prefix = "", head + "add "
                row += ("," if row else "") + item
            out.append(prefix + row)
        return out

    # State changes -----------------------------------------------------------------------------------------------
    def touch(self, user):
        self.changed = f"{self.clock()} by {user}"

    def arm(self, minutes):
        self.revert = time.monotonic() + minutes * 60, copy.deepcopy(self.blocks), dict(self.vlans)

    def undo(self):
        _, self.blocks, self.vlans = self.revert
        self.revert = None
        self.touch("rollback")

    def image(self, name):
        """The bytes of a file on flash."""
        path = self.flash and self.flash / re.sub(r"^flash:/?", "", name)
        if not path or not path.is_file():
            raise Rejected(f"%Error opening {name} (No such file or directory)\n")
        return path.read_bytes()

    def starts(self, name):
        """The version that image has."""
        found = re.match(rb"emulated (\S+)", self.image(name))
        return found and found[1].decode()

    def restart(self):
        """What it has not saved is gone. A version without install mode starts the first image of `boot system` it finds."""
        if "(" in self.version:
            for block in self.blocks:
                for name in (
                    block[0].removeprefix("boot system ").split(";")
                    if "boot system" in block[0]
                    else ()
                ):
                    try:
                        version = self.starts(name.split()[-1])
                    except Rejected:
                        continue
                    if version:
                        self.version = version
                        break
                else:
                    continue
                break
        self.blocks, self.vlans, self.revert = [], {}, None
        self.load(self.startup)
        self.booted, self.restarts = time.time(), True

    def expire(self):
        if self.trial and time.monotonic() >= self.trial[0]:
            self.version, self.trial = self.trial[1], None
            self.restart()
        if self.revert and time.monotonic() >= self.revert[0]:
            self.undo()

    def save(self, user):
        self.saved = f"{self.clock()} by {user}"
        self.startup = self.header() + self.stored()
        if self.store:
            temporary = self.store.with_suffix(".new")
            temporary.write_text(self.startup, encoding="utf-8")
            temporary.replace(self.store)

    def header(self):
        out = "!\n"
        if self.changed:
            out += f"! Last configuration change at {self.changed}\n"
        if self.saved:
            out += f"! NVRAM config last updated at {self.saved}\n"
        return out + ("!\n" if out != "!\n" else "")

    @staticmethod
    def clock():
        return time.strftime("%H:%M:%S UTC %a %b %d %Y", time.gmtime()).replace(" 0", " ")

    def ports(self):
        return [b for b in self.blocks if b[0].startswith("interface ")]


# Command rules -----------------------------------------------------------------------------------------------------
def interface_name(text):
    match = re.fullmatch(r"([A-Za-z-]+)(\d+(?:/\d+)*)", text)
    if not match:
        raise ValueError(text)
    kinds = [k for k in INTERFACES if k.lower().startswith(match[1].lower())]
    if len(kinds) != 1:
        raise ValueError(text)
    return kinds[0] + match[2]


def address(text):
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", text) or any(int(p) > 255 for p in text.split(".")):
        raise ValueError(text)
    return text


def vlan_id(text):
    if len(found := expand(text)) != 1:
        raise ValueError(text)
    return found.pop()


def number(text):
    if not text.isdigit():
        raise ValueError(text)
    return int(text)


PARAMETERS = {
    "<word>": str,
    "<line>": str,  # the rest of the line, spaces included
    "<vlan>": vlan_id,
    "<vlans>": expand,
    "<interface>": interface_name,
    "<ip>": address,
    "<number>": number,
}
RULES = {}


def rule(mode, *patterns, no=False):
    """Register a handler for command patterns in one CLI mode. Words may be abbreviated; `no` allows negation."""

    def register(function):
        for pattern in patterns:
            RULES.setdefault(mode, []).append((pattern.split(), function, no))
        return function

    return register


def match(mode, line, offset=0):
    """(handler, negated, parameter values) for one command, or the error IOS prints for it."""
    words = [(m.group(), m.start() + offset) for m in re.finditer(r"\S+", line)]
    if not words:
        raise invalid(offset)
    negated = words[0][0].lower() == "no" and mode != "exec"
    if negated:
        words.pop(0)
        if not words:
            raise Rejected("% Incomplete command.\n\n")
    live = [(tokens, function, []) for tokens, function, no in RULES[mode] if no or not negated]
    for index, (word, column) in enumerate(words):
        live = [item for item in live if len(item[0]) > index]
        literals = {
            t[index] for t, _, _ in live if t[index].startswith(word.lower()) and t[index][0] != "<"
        }
        if word.lower() in literals:
            literals = {word.lower()}
        if len(literals) > 1:
            raise Rejected(f'% Ambiguous command:  "{line.strip()}"\n')
        if literals:
            live = [item for item in live if item[0][index] in literals]
            continue
        taken = []
        for tokens, function, values in live:
            if tokens[index][0] != "<":
                continue
            rest = line[column - offset :].rstrip() if tokens[index] == "<line>" else word
            try:
                value = PARAMETERS[tokens[index]](rest)
            except ValueError:
                continue
            if tokens[index] == "<line>":
                return function, negated, [*values, value]
            taken.append((tokens, function, [*values, value]))
        if not taken:
            raise invalid(column)
        live = taken
    for tokens, function, values in live:
        if len(tokens) == len(words):
            return function, negated, values
    if negated:  # `no description`: the value may be left out
        for tokens, function, values in live:
            if all(token[0] == "<" for token in tokens[len(words) :]):
                return function, negated, values
    raise Rejected("% Incomplete command.\n\n")


class Shell:
    """One login. `run` takes a line and returns what the switch prints; `prompt` is the next prompt."""

    SUFFIX = {
        "exec": "",
        "config": "(config)",
        "port": "(config-if)",
        "vlan": "(config-vlan)",
        "acl": "(config-std-nacl)",
        "tacacs": "(config-server-tacacs)",
        "archive": "(config-archive)",
        "line": "(config-line)",
    }

    def __init__(self, switch, user="admin", *, write=True):
        self.switch, self.user, self.write = switch, user, write
        self.mode, self.block, self.vlans = "exec", None, ()
        self.answer = None  # takes the next line instead of the parser (a filename, a banner's text)
        self.asking = False  # `answer` wants a single key: [confirm]
        self.length, self.closed = 24, False

    @property
    def prompt(self):
        return "" if self.answer else f"{self.switch.hostname}{self.SUFFIX[self.mode]}#"

    def run(self, line):
        self.switch.expire()
        if self.answer:
            return self.answer(line)
        column = len(self.prompt)
        line = line.rstrip()
        if not line.strip() or line.lstrip().startswith("!"):
            return ""
        try:
            return self._run(line) or ""
        except Rejected as refused:
            caret = "" if refused.offset is None else " " * (column + refused.offset) + "^\n"
            return caret + refused.text

    def _run(self, line):
        word = line.split()[0].lower()
        if self.mode != "exec":
            if word == "end":
                self.leave("exec")
                return ""
            if word == "exit":
                self.leave("exec" if self.mode == "config" else "config")
                return ""
            if word == "do" and len(line.split()) > 1:
                return self._exec(line.lstrip()[2:].lstrip())
            return self._configure(line)
        return self._exec(line)

    def leave(self, mode):
        self.mode, self.block, self.vlans = mode, None, ()

    def _exec(self, line):
        command, _, pipe = line.partition("|")
        function, _, values = match("exec", self._join(command))
        out = function(self, *values) or ""
        return self._filter(out, pipe.strip()) if pipe else out

    def _configure(self, line):
        line = self._join(line)
        modes = [self.mode] if self.mode == "config" else [self.mode, "config"]
        error = None
        for mode in modes:  # a sub-mode also takes global commands, which leave it
            try:
                function, negated, values = match(mode, line)
            except Rejected as refused:
                error = error or refused
                continue
            before = self.switch.text(), dict(self.switch.vlans)
            place = self.mode, self.block, self.vlans
            if mode == "config":
                self.leave("config")
            try:
                out = function(self, negated, *values)
            except Rejected:
                self.mode, self.block, self.vlans = place
                raise
            if (self.switch.text(), self.switch.vlans) != before:
                self.switch.touch(self.user)
            return out
        raise error

    @staticmethod
    def _join(line):
        """`interface gi 1/0/1` is `interface gi1/0/1`."""
        return re.sub(r"(?i)(\bint\w*\s+[a-z-]+)\s+(?=\d)", r"\1", line)

    @staticmethod
    def _filter(text, pipe):
        action, _, pattern = pipe.partition(" ")
        names = [n for n in ("begin", "exclude", "include", "section") if n.startswith(action.lower())]
        try:
            wanted = re.compile(pattern.strip())
        except re.error:
            names = []
        if len(names) != 1 or not action or not pattern:
            raise Rejected("% Invalid input detected at '^' marker.\n", 0)
        lines = text.splitlines(keepends=True)
        if names[0] == "begin":
            start = next((i for i, line in enumerate(lines) if wanted.search(line)), len(lines))
            return "".join(lines[start:])
        if names[0] != "section":
            keep = names[0] == "include"
            return "".join(line for line in lines if bool(wanted.search(line)) == keep)
        out, inside = [], False
        for line in lines:
            inside = bool(wanted.search(line)) or (inside and line.startswith(" "))
            out += [line] if inside else []
        return "".join(out)

    def help(self, line):
        """What `?` lists: the words that can come next."""
        mode = "exec" if self.mode == "exec" else self.mode
        words = line.split()
        partial = words.pop().lower() if words and not line[-1].isspace() else ""
        rules = [r[0] for m in {mode, "config" if mode != "exec" else mode} for r in RULES[m]]
        found = set()
        for tokens in rules:
            if len(tokens) > len(words) and all(
                t[0] == "<" or t.startswith(w.lower()) for t, w in zip(tokens, words, strict=False)
            ):
                found.add(tokens[len(words)])
        listed = sorted(t for t in found if t.startswith(partial) or t[0] == "<")
        return "".join(f"  {t}\n" for t in listed) or "% Unrecognized command\n"

    # Changing a list of lines ------------------------------------------------------------------------------------
    def _global(self, negated, line, *, replaces=None):
        """Add or remove one top-level line; `replaces` is the prefix of the single value it overwrites."""
        have = self.switch.find(replaces) if replaces else self.switch.exact(line)
        if negated:
            if have:
                self.switch.blocks.remove(have)
        elif have:
            have[0] = line
        else:
            self.switch.insert(line)

    def _port(self, negated, line, *, replaces=None):
        """The same for one line of the current interface."""
        prefix = " " + (replaces or line)
        rest = [c for c in self.block[1:] if c != prefix and not (replaces and c.startswith(prefix))]
        if not negated:
            position = sum((rank(c[1:], PORT_ORDER) or 0) <= rank(line, PORT_ORDER) for c in rest)
            rest.insert(position, " " + line)
        self.block[1:] = rest


# Exec commands -----------------------------------------------------------------------------------------------------
def authorized(function):
    def checked(shell, *values):
        if not shell.write:
            raise Rejected("Command authorization failed.\n\n")
        return function(shell, *values)

    return checked


@rule("exec", "terminal length <number>")
def _(shell, length):
    shell.length = length


@rule("exec", "terminal width <number>")
def _(shell, width):
    pass


@rule("exec", "exit", "logout", "quit")
def _(shell):
    shell.closed = True


@rule("exec", "enable")
def _(shell):
    pass


@rule("exec", "configure terminal")
@authorized
def _(shell):
    shell.leave("config")
    return "Enter configuration commands, one per line.  End with CNTL/Z.\n"


# ASSUMED: the wording of the four answers about the countdown (the word "No Rollback Confirmed Change pending" is what
# cisco.ios looks for).
NONE_PENDING = "%No Rollback Confirmed Change pending\n"


@rule("exec", "configure terminal revert timer <number>")
@authorized
def _(shell, minutes):
    block = shell.switch.exact("archive")
    if not block or not any(line.startswith(" path ") for line in block[1:]):
        raise Rejected("% The configuration archive is not enabled.\n")
    if shell.switch.revert:
        raise Rejected("%Rollback Confirmed Change is already pending\n")
    if not 1 <= minutes <= 120:
        raise invalid(32)
    shell.switch.arm(minutes)
    shell.leave("config")
    return (
        "Rollback Confirmed Change: Backing up current running config\n\n"
        "Enter configuration commands, one per line.  End with CNTL/Z.\n"
    )


@rule("exec", "configure confirm")
@authorized
def _(shell):
    if not shell.switch.revert:
        return NONE_PENDING
    shell.switch.revert = None


@rule("exec", "configure revert now")
@authorized
def _(shell):
    if not shell.switch.revert:
        return NONE_PENDING
    shell.switch.undo()
    return "Rollback Done\n"


@rule("exec", "show archive config rollback timer")
def _(shell):
    if not shell.switch.revert:
        return NONE_PENDING
    left = int(shell.switch.revert[0] - time.monotonic())
    return f"Time configured(or reconfigured): now\nTimer value: {left // 60 + 1} min\nTimer type: absolute timer\n"


@rule("exec", "write", "write memory")
@authorized
def _(shell):
    shell.switch.save(shell.user)
    return "Building configuration...\n[OK]\n"


@rule("exec", "copy running-config startup-config")
@authorized
def _(shell):
    def answer(name):
        shell.answer = None
        if name.strip() not in ("", "startup-config"):
            return "%Error: only startup-config is emulated\n"
        shell.switch.save(shell.user)
        return "Building configuration...\n[OK]\n"

    shell.answer = answer
    return "Destination filename [startup-config]? "


@rule("exec", "show privilege")
def _(shell):
    return "Current privilege level is 15\n"


@rule("exec", "show running-config")
def _(shell):
    shell.switch.correct_clock()
    text = shell.switch.header() + shell.switch.text()
    return f"Building configuration...\n\nCurrent configuration : {len(text)} bytes\n{text}\n"


@rule("exec", "show running-config interface <interface>")
def _(shell, name):
    block = shell.switch.exact(f"interface {name}")
    if block is None:
        raise invalid(0)
    text = "!\n" + "".join(line + "\n" for line in shell.switch._print(block)) + "end\n"
    return f"Building configuration...\n\nCurrent configuration : {len(text)} bytes\n{text}\n"


@rule("exec", "show startup-config")
def _(shell):
    return f"Using {len(shell.switch.startup)} out of 2097152 bytes\n{shell.switch.startup}\n"


@rule("exec", "show version")
def _(shell):
    s = shell.switch
    minutes = int(time.time() - s.booted) // 60
    old = "(" in s.version  # 15.2(7)E8: IOS, not IOS XE
    software = "IOS Software, C2960X Software (C2960X-UNIVERSALK9-M)" if old else "IOS XE Software"
    return (
        f"Cisco {software}, Version {s.version}\n"
        "netops IOS-XE CLI emulator (lab/devices/ios); this is not Cisco software and not a switch\n\n"
        f"{s.hostname} uptime is {minutes // 60} hours, {minutes % 60} minutes\n"
        'System image file is "emulator:netops"\n\n'
        f"cisco {s.model} (EMULATED) processor with 1K/1K bytes of memory.\n"
        f"Processor board ID {s.serial}\n\n"
        f"Model Number                       : {s.model}\n"
        f"System Serial Number               : {s.serial}\n\n"
        "Switch Ports Model              SW Version        SW Image              Mode\n"
        "------ ----- -----              ----------        ----------            ----\n"
        f"*    1 24    {s.model:<18} {s.version:<17} "
        + ("C2960X-UNIVERSALK9-M\n\n" if old else "CAT9K_IOSXE           INSTALL\n\n")
        + "Configuration register is 0x102\n\n"
    )


# Firmware ----------------------------------------------------------------------------------------------------------
@rule("exec", "dir flash:")
def _(shell):
    files = sorted(shell.switch.flash.iterdir()) if shell.switch.flash else []
    rows = [
        f"{n:5}  -rw- {path.stat().st_size:16}  Jan 1 2026 00:00:00 +00:00  {path.name}\n"
        for n, path in enumerate(files, 1)
    ]
    return f"Directory of flash:/\n\n{''.join(rows)}\n11353194496 bytes total ({FREE} bytes free)\n"


@rule("exec", "verify /sha512 <word>")
@authorized
def _(shell, name):
    found = hashlib.sha512(shell.switch.image(name)).hexdigest()
    return f"....Done!\nverify /sha512 ({name}) = {found}\n"


@rule("exec", "reload")
@authorized
def _(shell):
    """ASSUMED: the wording and the order of the two questions."""

    def confirmed(key):
        shell.answer, shell.asking = None, False
        if key.lower() in ("y", "\r"):
            shell.switch.restart()
            shell.closed = True
        return "\n"

    def ask():
        shell.answer, shell.asking = confirmed, True
        return "Proceed with reload? [confirm]"

    def save(word):
        if word.lower() in ("y", "yes"):
            shell.switch.save(shell.user)
        return ask()

    if shell.switch.same():
        return ask()
    shell.answer = save
    return "System configuration has been modified. Save? [yes/no]: "


def _install_mode(shell):
    if "(" in shell.switch.version:
        raise invalid(0)


@rule("exec", "install add file <word>")
@authorized
def _(shell, name):
    _install_mode(shell)
    shell.switch.added = shell.switch.starts(name)
    if not shell.switch.added:
        return "FAILED: install_add : the file is no image\n"
    return f"install_add: Adding PACKAGE\nSUCCESS: install_add {name}\n"


@rule("exec", "install activate auto-abort-timer <number> prompt-level none")
@authorized
def _(shell, minutes):
    _install_mode(shell)
    s = shell.switch
    if not getattr(s, "added", None):
        return "FAILED: install_activate : nothing to activate\n"
    s.trial = time.monotonic() + minutes * 60, s.version
    s.version, s.added = s.added, None
    s.restart()
    shell.closed = True
    return "SUCCESS: install_activate\n"


@rule("exec", "install commit")
@authorized
def _(shell):
    _install_mode(shell)
    shell.switch.trial = None
    return "SUCCESS: install_commit\n"


@rule("exec", "show inventory")
def _(shell):
    s = shell.switch
    entry = 'NAME: "{}", DESCR: "{}"\nPID: {:<18}, VID: V01  , SN: {}\n\n'
    return entry.format("c93xx Stack", "c93xx Stack", s.model, s.serial) + entry.format(
        "Switch 1", s.model, s.model, s.serial
    )


@rule("exec", "show vtp status")
def _(shell):
    line = shell.switch.find("vtp mode ")
    mode = line[0].split()[2].capitalize() if line else "Server"
    return f"VTP Operating Mode                : {mode}\n"


@rule("exec", "show vlan", "show vlan brief")
def _(shell):
    members = {}
    for block in shell.switch.ports():
        name = block[0].split()[1]
        if name.startswith(VIRTUAL) or " no switchport" in block or " switchport mode trunk" in block:
            continue
        access = next((c.split()[-1] for c in block if c.startswith(" switchport access vlan ")), "1")
        members.setdefault(int(access), []).append(re.sub(r"^(..)[A-Za-z]*", r"\1", name))
    out = "\nVLAN Name                             Status    Ports\n"
    out += "---- -------------------------------- --------- -------------------------------\n"
    for vid, name in sorted({1: "default", **shell.switch.vlans}.items()):
        ports = members.get(vid, [])
        rows = [", ".join(ports[i : i + 4]) for i in range(0, len(ports), 4)] or [""]
        out += f"{vid:<4} {name or f'VLAN{vid:04d}':<32} {'active':<9} {rows[0]}".rstrip() + "\n"
        out += "".join(" " * 48 + row + "\n" for row in rows[1:])
    return out


@rule("exec", "show interfaces <interface>")
def _(shell, name):
    block = shell.switch.exact(f"interface {name}")
    if block is None:
        raise invalid(16)
    state = "administratively down" if " shutdown" in block else "down"
    return f"{name} is {state}, line protocol is down (disabled)\n"


@rule("exec", "test cable-diagnostics tdr interface <interface>")
@authorized
def _(shell, name):
    return "TDR test started on interface\nA TDR test can take a few seconds to run on an interface\n"


@rule("exec", "show cable-diagnostics tdr interface <interface>")
def _(shell, name):
    return f"Interface Speed Local pair Pair length\n{name} 1000M Pair A 12 +/- 10 meters Normal\n"


@rule("exec", "show interfaces status")
def _(shell):
    out = "\nPort         Name               Status       Vlan\n"
    for block in shell.switch.ports():
        name = block[0].split()[1]
        if name.startswith(VIRTUAL):
            continue
        value = {
            key: next((c[len(key) + 2 :] for c in block if c.startswith(f" {key} ")), "")
            for key in ("description", "switchport access vlan")
        }
        state = "disabled" if " shutdown" in block else "notconnect"
        vlan = value["switchport access vlan"] or "1"
        vlan = "trunk" if " switchport mode trunk" in block else vlan
        vlan = "routed" if " no switchport" in block else vlan
        short = re.sub(r"^(..)[A-Za-z]*", r"\1", name)
        out += f"{short:<12} {value['description'][:18]:<18} {state:<12} {vlan}\n"
    return out


# Global configuration ----------------------------------------------------------------------------------------------
@rule("config", "boot system <line>", no=True)
def _(shell, negated, text=""):
    """ASSUMED: printed as typed. A Catalyst 2960-X keeps one line, with `;` between the images; others keep one for each."""
    blocks = shell.switch.blocks
    if negated or "C2960" in shell.switch.model:
        blocks[:] = [
            block
            for block in blocks
            if not block[0].startswith(f"boot system {text if negated else ''}".rstrip())
        ]
    if not negated and not shell.switch.exact(f"boot system {text}"):
        shell.switch.insert(f"boot system {text}")


@rule("config", "ip scp server enable", no=True)
def _(shell, negated):
    shell._global(negated, "ip scp server enable")


@rule("config", "hostname <word>")
def _(shell, negated, name):
    shell._global(False, f"hostname {name}", replaces="hostname ")


def _vtp(mode):
    @rule("config", f"vtp mode {mode}")
    def vtp(shell, negated):
        # Server is the default and is not printed; the VLANs then leave the configuration too.
        shell._global(mode == "server", f"vtp mode {mode}", replaces="vtp mode ")
        return f"Setting device to VTP {mode.capitalize()} mode for VLANS.\n"


for _mode in ("server", "client", "transparent", "off"):
    _vtp(_mode)


@rule("config", "vlan <vlans>", no=True)
def _(shell, negated, vids=()):
    if not vids:
        raise Rejected("% Incomplete command.\n\n")
    if negated:
        if vids & {1, 1002, 1003, 1004, 1005}:
            return f"%Default VLAN {min(vids & {1, 1002, 1003, 1004, 1005})} may not be deleted.\n"
        for vid in vids:
            shell.switch.vlans.pop(vid, None)
        return ""
    for vid in vids - {1}:
        shell.switch.vlans.setdefault(vid, None)
    shell.mode, shell.vlans = "vlan", tuple(sorted(vids))
    return ""


@rule("config", "interface <interface>", no=True)
def _(shell, negated, name=""):
    head, virtual = f"interface {name}", name.startswith(VIRTUAL)
    block = shell.switch.exact(head)
    if negated:
        if not virtual:
            raise invalid(13)
        if block:
            shell.switch.blocks.remove(block)
        return
    if block is None:
        if not virtual:  # a physical port exists or it does not
            raise invalid(10)
        block = shell.switch.insert(head)
        if name.startswith("Vlan"):
            block.append(" no ip address")
    shell.mode, shell.block = "port", block


@rule("config", "archive", no=True)
def _(shell, negated):
    if negated:
        shell._global(True, "archive")
        return
    shell.mode, shell.block = "archive", shell.switch.exact("archive") or shell.switch.insert("archive")


def _archive(words, parameter=""):
    @rule("archive", f"{words} {parameter}".strip(), no=True)
    def setting(shell, negated, value=""):
        rest = [line for line in shell.block[1:] if not line.startswith(" " + words)]
        shell.block[1:] = rest if negated else [*rest, f" {words} {value}".rstrip()]


for _words, _parameter in (("path", "<line>"), ("maximum", "<number>"), ("write-memory", "")):
    _archive(_words, _parameter)


@rule(
    "config",
    *("ip name-server <ip>", "ip name-server <ip> <ip>", "ip name-server <ip> <ip> <ip>"),
    no=True,
)
def _(shell, negated, *servers):
    """IOS XE prints them on one line, in the order they were typed; IOS 15 has a line for each."""
    have = (shell.switch.find("ip name-server ") or [""])[0].split()[2:]
    if negated:
        have = [server for server in have if server not in servers]
    else:
        have += [server for server in servers if server not in have]
    shell._global(not have, " ".join(["ip name-server", *have]), replaces="ip name-server ")


@rule("config", "ntp server <ip>", no=True)
def _(shell, negated, server):
    shell._global(negated, f"ntp server {server}")


@rule("config", "logging host <ip>", no=True)
def _(shell, negated, server):
    shell._global(negated, f"logging host {server}")


@rule("config", "snmp-server contact <line>", no=True)
def _(shell, negated, text=""):
    shell._global(negated, f"snmp-server contact {text}", replaces="snmp-server contact ")


@rule("config", "snmp-server location <line>", no=True)
def _(shell, negated, text=""):
    shell._global(negated, f"snmp-server location {text}", replaces="snmp-server location ")


@rule("config", "snmp-server chassis-id <line>", no=True)
def _(shell, negated, text=""):
    shell._global(negated, f"snmp-server chassis-id {text}", replaces="snmp-server chassis-id ")


@rule("config", "snmp-server host <line>", no=True)
def _(shell, negated, text):
    shell._global(negated, f"snmp-server host {text}")


@rule("config", "snmp-server enable traps mac-notification change", no=True)
def _(shell, negated):
    shell._global(negated, "snmp-server enable traps mac-notification change")


@rule("config", "mac address-table notification change", no=True)
def _(shell, negated):
    shell._global(negated, "mac address-table notification change")


@rule("config", "ip access-list standard <word>", no=True)
def _(shell, negated, name):
    head = f"ip access-list standard {name}"
    block = shell.switch.exact(head)
    if negated:
        shell._global(True, head)
        return
    shell.mode, shell.block = "acl", block or shell.switch.insert(head)


@rule("config", "tacacs server <word>", no=True)
def _(shell, negated, name):
    head = f"tacacs server {name}"
    block = shell.switch.exact(head)
    if negated:
        shell._global(True, head)
        return
    shell.mode, shell.block = "tacacs", block or shell.switch.insert(head)


def _banner(kind):
    @rule("config", f"banner {kind} <line>", no=True)
    def banner(shell, negated, text=""):
        have = shell.switch.find(f"banner {kind} ")
        if have:
            shell.switch.blocks.remove(have)
        if negated:
            return ""
        delimiter = text[
            0
        ]  # also of `^C`: only the key Ctrl-C is one character, typed or pasted it is two
        body = []

        def answer(line):
            text, end, _ = line.partition(delimiter)
            if text or not end:
                body.append(text)
            if end:
                shell.answer = None
                shell.switch.insert(f"banner {kind} ^C").extend([*body, "^C"])
                shell.switch.touch(shell.user)
            return ""

        shell.answer = answer
        first = text[len(delimiter) :]
        if first:
            answer(first)
        return f"Enter TEXT message.  End with the character '{delimiter}'.\n" if shell.answer else ""


_banner("login")
_banner("motd")


# VLAN configuration ------------------------------------------------------------------------------------------------
@rule("vlan", "name <word>", no=True)
def _(shell, negated, name=None):
    if len(shell.vlans) != 1 or shell.vlans == (1,):
        raise invalid(0)
    if name and len(name) > 32:
        raise Rejected(
            "%You must disable VTPv1 and VTPv2 or switch to VTPv3 before configuring a VLAN name longer than "
            "32 characters\n"
        )
    vid = shell.vlans[0]
    shell.switch.vlans[vid] = None if negated or name == f"VLAN{vid:04d}" else name


# Interface configuration -------------------------------------------------------------------------------------------
@rule("port", "description <line>", no=True)
def _(shell, negated, text=""):
    shell._port(negated, f"description {text}", replaces="description ")


@rule("port", "shutdown", no=True)
def _(shell, negated):
    shell._port(negated, "shutdown")


@rule("port", "power inline auto")
def _(shell, negated):
    shell._port(True, "power inline auto", replaces="power inline ")


@rule("port", "power inline never")
def _(shell, negated):
    shell._port(False, "power inline never", replaces="power inline ")


@rule("port", "power inline static max <number>")
def _(shell, negated, watts):
    shell._port(False, f"power inline static max {watts}", replaces="power inline ")


@rule("port", "switchport", no=True)
def _(shell, negated):
    shell._port(not negated, "no switchport")


@rule("port", "switchport access vlan <vlan>", no=True)
def _(shell, negated, vid=1):
    shell._port(
        negated or vid == 1, f"switchport access vlan {vid}", replaces="switchport access vlan "
    )
    if not negated and vid != 1 and vid not in shell.switch.vlans:
        shell.switch.vlans[vid] = None
        return f"% Access VLAN does not exist. Creating vlan {vid}\n"


@rule("port", "switchport trunk native vlan <vlan>", no=True)
def _(shell, negated, vid=1):
    shell._port(
        negated or vid == 1,
        f"switchport trunk native vlan {vid}",
        replaces="switchport trunk native vlan ",
    )


@rule("port", "switchport mode access", no=True)
def _(shell, negated):
    shell._port(negated, "switchport mode access", replaces="switchport mode ")


@rule("port", "switchport mode trunk", no=True)
def _(shell, negated):
    shell._port(negated, "switchport mode trunk", replaces="switchport mode ")


@rule("port", "switchport mode", no=True)
def _(shell, negated):
    if not negated:
        raise Rejected("% Incomplete command.\n\n")
    shell._port(True, "switchport mode", replaces="switchport mode ")


@rule("port", "switchport nonegotiate", no=True)
def _(shell, negated):
    shell._port(negated, "switchport nonegotiate")


ALLOWED = "switchport trunk allowed vlan "
EVERY = frozenset(range(1, 4095))


def _allowed(shell, change):
    """Apply `change` to the current port's allowed VLANs; every VLAN is the default and is not printed."""
    line = next((c for c in shell.block if c.startswith(" " + ALLOWED)), None)
    value = line[len(ALLOWED) + 1 :] if line else ""
    have = set() if value == "none" else expand(value) if value else set(EVERY)
    want = change(have)
    shell._port(want == EVERY, ALLOWED + (",".join(compact(want)) or "none"), replaces=ALLOWED)


@rule("port", "switchport trunk allowed vlan <vlans>", no=True)
def _(shell, negated, vids=EVERY):
    _allowed(shell, lambda have: EVERY if negated else vids)


@rule("port", "switchport trunk allowed vlan add <vlans>")
def _(shell, negated, vids):
    _allowed(shell, lambda have: have | vids)


@rule("port", "switchport trunk allowed vlan remove <vlans>")
def _(shell, negated, vids):
    _allowed(shell, lambda have: have - vids)


@rule("port", "switchport trunk allowed vlan except <vlans>")
def _(shell, negated, vids):
    _allowed(shell, lambda have: EVERY - vids)


@rule("port", "switchport trunk allowed vlan all")
def _(shell, negated):
    _allowed(shell, lambda have: EVERY)


@rule("port", "switchport trunk allowed vlan none")
def _(shell, negated):
    _allowed(shell, lambda have: set())


@rule("port", "ip address <ip> <ip>", no=True)
def _(shell, negated, *values):
    shell._port(True, "no ip address")
    shell._port(True, "ip address", replaces="ip address ")
    shell._port(False, "no ip address" if negated else f"ip address {' '.join(values)}")


@rule("port", "snmp trap mac-notification change added", no=True)
def _(shell, negated):
    shell._port(negated, "snmp trap mac-notification change added")


@rule("port", "snmp trap mac-notification change removed", no=True)
def _(shell, negated):
    shell._port(negated, "snmp trap mac-notification change removed")


@rule("port", "spanning-tree portfast", no=True)
def _(shell, negated):
    shell._port(negated, "spanning-tree portfast")


@rule("port", "spanning-tree bpduguard enable", no=True)
def _(shell, negated):
    shell._port(negated, "spanning-tree bpduguard enable")


# Logins. They are kept and shown; who may log in to the emulator is decided by its secrets, not by these lines.
@rule("config", "aaa new-model", no=True)
def _(shell, negated):
    shell._global(negated, "aaa new-model")


def _aaa(kind):
    @rule("config", f"aaa {kind} <word> <word> <line>", no=True)
    def method(shell, negated, service, name, methods):
        if kind == "authentication" and service == "dot1x":
            name, methods = f"{name} {methods}".split(None, 1)
        shell._global(
            negated, f"aaa {kind} {service} {name} {methods}", replaces=f"aaa {kind} {service} {name} "
        )


_aaa("authentication")
_aaa("authorization")


@rule("config", "enable secret <line>", no=True)
def _(shell, negated, text=""):
    shell._global(negated, "enable secret 9 $9$emulated$notarealhash", replaces="enable secret ")


@rule("config", "username <word> <line>")
def _(shell, negated, name, text):
    text = re.sub(r"secret (?!9 ).*", "secret 9 $9$emulated$notarealhash", text)
    shell._global(False, f"username {name} {text}", replaces=f"username {name} ")


@rule("config", "username <word>", no=True)
def _(shell, negated, name):
    if not negated:
        raise Rejected("% Incomplete command.\n\n")

    def answer(key):
        shell.answer, shell.asking = None, False
        if key.lower().strip() in ("", "y"):
            shell._global(True, "", replaces=f"username {name} ")
            shell.switch.touch(shell.user)
        return "\n"

    shell.answer, shell.asking = answer, True
    return (
        "This operation will remove all username related configurations with same name.Do you want to continue? "
        "[confirm]"
    )


@rule("config", "snmp-server community <line>", no=True)
def _(shell, negated, text):
    shell._global(
        negated, f"snmp-server community {text}", replaces=f"snmp-server community {text.split()[0]} "
    )


@rule("config", "line <line>")
def _(shell, negated, text):
    block = shell.switch.exact(f"line {text}")
    if block is None:
        raise invalid(5)
    shell.mode, shell.block = "line", block


for _words in ("login authentication", "authorization exec", "access-class", "transport input"):

    @rule("line", f"{_words} <line>", no=True)
    def _(shell, negated, text="", words=_words):
        rest = [line for line in shell.block[1:] if not line.startswith(f" {words} ")]
        shell.block[1:] = rest if negated else [*rest, f" {words} {text}"]


# 802.1X and voice: the lines of standards/ports/ios. They are kept and shown; nothing is authenticated here.
@rule("config", "dot1x system-auth-control", no=True)
def _(shell, negated):
    shell._global(negated, "dot1x system-auth-control")


def _once(words, value=False):
    """A port line with one value: a new one replaces the old one."""

    @rule("port", f"{words} <line>" if value else words, no=True)
    def setting(shell, negated, text=""):
        shell._port(negated, f"{words} {text}".rstrip(), replaces=f"{words} " if value else None)


for _words in ("authentication periodic", "authentication open", "mab", "dot1x pae authenticator"):
    _once(_words)
for _words in (
    *("authentication event fail action", "authentication host-mode", "authentication order"),
    *("authentication priority", "authentication timer reauthenticate", "authentication violation"),
    *("authentication port-control", "dot1x timeout tx-period", "switchport voice vlan"),
):
    _once(_words, value=True)


# Standard access list ----------------------------------------------------------------------------------------------
def _entry(action, text):
    """`host 192.0.2.1 log` as IOS prints it. ASSUMED: `permit 192.0.2.1`, `deny   any log`."""
    source = text.removesuffix(" log")
    words = source.removeprefix("host ").split()
    try:
        if words != ["any"]:
            words = [address(word) for word in words]
    except ValueError:
        raise invalid(0) from None
    if len(words) not in (1, 2):
        raise invalid(0)
    return f"{action:<6} {' '.join(words)}{' log' if source != text else ''}"


def _acl(shell, negated, action, text, sequence=None):
    entries = {int(c.split()[0]): c.split(None, 1)[1] for c in shell.block[1:]}
    entry = _entry(action, text)
    if negated:
        entries = {k: v for k, v in entries.items() if v != entry}
    elif entry in entries.values():
        return ""
    elif sequence in entries:
        return f"%Duplicate sequence number {sequence}\n"
    else:
        entries[sequence or max(entries, default=0) // 10 * 10 + 10] = entry
    shell.block[1:] = [f" {k} {v}" for k, v in sorted(entries.items())]
    return ""


@rule("acl", "permit <line>", no=True)
def _(shell, negated, text):
    return _acl(shell, negated, "permit", text)


@rule("acl", "deny <line>", no=True)
def _(shell, negated, text):
    return _acl(shell, negated, "deny", text)


@rule("acl", "<number> permit <line>")
def _(shell, negated, sequence, text):
    return _acl(shell, negated, "permit", text, sequence)


@rule("acl", "<number> deny <line>")
def _(shell, negated, sequence, text):
    return _acl(shell, negated, "deny", text, sequence)


@rule("acl", "<number>", no=True)
def _(shell, negated, sequence):
    if not negated:
        raise Rejected("% Incomplete command.\n\n")
    shell.block[1:] = [c for c in shell.block[1:] if int(c.split()[0]) != sequence]


@rule("tacacs", "address ipv4 <ip>", no=True)
def _(shell, negated, server=""):
    rest = [c for c in shell.block[1:] if not c.startswith(" address ")]
    shell.block[1:] = rest if negated else [f" address ipv4 {server}", *rest]


@rule("tacacs", "key <line>", no=True)
def _(shell, negated, text=""):
    rest = [c for c in shell.block[1:] if not c.startswith(" key ")]
    shell.block[1:] = rest if negated else [*rest, f" key {text}"]


# SSH ---------------------------------------------------------------------------------------------------------------
class Terminal:
    """Characters in, characters out: echo, line editing, `?`, paging. One per SSH session."""

    MORE = " --More-- "

    def __init__(self, shell, write):
        self.shell, self.write = shell, write
        self.line, self.waiting, self.after_return = "", [], False
        write(self.shell.prompt)

    def feed(self, text):
        for char in text:
            skip = char == "\n" and self.after_return
            self.after_return = char == "\r"
            if not skip:
                self._key("\r" if char == "\n" else char)
            if self.shell.closed:
                return

    def _key(self, char):
        if self.waiting:
            self.write("\b" * len(self.MORE) + " " * len(self.MORE) + "\b" * len(self.MORE))
            if char in " \r":
                self._page(1 if char == "\r" else self.shell.length - 1)
            else:
                self.waiting = []
                self.write(self.shell.prompt)
        elif self.shell.asking:
            self.write(self.shell.run(char).replace("\n", "\r\n") + self.shell.prompt)
        elif char == "\r":
            line, self.line = self.line, ""
            self.write("\r\n")
            self.waiting = self.shell.run(line).splitlines(keepends=True)
            self._page(self.shell.length - 1 if self.shell.length else len(self.waiting))
        elif char in "\b\x7f":
            if self.line:
                self.line = self.line[:-1]
                self.write("\b \b")
        elif char in "\x03\x1a":
            self.line = ""
            self.shell.answer = None
            self.shell.leave("exec")
            self.write("^C\r\n" if char == "\x03" else "^Z\r\n")
            self.write(self.shell.prompt)
        elif char == "?" and not self.shell.answer:
            self.write("?\r\n" + self.shell.help(self.line).replace("\n", "\r\n"))
            self.write(self.shell.prompt + self.line)
        elif char.isprintable():
            self.line += char
            self.write(char)

    def _page(self, count):
        self.write("".join(self.waiting[:count]).replace("\n", "\r\n"))
        self.waiting = self.waiting[count:]
        if not self.shell.closed:
            self.write(self.MORE if self.waiting else self.shell.prompt)


async def serve(switch, accounts, key, port=22):
    """Listen until it restarts. `accounts`: {user: (password, may write)}."""
    import asyncio

    import asyncssh

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            expected = accounts.get(username, ("", False))[0]
            return bool(expected) and hmac.compare_digest(expected.encode(), password.encode())

    class Flash(asyncssh.SFTPServer):
        """`scp FILE switch:flash:/NAME`"""

        def map_path(self, path):
            name = os.fsdecode(path).removeprefix("flash:").strip("/")
            return os.fsencode(switch.flash / Path(name).name if name else switch.flash)

    async def session(process):
        user = process.get_extra_info("username")
        shell = Shell(switch, user, write=accounts[user][1])
        if process.command is not None:  # `ssh switch "show version"`: one answer, no prompt, no paging
            process.stdout.write(shell.run(process.command))
            process.exit(0)
            return
        terminal = Terminal(shell, process.stdout.write)
        while not shell.closed:
            try:
                data = await process.stdin.read(4096)
            except asyncssh.TerminalSizeChanged:
                continue
            except asyncssh.BreakReceived:
                data = "\x03"
            if not data:
                break
            terminal.feed(data)
        process.exit(0)

    server = await asyncssh.create_server(
        *(Server, "", port),
        reuse_address=True,  # it comes back while the old sessions are still ending
        server_host_keys=[key],
        process_factory=session,
        line_editor=False,
        sftp_factory=Flash if switch.flash else None,
        allow_scp=bool(switch.flash),
    )
    print(
        f"{switch.hostname}: {switch.model} {switch.version} emulator listening on port {port}",
        flush=True,
    )
    while not switch.restarts:
        await asyncio.sleep(0.2)
        switch.expire()
    server.close()


def main():
    """Container entry point: seed flash from /etc/ios/startup-config once, then boot from what was saved."""
    import asyncio

    import asyncssh

    state = Path("/var/lib/ios")
    startup, key = state / "startup-config", state / "ssh_host_rsa_key"
    flash = state / "flash"
    flash.mkdir(exist_ok=True)
    if not startup.exists():
        startup.write_text(
            Path("/etc/ios/startup-config").read_text(encoding="utf-8"), encoding="utf-8"
        )
    if not key.exists():
        asyncssh.generate_private_key("ssh-rsa", key_size=2048).write_private_key(key)
        key.chmod(0o600)

    def secret(name):
        return Path("/run/secrets", name).read_text(encoding="utf-8").strip()

    accounts = {
        "admin": (secret("lab_admin_password"), True),
        "netops-rw": (secret("lab_rw_password"), True),
        "netops-ro": (secret("lab_ro_password"), False),
    }
    switch = Switch(
        startup.read_text(encoding="utf-8"),
        model=os.environ["MODEL"],
        serial=os.environ["SERIAL"],
        version=os.environ["VERSION"],
        store=startup,
        flash=flash,
    )
    while True:
        asyncio.run(serve(switch, accounts, str(key)))  # its end also ends the open sessions
        time.sleep(REBOOT)
        switch.restarts = False


if __name__ == "__main__":
    main()
