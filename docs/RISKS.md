# What you risk by linking Signal

Relance reads Signal by adding your server as a linked device, through an unofficial client called signal-cli. **That
makes your Signal account less secure than it is today**, however careful Relance is. This page says how, in plain words. The
full analysis is the [threat model](THREAT_MODEL.md).

## The short version

1. **Your server can read every new Signal message you get**, not only the chats you enable.
2. **Whoever takes over that server can write to anyone as you.**
3. **The people you talk to are not told.** Their messages now also reach a machine they do not know about.

If you would not accept those three, do not link it.

## The risks

| Risk | What Relance does | What is left |
|---|---|---|
| **A second set of keys.** signal-cli's data directory is enough to impersonate you. Your phone's lock does not protect it | Only one small service can reach signal-cli. It can list your chats, receive, and send to you, and nothing else | Anyone with root on the server, or a flaw in signal-cli or that service, has your account |
| **It receives everything.** Signal offers no access to only some chats. signal-cli decrypts them all, and Relance filters afterwards | Messages from chats you did not enable are dropped before they are stored, logged or shown to a model | For a moment they are readable in memory. An attacker on the server can read them, whatever you chose in Settings |
| **End-to-end encryption now ends in one more place.** That holds for the people you talk to as well | Message text is encrypted in the database and erased after 90 days | The key is on the same server. Summaries, notes, names and numbers are **plain text** in the database, protected only by disk encryption |
| **Disappearing messages do not disappear.** Relance keeps them like any other message. The project's owner chose this | A timer is shown as a badge | The sender expects the message to be gone. "Delete for me" on your phone does not reach Relance either; "delete for everyone" does |
| **The client is unofficial.** Signal does not support it | Versions are pinned and traffic is low | Signal could restrict the account or break the client. We found no reports of bans, and no promise that there will be none. A malicious signal-cli release would have your account |
| **It sends signals you did not ask for.** signal-cli sends delivery receipts by itself and has no switch for that | Read receipts stay off | Senders, also in chats you did not enable, can see "delivered" because the server received the message |
| **Messages can trick the model** | A fooled model cannot send, delete or change settings | It can put a false item or a misleading summary in your list |
| **A cloud model would see your messages.** This is not connected today | Phone numbers, emails, links and card numbers are replaced first; a local model is planned as an alternative | Names inside the text are not replaced. The provider's terms would apply to other people's words |
| **Summaries travel back to your phone** | They hold names and summaries, not the original messages | They can show on your lock screen, and stay in Note to Self after the original is deleted |

Relance has had **no independent security audit**. It was reviewed by AI agents, and it has never run against a real
account.

## Do not use it if

- people rely on you to keep what they write confidential: sources, clients, patients;
- the chats are for work, or someone else sets rules for them;
- other people administer the server, or its disk is not encrypted;
- someone you talk to would object and you would not tell them.

## If you go ahead

1. Use a machine that does little else, with full-disk encryption, and keep it off the public internet.
2. Enable one conversation, and tell the people in it.
3. Keep signal-cli up to date, and repeat the read-only check in [HUMAN_STEPS.md](HUMAN_STEPS.md) after each update.
4. In Signal, check **Linked devices** now and then. You should recognise every entry.

## How to get out

1. On your phone, open Signal's settings, then **Linked devices**, and remove Relance. The server then receives nothing
   new. Do this first if you suspect a break-in.
2. Stop signal-cli and delete its data directory.
3. Delete what Relance stored, with its volumes: see [HUMAN_STEPS.md](HUMAN_STEPS.md). Delete any backups, and copies of
   the notes folder that you made or synced.

This stops new access. It cannot take back what someone already copied.
