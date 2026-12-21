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
only the messages meant for them. It sends from a normal Nextcloud account
that you set up for Home Assistant, so Nextcloud needs no bot or extra app.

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
- **Repairs** when Nextcloud cannot be reached for a while or a conversation
  no longer exists.
- English and German.

Receiving messages and chatting with Assist are planned.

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

> [!TIP]
> In group chats, Talk often notifies only about @-mentions. For a push
> notification on every message, each person opens the conversation in Talk
> and selects **Conversation settings → Notifications → All messages**.

### Change or sign in again

- **Reconfigure** on the entry changes the address or the certificate check.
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

## Examples

Replace the entity IDs with yours. They follow the name of the conversation,
for example `notify.family` for a group chat called "Family".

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
- **Diagnostics:** the integration entry offers **Download diagnostics**.
  The file has the versions of Nextcloud and Talk, the Talk features the
  integration uses, the connection state and the kind and permissions of each
  conversation. It leaves out the address, the login name, the user ID, the
  app password, the conversation tokens and the names of conversations.
- **Debug logging:** enable it on the integration entry, or add
  `custom_components.nextcloud_talk: debug` under `logger:` → `logs:` in
  `configuration.yaml`. The log shows each request with its HTTP status and
  duration, and why a message failed. It never contains the app password.
  Some lines name the entry, whose title holds the Nextcloud address, and
  attachment errors name the file path or address: remove those before you
  share the log.

## Known limitations

- Files cannot be sent to conversations on another Nextcloud server
  (federated conversations). Text works.
- Talk allows edits only up to 24 hours after sending.
- The Talk app on the iPhone shows a preview box for the first `http` or
  `https` link of a message, and it cannot be turned off. Links with another
  scheme, such as `homeassistant://`, get no preview.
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
