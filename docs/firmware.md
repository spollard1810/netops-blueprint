# Firmware

You choose one version per model. NetBox then shows which switches have another one, and a job brings the image and installs it, one
switch after another.

## Choose the versions

Add `inventory/firmware.yml` to [`network/settings`](settings.md), as in `examples/firmware.yml`: beginning of the part number, version,
file name, SHA-512 from the vendor's download page. A few minutes after the merge, NetOps > **Start** marks every model that has another
version, and the job `firmware_check` lists the switches.

Put the files on the server in `netops/state/firmware/`. The platform downloads none: Cisco and Arista want your login for that.

## Install

Everything is the job `firmware` in Semaphore: first `firmware plan` in *NetOps*, then `firmware` in *NetOps write* with the SHA256.

1. **Step `copy`,** during the day. The image goes over SSH to the flash of each switch, and the switch checks its SHA-512. Nothing
   else changes. A gigabyte can take half an hour per switch. A Catalyst needs `ip scp server enable`.
2. **Step `install`,** in a maintenance window. The switch restarts: **everything behind it is off for five to fifteen minutes.** The
   job waits until it is back, logs in, checks the version, and goes on to the next. It stops at the first that does not come back right.

Name an unimportant switch first. Do not put two switches that back each other up into one list if the second must stay up while the
first restarts slowly: the job waits, but only for the switch, not for spanning tree or the devices behind it.

| Switch | If the new version is no good |
|---|---|
| Catalyst 9000 in install mode | it goes back to the old one by itself after 60 minutes, unless the job has confirmed. The job confirms only after it has logged in and seen the new version |
| Arista, Catalyst 2960-X | nothing goes back by itself. Have a way to the console: `boot system` with the old file, then restart |

Refused, with the reason: an image that is missing or not the one you named, too little room on flash, a Catalyst 9000 in bundle mode,
unsaved changes, a switch CloudVision manages (use CloudVision).

**Before you trust it:** proven on Arista's virtual switch only. The steps for Catalyst are written from Cisco's documentation. Do the
first one next to its console.
