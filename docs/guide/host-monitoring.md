# Host monitoring

The factory watches the computer that it runs on. When a disk or the memory gets into trouble, the factory tells the
Supervisor of each team. At a critical level it also starts no new work that makes the trouble worse. Work that already
runs continues.

## Where you see it

- **Host**, in the menu of the web app, is for admins only. The first lines say if the host is healthy, what holds new
  work and what to do. Below them are **Disk space**, **Memory**, **Response**, **Time away** and **Sign of life**. The
  charts show the last 48 hours. Select **Details** to open a chart, then **Show as table** to see the readings.
  **Reload** fetches the latest report. The readings can stay the same until the next sample.
- **Overview** shows a card only while the host has a problem. An admin sees what it is, with the link **Open Host**. A
  member reads that the computer has a problem, and if new work is on hold, without folders or numbers.
- **Work** shows why a waiting item waits, for example "The host is low on memory. New work waits." The terminal client
  and the Android app show the same reason. These texts name no folder and no number.
- A person who starts a team or a Supervisor during a hold reads a warning, and can go on.
- In the terminal client and the Android app, admins also see the host on the Overview: a line for each problem, or
  **Host healthy**, the **Last away** time and the teams that are **Not started yet**. Charts, limits and the exception
  are only in the web app.

## What it watches

### Disks

The factory starts from folders, not from disks: its data and database folders, the backups, the work root, the home
folder of the agent user, the registered workspaces, `/tmp`, `/var/tmp` and `/dev/shm`. An admin can add up to 10
folders under **Watched folders** on **Host limits**. An added folder must not go through a symbolic link.

Folders on one disk give one row. The disk with the factory's data is the **Main disk**. A disk that holds only system
temporary folders is **Temporary files**.

The factory never guesses. A folder shows **Cannot be read** in these cases:

- The controller cannot see the folder.
- The agents see another disk, or another place, at the same path. A private `/tmp` or a container can do this.
- The disk does not answer.
- No tmux server of the agents runs, so the factory cannot compare its view with theirs. This can happen before the
  first team starts, and after a restart of the computer.

An unknown disk is not healthy. It starts no hold and ends none.

### Windows drive (WSL only)

On WSL, the Linux disk is a file on a Windows drive, and a full drive can damage it. That drive has its own row,
**Windows drive**. The factory asks Windows which drive holds the Linux disk. Without one clear answer the row cannot be
read: the factory does not assume `C:`.

To choose the drive, an admin opens **Host limits** and selects the letter under
**Drive that holds the Linux disk**. Then the admin selects **Save**. The list shows only on WSL, after the first disk
reading. **Ask Windows** returns to the question to Windows. The drive must be mounted in Linux. A change counts from the
next disk reading.

### Memory

**Memory** is what programs can still use. New work waits as soon as it is below the limit, 3000 MiB by default. The
setting `GITHUB_MIN_AVAILABLE_MEMORY_MB` still gives this default, and a value that you save on **Host limits** replaces
it. The critical level, with its card and its message, starts only when memory stays low for 10 minutes.

**Swap** gives a warning above 80 % used, and never holds work. **Files in memory** is `/dev/shm`. A computer without
swap has no **Swap** row.

### Response

**Answer time**, **Delay inside the controller** and **Agent calls that timed out** are
**Recorded only: no warnings yet**. They give no level and hold nothing.

## Levels and limits

A level is a warning or critical. An admin changes the limits on **Host limits**. Each change goes into the audit log.
**Use the default limits** fills in the defaults; select **Save** to keep them.

| On **Host limits** | Warning | Critical | Holds new work at critical |
|---|---|---|---|
| **Free space, large disk** | below 20 GiB | below 5 GiB | yes |
| **Free space, small disk** | below 10 % | below 3 % | yes, the same switch |
| **Free files** | below 10 % | below 3 % | yes |
| **Read-only disk** | — | at once | yes |
| **Growth in 24 hours** | more than 50 GiB | — | no |
| **Full at the present rate** | in less than 12 hours | in less than 1 hour | yes, after 10 minutes |
| **Free memory** | — | below 3000 MiB | yes, at once |
| **Swap in use** | above 80 % | — | no |

For each disk, the lower of the two free-space limits counts. Growth needs at least one hour of readings. A level ends,
or goes down, only after 5 minutes of better readings.

Under **Holds new work**, you can turn off the switch **At critical** of a limit. On WSL, the **Windows drive** has its
own switch.

At the start of each level, the Supervisor of each team gets one message. It omits folder names and measurement values
and includes the start time in UTC. A team without a Supervisor has the card on **Overview**. A signed-in client
also reads `host_warning` or `host_critical` in `/api/v1/health`.

## What waits, and what goes on

While a hold lasts, these wait: new issues, retries, handoffs, and new work after a continuation. The factory checks
again in the step that stores the assignment. Thus work that was in preparation when the hold came does not start. A
queued handoff and a continuation that waits for its acknowledgement get the time of the hold back.

Running work, reviews, merges and clean-up continue. An admin can [start new work anyway](#start-new-work-anyway).

After a start, new work waits while the factory restores its holds, for 5 minutes at most. The factory also waits a
short time for a first reading of the host. A hold stays over a restart only when its last reading is at most 10 minutes
old.

### Start new work anyway

An admin can let new work start despite one problem that holds it:

1. Open **Host**.
2. Select **Start new work anyway** at the problem.
3. Select **Start new work**.

This ends when the problem ends, after 4 hours at most, or when the factory restarts. **End now** ends it earlier. Other
problems still hold new work. The audit log keeps your name. Only a signed-in admin can do this. A phone or a key
cannot.

## Time away

The factory notes when it was away: the computer restarted or slept, or the controller did not run. **Time away** lists
the times of 5 minutes or more from the last 30 days. The Supervisor of each team gets a message for such a time, and
after each restart of the computer.

The time away does not stop an issue:

- After a sleep, or after a stop of the controller, the timers that can stop an issue wait 15 minutes.
- After a restart of the computer, they wait until 15 minutes after the team is started again. A team is started when
  its Leader and each agent with open work are connected and have read their inbox.
- Continuations and queued handoffs that were still open get the lost time back. The lost time also does not count for
  the release of a workspace from a silent agent.
- When a team in use is not started after 24 hours, its Supervisor gets another message. Its issues still wait.

A changed clock alone makes no time away.

## Sign of life

The factory cannot report that its own computer is gone. A sign of life lets a service outside tell you. The factory
calls your address every 5 minutes, and only while its own periodic rounds complete: for example the poll of each
repository, the reading of the host and the supervision of Supervisor sessions. A chat channel, a terminal pane or a
prompt watch that stops does not stop the sign.

For example, with [Healthchecks.io](https://healthchecks.io/docs/):

1. In Healthchecks.io, add a check. Set its period to 5 minutes and its grace time to 10 minutes.
2. Copy the ping URL of the check.
3. In the factory, open **Host limits**. Under **Sign of life**, enter the URL in **Secret HTTPS address**.
4. Select **Save**. Then select **Test saved address**.

The address is a secret: the factory does not show it and does not log it. To remove it, select **Clear saved address**,
then **Save**.

The factory has these rules for the address:

- It must use HTTPS. The factory follows no redirect, and only a success answer counts.
- The factory refuses an address of its own computer, and the addresses of cloud services for machine data.
- A private network address is allowed, so you can run your own monitor there.

The first sign after a start goes out after 5 minutes. **Host** shows under **Sign of life** when the last sign got
through, or **Not set up**.

## What the factory cannot see

- The computer below a virtual machine: its disks, memory and load. On WSL the factory reads only the free space of the
  Windows drive that holds the Linux disk.
- A pause of a virtual machine that no clock inside it counts. The factory then finds no time away.
- A computer that is off, that hangs or that has no network. The factory cannot send anything then. Set up a sign of
  life to learn of it.

A full disk can stop the database, and then the factory can store no message. The holds still work, because they are in
memory. The **Host** page needs a sign-in, so it works only while the database can be read.
