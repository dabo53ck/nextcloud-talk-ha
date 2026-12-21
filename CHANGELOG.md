# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[SemVer](https://semver.org/) with release candidates such as `v0.1.0-rc.1`.

## [Unreleased]

## [v0.1.0-rc.4] - 2026-12-21

### Fixed

- **An AI agent sees the quoted message of a reply.** It now gets the quote
  in front of the question. Before, the quote went in as an extra
  instruction, which small models tend to miss and which stayed for every
  later message of the conversation.

## [v0.1.0-rc.3] - 2026-12-21

### Added

- **Receive messages and reactions.** When you add a conversation, or later
  with the gear button next to it, choose what Home Assistant does with its
  new messages: only send, report them, or report them and let Assist
  answer. Reported messages and reactions update an event entity of the
  conversation and fire the event `nextcloud_talk_event`. Conversations you
  added before only send, as until now.
- **Assist answers in Talk.** It replies to each message in a one-to-one
  chat, and in a group chat to messages that @-mention the Home Assistant
  account. Public conversations never get Assist. You choose the assistant
  and, in a one-to-one chat, the person who writes there.
- Diagnostics show what each conversation does with messages and whether
  receiving works.

## [v0.1.0-rc.2] - 2026-12-21

### Changed

- **The first conversation is added right after the setup.** After **Use
  this account**, the dialog to add a conversation opens by itself.
- **Home Assistant no longer deletes app passwords from the browser
  sign-in.** The alternative sign-in with an app password in the browser
  hands back a password that already exists and may be in use elsewhere,
  and Home Assistant cannot tell it from a new one. If you cancel the setup
  after signing in or remove the entry, delete the app password in
  Nextcloud under **Settings → Security → Devices & sessions**. Entries from
  v0.1.0-rc.1 keep their password too. An app password Home Assistant made
  from the normal password of the account is still deleted.

### Fixed

- An unknown message ID in *Edit message*, *Delete message* or *Add
  reaction* gets a text about the message. Before, the text suggested
  removing the conversation.
- When a file in a blocked folder is a link, the error names the blocked
  folder (for example `/etc` for `/etc/os-release`) and no longer the folder
  the link leads to.
- The one-to-one chat option says that the person sees the chat in Talk once
  the first message arrives.

## [v0.1.0-rc.1] - 2026-12-21

### Added

- **Send messages to Nextcloud Talk.** First version of the integration. Each
  Talk conversation you add becomes a notify entity, so every person or group
  chat gets only its own messages. The actions send text with Markdown, a
  title, a picture or another file with a caption, silent messages and
  replies.
- **Sign in through the browser.** Setup opens the Nextcloud sign-in and gets
  an app password for Home Assistant. Entering an app password by hand works
  too.
- **Edit, delete and react.** *Send message* returns the message ID, and
  further actions edit or delete that message or add and remove reactions.
- **Repairs** for a Nextcloud that cannot be reached for a while, and for a
  conversation that no longer exists in Talk.
- Diagnostics, and English and German translations.
