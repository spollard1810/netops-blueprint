from netbox.plugins import PluginMenu, PluginMenuItem

menu = PluginMenu(
    label="NetOps",
    groups=(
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
