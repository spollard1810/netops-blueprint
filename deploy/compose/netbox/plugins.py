# NetBox plugins, baked into the image (deploy/compose/netbox/Dockerfile).
#
# netbox-config-diff: Config Diff Plugin > Config Compliances shows, per device, the rendered configuration standard
# (config template "Configuration standard", standards/) against standard/<device>.cfg in the "Observed state" data
# source, with missing/extra lines and a hier_config "patch" preview (docs/standards.md). It is used read-only:
#   * USERNAME and PASSWORD are required keys and stay empty: the plugin holds no device login, and NetBox is not
#     on the device management network, so it can neither read nor push a device;
#   * nobody is granted netbox_config_diff.approve_configurationrequest, so Configuration Requests can never be
#     approved or scheduled. Device writes happen only through Semaphore (automation/write/).
# The patch preview uses the plugin's own hier_config version; the lines a change sends are the ones its
# pull request review shows (tools/review.py) and its Semaphore plan prints.
PLUGINS = ["netbox_config_diff"]
PLUGINS_CONFIG = {"netbox_config_diff": {"USERNAME": "", "PASSWORD": ""}}
