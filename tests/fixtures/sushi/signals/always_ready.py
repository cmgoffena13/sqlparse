from sqlmesh.core.signal import signal
from sqlmesh.utils.date import DatetimeRanges


@signal()
def always_ready(batch: DatetimeRanges, snapshot, context) -> bool:
    return True
