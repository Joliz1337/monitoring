# Server details

Diagnostics for a single node: charts, processes, terminal and power control. This is where you go to find out why this particular server is slow.

## What you see

- Charts for CPU, RAM, disk, network and load average over 1 hour, 24 hours, 7 days, 30 days or a year.
- Per-core heatmap (on the 1-hour and 24-hour ranges): one row per core, colour is load — shows whether one core is pinned or load is spread.
- Process table sortable by CPU and memory.
- Terminal, reboot and shutdown buttons, system information.

## How to read it

| What you see | What it means |
|---|---|
| One core at 100%, others idle | Single-threaded workload — adding cores won't help |
| Load average above core count | Processes are queuing. Short spikes are fine, a permanent excess is not |
| RAM nearly full but the server is fine | Linux uses free memory as cache; look at available memory, not free |
| Charts have gaps | The node was offline then — there is no history for that window |
| No temperatures | Sensors are unavailable, common on VPS and in containers |

## Good to know

- Kill a process from the terminal: `kill <PID>` politely or `kill -9 <PID>` forcibly; the PID is in the process table.
- **Reboot** brings the server back in a minute or two. **Shutdown** on a VPS without access to the provider console means it won't come back on its own.
- When the server stops answering, the page does not go empty: a yellow banner above the cards shows when the last data arrived, and the charts cover the last period it was running (an hour, a day and so on up to that moment). The bandwidth limit, IP addresses and hoster access are shown as the panel remembered them the last time the page was opened, and cannot be changed until the server is back. Once it is back, the page refreshes on its own. Check connectivity with "Test" on the Servers page.
- In the IP addresses block, a local address (`192.168.x`, `10.x`) is followed in brackets by the address it is seen under on the internet: this is how clouds work where the provider substitutes the public IP. The server finds it out itself, once a minute; no brackets means the address does not go out or the server has not checked it yet.
- The yellow "Main address does not answer" banner means the server is alive but silent at the address from its settings, and the panel reaches it at another of its addresses (see "Reserve link addresses" in the Settings help). Clients that connect to the main address may not get through meanwhile.
- Metric history is stored in the panel database and thinned over time: recent points are detailed, older ones are aggregated hourly and daily.
