"""The home we measure. After a move, change this file and billing/tariff.py."""

from zoneinfo import ZoneInfo


PLANT_ID = "NE=147174083"  # FusionSolar station
MARKET = "BE"
TIMEZONE = "Europe/Brussels"
ZONE = ZoneInfo(TIMEZONE)
HAS_EV = True  # False drops EV charging from the daily report and the API.
