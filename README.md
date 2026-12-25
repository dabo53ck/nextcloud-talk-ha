<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="custom_components/nextcloud_talk/brand/dark_logo.png">
    <img src="custom_components/nextcloud_talk/brand/logo.png" alt="Nextcloud Talk HA: Home Assistant notifications for Nextcloud Talk" height="96">
  </picture>
</p>

# Nextcloud Talk HA

[![Release](https://img.shields.io/github/v/release/dabo53ck/nextcloud-talk-ha?label=release)](https://github.com/dabo53ck/nextcloud-talk-ha/releases)
[![Marketplace (HACS)](https://img.shields.io/badge/Marketplace%20%28HACS%29-Custom-orange.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![Validate](https://github.com/dabo53ck/nextcloud-talk-ha/actions/workflows/validate.yml/badge.svg)](https://github.com/dabo53ck/nextcloud-talk-ha/actions/workflows/validate.yml)
[![Tests](https://github.com/dabo53ck/nextcloud-talk-ha/actions/workflows/tests.yml/badge.svg)](https://github.com/dabo53ck/nextcloud-talk-ha/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Home Assistant integration that sends messages, pictures and other files to
[Nextcloud Talk](https://nextcloud.com/talk/) conversations. Each
conversation becomes a notify entity, so each person or group chat gets
only the messages meant for them. Conversations can also report new
messages to Home Assistant, and Assist can answer them. It uses a normal
Nextcloud account that you set up for Home Assistant, so Nextcloud needs no
bot or extra app.

> [!NOTE]
> **Not affiliated** with or endorsed by Nextcloud GmbH. Nextcloud and
> Nextcloud Talk are trademarks of their owner.
>
> This integration was written with [Claude](https://claude.ai) (AI-assisted)
> and is reviewed and tested by the maintainer on a live Home Assistant instance.
> See [AI-DECLARATION.md](AI-DECLARATION.md) for details.

## Features

- **One notify entity per conversation:** one-to-one chats and group chats,
  each with its own device. Automations pick who gets a message by picking
  the entity.
- **Sign in through the browser:** no password to type. An app password
  works too.
- **Pictures and files with a caption:** camera snapshots, files from the
  media, a file on the Home Assistant host or a file from an address.
- **Edit, delete and react:** the response of *Send message* holds the
  message ID, so a later action can change the message, delete it or add an
  emoji.
- **Silent messages** without a push notification, **replies** to an earlier
  message, and Markdown such as **bold** text and lists.
- **Messages and reactions as events:** a conversation can report new
  messages and emoji reactions, for example to pause alerts when someone
  reacts with 🔕.
- **Chat with Assist:** Assist answers in one-to-one chats, and in group
  chats when someone @-mentions the Home Assistant account.
- **Pictures from the chat:** Assist answers questions about a photo, and
  automations can have it described or send it on. To look at pictures, you
  need an AI that understands them.
- **Repairs** when Nextcloud cannot be reached for a while or a conversation
  no longer exists.
- English and German.

## Requirements

- Home Assistant 2026.11.0 or newer.
- Nextcloud 29 or newer with Talk 19 or newer, reachable from Home Assistant.
  Use https. Plain http works only if you enter the address with `http://`
  in front, and then the app password goes over the network unencrypted.
- A Nextcloud account for Home Assistant that may use Talk. Use a separate
  account, not your own: Nextcloud does not notify you about messages from
  your own account. If your Nextcloud limits Talk to certain groups, add the
  account to one of them.

## Installation

### Marketplace (HACS), recommended

[![Open in the Marketplace (HACS)](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=dabo53ck&repository=nextcloud-talk-ha&category=integration)

1. Open the link above, or go to **Settings → Marketplace** and search for **Nextcloud Talk HA**.
2. Select **Install**. If Home Assistant asks for a restart, restart it, then
   continue with [Setup](#setup).

If the search finds nothing, select **Add from link** in the upper-right
corner of **Settings → Marketplace** and enter `dabo53ck/nextcloud-talk-ha`.

### Manual

1. Copy `custom_components/nextcloud_talk` into `/config/custom_components/`.
2. Restart Home Assistant.

## Setup

[![Open your Home Assistant instance and start setting up Nextcloud Talk HA.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=nextcloud_talk)

### Connect the account

1. **Settings → Devices & services → Add integration → Nextcloud Talk HA**.
2. Enter the address you open Nextcloud with, for example
   `cloud.example.com`, and select **Sign in**.
3. A new browser tab opens the Nextcloud sign-in. Sign in with the account
   for Home Assistant and select **Grant access**. If Nextcloud shows your
   own account because you are signed in already, open the sign-in link
   from the dialog in a private window.
4. The dialog continues on its own and shows the account. Select **Use this
   account**.
5. The dialog for the first conversation opens next, see
   [Add conversations](#add-conversations).

Nextcloud creates an app password for Home Assistant. You find it under
**Settings → Security → Devices & sessions**. If you cancel the setup after
signing in, delete it there.

If the browser sign-in does not work, open **Browser sign-in not working?**
in the first step and enter the login name and an app password. Create one in
Nextcloud with the account for Home Assistant: **Settings → Security →
Devices & sessions → Create new app password**. If you enter the
normal password of the account instead, Home Assistant swaps it for an app
password right away and does not keep it.

Set up one entry per Nextcloud account. Two entries can use two accounts on
the same Nextcloud.

### Add conversations

Right after the setup, the dialog opens on its own. For more
conversations, select **Add conversation** on the entry. Each conversation
you add gets a device and a notify entity.

- **One-to-one chat:** select **Start a one-to-one chat with a person**,
  search for the person and pick them. Home Assistant starts the chat. The
  person sees it in Talk once the first message arrives.
- **Group chat**, for example for the whole family:
  1. In Talk, create the group chat with your own account and add the people
     who should get the messages.
  2. Add the Home Assistant account to the group chat as well.
  3. In Home Assistant, select **Add conversation → Choose a conversation**
     and pick the group chat from the list.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/add-conversation-dark.png">
    <img src="docs/images/add-conversation-light.png" alt="The Add a conversation dialog with two choices: start a one-to-one chat with a person, or choose a conversation the Home Assistant account is already part of" width="400">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/choose-conversation-dark.png">
    <img src="docs/images/choose-conversation-light.png" alt="The Choose a conversation step listing Alex (one-to-one chat), Family, Garden and Holiday planning (group chats), with Family selected and a note on push notifications in group chats" width="400">
  </picture>
</p>

The list shows the conversations the Home Assistant account is in and may
write to. Temporary conversations, such as those of calendar events or phone
calls, do not appear.

Next, Home Assistant asks what to do with new messages in the conversation.
**Only send** is the default; see [Receiving messages](#receiving-messages)
for the other choices.

> [!TIP]
> In group chats, Talk often notifies only about @-mentions. For a push
> notification on every message, each person opens the conversation in Talk
> and selects **Conversation settings → Notifications → All messages**.

### Change or sign in again

- **Reconfigure** on the entry changes the address or the certificate check.
- The gear button next to a conversation (**Change messages and Assist**)
  changes what Home Assistant does with its messages.
- If Nextcloud no longer accepts the app password, for example because
  someone revoked it, **Settings → Devices & services** asks you to sign in
  again with the same account.

## Actions

There is no default conversation. Every action targets the notify entities
of one or more conversations.

### Send message

For text and a title, the general action `notify.send_message` is enough.
For the other options, use `nextcloud_talk.send_message`.

| Field | Required | What it does |
|---|---|---|
| `message` | yes | The text. Talk shows Markdown, for example `**bold**` or lists. With an attachment, the text becomes its caption. |
| `title` | no | Shown as a bold first line. |
| `attachment` | no | An image, video or audio file from the media, or a camera snapshot. |
| `silent` | no | Send without a push notification. Default `false`. |
| `attachment_url` | no | Address of a file to attach, see [Attachments](#attachments). |
| `attachment_file` | no | Path of a file on the Home Assistant host, see [Attachments](#attachments). |
| `reply_to` | no | ID of a message in the same conversation that this message replies to. |
| `reaction` | no | An emoji that Home Assistant adds to the message right after sending it. |

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/send-message-dark.png">
    <img src="docs/images/send-message-light.png" alt="Developer tools with the Nextcloud Talk HA action Send message, sending a title, a message and an image from the media to the Family conversation" width="400">
  </picture>
</p>

The last four fields are under **More options** in the action editor. A
message can have one attachment, from one of the three fields.

The response holds one result for each targeted entity:

```yaml
notify.family:
  message_id: 1234
  reference_id: 0f3c5e...
  reaction_added: true
```

`reaction_added` is only there if you asked for a reaction. Store
`message_id` in a response variable to change the message later.

If a message reaches only some of several conversations, the action fails
with an error that names the conversations that got it, so you do not send
it to everyone again.

### Edit, delete and react

| Action | What it does |
|---|---|
| `nextcloud_talk.edit_message` | Changes the text of a message, or the caption of a file. Talk allows this up to 24 hours after sending. |
| `nextcloud_talk.delete_message` | Deletes a message for everyone in the conversation. |
| `nextcloud_talk.add_reaction` | Adds an emoji reaction to a message. |
| `nextcloud_talk.remove_reaction` | Removes a reaction that Home Assistant added. |

Each takes the `message_id` from the response of *Send message* and exactly
one conversation as the target. Home Assistant only edits and deletes its
own messages.

### Attachments

- **From the media** (`attachment`): pick an image, video or audio file of a
  media folder, a camera or another media source in the action editor. For
  other files, such as a PDF, use `attachment_file`.
- **A file on the host** (`attachment_file`): files in the media folder, for
  example `/media/snapshot.jpg` written by `camera.snapshot`, work right
  away. Files in `/config/www` work too, but anyone can open them without
  signing in, so do not keep snapshots there. For other folders, add them
  under `allowlist_external_dirs` in `configuration.yaml`; the error message
  says what to add. Folders with passwords or system files, such as
  `/config/.storage`, stay blocked.
- **A file from an address** (`attachment_url`): Home Assistant only loads
  addresses you allow under `allowlist_external_urls` in
  `configuration.yaml`; the error message says what to add.

Attachments can be up to 50 MB. Home Assistant uploads them into the Talk
folder of its account in Nextcloud and shares them only with the
conversation, never with a public link. They count against the storage of
that account. Deleting a file there also removes it from the message.

## Receiving messages

Each conversation does one of three things with new messages. You choose
when you add it, and can change it later with the gear button next to the
conversation on the integration page (**Change messages and Assist**).

| Choice | What happens |
|---|---|
| **Only send** (default) | Home Assistant does not read the conversation. |
| **Report messages and reactions** | New messages and reactions update an event entity and fire an event, see [Events](#events). |
| **Report them and let Assist answer** | The same, and Assist answers, see [Assist](#assist). |

Home Assistant keeps one request per conversation open, and Nextcloud
answers it as soon as something new arrives, or after 30 seconds with
nothing. Home Assistant does not report messages written before it started,
or while the integration reloads (for example after you change a
conversation). After a short outage, it reports what was written in between.
Conversations on another Nextcloud server only send.

Each of these open requests keeps one PHP process of Nextcloud busy. On a
small server with only a few PHP processes, let only the conversations
that need it report messages.

### Events

Each conversation that reports messages gets an event entity, for example
`event.family_message`, and each message or reaction fires the event
`nextcloud_talk_event`. Both have this data:

| Field | Description |
|---|---|
| `type` | `message`, `reaction` or `reaction_removed`. The event entity calls it `event_type`. |
| `message_id` | ID of the message. For a reaction, the message that got it. It matches the `message_id` in the response of *Send message*. |
| `message` | Text of the message, with mentions as `@name`. For a file without text, the file name. |
| `from_home_assistant` | For a reaction: `true` if it is on a message that Home Assistant sent, for example an alert. Always `false` for `message`, because Home Assistant does not report its own messages. |
| `reply_to`, `reply_to_message` | ID and text of the message that a new message replies to. Empty for reactions. |
| `file_type` | Kind of file in a new message: `image`, `video`, `voice`, `audio` or `file`. Empty without a file and for reactions. |
| `file_name` | Name of the file. |
| `media_content_id`, `media_content_type` | Only for `image`: what an action needs to use the picture as an attachment, see [Pictures](#pictures). |
| `reaction` | The emoji. Empty for a removed reaction if Home Assistant had not seen the message since it started. |
| `user_id`, `user_name` | Nextcloud user ID and name of the person who wrote or reacted. |
| `timestamp` | When the message or reaction was sent, in UTC. |

The event `nextcloud_talk_event` also has `entity_id`, the notify entity of
the conversation, and `device_id`. Nothing from the Home Assistant account
itself or from bots is reported, and neither are Talk's other system
messages, such as someone joining the conversation. If you set the
conversation back to **Only send**, Home Assistant removes its event entity.

Home Assistant stores the texts and file names: its database keeps the
events as long as the history, a file in `.storage` keeps the newest message
of each conversation, and traces of automations hold what started them. To
keep the events out of the database, exclude them:

```yaml
recorder:
  exclude:
    event_types:
      - nextcloud_talk_event
```

Anyone who can write or react in the conversation, including guests in a
public conversation, can start an automation on these events. For anything
that controls your home, add a condition on `user_id`.

### Assist

With **Report them and let Assist answer**, Assist replies in the
conversation:

- In a one-to-one chat, it answers each message of the other person.
- In a group chat, it answers only messages that @-mention the Home
  Assistant account. Pick the account from the list that Talk shows after
  you type @, so that Talk turns it into a mention. A mention of everyone
  does not count.
- It does not answer guests, or messages more than 2 minutes old, for
  example after an outage.
- If someone replies to a message, an AI agent also gets the quoted text,
  for example the text of a camera alert.
- It can answer questions about [pictures](#pictures). In a one-to-one chat,
  it also replies to a voice message or another file without text, to say
  that it cannot understand or open it.
- It answers each question as a reply, one after the other. A question that
  waited for more than 2 minutes, or a sixth one while 5 are waiting, is not
  carried out, and Assist says so. A question you delete while it waits is
  dropped.
- If Assist fails, for example because the AI is switched off, it says that
  it cannot answer. The reason is in the Home Assistant logs. If an answer
  takes more than 5 minutes, Assist gives up and says so; check then whether
  anything happened.
- Several files, or questions over the limit, get the same short sentence at
  most once a minute.
- It remembers what each person said, so follow-up questions work. After 5
  minutes without a message, it starts a new conversation.

What you can write, for example:

| You write | What happens |
|---|---|
| Turn off the lights in the kitchen. | Assist turns them off and answers, for example "Turned off the lights". |
| Turn on the lights. | If the device of the conversation has an area (see below), the lights in that area go on. |
| @Home Assistant What is the temperature in the living room? | In a group chat, with a mention of the account (here called "Home Assistant"), Assist answers with the temperature. |
| "Is that a delivery?" as a reply to the alert "A person is standing next to the car." | If the assistant uses an AI agent, it answers from the text of the alert. |
| A photo of a letter with the text "When is the appointment?" | With an AI for [pictures](#pictures), Assist answers from what that AI reads in the photo. |

After this choice, Home Assistant asks for these settings:

- **Assistant:** one of the assistants under **Settings → Voice
  assistants**. Left empty, the preferred one answers. Home Assistant uses
  its conversation agent, its language and its setting **Prefer handling
  commands locally**. In replies and for pictures, only commands are handled
  locally: Home Assistant's own agent does not see the quoted message or the
  picture, so questions go to the AI.
- **Who writes here?** Only in one-to-one chats: Assist answers as if this
  person's Home Assistant user asked. Leave it empty if the person has no
  user.
- **Look at pictures with:** the AI that looks at pictures for Assist, see
  [Pictures](#pictures). The field appears once Home Assistant has an AI Task
  that takes attachments. Left empty, Assist sees no pictures, and says so
  when someone sends only a photo.

Each conversation is a device. Give that device an area, and Assist takes
the area into account: "turn on the lights" then means the lights there.
Assist is part of the default setup of Home Assistant; without it, the
third choice does not appear.

> [!WARNING]
> Everyone who can write in the conversation can control your home through
> Assist, as far as the entities exposed to Assist allow (**Settings → Voice
> assistants → Expose**). Turn Assist on only in conversations with people
> you trust. Public conversations, which anyone with the link can join,
> never get Assist; if someone opens a group for guests, Assist stops there.
> Text in a picture can also try to give the AI orders.

### Pictures

**You need** an AI under **AI Task** in Home Assistant whose model understands
pictures. Home Assistant cannot tell whether it does: with Ollama, for
example, you can also choose a model that sees nothing, and it may then make
something up. To check, send a photo that leaves no doubt, such as one of a
cup on a table, and see whether the answer fits.

**In Assist:** select the gear button next to the conversation (**Change
messages and Assist**), keep **Report them and let Assist answer**, and choose
the AI under **Look at pictures with** in the next step. Then:

| You send | What happens |
|---|---|
| A photo with a question as its text | Assist answers the question. |
| A reply to a message with a picture, for example a camera alert | Assist looks at that picture and answers. |
| A photo without text | Assist says what it shows. |

In a group chat, all of this needs an @-mention of the Home Assistant account,
which can also be the only text.

What to expect:

- The AI works twice: it describes the picture, then your assistant answers
  from the description. With a local model on a home server, this took about
  15 seconds in our test. Several photos are answered one after the other.
- If your assistant uses Home Assistant's own agent instead of an AI, you get
  the description itself as the answer. A text that agent understands as a
  command is carried out without a look at the picture.
- Your assistant knows only the description. To ask about another detail,
  reply to the photo, and the AI looks at it again.
- Small models can be wrong. Do not rely on them for anything important.
- With an AI in the cloud, the pictures leave your home.

**In automations:** use `media_content_id` and `media_content_type` from the
[event](#events) as the attachment of an action, for example of
`ai_task.generate_data` or `nextcloud_talk.send_message`. The examples under
[Receiving](#receiving) include one.

Home Assistant downloads a picture only when something needs it, with the
account you signed in. It does not save it, but AI Task keeps a copy for a
few minutes. The last 100 pictures of each account since the last start of
Home Assistant are available, up to 20 MB each, in the formats JPEG, PNG, GIF
and WebP. A picture is gone when its message is deleted, or when you remove
the conversation or set it to **Only send**.

The media browser shows an empty **Nextcloud Talk** folder, because chats are
private. But the ID of the newest picture is an attribute of the event entity,
and every user of your Home Assistant who can run actions could use it to have
the picture described or sent on.

## Examples

Replace the entity IDs with yours. They follow the name of the conversation,
for example `notify.family` for a group chat called "Family".

### Sending

Send a camera snapshot when someone rings:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.doorbell
    to: "on"
actions:
  - action: camera.snapshot
    target:
      entity_id: camera.front_door
    data:
      filename: /media/doorbell.jpg
  - action: nextcloud_talk.send_message
    target:
      entity_id: notify.family
    data:
      title: Doorbell
      message: Someone is at the front door.
      attachment_file: /media/doorbell.jpg
```

Send a notice and mark it as done later:

```yaml
actions:
  - action: nextcloud_talk.send_message
    target:
      entity_id: notify.family
    data:
      message: The washing machine has finished.
    response_variable: sent
  - wait_for_trigger:
      - trigger: state
        entity_id: binary_sensor.washing_machine_door
        to: "on"
    timeout: "02:00:00"
    continue_on_timeout: false
  - action: nextcloud_talk.edit_message
    target:
      entity_id: notify.family
    data:
      message_id: "{{ sent['notify.family'].message_id }}"
      message: The washing machine has finished. The laundry is out.
```

A layout that reads well on phones, with an emoji per line:

```yaml
message: |-
  👤 **Person at the garage**
  *A person in a dark jacket is standing next to the car.*
  🎞️ [Open the history](homeassistant://navigate/history)
```

On the iPhone, the Talk app opens the `homeassistant://` link in the Home
Assistant app. Talk in the browser and the Talk desktop app show it as plain
text.

### Receiving

These examples need a conversation that reports messages, see
[Receiving messages](#receiving-messages).

Answer "status" with a short overview, without Assist. In a one-to-one chat
with Assist, Assist would answer "status" as well, so use a conversation
that only reports messages. In a group chat, Assist answers only when
someone mentions the account.

```yaml
triggers:
  - trigger: event
    event_type: nextcloud_talk_event
    event_data:
      type: message
      entity_id: notify.family
conditions:
  - condition: template
    value_template: "{{ trigger.event.data.message | trim | lower == 'status' }}"
actions:
  - action: nextcloud_talk.send_message
    target:
      entity_id: notify.family
    data:
      reply_to: "{{ trigger.event.data.message_id }}"
      message: |-
        🌡️ Inside: {{ states('sensor.living_room_temperature') }} °C
        🚗 Garage door: {{ states('cover.garage_door') }}
```

Let someone take over a task with 👍. When someone reacts with 👍 to the
message of the washing machine example above, Home Assistant adds their
name to it. The trigger compares the current text of the message, so it
works only until the message is edited: after the first 👍, or once the
door opens and the first example changes the text.

```yaml
triggers:
  - trigger: event
    event_type: nextcloud_talk_event
    event_data:
      type: reaction
      reaction: "👍"
      from_home_assistant: true
      entity_id: notify.family
      message: The washing machine has finished.
actions:
  - action: nextcloud_talk.edit_message
    target:
      entity_id: notify.family
    data:
      message_id: "{{ trigger.event.data.message_id }}"
      message: >-
        The washing machine has finished.
        {{ trigger.event.data.user_name }} is taking care of it.
```

Describe each photo someone sends, with an [AI that understands
pictures](#pictures). Use a conversation that only reports messages: where
Assist answers too, a photo would get two answers. `mode: queued` matters,
because several photos arrive as separate messages. The action uses the
preferred AI Task of Home Assistant. If you have none, or it cannot look at
pictures, add `entity_id` with one that can under `data`.

```yaml
mode: queued
triggers:
  - trigger: event
    event_type: nextcloud_talk_event
    event_data:
      type: message
      file_type: image
      entity_id: notify.family
actions:
  - action: ai_task.generate_data
    data:
      task_name: Picture from Talk
      instructions: Describe this picture in two short sentences.
      attachments:
        media_content_id: "{{ trigger.event.data.media_content_id }}"
        media_content_type: "{{ trigger.event.data.media_content_type }}"
    response_variable: result
  - action: nextcloud_talk.send_message
    target:
      entity_id: notify.family
    data:
      reply_to: "{{ trigger.event.data.message_id }}"
      message: "{{ result.data }}"
```

Pause camera alerts for an hour when someone reacts to one of them with 🔕.
Removing the 🔕 ends the pause early. Give the alerts the title *Camera
alert*: the automation looks for it, so a 🔕 on another message does
nothing. Send them with `reaction: "🔕"` as well, then the emoji is already
under each alert and one tap is enough. The pause is a timer helper, for
example *Camera alerts paused* (**Settings → Devices & services → Helpers →
Create helper → Timer**). Another 🔕 starts the hour again, and after a
restart of Home Assistant the alerts come back.

```yaml
triggers:
  - trigger: event
    id: pause
    event_type: nextcloud_talk_event
    event_data:
      type: reaction
      reaction: "🔕"
      from_home_assistant: true
      entity_id: notify.family
  - trigger: event
    id: resume
    event_type: nextcloud_talk_event
    event_data:
      type: reaction_removed
      reaction: "🔕"
      from_home_assistant: true
      entity_id: notify.family
conditions:
  - condition: template
    value_template: "{{ 'Camera alert' in trigger.event.data.message }}"
actions:
  - if:
      - condition: trigger
        id: pause
    then:
      - action: timer.start
        target:
          entity_id: timer.camera_alerts_paused
        data:
          duration: "01:00:00"
    else:
      - action: timer.cancel
        target:
          entity_id: timer.camera_alerts_paused
```

In the automation that sends the camera alerts, add this condition:

```yaml
conditions:
  - condition: state
    entity_id: timer.camera_alerts_paused
    state: idle
```

## When Nextcloud cannot be reached

The integration starts even when Nextcloud is down, so your automations and
entities stay in place. While Nextcloud cannot be reached, sending fails
with an error and nothing is sent; the action does not queue the message.
Home Assistant checks the connection every minute. If Nextcloud stays
unreachable, a repair under **Settings → Repairs** says so, and it goes away
by itself once Nextcloud answers again. A drop of less than a minute does
not create one.

If a conversation is deleted in Talk, or the Home Assistant account is
removed from it, a repair offers to remove the conversation from Home
Assistant. If you still need it, add the account to the conversation in
Talk again instead; the repair then goes away.

## Troubleshooting

- **No push notification for messages from Home Assistant:** Home Assistant
  sends from the same account you use on your phone, or the conversation is
  set to notify only about @-mentions. Use a separate account (see
  [Requirements](#requirements)) and select **Conversation settings →
  Notifications → All messages** in the conversation.
- **A conversation is missing in the list:** the Home Assistant account is
  not in it, may not write in it, or it was added already. Add the account
  to the conversation in Talk first.
- **"Nextcloud no longer accepts the app password":** the app password was
  revoked or the account was disabled. Sign in again when **Settings →
  Devices & services** asks for it.
- **"Nextcloud blocks sign-ins from Home Assistant for a while":** Nextcloud
  saw too many failed sign-ins from the address of Home Assistant. Wait 30
  minutes. If it comes back, look for a device or app in the same network
  that signs in with an old password.
- **The browser tab shows an error, or no tab opens:** close the dialog,
  start again and use **Browser sign-in not working?** with an app password.
- **"Home Assistant may not read files from …" or "only loads files from
  addresses you allow":** add the folder or address to `configuration.yaml`
  as the message says and restart Home Assistant, or put the file in the
  media folder.
- **"This Nextcloud accepts only 20 files in 10 minutes":** with Talk before
  version 24, Nextcloud limits how many files one account can share. Wait a
  few minutes.
- **No events, or Assist does not answer:** check with the gear button next
  to the conversation that it reports messages, and in a group chat
  @-mention the Home Assistant account. Assist skips messages more than
  2 minutes old, so the clocks of Home Assistant and Nextcloud must be
  right. The diagnostics show for each conversation whether receiving works
  and the last error.
- **Assist describes a picture wrongly or invents something:** the model of
  the AI Task may not understand pictures, see [Pictures](#pictures).
- **"I could not look at this picture", or the assistant says it cannot see
  it:** the Home Assistant logs say why. The AI may be switched off or take
  longer than 2 minutes, or the picture is larger than 20 MB or in a format
  AI models cannot read, such as HEIC.
- **The integration does not load, or another Nextcloud Talk integration
  stops working:** another custom integration uses the same domain
  `nextcloud_talk`, and Home Assistant can load only one of them. Remove the
  other one.
- **Diagnostics:** the integration entry offers **Download diagnostics**.
  The file has the versions of Nextcloud and Talk, the Talk features the
  integration uses, the connection state and, for each conversation, its
  kind and permissions, what it does with messages and whether receiving
  works. It leaves out the address, the login name, the user ID, the app
  password, the conversation tokens, the names of conversations and the
  assistant, person and AI for pictures chosen for Assist.
- **Debug logging:** enable it on the integration entry, or add
  `custom_components.nextcloud_talk: debug` under `logger:` → `logs:` in
  `configuration.yaml`. The log shows each request with its HTTP status and
  duration, and why a message failed. It never contains the app password.
  Some lines name the entry, whose title holds the Nextcloud address, and
  attachment errors name the file path or address: remove those before you
  share the log.

## Known limitations

- Conversations on another Nextcloud server (federated conversations) get
  text but no files, and Home Assistant gets no messages from them.
- If two Home Assistant instances use the same account and conversation,
  both report each message and Assist answers twice.
- Talk does not say which emoji was removed. Home Assistant works it out
  from the reactions it saw before, so after a restart `reaction` can be
  empty for `reaction_removed`.
- Talk does not answer the open request for a new reaction, so a reaction
  can reach Home Assistant up to 30 seconds late. Messages arrive at once.
- Talk allows edits only up to 24 hours after sending.
- Edited messages are not reported, and Assist answers the text as it was
  first sent.
- Assist does not understand voice messages, and an AI cannot look into PDFs
  or videos from a conversation.
- The Talk app on the iPhone shows a preview box for the first `http` or
  `https` link of a message, and it cannot be turned off. Links with another
  scheme, such as `homeassistant://`, get no preview.
- Talk in the browser and the Talk desktop app show links with a scheme
  other than `http` or `https`, such as `homeassistant://`, as plain text.
  The Talk app on the iPhone opens them.
- Talk on the iPhone does not show headings (`#`) in bold, and bold and
  italic together do not work.

## Removal

1. **Settings → Devices & services → Nextcloud Talk HA** → three-dot menu of
   the entry → **Delete**.
2. In Nextcloud, sign in with the account for Home Assistant and delete its
   app password under **Settings → Security → Devices & sessions**. Home
   Assistant deletes it itself only if you entered the normal password of
   the account during setup. An app password from the browser sign-in may
   also be in use elsewhere, so it stays.
3. Optional: **Settings → Marketplace** → **Nextcloud Talk HA** → three-dot
   menu → **Uninstall**, then restart Home Assistant. After a manual
   installation, delete the folder `custom_components/nextcloud_talk`
   instead.
4. Optional: delete the Nextcloud account for Home Assistant. Files it sent
   are in its Talk folder.

## License

[MIT](LICENSE)

The logo of this integration is an original drawing.
