# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/). Versions: [SemVer](https://semver.org/).

## [0.1.0] - 2026-12-26

First public version, extracted from a private setup. Machine details moved to a config file.

### Changed compared with the private version
- The PC's state is read from its SSH server instead of a remote-desktop vendor's CLI.
- GPU jobs are flagged as underused by load, not by power alone.

### Fixed compared with the private version
- A scheduled, headless run no longer receives task reports meant for a person.
- The phone service waits for a working network instead of restarting every few seconds.
- The watchdog no longer restarts phone entries while the network itself is down.
- `agentctl send` to Codex is refused when today's cost cannot be read, as `run` already was.
- A job launch is never repeated after a dropped connection.
