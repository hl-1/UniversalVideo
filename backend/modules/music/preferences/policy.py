"""Persistent schema identifiers remain compatible with existing discovery data."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
VERSION = 'discovery-pool-v1'
ZONE = ZoneInfo('Asia/Shanghai')
def today(now=None):
    return datetime.fromtimestamp(now, ZONE).date() if now is not None else datetime.now(ZONE).date()
def day_end(now):
    return datetime.combine(today(now)+timedelta(days=1), datetime.min.time(), ZONE).timestamp()
