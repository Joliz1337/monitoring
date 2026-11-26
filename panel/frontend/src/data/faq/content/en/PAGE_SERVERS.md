# Servers

Every node under monitoring: adding, connectivity checks, SSH auto-install and organisation into a tree. The panel↔node channel is encrypted with mTLS.

## Two ways to add a node

**Manually** — if the agent is already installed or you install it yourself:

1. **Add server** — an **Installer Token** appears at the top of the form, copy it.
2. Fill in the name, address (IP or domain) and port (`9100` by default) → **Create**.
3. On the node: `mon` → `Install Node`, paste the token.
4. Press **Test** — the status should turn green.

**SSH auto-install** — the panel logs into the server and does everything itself:

1. Enable "Install node over SSH" in the form, provide the port, login and either a password or a private key.
2. Tick what else to install: system optimisations (with profile and NIC mode), Cloudflare WARP, a Remnawave node, an HTTP proxy for restricted environments.
3. In the "Bind to profiles" block pick a ready HAProxy config, Firewall and DNAT profile — the panel binds the new server to them and rolls the rules out right after the install.
4. Start it — the install log streams live.

The install runs on the backend: closing the tab won't stop it, and you can return to the log for 10 minutes after it finishes. Only restarting the panel container aborts it. The install timeout is 25 minutes; the SSH password is never stored.

## Single-server key

When someone else installs the node — the owner of a server you rent — the shared **Installer Token** must not be handed over: it carries the private key of a certificate identical across your whole fleet, enough to impersonate the panel towards any of your nodes. The form has a **Single-server key** block for exactly this.

- Such a key carries its own certificate, good only for acting as a node: it grants no access to your other servers.
- The lifetime is chosen at issue time, from 30 to 1095 days. Once it ends the panel stops seeing that node — you'll need a fresh key and a reinstall.
- It installs like any token: `mon` → `Install Node`. The **Install command** button copies a ready one-liner you can simply forward.
- An issued key cannot be revoked from an already installed node — deleting it in the panel only removes it from the list. Limit the lifetime instead of counting on revocation.

The **"One-time (personal) key"** checkbox in auto-install does the same thing on its own: the panel issues such a key, uses it for the install and stores it nowhere — nothing to issue upfront or copy around. The node ends up on a personal certificate, and the migrate-to-shared-key prompt leaves it alone.

## A node under blocking (no access to the image registry)

If a server is behind heavy DPI (e.g. Russia's TSPU) and cannot pull the node image from the registry, the panel ships the image over SSH itself.

**Install a node via auto-install.** Turn on **"Download everything through the panel"** in the auto-install form: the server gets the installer, code, Docker, images and packages through the panel. The panel forwards a proxy inside the SSH session for the duration of the install only, and the installer removes it afterwards. SSH port forwarding must be allowed on the server — on Ubuntu it is by default.

**Update an already installed node.** On the **Updates** page each node has a **"Deliver image over SSH"** button: the panel pulls the fresh image to itself, uploads it to the node over SSH and brings it up — nothing is downloaded on the node itself. Requires root access; SSH credentials can be saved (stored encrypted) or entered each time. Progress is shown as a live log.

**Install a node manually on a bare/blocked server:**

1. Copy the NODE_SECRET (the "Add server" button).
2. On the server, run the installer in blocked mode — it installs Docker, files, certificates and `.env`, then stops quickly at the image instead of hanging on the download:

   ```
   MON_BRANCH=main MON_ALLOW_LOCAL_BUILD=0 bash <(curl -fsSL https://raw.githubusercontent.com/Joliz1337/monitoring/main/install.sh) <NODE_SECRET>
   ```

   `MON_BRANCH` **and** the branch in the URL must match your update channel: `main` for stable, `dev` for dev. For the dev channel replace `main` with `dev` in both places. `MON_BRANCH` matters: it sets which branch the installer takes the node code from.
3. Add the server in the panel manually: name + address `https://IP:port`. It appears offline.
4. Updates → **"Deliver image over SSH"** on the node → it comes up and goes online.

The same blocked-mode command fixes a node with an old or missing `.env`: the installer rewrites the config and certificates, then deliver the image. The order is such because a bare server first needs the installer (Docker, certificates, `.env`), and only then the image.

The installer pulls the node code from GitHub. It falls back to the mirror (`ghfast.top`) only when it knows which commit to expect: the panel passes it during auto-install, for a manual run add `MON_EXPECTED_COMMIT=<SHA>` — the latest commit of the branch (`main` or `dev`), shown on GitHub or by `git ls-remote https://github.com/Joliz1337/monitoring.git main` from a machine that can reach GitHub. If even the installer address is blocked, run it via the mirror by prefixing `https://ghfast.top/` before `https://raw...` (the installer itself is not verified then — "Download everything through the panel" is safer):

```
MON_BRANCH=main MON_ALLOW_LOCAL_BUILD=0 MON_EXPECTED_COMMIT=<SHA> bash <(curl -fsSL https://ghfast.top/https://raw.githubusercontent.com/Joliz1337/monitoring/main/install.sh) <NODE_SECRET>
```

## What the node hands over

By default a node is fully open to the panel. If the server belongs to someone else, or you simply don't want to hand over everything, trim the permissions on the node itself: the file `/opt/monitoring-node/.env`, the line `NODE_CAPABILITIES=`. Empty, or no line at all, means everything is allowed, exactly as before.

Words are comma-separated; the `:ro` suffix leaves viewing only: `haproxy:ro` — rules are visible but cannot be changed.

| Word | What it opens |
|---|---|
| `traffic` | Port tracking and the migration of old traffic history |
| `haproxy` | The balancer and its certificates |
| `firewall` | UFW rules and firewall profiles |
| `ipset` | IP blocking: blocklists, allowed addresses, torrent bans |
| `ssh` | SSH settings, fail2ban, keys, root password |
| `ssl` | Wildcard SSL deployment |
| `antiddos` | Emergency mode, watchdog, anti-DDoS whitelist |
| `remnawave` | Nginx on Remnawave nodes |
| `system` | Optimisations and time sync |
| `exec` | The terminal and the "Reboot" / "Shutdown" buttons |

Instead of listing words you can take a ready-made set: `monitoring` — view traffic and system data, `readonly` — everything visible, nothing changeable, `full` — same as no line at all. A set adds up with individual words: `readonly,haproxy` — view everything plus full access to the balancer. Common recipes: `monitoring` — watch and don't touch; `readonly` — someone else's server under full observation, no interference; `readonly,haproxy,firewall` — the balancer and the firewall are yours, the rest is view-only.

An unknown word is silently skipped: a typo never opens more than intended, but it won't give you what you meant either — `readonly,haproxi` leaves just `readonly`, while `redonly` closes everything. The `:ro` suffix only works with the words from the table; `monitoring`, `readonly` and `full` must never carry it. The **Test** button on the server card shows what the node actually understood.

After editing, reload the line: `cd /opt/monitoring-node && docker compose restart api`. Updating the node never overwrites it.

Five things can never be closed: metrics, the health check, the agent version, updates and certificate rotation. Otherwise the panel would treat the node as dead, fire false "server offline" alerts and be unable to update it — you'd have to restore the permissions by hand over SSH. Metrics therefore always flow in full: load, disks, per-port counters, certificate expiry and the anti-DDoS state stay visible even for closed sections. The flip side: if you close `antiddos` and the watchdog turns emergency mode on, you can no longer turn it off from the panel — only on the server.

Here is what it looks like in the panel: the server card gets a **Restricted** badge whose tooltip lists what is still allowed, and closed sections show a padlock notice instead of their tables. The panel sends no requests there at all — no waiting, no red errors.

## Good to know

- The **Installer Token** is shared by all nodes, is not single-use and doesn't rotate. Closed the form? Open it again — same token. Hand it to your own servers only.
- Port `9100` carries the mTLS handshake. Open it in the node firewall for the panel IP only, otherwise scanners will fill your logs.
- **Reserve link addresses** in the server edit form tell the panel where to go when the server stops answering at its main address (turned on in Settings → Nodes). The server names its own addresses itself, they are listed under the field; add only what it cannot know, such as an entry forwarded through NAT on another address or port. Format `ip` or `ip:port`, comma-separated, up to eight. A reserve address is accepted only if the same machine answers at it: the panel will not take an address that moved to another server.
- The **SOCKS5 proxy** field is for nodes behind NAT or blocked by IP. Everything goes through it: metrics, commands, blocklist sync, even SSH during auto-install. Format `ip:port` or `ip:port@login:password`. If the proxy dies, the node shows offline with a "Proxy connection error" — that distinguishes a dead proxy from a dead node.
- The **Old key** badge means the node still uses a per-server certificate: migrate it with the button. Very old nodes on `X-API-Key` need a reinstall.
- The **Restricted** badge means the node did not hand the panel everything. The badge tooltip lists what is still allowed. It is changed on the node itself; there is no such setting in the panel.
- The list is grouped by the **dashboard folders**, servers without a folder come last. Pick a folder for a new server right in the add form — you can create a new one there too. After that folders work the same as on the dashboard: drag a server by its handle into another folder, reorder folders, and create a new one with the button next to "Add server". The order is shared by both pages. The folder header shows how many of its servers are online, offline and disabled. Dragging is off while searching.
- The **"Account → Project → Servers" tree** is a second, independent way to organise nodes by cloud account and cluster. Deleting an account or project never deletes servers. Clicking an empty spot on a server card selects it and expands the tree down to it, so you can see which account and project it belongs to; click again to clear the selection.
- Disabling monitoring keeps the server in the list but stops polling and alerts for it.
- Deleting a server erases its history and rules in the panel but doesn't touch the node itself — its containers keep running.

## When "Test" fails

Work bottom-up: ping the address → `nc -zv <ip> 9100` → `openssl s_client -connect <ip>:9100`.

| Response | Meaning |
|---|---|
| `certificate required` | Normal: the node is alive and wants the panel's client certificate |
| `unknown ca` | The node was installed with a different token — reinstall with the current one |
| Timeout, port closed | Node or provider firewall, or the agent isn't running |
| `Proxy connection error` | The SOCKS5 proxy is down, not the node |
