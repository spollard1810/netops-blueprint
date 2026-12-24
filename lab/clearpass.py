"""Send syslog like ClearPass's export filter "Insight Logs > Endpoints" in CEF: python -m lab.clearpass HOST PORT MAC TYPE NAME

The form is the one in Trellix's published ClearPass sample (docs: connectors/clearpass/README.md). No ClearPass is involved.
"""

import socket
import sys


def message(mac, category, name, maker="Axis Communications AB", status="Known", family="Axis"):
    return (
        "<143>Dec 23 2026 14:59:50 192.0.2.100 CEF:0|Aruba Networks|ClearPass|6.11.1.251104|1009|Endpoints|1| "
        f"dmac={mac} cs6={maker} cs6Label=Endpoint.MAC-Vendor dst=192.0.2.50 "
        f"cs3={category} cs3Label=Endpoint.Device-Category cs4={family} cs4Label=Endpoint.Device-Family "
        f"cs5={name} cs5Label=Endpoint.Device-Name ArubaClearpassEndpointConflict=f "
        f"ArubaClearpassEndpointStatus={status} deviceCustomDate1=Aug 03 2026 14:31:54 "
        "deviceCustomDate1Label=Endpoint.Added-At rt=Dec 23 2026 14:56:52 dvc=192.0.2.100 cat=Insight Logs"
    )


if __name__ == "__main__":
    host, port, *endpoint = sys.argv[1:]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.sendto(message(*endpoint).encode(), (host, int(port)))
