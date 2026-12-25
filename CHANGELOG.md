# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[SemVer](https://semver.org/) with release candidates such as `v0.1.0-rc.1`.

## [Unreleased]

## [v0.2.0-rc.2] - 2026-12-25

### Fixed

- With **Prefer handling commands locally**, a question in a reply or about a
  picture now goes to the AI. Before, Home Assistant's own agent could answer
  it without knowing the quoted message or the picture, for example "None" to
  "Who is that?" below a camera alert.

## [v0.2.0-rc.1] - 2026-12-25

### Added

- **Assist answers questions about pictures.** Choose an AI under **Look at
  pictures with** in the settings of the conversation. Then send a photo with
  a question, or reply to a camera alert with one. The AI has to understand
  pictures; the README says how to check. Without a choice, Assist sees no
  pictures, as before.
- **Automations can use pictures from the chat.** `nextcloud_talk_event` tells
  whether a message has a picture, a video, a voice message or another file.
  For a picture it also has an ID that other actions take as an attachment,
  for example to describe it with AI Task.
- An AI agent now knows when there is a picture or file it cannot see, and
  when someone replies to a message from Home Assistant.

### Changed

- **Assist says so when it cannot answer.** Until now, it stayed silent. The
  reason is in the logs. In one-to-one chats, photos, voice messages and
  other files without text also get a reply.
- **Questions that waited for more than 2 minutes are no longer carried out.**
  Assist says so in the chat. A question deleted while it waits is dropped.

### Fixed

- Receiving goes on within a minute when Nextcloud is back. Before, it could
  take up to 5 minutes.
- No messages are lost when a proxy answers for Nextcloud with "not found",
  for example during a restart, or when Nextcloud fails right after Home
  Assistant started.
- Assist stops as soon as someone opens a group for guests. Before, it could
  go on until the integration was loaded again.
- When Talk could not find the file of a message, its sentence about that
  ("shared a file which is no longer available") ended up in the event and
  with Assist. Now the message is read again, and the sentence is left out.
- Home Assistant no longer asks the entities for their state every 30 seconds.

## [v0.1.0] - 2026-12-21

### Added

- **Send messages to Nextcloud Talk.** First version of the integration. Each
  Talk conversation you add becomes a notify entity, so every person or group
  chat gets only its own messages. The actions send text with Markdown, a
  title, a picture or another file with a caption, silent messages and
  replies.
- **Sign in through the browser.** Setup opens the Nextcloud sign-in, gets an
  app password for Home Assistant and then opens the dialog to add the first
  conversation. Entering an app password by hand works too. When you remove
  the entry, Home Assistant deletes the app password only if it made it from
  the normal password of the account; delete any other one yourself in
  Nextcloud under **Settings → Security → Devices & sessions**.
- **Edit, delete and react.** *Send message* returns the message ID, and
  further actions edit or delete that message or add and remove reactions.
- **Receive messages and reactions.** When you add a conversation, or later
  with the gear button next to it, choose what Home Assistant does with its
  new messages: only send, report them, or report them and let Assist
  answer. Reported messages and reactions update an event entity of the
  conversation and fire the event `nextcloud_talk_event`.
- **Assist answers in Talk.** It replies to each message in a one-to-one
  chat, and in a group chat to messages that @-mention the Home Assistant
  account. Public conversations never get Assist. You choose the assistant
  and, in a one-to-one chat, the person who writes there. In a reply, an AI
  agent also gets the quoted message.
- **Repairs** for a Nextcloud that cannot be reached for a while, and for a
  conversation that no longer exists in Talk.
- Diagnostics, and English and German translations.
