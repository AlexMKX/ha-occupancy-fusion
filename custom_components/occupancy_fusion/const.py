"""Constants for the Occupancy Fusion lingering occupancy integration."""

DOMAIN = "occupancy_fusion"

# Config subentry storage keys.
SUBENTRY_GROUP = "group"
CONF_PRESENCE = "presence"
CONF_ACTIVITY_LIGHTS = "activity_lights"
CONF_ACTIVITY_SWITCHES = "activity_switches"
CONF_DELAY = "delay"
ACTIVITY_DOMAINS = {CONF_ACTIVITY_LIGHTS: "light", CONF_ACTIVITY_SWITCHES: "switch"}
PRESENCE_DEVICE_CLASSES = frozenset({"occupancy", "motion", "presence"})

SERVICE_SET_GROUP = "set_group"
SERVICE_DELETE_GROUP = "delete_group"
SERVICE_DUMP_GROUP = "dump_group"
SERVICE_PING = "ping"
CONF_GROUP_NAME = "group_name"

PLATFORMS = ["binary_sensor", "sensor"]
