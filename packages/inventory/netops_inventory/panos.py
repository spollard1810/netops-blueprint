import os
from ipaddress import ip_address

from defusedxml import ElementTree

from .model import Facts
from .source import request


def collect(device, backup):
    address = device.address if ip_address(device.address).version == 4 else f"[{device.address}]"

    def api(**data):
        result = request(
            "POST",
            f"https://{address}/api/",
            headers={"X-PAN-KEY": os.environ["PANOS_API_KEY"]},
            data=data,
        )
        root = ElementTree.fromstring(result.content)
        if root.get("status") != "success":
            raise ValueError("PAN-OS rejected operation")
        return root

    system = api(type="op", cmd="<show><system><info></info></system></show>").find("./result/system")
    if system is None:
        raise ValueError("no system information")
    facts = Facts(*(system.findtext(k) for k in ("model", "serial", "sw-version")))
    if not backup:
        return facts, None
    config = api(type="config", action="show", xpath="/config").find("./result/config")
    if config is None or not len(config):
        raise ValueError("empty PAN-OS configuration")
    from xml.etree.ElementTree import tostring

    return facts, tostring(config, encoding="utf-8")
