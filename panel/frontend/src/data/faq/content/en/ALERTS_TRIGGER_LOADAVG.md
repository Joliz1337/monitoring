# Trigger: load average

Load average is the average number of processes running or waiting to run. The threshold is an offset above the core count, not an absolute number.

## Parameters

| Parameter | Meaning |
|---|---|
| Threshold offset | Threshold = cores + offset. With +1 on 4 cores the alert fires once LA is above 5 |
| Consecutive checks | How many checks in a row LA must stay above the threshold |
| Cooldown | Interval between repeated messages, shared by all triggers |

## Good to know

- The threshold follows the core count because LA 8 is a catastrophe on two cores and half the capacity on sixteen.
- Rule of thumb: LA within the core count is fine, above means queuing.
- LA is jumpy, so a single check almost always produces false alarms.
- LA is not CPU usage: the processor can be idle while LA grows because processes wait on disk or network.
- Steal inflates LA: while the hoster withholds the CPU, processes queue up although the server itself is not overloaded. So the threshold is compared with LA minus the steal share: LA × (1 − steal). If that is below the threshold, there is no load average alert — the Steal trigger reports the hoster. If it is above, the message shows the steal and LA without it.
