# Network card mode

Defines how incoming packet processing is spread across cores. Untuned, interrupts often land on a single core, and it saturates long before the network does.

| Mode | When it fits |
|---|---|
| Auto | Fits almost always. The panel looks at the card's queues and the core count and takes one of the modes below |
| Hardware queues | The card has three or more queues, or at least as many as there are cores. The most efficient option |
| Hybrid | Only two queues and more cores than that. Hardware queues on some cores, software distribution on the rest |
| Software | The card has no queues at all. Works everywhere, but processing costs more |

## Good to know

- Cards joined in LACP are tuned one by one. A single-queue card next to a multi-queue one gets software distribution in any mode.
- To see the queue count on a node: `ethtool -l <interface>`, the Combined line under preset maximums.
- The modes are mutually exclusive: switching removes the previous configuration automatically.
- Settings are re-applied on every boot, so they survive reboots and plan changes.
- Resizing the card's ring buffers is deliberately not used: on some providers that command resets the link and the server loses networking.
- The effect shows in per-core load: one core buried in soft interrupts before, spread out after.
