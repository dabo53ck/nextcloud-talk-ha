"""Pictures from conversations as a media source, for AI tasks.

Only gives out single pictures by the ID from ``nextcloud_talk_event``.
There is no list and no web address of them: the media browser is open to
every user of Home Assistant, and chats are private.
"""

from __future__ import annotations

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_source import (
    BrowseMediaSource,
    MediaImage,
    MediaSource,
    MediaSourceItem,
    PlayMedia,
    Unresolvable,
)
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .pictures import async_load_picture


async def async_get_media_source(hass: HomeAssistant) -> NextcloudTalkMediaSource:
    """Set up the media source."""
    return NextcloudTalkMediaSource(hass)


class NextcloudTalkMediaSource(MediaSource):
    """Gives AI tasks and actions the pictures of messages."""

    name: str = "Nextcloud Talk"

    def __init__(self, hass: HomeAssistant) -> None:
        """Set up the media source."""
        super().__init__(DOMAIN)
        self._hass = hass

    async def async_get_media_image(self, item: MediaSourceItem) -> MediaImage:
        """Download the picture of one message."""
        content, mime_type = await async_load_picture(self._hass, item.identifier)
        return MediaImage(content, mime_type)

    async def async_resolve_media(self, item: MediaSourceItem) -> PlayMedia:
        """Pictures have no address of their own, so nothing can play them."""
        raise Unresolvable(
            translation_domain=DOMAIN, translation_key="picture_no_address"
        )

    async def async_browse_media(self, item: MediaSourceItem) -> BrowseMediaSource:
        """An empty folder: pictures of private chats are not listed."""
        return BrowseMediaSource(
            domain=DOMAIN,
            identifier=None,
            media_class=MediaClass.DIRECTORY,
            media_content_type=MediaType.IMAGE,
            title=self.name,
            can_play=False,
            can_expand=True,
            children=[],
        )
