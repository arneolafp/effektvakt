"""Konstanter for Effektvakt."""

DOMAIN = "effektvakt"

SUBENTRY_LOAD = "load"

CONF_ENTITY = "entity"
CONF_PRIORITY = "priority"
CONF_ENABLED = "enabled"
CONF_POWER_KW = "power_kw"
CONF_POWER_ENTITY = "power_entity"
CONF_SETPOINT_ENTITY = "setpoint_entity"
CONF_REDUCE_DEGREES = "reduce_degrees"
CONF_MIN_TEMP = "min_temp"
# Hvor rommets temperatur leses, når termostatens egen måling ikke er
# rommet. Badets termostat står i gangen; uten dette feltet vernet vakten
# gangen og trodde den vernet badet.
CONF_TEMP_ENTITY = "temp_entity"
# Settpunktet eies av en annen regulator. Da er `hvac_mode: off` det eneste
# kuttet som biter, og det eneste som ikke starter en skrivekrig.
CONF_EXTERNAL_SETPOINT = "external_setpoint"

DEFAULT_PRIORITY = 50
DEFAULT_POWER_KW = 1.5
DEFAULT_REDUCE_DEGREES = 3.0
DEFAULT_MIN_TEMP = 10.0

# --- hovedoppsett (options flow) ---------------------------------------
CONF_POWER_SOURCE = "power_source"
CONF_STEP = "step"
CONF_MARGIN = "margin"
CONF_INTERVAL = "interval"
CONF_SMOOTHING = "smoothing"
CONF_RESTORE_MARGIN = "restore_margin"
CONF_MIN_SHED = "min_shed"
CONF_SETTLE = "settle"

DEFAULT_MARGIN = 0.5
DEFAULT_INTERVAL = 20
DEFAULT_SMOOTHING = 120
DEFAULT_RESTORE_MARGIN = 0.3
DEFAULT_MIN_SHED = 300
DEFAULT_SETTLE = 60
