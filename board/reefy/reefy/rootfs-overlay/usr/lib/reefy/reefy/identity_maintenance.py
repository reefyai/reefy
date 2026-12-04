"""One event-driven renewal worker, independent of MQTT admission."""
import random

DAILY_SECONDS = 24*60*60
RETRY_MIN_SECONDS = 60
RETRY_MAX_SECONDS = 60*60


def run(check, wakeup, stopped, on_error):
    """Check at boot, reconnect or daily; back off only pending/failed work."""
    retry = RETRY_MIN_SECONDS
    while not stopped():
        # Clear before checking so a reconnect during the operation is retained.
        wakeup.clear()
        try:
            pending = check()
        except Exception as error:
            on_error(error)
            pending = True
        if pending:
            delay = random.uniform(retry*.8, retry)
            retry = min(retry*2, RETRY_MAX_SECONDS)
        else:
            delay = DAILY_SECONDS
            retry = RETRY_MIN_SECONDS
        if not stopped():
            wakeup.wait(delay)
