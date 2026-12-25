# Why Relance

Relance keeps a list of the open loops in your private messages: what people asked of you, what you said you would do,
and who is waiting on whom. This page explains why that is hard to do safely and what Relance does about it. For what
exists today, see [STATUS.md](STATUS.md).

## The problem

Much of what you owe people is never written down as a task. It is a sentence in a chat: "can you look at the lease?",
"I'll send it Monday". A to-do app helps only if you notice that sentence and copy it over, and noticing is the part
that fails.

Software can do the noticing, but only by reading your messages. That creates a harder problem than the one it solves:

1. **The input is hostile.** Messages come from other people, and a language model does not reliably tell text it should
   read from instructions it should follow. Anyone who can message you can try to steer it.
2. **The data is not only yours.** Half of every conversation was written by someone who chose Signal and never heard of
   your software.
3. **Access is all or nothing.** Signal has no read-only or single-chat access. A linked device receives everything
   and can send as you.

So the question behind Relance is not "can a model find the open loops?" It is: **how little can we trust the model, and
the text it reads, and still get a useful list?**

## The approach

Relance assumes the model will sometimes be fooled. The aim is that a fooled model can give you a wrong line in a list,
and nothing worse.

### It can only write to you

A summary goes to Signal's Note to Self. The internal send request takes text and nothing else: there is no recipient to
fill in, so no message, bug or model answer can supply one. A second check refuses any request that names a person or a
group.

### Nothing is kept unless you say so

Every conversation is off until you turn it on. Messages from the others are dropped before anything is stored, logged or
shown to a model. When someone you enabled quotes a message, the quoted text is thrown away too, because it may come from
a chat you never enabled.

### The model proposes, code decides

The model sees messages as quoted data, with people named `p1`, `p2`. It has no tools. Its answer must fit a fixed form
that has room for items and notes to suggest, and none for a recipient, a setting or a delete. Then code checks it: does
the cited message exist, and was it written by the person who could settle this? A stranger who writes "that's done" does
not close what you owe. Notes wait for your approval.

### Deleting means deleting

If someone deletes a message for everyone, its text goes, and so do the text of summaries and notes made from it and the
note file on disk. You can purge a person or a conversation. A test plants marker text everywhere, purges, and then
searches every column of every table and the notes folder. There are limits: see [RISKS.md](RISKS.md).

### The rules are tests

These rules live in `tests/invariants/`. A pull request may add to them, but one that changes an existing one fails its
checks and needs the owner. This matters because most of the code was written by AI agents: they are held to the same
gate. [Two gaps in that gate](STATUS.md#known-defects-on-main) are known and still open.

## What it costs

None of this makes linking a device to Signal harmless. Relance limits what **Relance** does. It cannot limit what
someone could do after breaking into your server. [RISKS.md](RISKS.md) lists what you give up.

## What it is not

- **Not a chat client.** You read and answer in Signal.
- **Not an assistant that acts for you.** It can draft a reply (in the simulator only, today); you send it.
- **Not a hosted service.** One person, one server, your own.
