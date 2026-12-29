# Firmware

You choose one version per model. NetBox then shows which switches have another one, and a job brings the image and installs it, one
switch after another.

## Choose the versions

Add `inventory/firmware.yml` to [`network/settings`](settings.md), as in `examples/firmware.yml`: beginning of the part number, version,
file name, SHA-512 from the vendor's download page. A few minutes after the merge, NetOps > **Start** marks every model that has another
version, and the job `firmware_check` lists the switches.

A switch that runs a **newer** version than the rule is left alone, for somebody may have wanted that: `firmware_check` lists it under
`newer`, and the plan refuses it. Write the newer version into the rule, or `older: true` if every switch of this model shall go back.

Put the files on the server in `netops/state/firmware/`. The platform downloads none: Cisco and Arista want your login for that.

## Install

Both copying and restarting require a reviewed [change window](intent-push.md#ticket-and-maintenance-window).
Allow for transfer time: after the copy and again after unpacking the job looks at the switch and at the window once more. If somebody
typed something meanwhile, it changes nothing and does not restart. The image stays on flash, so the next plan is quick.

Everything is the job `firmware` in Semaphore: first `firmware plan` in *NetOps*, then `firmware` in *NetOps write* with the SHA256.

1. **Step `copy`,** during the day. The image goes over SSH to the flash of each switch, and the switch checks its SHA-512. Nothing
   else changes. A gigabyte can take half an hour per switch. A Catalyst needs `ip scp server enable`.
2. **Step `install`,** in a maintenance window. The switch restarts: **everything behind it is off for five to fifteen minutes.** The
   job waits until it is back, logs in, checks the version, and goes on to the next. It stops at the first that does not come back right.

**What the switch starts from** is in its `boot system` lines (Arista, older Catalyst; a Catalyst 9000 in install mode has none to
change). The plan shows each line that goes and each that comes, and under `rollback` how to get back:

| Switch | The new image | What was there |
|---|---|---|
| Catalyst 2960, 3560, 3750 | first in the one line there is | stays behind it in the same line, after `;` |
| other Catalysts without install mode | the first line | every line stays, in the same order, after it. They are typed again, because IOS puts a new one at the end |
| Arista | the only line | **goes**: EOS starts from one image. The old file stays on flash |

An older Catalyst whose configuration shows no such line is refused at this step: some models, by what their users report the 2960
too, keep it elsewhere, and a new line would replace one nobody has seen. Look at `show boot`. Type `boot system flash:FILE` for the
image it runs now, save, and plan again. If the configuration still does not show the line, do the step by hand.

The job saves its `boot system` lines, because the restart follows at once. When the switch shows anything else than planned, or
somebody types something in this moment, the job brings the old lines back and does not restart.

Name an unimportant switch first. Do not put two switches that back each other up into one list if the second must stay up while the
first restarts slowly: the job waits, but only for the switch, not for spanning tree or the devices behind it.

| Switch | If the new version is no good |
|---|---|
| Catalyst 9000 in install mode | it goes back to the old one by itself after 60 minutes, unless the job has confirmed. The job confirms only after it has logged in and seen the new version |
| Arista, Catalyst 2960-X | nothing goes back by itself. Have a way to the console: `boot system` with the old file, then restart |

Refused, with the reason: an image that is missing or not the one you named, too little room on flash, a Catalyst 9000 in bundle mode,
unsaved changes, a stack of older Catalysts (each switch needs the image on its own flash), a switch CloudVision manages (use
CloudVision).

**Before you trust it:** proven on Arista's virtual switch only. The steps for Catalyst are written from what Cisco and its users
publish and ran against the emulator, both with and without install mode. Do the first one next to its console, and look at `show boot` before you
confirm that model for others.
