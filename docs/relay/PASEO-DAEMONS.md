# Paseo daemons and saved-host edges

Last checked 2026-12-05 by read-only `paseo --host wss://NAME.greyhound-sidemirror.ts.net:7263 daemon status --json`
and `host ls`. A daemon is a Paseo daemon that answers on tailnet port 7263. Not daemons (7263 closed): defeat,
grok-bot-box, pastebin, pastebin-1, get.

## Daemons

| Label | serverId | Version | Notes |
| --- | --- | --- | --- |
| bigmac | `srv_3QHQeiJniWBD` | 0.19.1 | Main Mac. Daemon password set (D1.9a). |
| mac | `srv_Tx7RCZhoP1fs` | 0.19.1 | Other Mac, being repurposed (2026-12-04). Status calls can time out at 1500 ms. |
| dann | `srv_DIviLykMZPIM` | 0.18.1 | dann.dclark.us keeper. |
| vps-hub | `srv_N-kMZYxz7uv1` | 0.18.2 | Hub. Same serverId as vps-primary, see below. |
| vps-primary | `srv_N-kMZYxz7uv1` | 0.18.2 | Deprecated (operator 2026-11-29). Excluded from the mesh. |

vps-hub and vps-primary are separate boxes with separate processes. Their `~/.paseo/daemon-keypair.json` files carry the
identical mtime (2026-10-18 16:17:40.885406671), so vps-hub was cloned from vps-primary's Paseo state and both daemons
share one identity. Consequence: a daemon cannot hold both as saved hosts (`duplicate_host`), and an identity pin on
`srv_N-kMZYxz7uv1` is satisfied by either box. Fix is the operator's decision; nothing was changed on either box.

## Saved-host edges (source holds target)

Policy: full mesh among bigmac, mac, dann and vps-hub. vps-primary is never a source or target (D1.9). No Tailscale ACL,
`tailscale serve` or daemon restart changes were made to add edges.

| Source | Target | State |
| --- | --- | --- |
| bigmac | vps-hub | existed |
| bigmac | mac | added |
| bigmac | dann | added |
| mac | bigmac | added (password injected from `PASEO_BIGMAC_DAEMON_PASSWORD` via `sudo-secretspec run`, never argv) |
| mac | vps-hub | added, after replacing mac's stale `vps-primary` entry (same serverId made a second entry `duplicate_host`); see the restore record below |
| mac | dann | added |
| dann | bigmac | BLOCKED: D1.9a check 3 failed (a connection-only probe from vps-primary to bigmac:7263 succeeded, so the ACL does not deny it). Do not add until the ACL is fixed and the three checks pass |
| dann | vps-hub | added |
| dann | mac | added |
| vps-hub | bigmac | existed |
| vps-hub | mac | added |
| vps-hub | dann | added |

## Restore record: mac's removed `vps-primary` entry

Removed from mac's saved hosts on 2026-12-05 (ADE lead ruling: vps-primary is deprecated and excluded). To restore, run
`paseo --host wss://mac.greyhound-sidemirror.ts.net:7263 host add wss://vps-primary.greyhound-sidemirror.ts.net:7263 --label vps-primary`
after `vps-hub` is removed from mac, because both share one serverId.

| Field | Value |
| --- | --- |
| registrationId | `hst_c77a1bb4-4b9e-4eec-aa48-592c6dc0363d` |
| label | vps-primary |
| serverId | `srv_N-kMZYxz7uv1` |
| target | `wss://vps-primary.greyhound-sidemirror.ts.net:7263` |
| enabled / status when removed | true / online |
| metadata | none |

The same registrationId is the one bigmac holds for vps-hub, which is more evidence that saved-host state was copied
between these daemons.

## Adding an edge that needs a password

`paseo host add` takes the target only as an argument, and a password rides in the URI (`wss://HOST:7263?password=...`).
That puts it in argv. Use a script that builds the URI in-process from an environment variable supplied by
`sudo-secretspec run`, and calls `client.addHost` from `@getpaseo/client`. Print only the registration id and status.

## Open finding for the operator

Connection-only probes (`nc -z`) from dann and from vps-primary to `bigmac:7263` both succeed. D1.9a says the ACL
denies vps-primary to bigmac, so at TCP level it does not. The daemon password still rejects an unauthenticated
session, but the network-level isolation described in D1.9 does not currently hold. No ACL change was made.
