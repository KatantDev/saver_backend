import asyncio
import logging
import secrets
from typing import Any, ClassVar, List, Tuple, Union

from vkbottle import API, VKAPIError
from vkbottle.http import AiohttpClient
from vkbottle_types.objects import (
    PhotosPhoto,
    VideoVideo,
    WallWallpostAttachment,
    WallWallpostAttachmentType,
    WallWallpostFull,
)
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import ContentTypeEnum, ProxyType, SourceEnum
from saver_backend.services.downloaders.schema import AudioDTO, PhotoDTO, VideoDTO
from saver_backend.services.downloaders.vk_common import (
    is_gone_refusal,
    is_login_refusal,
    is_russia_only_refusal,
)
from saver_backend.services.downloaders.ydl_source import YtDlpController
from saver_backend.settings import settings


class VKAPIController(YtDlpController):
    """
    Unified controller for VK Wall posts, Photos and tracks via VK API (using vkbottle).

    Handles:
    - vk.com/wall-XXXX_YYYY (Posts with mixed content)
    - vk.com/photo-XXXX_YYYY (Direct photos)
    - vk.com/audioXXXX_YYYY[_KEY] (A music track, sent as an mp3)
    """

    SOURCE: ClassVar[SourceEnum] = SourceEnum.VK_API_YDL
    COOKIES: ClassVar[bool] = False
    PROXY_TYPE: ClassVar[ProxyType] = ProxyType.RU
    # What a post can carry that the bot sends
    MEDIA_TYPES: ClassVar[frozenset[WallWallpostAttachmentType]] = frozenset(
        {
            WallWallpostAttachmentType.PHOTO,
            WallWallpostAttachmentType.VIDEO,
            WallWallpostAttachmentType.AUDIO,
        },
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Videos of the post VK does not give: closed, deleted, login only
        self._closed_videos = 0
        self._left_russia = False

        if not settings.vk_service_token:
            logging.error("VK_SERVICE_TOKEN is not set in .env")
        vk_service_token = secrets.choice(settings.vk_service_token)

        self._api = API(
            token=vk_service_token,
            http_client=AiohttpClient(),
        )

        vk_params = {
            "downloader": "aria2c",
            "downloader_args": ["-x", "16", "-s", "16", "-k", "1M"],
            "quiet": True,
            "noprogress": True,
        }
        self._yt_dlp.params.update(vk_params)

    async def close(self) -> None:
        """Close the VK API client and the superclass resources."""
        if self._api:
            await self._api.http_client.close()
        await super().close()

    async def _get_post_from_api(self, post_id: str) -> WallWallpostFull | None:
        """
        Fetch post data using wall.getById via vkbottle.

        Returns a typed WallWallpostFull object.
        """
        try:
            response = await self._api.wall.get_by_id(posts=[post_id])
            if not response or not response.items:
                logging.warning("VK API returned no items for post %s", post_id)
                return None

            return response.items[0]
        except VKAPIError as e:
            logging.error(
                "VK API Error (wall.getById): code=%s, msg=%s",
                e.code,
                e.error_msg,
            )
            return None
        except Exception as e:
            logging.exception("Failed to fetch VK API (wall.getById): %s", e)
            return None

    async def _get_photos_from_api(self, photo_id: str) -> List[PhotosPhoto]:
        """Fetch photo data using photos.getById via vkbottle."""
        try:
            response = await self._api.photos.get_by_id(photos=[photo_id])
            if not response:
                return []

            return response
        except VKAPIError as e:
            logging.error(
                "VK API Error (photos.getById): code=%s, msg=%s",
                e.code,
                e.error_msg,
            )
            return []
        except Exception as e:
            logging.exception("Failed to fetch VK API (photos.getById): %s", e)
            return []

    async def _update_yt_dlp_format(self, video_url: str) -> None:
        """
        Pick the format of one video of the post.

        :param video_url: Link of the video.
        """
        # The format picked for the previous video of the post stays in yt-dlp,
        # and a video without it is refused before its formats are read (prod
        # 25.12: 16 videos of one post, «Requested format is not available»)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=self._yt_dlp.params["format"],
        )
        info_dict = await super().get_video_info(video_url)
        if not info_dict:
            return

        video_dto = VideoDTO.from_yt_dlp(info_dict)
        if not video_dto.unique_labels:
            raise ValueError("No format labels available")

        first_label = video_dto.unique_labels[0]
        formats_for_label = video_dto.unique_formats.get(first_label, [])

        if not formats_for_label:
            raise ValueError(f"No formats for label: {first_label}")

        self._selected_format_id = formats_for_label[0].format_id
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=self._selected_format_id,
        )
        return

    async def _process_video_attachment(
        self,
        video: VideoVideo,
    ) -> VideoDTO | None:
        """Process a single video attachment (Cache Check -> Download)."""
        if not video.owner_id or not video.id:
            return None

        source_id = f"{video.owner_id}_{video.id}"
        video_url = f"https://vk.ru/video{source_id}"
        if video.access_key:
            video_url += f"?list={video.access_key}"

        # 1. Check Cache
        cached_item = await self._cache_dao.get_by_filters(
            source=SourceEnum.VK_VIDEO_YDL,
            source_id=source_id,
            quality="best",
            content_type=ContentTypeEnum.VIDEO,
        )

        if cached_item and isinstance(cached_item.meta_data_dto, VideoDTO):
            logging.info("Cache hit for video %s. Using file_id.", source_id)
            cached_dto = cached_item.meta_data_dto.model_copy()
            cached_dto.direct_download_url = cached_item.file_id
            cached_dto.path = None
            return cached_dto

        # 2. Download Info via yt-dlp
        logging.info("Downloading video attachment info: %s", video_url)
        try:
            await self._update_yt_dlp_format(video_url)

            info_dict = await asyncio.to_thread(
                self._yt_dlp.extract_info,
                url=video_url,
                download=True,
            )

            file_id = info_dict.get("id")
            predicted_path = (
                self._download_directory
                / f"{file_id}.{self._download_token}.{info_dict.get('ext', 'mp4')}"
            )
            video_dto = VideoDTO.from_yt_dlp(
                info=info_dict,
                file_path=predicted_path,
                quality="best",
            )
            video_dto.source_id = source_id
            video_dto.thumbnail = self._get_thumbnail(file_id)
            return video_dto
        except DownloadError as e:
            return await self._video_refused(video, video_url, e)
        except Exception:
            logging.exception("Unexpected error downloading video %s", video_url)
            return None

    async def _video_refused(
        self,
        video: VideoVideo,
        video_url: str,
        error: DownloadError,
    ) -> VideoDTO | None:
        """
        Deal with a video of the post that yt-dlp could not read.

        :param video: The attachment.
        :param video_url: Its link.
        :param error: What yt-dlp said.
        :return: The video when a second try from outside Russia got it.
        """
        error_msg = str(error)
        if is_russia_only_refusal(error_msg) and self._proxy and not self._left_russia:
            # Hidden from Russia only: the server's own address is outside
            self._left_russia = True
            logging.info("VK hides %s from Russia, asking directly", video_url)
            self._switch_to_direct()
            return await self._process_video_attachment(video)
        if (
            is_login_refusal(error_msg)
            or is_gone_refusal(error_msg)
            or "Видео доступно только подписчикам" in error_msg
            or "Private video" in error_msg
        ):
            self._closed_videos += 1
            logging.warning("Video privacy error: %s", error_msg)
            return None
        logging.error("Failed to download video %s: %s", video_url, error)
        return None

    async def _parse_wall_attachments(
        self,
        attachments: List[WallWallpostAttachment],
    ) -> Tuple[List[Union[PhotoDTO, VideoDTO]], List[AudioDTO]]:
        """Parse post attachments using vkbottle types."""
        media_group: List[Union[PhotoDTO, VideoDTO]] = []
        audio_list: List[AudioDTO] = []
        if not attachments:
            return media_group, audio_list

        for att in attachments:
            if att.type == WallWallpostAttachmentType.PHOTO and att.photo:
                photo_dto = PhotoDTO.from_vk_api(
                    photo_data=att.photo.model_dump(),
                    resolution_url=self._resolution.url,
                )
                if photo_dto:
                    media_group.append(photo_dto)
            elif att.type == WallWallpostAttachmentType.VIDEO and att.video:
                video_dto = await self._process_video_attachment(att.video)
                if video_dto:
                    media_group.append(video_dto)
            elif att.type == WallWallpostAttachmentType.AUDIO and att.audio:
                audio_dto = AudioDTO.from_vk_api(
                    audio_data=att.audio.model_dump(),
                    resolution_url=self._resolution.url,
                )
                if audio_dto:
                    audio_list.append(audio_dto)

        return media_group, audio_list

    async def _send_wall_audio(self, audio_list: List[AudioDTO]) -> None:
        """Send audio files sequentially."""
        if not audio_list:
            return

        for i, audio in enumerate(audio_list):
            should_del = (i == len(audio_list) - 1) and (self._message_id is not None)
            msg_id_to_del = self._message_id if should_del else None

            await self._telegram_bot_controller.send_finish_downloading_audio(
                audio=audio,
                telegram_id=self._telegram_id,
                message_id=msg_id_to_del,
            )

    async def _handle_wall_post(self, code: str) -> None:
        """Handle downloading of a wall post."""
        # 1. Fetch Post Data (Typed Object)
        post = await self._get_post_from_api(code)
        if not post:
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_content_not_found_error(
                telegram_id=self._telegram_id,
            )
            return

        logging.info("Processing post ID: %s", post.id)

        # 2. Collect Attachments (including reposts)
        attachments: List[WallWallpostAttachment] = post.attachments or []

        if post.copy_history:
            for repost in post.copy_history:
                if repost.attachments:
                    attachments.extend(repost.attachments)

        # 3. Parse Attachments into DTOs
        media_group, audio_list = await self._parse_wall_attachments(attachments)
        if not media_group and not audio_list:
            await self._answer_nothing_to_send(attachments)
            return

        self._process_percent(86)

        # 4. Send Visual Content (Photos/Videos)
        if media_group:
            msg_id = self._message_id if not audio_list else None
            await self._telegram_bot_controller.send_finish_downloading_group(
                files=media_group,
                telegram_id=self._telegram_id,
                message_id=msg_id,
            )

        # 5. Send Audio
        await self._send_wall_audio(audio_list)

        # 6. Cleanup
        self.cleanup_files(media_group)

    async def _answer_nothing_to_send(
        self,
        attachments: List[WallWallpostAttachment],
    ) -> None:
        """
        Say why the post gave nothing, instead of a bare «Error».

        On prod on 22-25.11: posts with a closed or removed video (8) and
        posts with nothing but text, links or an article (3).

        :param attachments: Attachments of the post and of what it reposts.
        """
        if self._closed_videos:
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_content_not_found_error(
                telegram_id=self._telegram_id,
            )
            return
        if not any(att.type in self.MEDIA_TYPES for att in attachments):
            logging.info("VK post has no photo, video or audio")
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_post_without_media(
                telegram_id=self._telegram_id,
            )
            return
        await self._send_error_message()

    async def _handle_single_photo(self, code: str) -> None:
        """Handle downloading of a direct photo link."""
        photos = await self._get_photos_from_api(code)
        if not photos:
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_content_not_found_error(
                telegram_id=self._telegram_id,
            )
            return

        logging.info("Processing photo ID: %s", photos[0].id)

        photo_dto = PhotoDTO.from_vk_api(
            photo_data=photos[0].model_dump(),
            resolution_url=self._resolution.url,
        )
        if not photo_dto:
            await self._send_error_message()
            return

        self._process_percent(86)

        await self._telegram_bot_controller.send_finish_downloading_photo(
            photo=photo_dto,
            telegram_id=self._telegram_id,
            message_id=self._message_id,
        )

    async def _get_audio_from_api(self, code: str) -> dict[str, Any] | None:
        """
        A track by its id through audio.getById.

        The method is not in the public VK API schema, so vkbottle has no
        typed wrapper for it; the bot's token is a user token and VK answers.

        :param code: owner_track or owner_track_accesskey from the link.
        :return: The track as VK gives it, None when VK gives nothing.
        """
        try:
            response = await self._api.request("audio.getById", {"audios": code})
        except VKAPIError as e:
            logging.error(
                "VK API Error (audio.getById): code=%s, msg=%s",
                e.code,
                e.error_msg,
            )
            return None
        except Exception as e:
            logging.exception("Failed to fetch VK API (audio.getById): %s", e)
            return None
        items = response.get("response") or []
        return items[0] if items else None

    async def _handle_audio(self, code: str) -> None:
        """
        Send a music track from a direct link.

        28 refusals from 21 users on prod on 21-30.11: the bot took
        vk.ru/audio... links for an unsupported site.

        :param code: owner_track or owner_track_accesskey from the link.
        """
        track = await self._get_audio_from_api(code)
        # No link to the file: deleted, closed by the owner or by the
        # rights holder in the bot's region
        audio_dto = (
            AudioDTO.from_vk_api(audio_data=track, resolution_url=self._resolution.url)
            if track
            else None
        )
        if not audio_dto:
            logging.info("VK track %s not available: %s", code, bool(track))
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_content_not_found_error(
                telegram_id=self._telegram_id,
            )
            return

        self._process_percent(86)
        message = await self._telegram_bot_controller.send_finish_downloading_audio(
            audio=audio_dto,
            telegram_id=self._telegram_id,
            message_id=self._message_id,
        )
        if message is None:
            await self._send_error_message()

    async def download_video(self) -> None:
        """Main entry point: Routes to Wall, Photo or Audio logic based on metadata."""
        code = self._resolution.metadata.get("code")
        meta_type = self._resolution.metadata.get("type")
        if not code:
            await self._send_error_message()
            return

        self._process_percent(16)

        if meta_type == "photo":
            await self._handle_single_photo(code)
        elif meta_type == "audio":
            await self._handle_audio(code)
        else:
            # Default to wall post (type="wall")
            await self._handle_wall_post(code)
