"""Constants for the Play-Fi integration."""

from datetime import timedelta

DOMAIN = "playfi"

CONF_BROADCAST_TARGETS = "broadcast_targets"
CONF_LISTEN_PORT = "listen_port"
CONF_VENDOR_CERT = "vendor_cert"
CONF_VENDOR_KEY = "vendor_key"
OPTION_HIRES = "hires"  # per-device local-media hi-res switch states (config-entry options)

DEFAULT_BROADCAST_TARGETS = ["255.255.255.255"]
DEFAULT_LISTEN_PORT = 10108

# Announce pulses are only sent while a refresh collects replies: one every
# PULSE_INTERVAL seconds for POLL_WINDOW seconds (UDP can drop a single pulse).
PULSE_INTERVAL = 2.0
POLL_WINDOW = 6.0
UPDATE_INTERVAL = timedelta(seconds=60)

# Speakers update their announced state a few seconds after a control op.
POST_OP_REFRESH_DELAY = 25

# An aux zone change seen within this many seconds after HA's own open/close/re-sync counts as
# HA's (the speakers announce it within seconds; the post-op refresh and next poll are later).
AUX_OWN_CHANGE_WINDOW = 60.0

# Some status broadcasts leave out the track info (mostly around source changes); keep the
# last one this long before treating the track as gone.
METADATA_HOLD = 10.0

CONNECT_TIMEOUT = 5.0
REPLY_TIMEOUT = 10.0

# After an aux zone is closed, the source refuses a new one ("denied-cleanup") for ~5-6 s.
CLEANUP_RETRY_INTERVAL = 1.0
CLEANUP_RETRY_TIMEOUT = 15.0

# Pause before retrying a query-31 code the speaker answered with `denied` (busy).
TRANSPORT_RETRY_DELAY = 1.0
# Volume to unmute to when the volume before muting is unknown (e.g. muted before HA started).
DEFAULT_UNMUTE_VOLUME = 20
# After the zone source's volume changed outside HA (remote): wait this long before following.
ZONE_FOLLOW_DELAY = 1.0
# After an aux zone opened / got a new member: wait for the TV's own member volumes, then
# apply the zone shares.
ZONE_OPEN_DELAY = 5.0
# A speaker joining a Spotify group announces garbage, then 255, and plays at full volume for
# ~20 s (live 2026-11-04). HA holds every new member at its volume for this long after the join,
# re-sending the volume at most every SPOTIFY_GUARD_RESEND seconds while it announces another one.
SPOTIFY_GUARD_TIME = 40.0
SPOTIFY_GUARD_RESEND = 2.0
