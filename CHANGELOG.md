# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions follow
[SemVer](https://semver.org/) with release candidates such as `v0.1.0-rc.1`.

## [Unreleased]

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
- **Repairs** for a Nextcloud that cannot be reached for a while, and for a
  conversation that no longer exists in Talk.
- Diagnostics, and English and German translations.
