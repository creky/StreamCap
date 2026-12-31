import asyncio
import os.path
import sys
from zlib import crc32

import flet as ft

from ....models.recording.recording_model import Recording
from ....models.recording.recording_status_model import RecordingStatus
from ....utils import utils
from ....utils.logger import logger
from ...filters import RecordingFilters
from ...views.storage_view import StoragePage
from ..dialogs.card_dialog import CardDialog
from ..state.recording_card_state import RecordingCardState
from .recording_dialog import RecordingDialog
from .video_player import VideoPlayer


class RecordingCardManager:
    PLATFORM_COLORS = ("#694393", "#635550", "#6A606D", "#755481", "#49454B", "#694F43", "#56515E", "#575757")

    def __init__(self, app):
        self.app = app
        self.cards_obj = {}
        self.duration_updater_task = None
        self.selected_cards = {}
        self.app.language_manager.add_observer(self)
        self._ = {}
        self.load()
        self.pubsub_subscribe()

    def load(self):
        language = self.app.language_manager.language
        self._["logs_page"] = language["logs_page"]
        for key in ("recording_card", "recording_manager", "base", "recordings_page", "video_quality", "storage_page"):
            self._.update(language.get(key, {}))

    def pubsub_subscribe(self):
        self.app.page.pubsub.subscribe_topic("update", self.subscribe_update_card)
        self.app.page.pubsub.subscribe_topic("delete", self.subscribe_remove_cards)

    async def create_card(self, recording: Recording, subscribe_add_cards: bool = False, *, newly_added: bool = False):
        """Create a card for a given recording."""
        rec_id = recording.rec_id
        if not self.cards_obj.get(rec_id):
            check_live_on_browser_refresh = self.app.settings.user_config.get("check_live_on_browser_refresh", True)
            if self.app.recording_enabled and not subscribe_add_cards and not recording.account_check_blocked:
                if newly_added or check_live_on_browser_refresh or recording.streamer_name == self._["live_room"]:
                    self.app.page.run_task(self.app.record_manager.check_if_live, recording)

        card_data = self._create_card_components(recording)
        self.cards_obj[rec_id] = card_data
        self.ensure_duration_updater()
        return card_data["card"]

    def _create_card_components(self, recording: Recording):
        """create card components."""
        speed = recording.speed
        duration_text_label = ft.Text(self.app.record_manager.get_duration(recording), size=12)

        record_button = ft.IconButton(
            icon=self.get_icon_for_recording_state(recording),
            icon_color=ft.Colors.PRIMARY,
            tooltip=self.get_tip_for_recording_state(recording),
            on_click=lambda e, rec=recording: self.app.page.run_task(self.recording_button_on_click, e, rec),
        )

        edit_button = ft.IconButton(
            icon=ft.Icons.EDIT,
            icon_color=ft.Colors.PRIMARY,
            tooltip=self._["edit_record_config"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.edit_recording_button_click, e, rec),
        )

        preview_button = ft.IconButton(
            icon=ft.Icons.VIDEO_LIBRARY,
            icon_color=ft.Colors.PRIMARY,
            tooltip=self._["preview_video"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.preview_video_button_on_click, e, rec),
        )

        monitor_button = ft.IconButton(
            icon=self.get_icon_for_monitor_state(recording),
            icon_color=ft.Colors.PRIMARY,
            tooltip=self.get_tip_for_monitor_state(recording),
            on_click=lambda e, rec=recording: self.app.page.run_task(self.monitor_button_on_click, e, rec),
        )

        delete_button = ft.IconButton(
            icon=ft.Icons.CLOSE,
            icon_color=ft.Colors.RED,
            icon_size=18,
            width=28,
            height=28,
            padding=0,
            top=0,
            right=0,
            tooltip=self._["delete_monitor"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.recording_delete_button_click, e, rec),
        )

        pause_today_button = ft.IconButton(
            icon=ft.Icons.EVENT_BUSY,
            icon_color=ft.Colors.ORANGE if recording.paused_today else ft.Colors.PRIMARY,
            tooltip=self._["pause_today"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.pause_today_on_click, e, rec),
        )

        platform_label = ft.Container(
            content=ft.Text(size=12, color=ft.Colors.WHITE, weight=ft.FontWeight.BOLD, no_wrap=True),
            border_radius=5,
            padding=ft.Padding.symmetric(horizontal=6, vertical=2),
        )
        self.sync_platform_label(platform_label, recording)
        display_title = RecordingCardState.get_display_title(recording, self._)
        display_title_label = ft.Text(
            display_title,
            size=14,
            color=RecordingCardState.get_title_color(recording),
            selectable=True,
            max_lines=1,
            no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
            expand=True,
            weight=RecordingCardState.get_title_weight(recording),
        )

        open_folder_button = ft.IconButton(
            icon=ft.Icons.FOLDER,
            icon_color=ft.Colors.PRIMARY,
            tooltip=self._["open_folder"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.recording_dir_button_on_click, e, rec),
        )
        recording_info_button = ft.IconButton(
            icon=ft.Icons.INFO,
            icon_color=ft.Colors.PRIMARY,
            tooltip=self._["recording_info"],
            on_click=lambda e, rec=recording: self.app.page.run_task(self.recording_info_button_on_click, e, rec),
        )
        speed_text_label = ft.Text(speed, size=12)

        status_label = self.create_status_label(recording)
        account_status_label = ft.Container(
            content=ft.Text(
                self._.get(recording.account_status, ""),
                color=ft.Colors.WHITE,
                size=12,
                weight=ft.FontWeight.BOLD,
                no_wrap=True,
            ),
            bgcolor=ft.Colors.RED,
            border_radius=5,
            padding=5,
            height=26,
            alignment=ft.Alignment.CENTER,
            visible=bool(recording.account_status),
        )

        duplicate_text = self._["duplicate_recording"].format(names="、".join(recording.duplicate_names))
        duplicate_label = ft.Container(
            content=ft.Text(
                duplicate_text,
                color=ft.Colors.WHITE,
                size=12,
                weight=ft.FontWeight.BOLD,
                max_lines=1,
                no_wrap=True,
                overflow=ft.TextOverflow.ELLIPSIS,
            ),
            bgcolor=ft.Colors.DEEP_ORANGE,
            border_radius=5,
            padding=5,
            width=160,
            expand=True,
            expand_loose=True,
            height=26,
            tooltip=duplicate_text,
            visible=bool(recording.duplicate_names),
        )
        title_row = ft.Row(
            [platform_label, display_title_label, account_status_label, duplicate_label]
            + ([status_label] if status_label else []),
            alignment=ft.MainAxisAlignment.START,
            spacing=6,
            tight=True,
        )

        card_container = ft.Container(
            content=ft.Column(
                [
                    ft.Stack(
                        [
                            ft.Container(content=title_row, padding=ft.Padding.only(right=32)),
                            delete_button,
                        ],
                    ),
                    duration_text_label,
                    speed_text_label,
                    ft.Row(
                        [
                            record_button,
                            open_folder_button,
                            recording_info_button,
                            preview_button,
                            edit_button,
                            pause_today_button,
                            monitor_button,
                        ],
                        spacing=3,
                        alignment=ft.MainAxisAlignment.START,
                        scroll=ft.ScrollMode.HIDDEN,
                    ),
                ],
                spacing=3,
                tight=True,
            ),
            padding=8,
            on_click=lambda e, rec=recording: self.app.page.run_task(self.recording_card_on_click, e, rec),
            bgcolor=self.get_card_background_color(recording),
            border_radius=5,
            border=ft.Border.all(2, self.get_card_border_color(recording)),
        )
        card = ft.Card(key=str(recording.rec_id), content=card_container)

        return {
            "card": card,
            "title_row": title_row,
            "platform_label": platform_label,
            "pause_today_button": pause_today_button,
            "display_title_label": display_title_label,
            "duration_label": duration_text_label,
            "speed_label": speed_text_label,
            "record_button": record_button,
            "open_folder_button": open_folder_button,
            "recording_info_button": recording_info_button,
            "edit_button": edit_button,
            "monitor_button": monitor_button,
            "status_label": status_label,
            "account_status_label": account_status_label,
            "duplicate_label": duplicate_label,
        }

    def get_card_background_color(self, recording: Recording):
        is_dark_mode = self.app.page.theme_mode == ft.ThemeMode.DARK
        if recording.selected:
            return ft.Colors.GREY_800 if is_dark_mode else ft.Colors.GREY_400
        return None

    @staticmethod
    def get_card_border_color(recording: Recording):
        """Get the border color of the card."""
        return RecordingCardState.get_border_color(recording)

    def _status_config(self, recording):
        config = RecordingCardState.get_status_label_config(recording, self._)
        if config and sys.platform == "win32" and not self.app.page.web:
            status = recording.status_info
            if status == RecordingStatus.KUAISHOU_LIVE_WAIT:
                status = recording.kuaishou_wait_reason
            if status in (RecordingStatus.KUAISHOU_LOGIN_REQUIRED, RecordingStatus.KUAISHOU_CDP_LOGIN):
                if self.app.services.settings_config.use_kuaishou_login:
                    config["on_click"] = self.app.open_kuaishou_login
                    config["tooltip"] = self._["kuaishou_open_login"]
                else:
                    config["tooltip"] = self._["kuaishou_guest_login_required"]
            elif status == RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED and recording.monitor_status:
                async def open_verification(_):
                    monitor = self.app.record_manager.kuaishou_monitor
                    if monitor.waiting_for_verification(recording):
                        monitor.browser.request_login(manual=True, verify_key=monitor.room_key(recording))

                config["on_click"] = open_verification
                config["tooltip"] = self._["kuaishou_open_verification"]
        return config

    def create_status_label(self, recording: Recording):
        config = self._status_config(recording)
        if not config:
            return None

        return ft.Container(
            content=ft.Text(config["text"], color=config["text_color"], size=12, weight=ft.FontWeight.BOLD),
            bgcolor=config["bgcolor"],
            tooltip=config.get("tooltip"),
            on_click=config.get("on_click"),
            border_radius=5,
            padding=5,
            width=config.get("width", 60),
            height=26,
            alignment=ft.Alignment.CENTER,
        )

    def ensure_duration_updater(self):
        if self.duration_updater_task is None:
            self.duration_updater_task = self.app.page.run_task(self.update_duration_loop)

    @staticmethod
    def safe_update(control, error_message: str):
        try:
            control.update()
            return True
        except (ft.FletPageDisconnectedException, AssertionError) as e:
            logger.debug(f"{error_message}: {e}")
            return False

    def sync_platform_label(self, label: ft.Container, recording: Recording):
        name = (recording.platform or "").removesuffix("直播")
        if recording.platform_key == "douyin" or name == "抖音":
            name, color = "抖音", "#75429C"
        elif recording.platform_key == "kuaishou" or name == "快手":
            name, color = "快手", "#505050"
        else:
            name = name or recording.platform_key or ""
            color = self.PLATFORM_COLORS[crc32(name.encode()) % len(self.PLATFORM_COLORS)]
        label.visible = bool(name)
        label.content.value = name
        label.bgcolor = color

    def sync_status_label(self, recording_card: dict, recording: Recording):
        status_config = self._status_config(recording)
        card = recording_card.get("card")
        if not card or not card.content or not card.content.content:
            return

        title_row = recording_card["title_row"]
        title_row.alignment = ft.MainAxisAlignment.START
        title_row.spacing = 6
        title_row.tight = True

        account_status_label = recording_card["account_status_label"]
        account_status_label.content.value = self._.get(recording.account_status, "")
        account_status_label.visible = bool(recording.account_status)
        duplicate_label = recording_card["duplicate_label"]
        duplicate_text = self._["duplicate_recording"].format(names="、".join(recording.duplicate_names))
        duplicate_label.content.value = duplicate_text
        duplicate_label.tooltip = duplicate_text
        duplicate_label.visible = bool(recording.duplicate_names)

        status_label = recording_card.get("status_label")
        if not status_config:
            if status_label:
                title_row.controls.remove(status_label)
            recording_card["status_label"] = None
            return

        if status_label is None:
            status_label = self.create_status_label(recording)
            title_row.controls.append(status_label)
            recording_card["status_label"] = status_label
            return

        if isinstance(status_label.content, ft.Text):
            status_label.content.value = status_config["text"]
            status_label.content.color = status_config["text_color"]
        status_label.bgcolor = status_config["bgcolor"]
        status_label.width = status_config.get("width", 60)
        status_label.tooltip = status_config.get("tooltip")
        status_label.on_click = status_config.get("on_click")

    async def update_card(self, recording):
        """Update the recording card, filter visibility and status counts."""
        editor = self.app.active_recording_dialog
        if editor and editor.recording is recording:
            locked = self.app.record_manager.link_locked(recording)
            if editor.url_field.read_only != locked:
                editor.url_field.read_only = locked
                self.safe_update(editor.url_field, "Update recording link failed")
        if recording.rec_id in self.cards_obj:
            try:
                self.app.recordings.refresh_status_counts()
                recording_card = self.cards_obj[recording.rec_id]

                display_title = RecordingCardState.get_display_title(recording, self._)
                if recording_card.get("display_title_label"):
                    recording_card["display_title_label"].value = display_title
                    recording_card["display_title_label"].color = RecordingCardState.get_title_color(recording)
                    recording_card["display_title_label"].weight = RecordingCardState.get_title_weight(recording)

                self.sync_platform_label(recording_card["platform_label"], recording)
                self.sync_status_label(recording_card, recording)

                if recording_card.get("duration_label"):
                    recording_card["duration_label"].value = self.app.record_manager.get_duration(recording)

                if recording_card.get("speed_label"):
                    recording_card["speed_label"].value = recording.speed

                if recording_card.get("record_button"):
                    recording_card["record_button"].icon = self.get_icon_for_recording_state(recording)
                    recording_card["record_button"].tooltip = self.get_tip_for_recording_state(recording)

                if recording_card.get("monitor_button"):
                    recording_card["monitor_button"].icon = self.get_icon_for_monitor_state(recording)
                    recording_card["monitor_button"].tooltip = self.get_tip_for_monitor_state(recording)

                recording_card["pause_today_button"].icon_color = (
                    ft.Colors.ORANGE if recording.paused_today else ft.Colors.PRIMARY
                )

                if recording_card["card"] and recording_card["card"].content:
                    recording_card["card"].content.bgcolor = self.get_card_background_color(recording)
                    recording_card["card"].content.border = ft.Border.all(2, self.get_card_border_color(recording))
                    recordings_page = self.app.recordings
                    visible = RecordingFilters.should_show_recording(
                        recordings_page.current_filter, recordings_page.current_platform_filter, recording
                    )
                    if recordings_page.search_result_ids is not None:
                        visible = visible and recording.rec_id in recordings_page.search_result_ids
                    visibility_changed = recording_card["card"].visible != visible
                    recording_card["card"].visible = visible
                    update_target = recording_card["card"]
                    if visibility_changed and self.app.current_page == recordings_page:
                        update_target = recordings_page.recording_card_area
                    if not self.safe_update(update_target, "Update card failed"):
                        return

            except (ft.FletPageDisconnectedException, AssertionError) as e:
                logger.debug(f"Update card failed: {e}")
                return
            except Exception as e:
                logger.debug(f"Update card failed: {e}")

    async def pause_today_on_click(self, _, recording: Recording):
        await self.app.record_manager.pause_recording_today(recording)
        await self.app.snack_bar.show_snack_bar(self._["pause_today_tip"])

    async def update_monitor_state(self, recording: Recording):
        """Update the monitor button state based on the current monitoring status."""
        if recording.monitor_status and not recording.paused_today:
            await self.app.record_manager.stop_monitor_recording(recording)
            self.app.page.run_task(self.app.snack_bar.show_snack_bar, self._["stop_monitor_tip"])
        elif recording.account_check_blocked:
            await self.app.snack_bar.show_snack_bar(self._[recording.account_status])
        else:
            await self.app.record_manager.start_monitor_recording(recording)
            self.app.page.run_task(self.app.snack_bar.show_snack_bar, self._["start_monitor_tip"], ft.Colors.GREEN)

    async def show_recording_info_dialog(self, recording: Recording):
        """Display a dialog with detailed information about the recording."""
        try:
            dialog = CardDialog(self.app, recording)
            dialog.open = True
            self.app.dialog_area.content = dialog
            try:
                self.app.page.update()
            except (ft.FletPageDisconnectedException, AssertionError) as e:
                logger.debug(f"Update recording info dialog failed: {e}")
        except (ft.FletPageDisconnectedException, AssertionError) as e:
            logger.debug(f"Show recording info dialog failed: {e}")
        except Exception as e:
            logger.debug(f"Show recording info dialog failed: {e}")

    async def on_toggle_recording(self, recording: Recording):
        """Toggle the recording state for a specific recording."""
        if recording and recording.account_check_blocked and not recording.is_recording:
            await self.app.snack_bar.show_snack_bar(self._[recording.account_status])
            return
        if recording and recording.paused_today:
            await self.app.snack_bar.show_snack_bar(self._["pause_today_tip"])
            return
        if recording and self.app.recording_enabled:
            if recording.is_recording:
                self.app.record_manager.stop_recording(recording, manually_stopped=True)
                await self.app.snack_bar.show_snack_bar(self._["stop_record_tip"])
            else:
                if recording.monitor_status:
                    await self.app.record_manager.check_if_live(recording, restart_strategy=True)
                    if recording.account_check_blocked:
                        await self.app.snack_bar.show_snack_bar(self._[recording.account_status])
                    elif recording.status_info in (
                        RecordingStatus.AWAITING_ROOM_STATUS, RecordingStatus.KUAISHOU_QUEUED,
                        RecordingStatus.KUAISHOU_CDP_LOGIN, RecordingStatus.KUAISHOU_LIVE_WAIT,
                        RecordingStatus.KUAISHOU_LOGIN_REQUIRED, RecordingStatus.KUAISHOU_TIMEOUT,
                        RecordingStatus.KUAISHOU_RATE_LIMITED,
                        RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED,
                        RecordingStatus.STRATEGY_PAUSED, RecordingStatus.STRATEGY_COMPLETE,
                        RecordingStatus.NOT_IN_SCHEDULED_CHECK, RecordingStatus.NOT_RECORDING_SPACE,
                        RecordingStatus.RECORDING_ERROR,
                        RecordingStatus.LIVE_STATUS_CHECK_ERROR, RecordingStatus.LIVE_BROADCASTING,
                    ):
                        message = RecordingCardState.status_message(recording, self._)
                        await self.app.snack_bar.show_snack_bar(message)
                    elif recording.is_recording:
                        await self.app.snack_bar.show_snack_bar(self._["pre_record_tip"], bgcolor=ft.Colors.PRIMARY)
                    else:
                        await self.app.snack_bar.show_snack_bar(self._["is_not_live_tip"])
                else:
                    await self.app.snack_bar.show_snack_bar(self._["please_start_monitor_tip"])

            await self.update_card(recording)
            self.app.page.pubsub.send_others_on_topic("update", recording)

    async def on_delete_recording(self, recording: Recording):
        """Delete a recording from the list and update UI."""
        if recording:
            if recording.is_recording:
                await self.app.snack_bar.show_snack_bar(self._["please_stop_monitor_tip"])
                return
            if not await self.app.record_manager.delete_recording_cards([recording]):
                await self.app.snack_bar.show_snack_bar(self._["add_recording_save_failed"], bgcolor=ft.Colors.ERROR)
                return
            current_page = getattr(self.app, "current_page", None)
            if current_page is not None and getattr(current_page, "page_name", None) == "recordings":
                current_page.content_area.controls[1] = current_page.create_filter_area()
                current_page.content_area.update()
            await self.app.snack_bar.show_snack_bar(
                self._["delete_recording_success_tip"], bgcolor=ft.Colors.PRIMARY, duration=2000
            )

    async def remove_recording_card(self, recordings: list[Recording]):
        try:
            recordings_page = self.app.recordings

            existing_ids = {rec.rec_id for rec in self.app.record_manager.recordings}
            if not existing_ids:
                recordings_page.current_platform_filter = "all"
            remove_ids = {rec.rec_id for rec in recordings}
            keep_ids = existing_ids - remove_ids

            cards_to_remove = [
                card_data["card"] for rec_id, card_data in self.cards_obj.items() if rec_id not in keep_ids
            ]

            recordings_page.recording_card_area.content.controls = [
                control
                for control in recordings_page.recording_card_area.content.controls
                if control not in cards_to_remove
            ]

            self.cards_obj = {k: v for k, v in self.cards_obj.items() if k in keep_ids}
            self.selected_cards = {k: v for k, v in self.selected_cards.items() if k in keep_ids}

            try:
                recordings_page.recording_card_area.update()
                recordings_page._refresh_filter_area()
                recordings_page.refresh_status_counts()
            except (ft.FletPageDisconnectedException, AssertionError) as e:
                logger.debug(f"Update recording card area failed: {e}")

        except (ft.FletPageDisconnectedException, AssertionError) as e:
            logger.debug(f"Remove recording card failed: {e}")
        except Exception as e:
            logger.debug(f"Remove recording card failed: {e}")

    @staticmethod
    async def update_record_hover(recording: Recording):
        return ft.Colors.GREY_400 if recording.selected else None

    @staticmethod
    def get_icon_for_recording_state(recording: Recording):
        """Return the appropriate icon based on the recording's state."""
        return RecordingCardState.get_recording_icon(recording)

    def get_tip_for_recording_state(self, recording: Recording):
        return self._["stop_record"] if recording.is_recording else self._["start_record"]

    @staticmethod
    def get_icon_for_monitor_state(recording: Recording):
        """Return the appropriate icon based on the monitor's state."""
        return RecordingCardState.get_monitor_icon(recording)

    def get_tip_for_monitor_state(self, recording: Recording):
        if recording.paused_today:
            return self._["start_monitor"]
        return self._["stop_monitor"] if recording.monitor_status else self._["start_monitor"]

    async def update_duration_loop(self):
        """Refresh duration labels with a single shared background loop."""
        while True:
            await asyncio.sleep(1)
            if not self.cards_obj or not hasattr(self.app, "record_manager"):
                continue
            if self.app.current_page != self.app.recordings:
                continue

            try:
                for rec_id, card_info in list(self.cards_obj.items()):
                    recording = self.app.record_manager.find_recording_by_id(rec_id)
                    if not recording or not recording.is_recording:
                        continue

                    card = card_info.get("card")
                    duration_label = card_info.get("duration_label")
                    if not card or not duration_label or not card.visible:
                        continue

                    new_duration = self.app.record_manager.get_duration(recording)
                    if duration_label.value != new_duration:
                        duration_label.value = new_duration
                        if not self.safe_update(duration_label, "Update duration failed"):
                            self.duration_updater_task = None
                            return
            except Exception as e:
                logger.debug(f"Update duration failed: {e}")

    async def on_card_click(self, recording: Recording):
        """Handle card click events."""
        try:
            recording.selected = not recording.selected
            if recording.selected:
                self.selected_cards[recording.rec_id] = recording
            else:
                self.selected_cards.pop(recording.rec_id, None)
            self.cards_obj[recording.rec_id]["card"].content.bgcolor = await self.update_record_hover(recording)
            self.safe_update(self.cards_obj[recording.rec_id]["card"], "Update card click state failed")
        except (ft.FletPageDisconnectedException, AssertionError) as e:
            logger.debug(f"Handle card click event failed: {e}")
        except Exception as e:
            logger.debug(f"Handle card click event failed: {e}")

    async def recording_dir_on_click(self, recording: Recording):
        if recording.recording_dir:
            if os.path.exists(recording.recording_dir):
                if not utils.open_folder(recording.recording_dir):
                    await self.app.snack_bar.show_snack_bar(self._["no_video_file"])
            else:
                await self.app.snack_bar.show_snack_bar(self._["no_recording_folder"])

    async def edit_recording_button_click(self, _, recording: Recording):
        """Handle edit button click by showing the edit dialog with existing recording info."""

        await RecordingDialog(self.app, recording=recording).show_dialog()

    async def recording_delete_button_click(self, _, recording: Recording):
        try:

            async def confirm_dlg(_):
                self.app.page.run_task(self.on_delete_recording, recording)
                await close_dialog(None)

            async def close_dialog(_):
                try:
                    delete_alert_dialog.open = False
                    delete_alert_dialog.update()
                except (ft.FletPageDisconnectedException, AssertionError) as err:
                    logger.debug(f"Close delete dialog failed: {err}")

            delete_alert_dialog = ft.AlertDialog(
                title=ft.Text(self._["confirm"]),
                content=ft.Text(self._["delete_confirm_tip"]),
                actions=[
                    ft.TextButton(content=self._["cancel"], on_click=close_dialog),
                    ft.TextButton(content=self._["sure"], on_click=confirm_dlg),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
                modal=False,
            )
            delete_alert_dialog.open = True
            self.app.dialog_area.content = delete_alert_dialog
            try:
                self.app.page.update()
            except (ft.FletPageDisconnectedException, AssertionError) as e:
                logger.debug(f"Update delete dialog failed: {e}")
        except (ft.FletPageDisconnectedException, AssertionError) as e:
            logger.debug(f"Show delete dialog failed: {e}")
        except Exception as e:
            logger.debug(f"Show delete dialog failed: {e}")

    async def preview_video_button_on_click(self, _, recording: Recording):
        if self.app.page.web and recording.record_url:
            video_player = VideoPlayer(self.app)
            await video_player.preview_video(recording.preview_url, is_file_path=False, room_url=recording.url)
        elif recording.recording_dir and os.path.exists(recording.recording_dir):
            video_files = []
            for root, _, files in os.walk(recording.recording_dir):
                for file in files:
                    file_str = str(file)
                    if utils.is_valid_video_file(file_str):
                        video_files.append(os.path.join(str(root), file_str))

            if video_files:
                video_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                latest_video = video_files[0]
                await StoragePage(self.app).preview_file(latest_video, recording.url)
            else:
                await self.app.snack_bar.show_snack_bar(self._["no_video_file"])
        else:
            await self.app.snack_bar.show_snack_bar(self._["no_recording_folder"])

    async def recording_button_on_click(self, _, recording: Recording):
        await self.on_toggle_recording(recording)

    async def recording_dir_button_on_click(self, _, recording: Recording):
        await self.recording_dir_on_click(recording)

    async def recording_info_button_on_click(self, _, recording: Recording):
        await self.show_recording_info_dialog(recording)

    async def monitor_button_on_click(self, _, recording: Recording):
        await self.update_monitor_state(recording)

    async def recording_card_on_click(self, _, recording: Recording):
        await self.on_card_click(recording)

    async def subscribe_update_card(self, _, recording: Recording):
        await self.update_card(recording)

    async def subscribe_remove_cards(self, _, recordings: list[Recording]):
        await self.remove_recording_card(recordings)
