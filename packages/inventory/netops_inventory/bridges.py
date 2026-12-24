"""Wireless bridges between switches (SW1 - AP1 ~ AP2 - SW2), found without asking the access points.

LLDP names the access point on a switch port, but no switch reports the hop through the air. The MAC tables show it: SW1
sees what belongs to SW2 on its port to AP1, and SW2 sees what belongs to SW1 on its port to AP2.
"""

from collections import defaultdict


def infer(sightings, access_points, own, located):
    """[{ends: ((switch, port), (switch, port)), seen: (n, n), sure}], ends in order of name.

    sightings: {mac, switch, port} rows; access_points: {(switch, port)} with an access point as neighbor; own: {mac:
    switch} of the switches themselves; located: {mac: sighting}, the one port each device is on (endpoints.locate).
    `seen`: how many MACs of the other side each end sees. Not `sure`: more than two access points share the link, or a
    third switch may be in between; the MAC tables cannot tell which two are linked.
    """
    home = {
        mac: row["switch"]
        for mac, row in located.items()
        if (row["switch"], row["port"]) not in access_points
    } | own
    behind = defaultdict(
        set
    )  # (switch, port, other switch) -> MACs of the other switch seen on that port
    for row in sightings:
        other = home.get(row["mac"])
        if other and other != row["switch"]:
            behind[row["switch"], row["port"], other].add(row["mac"])
    ways = defaultdict(set)  # (switch, other switch) -> ports the other one is seen on
    for switch, port, other in behind:
        ways[switch, other].add(port)

    def between(a, b):
        """Whether a third switch lies between these ends: True, False, or None when that cannot be told."""
        answer = False
        for switch, port, third in behind:
            if (switch, port) != a or third == b[0] or (*b, third) not in behind:
                continue
            to_a, to_b = ways[third, a[0]], ways[third, b[0]]
            if to_a and to_b and not to_a & to_b:
                return True
            if not to_a or not to_b:
                answer = None
        return answer

    links = []
    ends = sorted(access_points)
    for index, a in enumerate(ends):
        for b in ends[index + 1 :]:
            there, back = behind.get((*a, b[0])), behind.get((*b, a[0]))
            if there and back and (third := between(a, b)) is not True:
                links.append({"ends": (a, b), "seen": (len(there), len(back)), "sure": third is False})
    partners = defaultdict(int)
    for link in links:
        for end in link["ends"]:
            partners[end] += 1
    for link in links:
        link["sure"] &= all(partners[end] == 1 for end in link["ends"])
    return links
