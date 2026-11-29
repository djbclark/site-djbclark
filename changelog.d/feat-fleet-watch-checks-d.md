### Added

- Added caller-owned executable drop-in runner `bin/fleet_watch_checks_d.py` (`fleet-watch checks-d ls|run`) wired into `fleet-watch check` so sibling repo watchers ride `fleet-watch`'s schedule with fd-anchored state/lock safety, live bounded output capture, full process-group timeout teardown, and sanitized threshold alerting (#321)
