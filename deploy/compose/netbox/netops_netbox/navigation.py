from netbox.plugins import PluginMenu, PluginMenuItem

menu = PluginMenu(
    label="NetOps",
    groups=(
        ("Overview", (PluginMenuItem(link="plugins:netops_netbox:home", link_text="Start"),)),
        (
            "Where is it plugged in?",
            (
                PluginMenuItem(
                    link="plugins:netops_netbox:endpoint_list",
                    link_text="Endpoints",
                    permissions=["netops_netbox.view_endpoint"],
                ),
            ),
        ),
    ),
    icon_class="mdi mdi-lan-connect",
)
