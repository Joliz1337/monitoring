# Settings

Global panel parameters, organised into tabs. Everything is saved as soon as it changes; the open tab is kept in the page address.

| Tab | What's there |
|---|---|
| Interface | Language, server list layout, how often the page pulls fresh data, panel timezone, how charts are drawn |
| Nodes | How often the panel polls nodes, reserve link addresses, time synchronisation on servers, Remnawave install path |
| Sections | Which sections appear in the menu |
| System | Panel host resources, the panel's own SSL certificate, update channel (stable / dev) |
| Backups | Database backups and automatic backups to Telegram |

## Good to know

- The metrics interval ("Nodes") affects database size the most: five seconds instead of thirty is six times more points. History is thinned automatically, but recent data is kept as is.
- Polling too often across a large fleet strains the network and the nodes rather than the panel.
- **Reserve link addresses** ("Nodes"): when a server stops answering at the address from its settings, the panel tries its other addresses and keeps the link through the one that answers. This survives a main IP that the provider removed or null-routed: the server keeps running, and the panel keeps seeing and managing it. Servers name their addresses themselves (public addresses of their cards and addresses behind NAT); you can add your own in the server's settings on the Servers page. While the link runs through a reserve address, the dashboard and the server page are marked — the main address is silent meanwhile, and clients may not reach it. If it stays silent for more than 10 minutes, an alert goes to Telegram; the delay is set in Alerts, in the "Server Availability" trigger. Once it is back, the panel returns to it on its own. Off by default.
- The panel timezone ("Interface") is presentation only. To align times in server logs, use time synchronisation ("Nodes").
