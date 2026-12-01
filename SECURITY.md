# Security policy

## Reporting a problem

Please report security issues **privately** through GitHub's
[private vulnerability reporting](https://github.com/fralapo/kobra-x-mcp/security/advisories/new) for this
repository. Do not open a public issue for a vulnerability.

Useful reports include, for example: a way to make a physical action run without `confirm=true` and the human
confirmation, a way around the limits (temperature, jog distance, Z direction, idle-only checks, speed mode only 1-3
and only while printing), a leak of
credentials, the upload token or the device id, or a way to make the server talk to a host other than `KOBRA_HOST`.

Please include the version (commit), the MCP client used, the steps to reproduce and, if possible, a test that uses
the fake printer in `tests/spy.py`. **Do not reproduce issues on a real printer that is printing.**

This is a small, unofficial hobby project: fixes are best effort and there is no guaranteed response time.

## Physical safety

This server controls a machine with hot parts and moving axes. The safety checks in the code reduce mistakes but
cannot replace a person watching the printer. If you find behaviour that could start heating, motion or a print
unexpectedly, treat it as a security issue and report it privately as described above.

Known limitations that are **not** considered vulnerabilities (they are documented in the README):

- the MQTT TLS certificate of the printer is not verified (self-signed, different on each printer);
- the handshake and uploads use plain HTTP, as the LAN protocol requires;
- an MCP client or hook that answers elicitation requests automatically defeats the human confirmation.
