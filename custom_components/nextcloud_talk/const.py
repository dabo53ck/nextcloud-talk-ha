"""Constants for the Nextcloud Talk integration.

Kept free of Home Assistant imports: the API client in ``api.py`` reads its
defaults from here and must stay usable without Home Assistant.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "nextcloud_talk"

# Same value as "version" in manifest.json; Nextcloud sees it in the
# User-Agent of every request.
VERSION: Final = "0.2.0"

# Own User-Agent for every request. It must never look like one of the Talk
# apps ("Mozilla/5.0 (Android) Nextcloud-Talk v..."): Talk checks the
# version of those clients and may answer 426 Upgrade Required.
USER_AGENT: Final = f"Nextcloud Talk HA/{VERSION} (Home Assistant)"

# Sent as User-Agent when a browser sign-in (Login Flow v2) starts. Nextcloud
# names the new app password after it in **Settings → Security**, so it has
# to tell people which app the password belongs to.
LOGIN_FLOW_DEVICE_NAME: Final = "Home Assistant (Nextcloud Talk HA)"

# Nextcloud deletes a browser sign-in that nobody confirmed after 20 minutes.
LOGIN_FLOW_TIMEOUT: Final = 20 * 60

# Seconds for one API request, and for uploading a file over WebDAV.
REQUEST_TIMEOUT: Final = 30
UPLOAD_TIMEOUT: Final = 120

# Seconds Talk keeps a request for new messages open when nothing comes in.
# Talk caps the wait at 30 seconds (its docs say 60, its code says 30).
POLL_TIMEOUT: Final = 30
# Extra seconds on top of POLL_TIMEOUT before the request counts as lost.
POLL_GRACE: Final = 15

# Longest chat message Talk accepts when the server does not say
# (capability config.chat.max-length, fixed at 32000 since Nextcloud 16).
DEFAULT_MAX_LENGTH: Final = 32000

# Talk stores a file message as JSON and counts the JSON text: "ä" takes 6
# characters there, an emoji 12, plus the file id and MIME type. Captions
# therefore get a smaller limit than text messages; the reserve covers the
# JSON around the caption.
CAPTION_RESERVE: Final = 1000

# Talk features this integration needs (both since Talk 19).
REQUIRED_TALK_FEATURES: Final = frozenset({"edit-messages", "media-caption"})

# Folder Talk uses for shared files when the server does not name one.
DEFAULT_ATTACHMENT_FOLDER: Final = "/Talk"

# Keys of the config entry data that Home Assistant has no constant for
# (url, verify_ssl and username use CONF_URL, CONF_VERIFY_SSL, CONF_USERNAME).
CONF_APP_PASSWORD: Final = "app_password"
CONF_APP_PASSWORD_CREATED: Final = "app_password_created"
CONF_USER_ID: Final = "user_id"

# Subentry type for one conversation (one notify entity each).
SUBENTRY_TYPE_CONVERSATION: Final = "conversation"

# Subentry data key: the conversation is on another Nextcloud server
# (federated) and takes no files. Older subentries do not have the key.
CONF_FEDERATED: Final = "federated"

# Subentry data keys for incoming messages. Subentries from before do not
# have them and stay "send only", so reading uses .get() with that default.
CONF_MESSAGES: Final = "messages"
MESSAGES_SEND_ONLY: Final = "send_only"
MESSAGES_EVENTS: Final = "events"
MESSAGES_ASSIST: Final = "assist"
MESSAGES_MODES: Final = (MESSAGES_SEND_ONLY, MESSAGES_EVENTS, MESSAGES_ASSIST)
# ID of the Assist pipeline that answers; missing means the preferred one,
# so a change of the preferred assistant applies without reconfiguring.
CONF_ASSISTANT: Final = "assistant"
# Person entity of whoever writes in a one-to-one chat (optional). Assist
# then acts as that person's user, which the logbook shows.
CONF_PERSON: Final = "person"

# AI Task entity that looks at pictures for Assist (optional). Missing means
# that Assist sees no pictures.
CONF_PICTURE_AI: Final = "picture_ai"

# Assist only answers messages at most this many seconds old, so that a
# backlog after an outage does not switch lights hours later. It counts when
# a message arrives and again when its turn comes.
ASSIST_MAX_AGE: Final = 120

# Seconds an AI may take to look at one picture, within the time Assist has
# for the whole answer.
PICTURE_TIMEOUT: Final = 120

# Event on the bus for every incoming message and reaction, and the event
# types of the event entity of a conversation.
EVENT_NEXTCLOUD_TALK: Final = f"{DOMAIN}_event"
EVENT_TYPE_MESSAGE: Final = "message"
EVENT_TYPE_REACTION: Final = "reaction"
EVENT_TYPE_REACTION_REMOVED: Final = "reaction_removed"
EVENT_TYPES: Final = (
    EVENT_TYPE_MESSAGE,
    EVENT_TYPE_REACTION,
    EVENT_TYPE_REACTION_REMOVED,
)

# Seconds between two checks while Nextcloud cannot be reached. Each check
# is one signed-in request; the checks stop once Nextcloud answers.
CONNECTION_CHECK_INTERVAL: Final = 60

# Seconds between two questions to Nextcloud while the browser sign-in
# waits for approval. The poll endpoint has no brute-force protection; the
# step also asks right away whenever the person comes back to the dialog.
LOGIN_POLL_INTERVAL: Final = 3

# Collapsed section of the sign-in forms for typing in an app password.
SECTION_MANUAL: Final = "manual"

# Shown as manufacturer of the account device and of every conversation.
MANUFACTURER: Final = "Nextcloud"

# Largest attachment Home Assistant loads into memory to send it. Nextcloud,
# or a proxy in front of it, may accept less (then file_too_large).
MAX_ATTACHMENT_SIZE: Final = 50 * 1024 * 1024

# Largest picture from a conversation Home Assistant loads for an AI, and
# the number of newest pictures per account that can be loaded.
MAX_PICTURE_SIZE: Final = 20 * 1024 * 1024
PICTURE_MEMORY: Final = 100

# Seconds for downloading an attachment from an address, or a picture from
# a conversation.
DOWNLOAD_TIMEOUT: Final = 60

# Actions (services.yaml) and the fields they share. ATTR_MESSAGE and
# ATTR_TITLE come from the notify integration.
SERVICE_SEND_MESSAGE: Final = "send_message"
SERVICE_EDIT_MESSAGE: Final = "edit_message"
SERVICE_DELETE_MESSAGE: Final = "delete_message"
SERVICE_ADD_REACTION: Final = "add_reaction"
SERVICE_REMOVE_REACTION: Final = "remove_reaction"
ATTR_ATTACHMENT: Final = "attachment"
ATTR_ATTACHMENT_URL: Final = "attachment_url"
ATTR_ATTACHMENT_FILE: Final = "attachment_file"
ATTR_SILENT: Final = "silent"
ATTR_REPLY_TO: Final = "reply_to"
ATTR_REACTION: Final = "reaction"
ATTR_MESSAGE_ID: Final = "message_id"
