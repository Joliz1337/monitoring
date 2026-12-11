# Torrent blocker

The panel polls Remnawave, finds sessions with torrent traffic and bans those addresses on the nodes.

## Parameters

| Parameter | Meaning |
|---|---|
| Poll interval | How often the panel asks Remnawave for new detections. 5 minutes by default |
| Ban duration | How long an address stays blocked |
| Where to ban | «Everywhere except selected» — every node except the list; «Only on selected» — only the nodes in the list. Each mode keeps its own list grouped by folders; a whole folder can be added at once, and «Clear list» removes everything. While a whole folder is on the list, a server created in it or moved into it joins the list on its own — the switch under the list turns this off |
| Webhook warning | Send a notification and give the user time to stop the client before the ban |

## Ban only ports

Click a server in the list to choose how it bans: the mode default («Don't ban» or «Ban the whole IP») or «Ban only ports». Useful on a bridge where each port leads to its own exit node: close only the port of the node where torrents are forbidden, and the client keeps every other server. Ports are comma-separated, ranges like `10000-10010` work, TCP and UDP are both closed. Requires node 10.35.0.

A whole folder can get ports too — use the settings button in its row: they apply to the folder's servers that have no setting of their own. A server's own setting wins over the folder; when it differs, the folder shows a warning icon naming those servers.

## Mixed balancer

A relay may have, behind one port, both servers where torrents are forbidden and servers where they are allowed. Banning ports does not fit here: it closes the whole port for the client, allowed servers included.

That is what the «Keep caught clients off servers where torrents are forbidden» switch is for. A caught client stays on the relay but only reaches the servers without the ban. Its open connections are dropped the moment it is caught. If every allowed server of the balancer is down, the caught client is refused.

The term is set apart from the ban — in the «Keep on servers without the ban, days» field under the switch, up to 30 days. The client keeps working all that time, so the term is best set much longer than the ban: with equal terms the client lands on a forbidden server again once the ban ends, and it all repeats. 0 — as long as «Ban duration»; the term is never shorter than the ban.

A caught client is kept away in every mixed balancer on every relay, not only where it was caught. The ban on the nodes does not depend on this term and ends by «Ban duration». A new value applies to clients caught after it is saved.

A server counts as forbidden when the blocker bans the whole IP on it according to «Where to ban». Nothing has to be marked by hand: the relay compares the server addresses in the balancer with the addresses of the panel's servers — by address, the port does not matter. A rule where every server is forbidden, or every server is allowed, is left alone — for the first case port bans remain.

When the switch is turned on, every relay with a mixed balancer reloads HAProxy once; connections are not dropped by that. Addresses from the node's allowlist (other nodes, the panel) are never treated as caught.

It works on relays with HAProxy; DNAT forwards are not covered yet. It requires node 10.36.3 and HAProxy 2.8 or newer. Relays on an older node are named under the switch.

Where it does not work:

- The client changed its IP. The term is tied to the address, not to the user: from a new address it gets caught once more, and then that address is kept away too.
- The balancer has an address that belongs to none of the panel's servers. Such an address counts as allowed.
- A server in the balancer is written as a domain. It only matches when it is the same domain as in the server's address in the panel.
- The balancer leads to an intermediate relay. The ban of the final node behind it is not visible: the relay judges by the setting of the intermediate server itself.
- The client arrives through another relay with PROXY protocol. New connections go to the allowed servers, while the ones already open are not dropped and run out on their own.
- The relay's kernel is built without `CONFIG_INET_DIAG_DESTROY` and cannot close other processes' connections. The ban covers new connections, open ones run out on their own; the node says so in its log.

## Unban

In the «Currently banned IPs» block a ban can be lifted early — with the «Unban» button in the address row, or through the «IP address» field when the address is not in the table. The panel lifts everything at once on every online server: the whole-IP ban, the port ban and the steering to servers without the ban. A node older than 10.36.3 lifts only the whole-IP ban, and on an offline server the ban runs out its term — after the unban the page says where lifting failed.

To keep your own address from being banned again, add it to the allowlist on the IP Blocklist page.

## How the warning works

With the webhook enabled the panel first sends a request to your endpoint (a bot that messages the user in Telegram, for example), waits the configured delay and only then bans. A failed webhook does not cancel the ban — the block happens regardless.

## Good to know

- Detection is Remnawave's job, blocking is the panel's: without a working Remnawave integration this page is useless.
- Bans use the same mechanism as the blocklist and expire automatically.
- Remnawave may also block the user on its own side with its own duration — that block is independent of the panel's.
- False positives usually come from update clients that use P2P: such nodes are easiest to exclude.
