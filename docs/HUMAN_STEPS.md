# Steps only you can do

Do these in order. Steps 1 to 4 connect your real Signal account. Step 5 is waiting for your
decision, and the rest are optional. Nothing here has been run against a real account or service:
[STATUS.md](STATUS.md) ends with the list of what is untested.

## Decisions waiting for you

| Decision | Why it matters |
|---|---|
| May message text go to an external provider (Claude, Codex)? Relance cannot guarantee that consent still holds at the instant text is handed over. Accept that, or require an enforceable limit first | Until you decide, only a [model on this computer](#5-choose-the-model) reads real messages |
| Is P5-10, documents that match the code, met? A test checks the names in them. The sentences were only read | The definition of done stays unmet until you accept this or say what is missing |
| Does "90 days" count from when Relance stored a message, as built, or from when it was sent? | An imported old chat is kept 90 days from the import |

**Before you enable real conversations,** set up [backups](#backups), or there are none. Delete-for-everyone and
[purge](#purge-a-contact-or-conversation) do work, and message text is erased after 90 days (see
[Background worker](#background-worker)).

## 0. Try it with fictional data

Copy `.env.example` to `.env` and set `POSTGRES_PASSWORD`. Then:

```sh
podman compose up -d --build
```

To watch the whole loop, run `COMPOSE="podman compose" ./demo.sh`. Fictional people write to the
simulated account, a rule-based stand-in for a model turns their messages into items and note
candidates, and `done`, `snooze` and `approve` are typed in the simulated Note to Self.

Open `http://localhost:8000` and sign in with `relance-simulator`. Choose a fictional conversation in
Settings. Only this address is published, and only on this computer. To use another port, set
`RELANCE_PORT` in `.env`, and `RELANCE_WEB_ORIGIN` to the new address for the links in highlights.
`RELANCE_FAKE_SIGNAL_MODE` makes the simulated Signal fail, in one of the ways listed in the
[contract](signal-cli-contract.md#simulator). Each container has memory, CPU
and process limits. Rootless Podman can apply them only if `podman info` lists `cpu`, `memory` and
`pids` under `cgroupControllers`. Before you go on, remove the
simulator and its data:

```sh
podman compose down -v
```

A stack started before the notes volume was renamed from `vault` to `notes` may also have left that
old volume, which `down -v` does not remove. The prefix is the project name, by default the name of the
checkout directory. Keep the `exists` test: podman completes a partial name, so removing a `vault`
volume that is not there can remove `vault-db` instead.

```sh
podman volume exists relance_vault && podman volume rm relance_vault
```

## 1. Prepare the switch to real Signal

1. Turn off model training: <https://claude.ai/settings/data-privacy-controls>, and "Improve the
   model for everyone" in ChatGPT settings.
2. Check that the disk is encrypted. Summaries, notes and names are stored as plain text in the
   database, and notes as plain files.
3. Create the sign-in password. The command asks for it and writes a hash to a new private file:

   ```sh
   uv run python -m relance.web.auth /path/to/private/hash
   ```

4. Put these in `.env`. Set `POSTGRES_PASSWORD` once: the database keeps the first one.

   | Setting | Value |
   |---|---|
   | `POSTGRES_PASSWORD` | a long random value |
   | `RELANCE_WEB_PASSWORD_HASH` | the contents of the hash file, in single quotes, so that Compose keeps its dollar signs |
   | `RELANCE_WEB_HOSTS` | your Tailscale HTTPS hostname. Add `,localhost` if you also open it on this computer |
   | `RELANCE_WEB_ORIGIN` | `https://` and that hostname, with no trailing slash. Highlights link to it |
   | `RELANCE_LIVE_SOCKET_DIR` | `signal-socket` to use the signal-cli container in step 2. With your own signal-cli, the absolute path of the directory for its socket |
   | `RELANCE_SIGNAL_OWNER_ACI` | your account's ID, from step 2 |

5. Serve port 8000 over HTTPS with [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve),
   for your own devices only. Never publish it to the internet.

The live stack uses its own project name, so it shares nothing with the simulator. Define this
shorthand in your shell, in the checkout. The commands below use it:

```sh
relance() { podman compose -p relance-live -f compose.yaml -f compose.signal.yaml "$@"; }
```

An optional overlay goes right after `relance`, as in `relance -f compose.bridge.yaml up -d`. Name the
ones you use every time you run `up`, or they are switched off. Never repeat `compose.yaml` after
`compose.signal.yaml`: that puts the services back in simulator mode.

## 2. Link the device

**Read [what you risk by linking Signal](RISKS.md) first.** From this step on, this computer can read all your new
Signal messages, not only the chats you enable, and can send as you.

The simplest way runs signal-cli in a container, and needs nothing else installed. It downloads
[signal-cli v0.14.11](https://github.com/AsamK/signal-cli/releases/tag/v0.14.11) and checks it
against a fixed checksum:

```sh
podman compose -p relance-live -f compose.signal-cli.yaml --profile signal-link run --rm signal-link
```

A QR code appears. In Signal on your phone, open Linked devices and scan it. The command then prints
`RELANCE_SIGNAL_OWNER_ACI=...`: put that line in `.env`. The QR code is a secret, so show it to
nobody. The `relance-live_signal-account` volume now holds your account and is enough to impersonate
you. `down -v` deletes it; then remove the old entry in Linked devices and link again.

Add `-f compose.signal-cli.yaml` right after `relance` in every `up` command from now on. It then
replaces the daemon below, and you can go to step 3.

### Or run signal-cli yourself

Install [signal-cli v0.14.11](https://github.com/AsamK/signal-cli/blob/v0.14.11/man/signal-cli.1.adoc).
Set `SIGNAL_STATE` to a private directory outside the checkout, and `SIGNAL_SOCKET_DIR` to the same
path as `RELANCE_LIVE_SOCKET_DIR`. Then link it as a device:

```sh
signal-cli --data-dir "$SIGNAL_STATE" link -n Relance
```

In Signal on your phone, open Linked devices and scan the QR code. If the command prints a link
instead of a code, turn it into a QR code on this computer, for example with `qrencode -t utf8`, not
on a website. The link and the directory are secrets: the directory is enough to impersonate you.

Keep this daemon running, with only this one account:

```sh
signal-cli --data-dir "$SIGNAL_STATE" daemon --socket "$SIGNAL_SOCKET_DIR/signal.sock" \
  --receive-mode=manual --no-receive-stdout --ignore-attachments --ignore-stories \
  --ignore-avatars --ignore-stickers
```

Let the gateway's container user (UID 10001) enter the socket directory and connect to the socket,
and nobody else. Keep the account directory outside it. Then read your account ID and put it in
`RELANCE_SIGNAL_OWNER_ACI`:

```sh
SIGNAL_CLI_SOCKET="$SIGNAL_SOCKET_DIR/signal.sock" python3 -c '
import json, os, socket
with socket.socket(socket.AF_UNIX) as s:
    s.connect(os.environ["SIGNAL_CLI_SOCKET"])
    s.sendall(b"{\"jsonrpc\": \"2.0\", \"id\": 1, \"method\": \"listAccounts\"}\n")
    print([row["aci"] for row in json.loads(s.makefile().readline())["result"]])'
```

## 3. Run the contract tests against real signal-cli

```sh
SIGNAL_CLI_SOCKET="$SIGNAL_SOCKET_DIR/signal.sock" PYTHONPATH=. \
  uv run python tests/integration/test_signal_contract.py --live
```

With the container, its socket is in a volume, so run the same test this way, after step 4:

```sh
SIGNAL_CLI_SOCKET="$(podman volume inspect relance-live_signal-socket --format '{{.Mountpoint}}')/signal.sock" \
  PYTHONPATH=. podman unshare uv run python tests/integration/test_signal_contract.py --live
```

It reads the version, contacts and groups. It sends nothing and prints none of your data. If it does
not print `Signal CLI read contract passed`, paste its one-line message into an issue or back to the
agent, and stop here.

## 4. Start Relance and enable conversations

```sh
relance up -d --build
```

The gateway starts only if the socket holds exactly the account you configured, and tries again until
it does. If it keeps stopping, check the daemon, the socket permissions and the account ID.

Open Settings and enable conversations one at a time. Start with one, and compare what Relance shows
with your phone. Nothing sent before you enable a conversation is stored. Turn on knowledge only
where you want notes suggested; that waits for extraction too. Disabling a conversation stops
storage but keeps what is already stored.

Then test Note to Self: send `open` to yourself, and check that one answer comes back.

Docker starts the services again after the computer restarts. Rootless Podman does not: enable
`podman-restart.service` for your user and `loginctl enable-linger`, or run your `up -d` command from a
unit of your own, and restart the computer once to check it.

If you use ntfy: a gateway that starts while the account is unlinked stops and tries again without
sending an alert.

### Switching on every new chat

Settings has a switch that turns on each Signal chat at its first new message, so you need not enable
them one by one. It is off until you press it. With it on:

- A direct chat switches on when a message passes between you and that person, either way. Someone you
  only see in a group does not. A group switches on with its first message.
- Knowledge is off for these chats. A chat you disable or purge stays off; for that, a purge keeps a
  one-way digest of its Signal ID. A chat you purged before
  upgrading to this version is not remembered and can switch on again.
- A chat you start is called "New chat" until that person writes.
- Restoring a backup turns the switch off.
- Anyone who writes to you is stored and read by the model, people you do not know too, and work chats.
  Disable what you do not want, or purge it.
- Each reading counts towards the day's limit of model calls, `RELANCE_DAILY_MODEL_CALLS`.

## 5. Choose the model

Relance can run a model on this computer. It reads the chats you enabled, finds items and note
candidates, and writes the reply that `draft N` asks for. No message text leaves the computer: the
model server has no network but the worker's, which has no route to the internet. Providers outside
this computer are not used by any service, and whether they may be is still your decision above.

It needs about 8 GB of memory for the model and 10 GB of disk. A graphics card is optional: with an
NVIDIA card of 8 GB, its container toolkit and CDI file, a conversation takes a few seconds. Without
one, on an 8-core desktop-class processor, a batch of 8 short messages took about 40 seconds. A reading
that takes longer than 150 seconds is abandoned and tried again, so a much slower computer, or very
long messages, may never finish. Download the model once:

```sh
relance -f compose.llm.yaml --profile llm-pull run --rm llm-pull
```

Then add `-f compose.llm.yaml` to your `up -d` command, after the other files, and with an NVIDIA card
`-f compose.llm.gpu.yaml` after it. Name them in every command from then on, `down` too, or the model
server stays behind and holds up the next `up`. The easiest way is to put them in your `relance`
shorthand; then leave `-f compose.llm.yaml` out of the commands here, as a file named twice does not
work. To switch the model off, run `down` with the files first, then `up` without.
`RELANCE_LOCAL_MODEL` in `.env` names
another model; download it with the command above. The worker then reports
extraction as `local`.

A small model makes mistakes. It can miss a request, or list something nobody asked of you. It never
closes an item by itself: at most it marks one "maybe done" for you to confirm. Check the list
against your chats before you rely on it.

### Your time zone

Set `RELANCE_TIMEZONE` in `.env` to a name such as `Europe/Zurich`, then run your `up -d` command
again. Without it everything follows UTC: the digest at 07:30, quiet hours from 21:00 to 07:00, the
day a message means by "tomorrow", and the daily limit on model calls. The web pages that show a time
of day still show UTC.

## 6. Set the ntfy topic

Set `RELANCE_NTFY_TOPIC_URL` in `.env` to your HTTPS topic URL, then run your `up -d` command again. Use
a topic with access control: its server sees when an alert is sent. You get the fixed text
`Relance: check Signal link` once when the link fails or no message arrives for a day. Change that
time with `RELANCE_SIGNAL_SILENCE_SECONDS` (default 86400). A quiet account can cause an alert.
The timer runs only while ingest is connected.

You also get the fixed text `Relance: intake interrupted, check Signal` after the gateway starts, or
after ingest stops or loses its database, or when the link fails and `check Signal link` was already
sent since the last message: messages on their way at that moment may be missing from
Relance, so look at Signal itself. It comes at the next full hour (UTC), at most once an hour, and
only if the gateway is running then. Your own `up -d` causes one too. If signal-cli answers but refuses to
start receiving, you get only the one `check Signal link`. In that case, or if this notice comes every hour,
check signal-cli's log.
[ntfy publishing documentation](https://docs.ntfy.sh/publish/).

### Getting notified of highlights

Signal may not notify you about a message in Note to Self. Two settings can help.
Both are off by default. Set them in `.env`, then run your
`up -d` command again.

- `RELANCE_SIGNAL_NOTIFY_SELF=true` makes signal-cli send each relay message,
  command answers included, as a normal message to yourself, which Signal may
  notify you about.
- `RELANCE_NTFY_HIGHLIGHTS=true` publishes the fixed text `Relance: new highlight`
  to `RELANCE_NTFY_TOPIC_URL` after highlights are posted. It needs that HTTPS
  topic URL, and the gateway refuses to start without it. Subscribe to the topic
  in the ntfy app on your phone.

The ping holds no names, counts, message text or links. It is sent once for the
highlights posted together, never in quiet hours (21:00 to 07:00, [your time](#your-time-zone)) and not
for command answers. It is best effort: it is tried once, so a failure loses that
ping, never the highlight, and logs a warning without the URL. A highlight whose
delivery was not confirmed gets no ping.

After linking, turn on one setting at a time and see which reaches your lock
screen.

## 7. Label your evaluation set

The labelling page is off by default. It lets you turn stored messages from
enabled conversations into the eval set described in [EVAL.md](EVAL.md). It
writes only `data/eval/labelled.jsonl` in this checkout, which git ignores.

For a host-side web process, set `RELANCE_LABELLING=true` and restart it. For
rootless Podman, run this in the checkout. It creates the directory, hands it to
the container user and adds the overlay:

```sh
if [ -L data ] || [ -L data/eval ]; then
  echo "Stopped: data and data/eval must be real directories, not links" >&2
else
  mkdir -p data/eval && touch data/labelling.env && chmod o+rx data &&
    podman unshare chown -R 10001:10001 data/eval &&
    relance -f compose.labelling.yaml up -d
fi
```

`data` and `data/eval` must be real directories, not links, for example into a synced folder. A link
at `data` meets two checks:

- Compose needs the empty file `data/labelling.env`, which the block makes. Where it is missing, as
  behind most links, Compose stops with "does not exist" before it creates or mounts anything there.
- Compose follows any other link before the container starts, so the overlay also mounts its own file,
  and the page compares where the two mounts really come from. It also refuses a `data` that is a
  separate disk, dataset or mount of its own, and a linked `compose.labelling.yaml`.

The page refuses a link at `data/eval` too. When it refuses, `/label` answers "Relance storage
unavailable" and the web log repeats `label_recheck_failed`. The overlay gives the web service all of
`data`, so keep nothing else there.

Still run the whole block for any later `up` with this overlay, not its last line alone: the `chown`
would follow a link, and on a system with SELinux Podman relabels a folder that `data` links to, if it
holds a `labelling.env`, before the page can refuse it. If `data` or `data/eval` was a link before, or
`data` is now refused, deletions no longer reach a file written there: delete `labelled.jsonl` where it
really is.

If you turned the page on with an older version, run the whole block before your next `up` with the
overlay. Compose now needs `data/labelling.env`, and the container user has to enter `data`, which may
be private to you. Without that, `/label` cannot open the set, and deletions and retention no longer
reach it.

Open `/label`, pick a conversation, mark the first and last message of a segment,
and fill in what extraction should produce. When you are done, restart without the
overlay, take the files back with `podman unshare chown -R 0:0 data/eval`, and
score the set. The overlay has not been tested with rootful Docker.

```sh
uv run python scripts/eval.py --baseline eval/baseline.json \
  --corpus data/eval/labelled.jsonl --report data/eval/report.json
```

The scorer only runs the offline `FakeLLM`. Exit status 1 is expected, because
the committed thresholds describe the synthetic corpus. Exit status 2 means the
set was refused. It needs at least one `ask`, one `commitment`, one due date, one
knowledge label and one resolution before it can be scored.

The file holds real message text in the clear. While the page is turned on, a
segment is removed within about a minute of one of its messages being deleted,
edited or erased by retention. While it is off nothing re-checks the file, so
delete it when you no longer need it, along with any copy you made. Editing message
text in the file by hand removes that segment at the next check.

Keep one JSON object per line. A line that is not one cannot be traced to its
messages, so it is never checked or removed, even if it holds text you have since
deleted. The other lines are still checked, but `/label` answers "Relance storage
unavailable", saving is refused and the web log repeats `label_recheck_failed`. Repair or delete
the line.

Disabling a conversation does not remove segments you already labelled. Starting
the page against a different or restored database removes segments it cannot
match, including any whose stored message can no longer be decrypted.

## 8. Import a WhatsApp export (optional)

The parser has not been checked against a real export, so try a short chat first.

1. In WhatsApp, export the chat without media. Unzip it if you get a zip file.
2. In Settings, create a WhatsApp conversation for that chat and choose the text file.
3. Check the dates, choose the participant who is you, and import.

Later exports of the same chat go into the same conversation and add only new messages. If you
answered wrongly the first time, [purge](#purge-a-contact-or-conversation) that conversation and import into a new one. Delete the
export from your computer yourself: Relance only drops its own copy.

To join the same person across Signal and WhatsApp, open Contacts, then Merge suggestions. Check
the conversations on both sides before you merge. You can undo a merge on the same page.

## 9. Pair a WhatsApp bridge (optional, untested against the live service)

**Ban risk.** WhatsApp says an account
[may be temporarily or permanently banned](https://faq.whatsapp.com/general/download-and-installation/about-linked-devices)
for linking an unofficial app, and its [terms](https://www.whatsapp.com/legal/terms-of-service)
forbid automated or unauthorised collection. A bridge such as
[mautrix-whatsapp](https://github.com/mautrix/whatsapp) is an unofficial app linked to your account.
Losing the account is possible. Importing exports carries none of this risk.

Relance's adapter is tested only against a simulator. It only reads, but the bridge can still send to
WhatsApp if a Matrix client posts in a bridged room, and it may send receipts. Run the homeserver and
the bridge yourself, keep them private, and post nothing in those rooms.

1. Set up your homeserver and the bridge, with room encryption off: encrypted rooms are not read.
2. Create a separate Matrix account for Relance. Join it to only the rooms you want read, and give it
   a power level too low to post. Relance never joins a room itself.
3. Put that account's access token alone in a file outside the checkout, readable by user 10001
   in the container and by nobody else (`podman unshare chown 10001:10001 FILE`, mode `0400`).
4. In `.env`, set `RELANCE_MATRIX_ORIGIN` (`https://`, or `http://` to a single-label host name),
   `RELANCE_MATRIX_TOKEN_PATH` (that file) and `RELANCE_MATRIX_SELF`: every Matrix user ID that is
   you, separated by commas, including your own WhatsApp ghost user if the bridge uses one for you.
   Set `RELANCE_MATRIX_BOTS` to the bridge's bot user (mautrix-whatsapp's default is
   `@whatsappbot:your.server`). A wrong value here erases disappearing messages when their timer
   runs out, instead of keeping them.
5. Start the stack with `relance -f compose.bridge.yaml up -d`. Connect the homeserver to the
   `matrix` network, or use an address the ingest container can reach.
6. In Settings, enter each room's ID and enable it. Messages from before that moment are not stored.

Look for `bridge_read_failed`, `bridge_failed` and `bridge_history_cut_short` in the ingest log: the
health check does not report this adapter.
To turn it off, run `up -d` without the overlay. Deletions made on WhatsApp while it is
off are applied when you turn it on again. Messages are caught up to 10,000 events per room, or
64 MiB of text held in memory if that comes first. Older messages in that gap are not stored, their
deletions still apply, and `bridge_history_cut_short` is logged.

The overlay gives `ingest` 1 GiB for this. A service that reaches its memory limit is killed (exit code 137 in `relance ps -a`) and started
again. If `ingest` is killed again
and again, raise its `mem_limit` in `compose.bridge.yaml`.

Disappearing messages are kept, as for Signal: the bridge bot's "Message disappeared" redaction is
ignored. One whose timer ran out before the adapter read it cannot be stored. Bridged messages carry
no timer badge. A message you "delete for me" on your phone may be erased here too, because the
bridge redacts it like any other deletion.

# Reference

The commands below are written for rootless Podman. With Docker as root, use `docker` for `podman`,
drop `podman unshare`, and read `podman volume export VOLUME > FILE` as
`docker run --rm -v VOLUME:/v:ro debian:trixie-slim tar -C /v -c . > FILE`. Define `relance` with
`docker compose`, and name in it every Compose file you use, or the next command drops a service.

## Upgrade

The database only moves forward: no version can be rolled back, and an older program cannot use a newer
database. There is no release yet, so you upgrade from `main`.

1. Read [What changes](#what-changes-when-you-upgrade) below.
2. Set `COPY_DIR` to a private directory outside the checkout, so that nothing real can be committed.
   Stop everything, start only the database, and copy it and its key:

   ```sh
   umask 077 && mkdir -p "$COPY_DIR" && relance down && relance up -d postgres &&
     until relance exec -T postgres pg_isready -h 127.0.0.1 -U relance; do sleep 1; done &&
     relance exec -T postgres pg_dump -U relance -Fc relance > "$COPY_DIR/relance.dump" &&
     podman volume export relance-live_field > "$COPY_DIR/field.tar" && echo "Copy complete"
   ```

   Go on only if it prints `Copy complete`. If it does not, `relance up -d` starts the version you had.
   This works from any version, because it does not name services that an older one lacks. Nothing is
   stored while Relance is stopped.

   If `compose.backup.yaml` was already in your version, you can [make a backup](#backups) instead.

   Keep both files on an encrypted disk. The first holds names, summaries and notes as plain text. The
   second is the key to every message body: without it, a restored database cannot be read. Delete old
   copies yourself.
3. Get the new version and start it. The volumes are kept, and the database is upgraded before the
   other services start. The notes volume was renamed from `vault` to `notes`, so if you still have the
   old one, this moves your note files across first:

   ```sh
   relance down && git pull --ff-only &&
     if podman volume exists relance-live_vault; then
       podman volume create --label io.podman.compose.project=relance-live \
           --label com.docker.compose.project=relance-live relance-live_notes &&
         (set -o pipefail
          podman volume export relance-live_vault | podman volume import relance-live_notes -) &&
         podman volume rm relance-live_vault
     fi &&
     relance up -d --build
   ```

   Move them before the new version first starts. Otherwise a removal can run while the files are not
   there, and a later copy would bring back a note that should be gone. The labels let `down -v` remove
   the new volume. If the block stops, nothing was started, so fix the cause. If it stopped during the
   copy, run `podman volume rm relance-live_notes` and repeat the block.

   If it stops because `relance-live_notes` already exists and the new version has run with it, do not
   copy the old files in. Save them with `podman volume export relance-live_vault > "$COPY_DIR/vault.tar"`,
   add any note you still want again on its contact's page, run
   `podman volume exists relance-live_vault && podman volume rm relance-live_vault`, then
   `relance up -d --build`, and delete the saved file.

4. Check the worker as shown under [Background worker](#background-worker), then sign in.
5. If you use the labelling page, run the whole block in [step 7](#7-label-your-evaluation-set) again.
   The `up` above leaves the page off, and the overlay now needs `data` opened to the container user
   and the file `data/labelling.env`.

Never add `-v` to `down` on the live stack: it deletes the database and the key. To delete everything on
purpose, run the block below. Its second line is for a stack that may still have the old `vault` volume,
with its note files. Keep the `exists` test, for the reason in [step 0](#0-try-it-with-fictional-data).

```sh
relance down -v
podman volume exists relance-live_vault && podman volume rm relance-live_vault
```

If the upgrade fails, the database keeps its earlier version, and the services do not start. Keep it
and wait for a fix, or [restore a backup](#restore-a-backup) with the version you had. The unencrypted
copy above has no tested restore. Use it only on an isolated machine, with ingest, the relay and the
vault stopped, and do not return it to service: messages that people deleted later come back in it.

### What changes when you upgrade

From a version before 22 December 2026 (database revision 0015 or earlier) to revision 0041:

- Three services are new: `worker`, `relay` and `vault`. Their database users and volumes are created
  on the first start.
- Relance now writes to you. The relay runs commands from Note to Self and sends up to 12 highlights a
  day. If items already exist, a late digest and weekly review can arrive soon after quiet hours.
- Set `RELANCE_WEB_ORIGIN`, or the links in highlights do not open on your phone.
- Notes you saved earlier are written to the notes volume as Markdown files.
- A command typed before the upgrade about an existing item is refused. Send it again.
- A new voice note in an enabled direct chat adds a "Voice note from" item, and your 👍 or ✅ on a message
  behind an open ask marks it "maybe done". `RELANCE_CRM_ENABLED=false` turns both off.
- Settings links to an activity log of sign-ins, consent changes, imports, merges, purges and commands. It holds no
  names or text and starts empty.
- Today is ordered by urgency, VIP and age instead of oldest first.
- Contacts is now **People**, with a profile for each person that only you fill in (value to you, company,
  role, how you met, tags, notes, how often to reach out or a next date), and a **Reach out** page. Due
  days follow `RELANCE_TIMEZONE`. Nothing reminds you on Signal: open the page.
- The page after signing in is now three lanes of people, **Overdue**, **This week** and **Later**, with
  one person a week to reconnect with. The list of conversations moved to **More**. A person's page has
  **We talked**, **Later** and, if Signal gave their number, **Open in Signal**; `talked N` does the first
  from your phone.
- The daily digest and the `people` command list who is waiting on your reply and who is due to hear
  from you, with `skip N`, `key N`, `important N` and `casual N` to answer from your phone. A tier
  with no number of days now means 30 (Key), 90 (Important) or 180 (Casual).
- Message text is erased for good 90 days after Relance stored it, counted from before the upgrade too.
  To keep it longer, set `RELANCE_RETENTION_DAYS` in `.env` **before** you start the new version.
- Wrong passwords are now counted in the database, so restarting the web service does not reset the limit.
- With an ntfy topic set, you also get `Relance: intake interrupted, check Signal` after a start or an interruption
  (see [step 6](#6-set-the-ntfy-topic)).
- Logs are one JSON object per line and leave out error text. PostgreSQL's log also leaves out ordinary
  errors.
- `python -m relance.serve` starts a service outside Compose. Do not start one with `uvicorn`, which
  skips the log filter.

From a version before revision 0004, stop every ingest process first. PostgreSQL refuses messages
from the older program after the upgrade, and existing messages stay readable.

## Backups

Backups are off until you set them up. Each one is a single file with the whole database, encrypted
with [age](https://github.com/FiloSottile/age). It does not contain the field key, your sign-ins, the
vault's files or signal-cli's state.

1. On another device, or on this one if you then move the file away, create the key pair with
   `age-keygen -o relance-identity.txt`. It prints the public key.
2. Save the field key. Message text in a backup cannot be read without it:

   ```sh
   (umask 077 && relance exec -T ingest cat /run/relance/field/value > "$KEY_DIR/field.key")
   ```

   Keep both key files off this machine, for example in a password manager, and never beside the
   backups: together with one backup they open everything. Without either of them the backups are
   useless, and nobody can help.
3. Create a directory outside the checkout, best on another disk, that only the container user may enter.
   `RELANCE_BACKUP_DIR` is its absolute path and `RELANCE_BACKUP_RECIPIENT` the public key
   (`age1...`). Put both in `.env`.

   ```sh
   mkdir -p "$RELANCE_BACKUP_DIR" && podman unshare chown 10001:10001 "$RELANCE_BACKUP_DIR" &&
     podman unshare chmod 700 "$RELANCE_BACKUP_DIR"
   ```

4. Make a backup while the stack runs. Let a timer on this computer repeat it every day, and watch its exit
   status: Relance does not remind you.

   ```sh
   relance -f compose.backup.yaml run --rm -T backup
   ```

Never use `up` with this overlay. After each successful backup, the ones that are more than 14 days old are
deleted, but never the newest one that is still intact. Other files in the directory, and backups of
another database, are left alone: delete those yourself. A new, empty database counts as another one, even with
the same field key. A restored database counts as the one it was restored from. If you stop making backups, the old
ones stay too.

The directory is closed to your own user. To copy a backup off this machine, which you then delete
yourself, run `podman unshare cp "$RELANCE_BACKUP_DIR/FILE" "$COPY_DIR/"`.

Relance cannot tell whether you still have the private key that belongs to the public one. Try a
restore, as below, in a second project after you set this up and after every key change.

### Restore a backup

A restore needs the backup, both key files, the `.env` settings, and a version of Relance at least as new as
the one that made the backup. It only fills an empty database. If anything is wrong, it changes nothing.

1. Prepare an empty database. On a new machine, set `RELANCE_BACKUP_DIR` as in the setup above, copy the
   backup in and hand it to the container user, who cannot read it otherwise. Then build the images, start the
   database and give it the field key:

   ```sh
   mkdir -p "$RELANCE_BACKUP_DIR" && cp FILE "$RELANCE_BACKUP_DIR/" &&
     podman unshare chown -R 10001:10001 "$RELANCE_BACKUP_DIR" &&
     podman unshare chmod 700 "$RELANCE_BACKUP_DIR"
   relance build && relance up -d postgres
   relance run --rm -T --no-deps migrate python -m relance.deploy field-key < "$KEY_DIR/field.key"
   ```

   To replace a damaged database on the same machine, run `relance down`, then
   `podman volume rm relance-live_pgdata`, which deletes it for good, then `relance up -d postgres`. The field
   key is still there, and so is the notes volume. Notes written after the backup are only in that volume, and
   step 5 removes them: [copy out](#knowledge-vault) any you want to keep first, while the old stack still runs.
   If you cannot start it, use `podman volume export relance-live_notes > "$COPY_DIR/vault.tar"`. Do not put
   these copies back into the vault, and delete them when a person in them is purged.
2. Restore the file. `podman unshare ls "$RELANCE_BACKUP_DIR"` lists the names, which hold the UTC time
   of each backup. The age identity is read from standard input and not stored:

   ```sh
   relance -f compose.backup.yaml run --rm -T recovery restore FILE < relance-identity.txt
   ```

3. **The restored copy is isolated.** Everything that was purged or deleted for everyone after the
   backup is back in it. Ingest, the relay, the vault and further backups refuse to start with it, and every
   conversation is disabled. Only the web page and the worker accept it:

   ```sh
   relance up -d web && relance up -d --no-deps worker
   ```

   The worker reports failures, because it cannot reach ingest. It still purges and erases expired text.
4. Repeat the deletions. Purge again whoever and whatever you purged since the backup, and wait until
   Settings shows "Waiting for the vault". Relance cannot list the messages that other people deleted
   for everyone since then, and Signal does not send those deletions again. Look for "This message was
   deleted" in the chats on your phone, and purge each conversation where you find one or are not sure. For
   WhatsApp, enable the conversation and import a fresh export: it erases the messages shown there as deleted.
5. If you cannot do step 4, leave the copy isolated. Otherwise release it, start everything, and enable
   the conversations you still want:

   ```sh
   relance -f compose.backup.yaml run --rm -T recovery release --deletions-reapplied
   relance up -d
   ```

   Relance takes your word for the deletions. It only refuses while a purge is still running.
   The vault then removes every note file that the restored database does not know, whether you renamed it or
   not. Settings shows "Waiting for the vault" for each repeated purge until that is done.

Notes come back in the database. Their files do not: a lost notes volume is not filled again. The web
page shows the notes. On a new machine, [link signal-cli again](#2-link-the-device).

## Change the password

Create a new hash file as in step 1, and put the new hash in `.env`. The old hash is kept in a volume, so
remove that volume while the stack is down. Every browser is signed out.

```sh
relance down
podman volume rm relance-live_web-password
relance up -d
```

To run the web page outside Compose, set `RELANCE_WEB_PASSWORD_FILE` to the hash file and use
`uv run python -m relance.serve web relance.web.browser:from_env 127.0.0.1`. It needs the other
settings that `compose.yaml` gives the `web` service.

## Database users and the field key

The Compose migration service keeps the database bootstrap credential. Web,
ingest, the worker, the vault and the relay use separate generated database users.
The worker, the vault and the relay have no field key; only the simulator overlay
`compose.extraction.yaml` gives it to the worker. The first provisioning
transaction binds the database to its deployment mode, owner ACI, and field
key. Keep a copy of the [field key](#backups), apart from the database backups. A database
with a missing or different field key must recover its matching key before
the application services start. Use a fresh Compose project for a new deployment.

## Background worker

The `worker` service needs no setup. Set `RELANCE_CRM_ENABLED=false` or
`RELANCE_KNOWLEDGE_ENABLED=false` in `.env` to stop that consumer's scheduled
changes. Deletions still apply to both.

It also erases message text 90 days after Relance stored it. Items, notes and vault files stay. Set
`RELANCE_RETENTION_DAYS` in `.env` to a whole number from 1 to 3650 to change that; with any other value
the worker does not start. Erased text cannot be brought back, not even by importing the chat again.

Check it with:

```sh
relance exec -T worker python -c \
  'import urllib.request as r; print(r.urlopen("http://127.0.0.1:8000/healthz").read().decode())'
```

It reports extraction dispatch as `disabled` and counts the messages waiting for it.

To see items and note candidates from the synthetic conversations, add `compose.extraction.yaml` to
the simulator stack. A conversation is read once it has been quiet for 10 minutes, or 2 if a VIP
wrote or the text sounds urgent. It uses simple rules, not a model, and nothing leaves the machine.
With it, `draft 12` in Note to Self answers with a suggested reply; without it, drafts are
unavailable. With a model on, `write 3`, for person 3 of the follow-up lists, or **Suggest a message**
on a person's page puts a suggested message to them in your Note to Self. Nothing is sent to them: edit
it and send it yourself. A live stack with this file refuses to start. The overlay also gives the
worker the field key and more database rights. To take both back, run `up -d` without it.

Extraction and drafts together may make 200 model calls a day (UTC). Set `RELANCE_DAILY_MODEL_CALLS` in
`.env` to a whole number from 10 to 100000 to change that, then run `up -d`; with any other value the
`worker` and `web` services do not start. When the calls are used up, messages stay queued until the next day,
Settings says so, and `draft 12` answers that you should ask again tomorrow.

`retention` shows the jobs that erase old text and unsent drafts, and `purge` the job that works through
purges. The status is `degraded` while a job is failing or
overdue. If a job stays overdue with no failures, it is hanging: restart the `worker` service.

## Knowledge vault

Approved notes and manual notes are written as Markdown files to the `notes` volume, and need no
setup. To copy them out, set `COPY_DIR` to a private directory outside the checkout, which is public:

```sh
mkdir -p "$COPY_DIR" && relance exec -T vault tar -c -C /run/relance/vault . | tar -x -C "$COPY_DIR"
```

A copy is not updated: delete it when you no longer need it, because later deletions only reach the
volume. You may rename, move and edit files in the volume itself. Keep the `relance_id` line at the
top, since a renamed file is found by it when its source is deleted. Do not put other tools' private
files there: a file the service cannot read keeps removals retrying.

Check it like the worker, with `vault` as the service name. `pending` counts notes waiting for consent
or for a retry. While `retrying` is above zero, look for `vault_delivery_failed` in the service's log.

## Purge a contact or conversation

Use the Purge link on a person's page or in Settings. Purging a person also deletes your profile of them. For someone without a contact page, use "Choose a
contact to purge" in Settings. The worker does the removing, and Settings shows the purge until the
vault has finished too. Encrypted [backups](#backups) keep the data until they expire after 14 days: to be rid
of it now, make a new backup and delete the older files. A WhatsApp chat in which only you wrote is not linked to anyone: purge it
from Settings. Messages from a purged person that reach Relance later, for example because the WhatsApp
bridge was behind, are stored as a new contact. If a purge stays in Settings, check the `worker` and `vault` services
as described above. The activity log keeps the ID and time of each purge, without a name. If you made a labelled evaluation set and the labelling page is off, delete
`data/eval/labelled.jsonl` or turn the page on until the segments are gone.

## Logs, health and metrics

Each service writes one JSON object per line: a fixed event name, and for a failure the error class
and the line of Relance code that raised it (`at`). Error messages are never written, because they
can quote a message, a name or a number. To learn why a service did not start, read the code at
`at`. A live gateway that cannot confirm your account logs `signal_owner_unverified`. A record from a library shows as `external_log`, with its logger. PostgreSQL's log keeps only
fatal errors and its own operating notices, without details or statements. signal-cli writes its own
logs, which Relance does not filter: treat them as private.

The ingest, gateway, worker, relay and vault services answer `/metrics` with counts and states, on
their internal networks only. Read one with:

```sh
relance exec -T worker python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode())"
```

The gateway's `/healthz` shows the link as `up`, `down` or `unknown` (nothing is asking to receive).
Settings lists the conversations with queued or failed extraction work, and says when the daily limit on
model calls holds them up.

## Changing a gate

Workflows, `ci/`, scanner settings, every Containerfile and Compose file, `.env` and existing invariant and smoke tests are frozen: `guard` fails any pull request that touches them (bumping a pinned action or image is allowed). To change one on purpose, remove `guard` from the required checks in the repository's branch settings, merge after reading the diff yourself, then run `ci/protect-main.sh` again.

## If the data check fails on a pushed branch

The repository is public, so treat the data as published: rewrite the branch, delete the pull request's refs through GitHub support, and rotate anything secret.

## Running a build agent

- Run it in a container that holds only a token for this repository and your Claude and Codex sign-ins. Do not run it with `--dangerously-skip-permissions` on a machine with other accounts signed in.

## Isolated subscription CLI worker

Nothing runs this yet (step 5).

`Containerfile.llm` builds the one-request worker for Linux AMD64. The worker
expects a redacted extraction JSON object on stdin and returns the CLI event
stream to the subscription adapter. Deployment and live verification are
separate steps. The synthetic checks run with networking disabled and without
provider credentials.

```sh
podman build -f Containerfile.llm -t localhost/relance-llm:dev .
podman run --rm --network none --ipc none --log-driver none --read-only \
  --read-only-tmpfs=false --cap-drop ALL \
  --security-opt no-new-privileges \
  --tmpfs /run/relance-llm:rw,nodev,nosuid,noexec,mode=1777,size=64m \
  --entrypoint /app/.venv/bin/python localhost/relance-llm:dev \
  -c 'from relance.extraction.runner import require_isolation; require_isolation()'
```

An individual worker invocation selects one provider, `claude` or `codex`,
and receives only that provider's secret at `/run/secrets/relance_provider_auth`.
The host-side `PodmanTransport` takes the locally built image ID and private
`0400` credential files for the configured providers. It mounts only the selected
credential and a per-request relay socket, read-only. Each run gets separate
network and PID namespaces, no non-loopback network interface, a bounded tmpfs,
and a container lifetime limit. The host relay only accepts CONNECT requests for
the selected provider's configured HTTPS endpoints. The CLI verifies upstream
TLS through the tunnel. Keep the checkout,
database credentials, Signal socket, field key, and container engine socket
outside the worker. The worker places Codex's temporary auth copy and both
providers' scratch state in its private tmpfs directory. Codex login refreshes in
that copy do not update the mounted original. Keep container logging disabled
and send stdout directly to the validating adapter.
[Claude subscription authentication](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token).
[Codex credential storage](https://learn.chatgpt.com/docs/auth#login-caching).
