"""Report whether the deployed Weather App is serving recent station data."""

import json

from weather_pilot import APP_ID, probe_recovery


def main():
    status, detail = probe_recovery()
    print(json.dumps({"app": APP_ID, "status": status, "detail": detail}))
    return {"pass": 0, "fail": 1, "unknown": 2}[status]


if __name__ == "__main__":
    raise SystemExit(main())
