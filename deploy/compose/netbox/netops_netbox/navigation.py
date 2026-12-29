from netbox.plugins import PluginMenu, PluginMenuItem

menu = PluginMenu(
    label="NetOps",
    groups=(
        ("Overview", (PluginMenuItem(link="plugins:netops_netbox:home", link_text="Start"),)),
        (
            "Changes",
            (
                PluginMenuItem(
                    link="plugins:netops_netbox:changed_on_switches",
                    link_text="Changed on switches",
                    permissions=["dcim.view_device", "core.view_datafile"],
                ),
                PluginMenuItem(
                    link="plugins:netops_netbox:branch_changes",
                    link_text="Changes in this branch",
                    permissions=["dcim.view_device", "core.view_datafile"],
                ),
            ),
        ),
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
