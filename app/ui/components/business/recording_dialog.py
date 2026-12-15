import flet as ft

from ....core.platforms.platform_handlers import get_platform_info
from ....core.recording.kuaishou_monitor import KuaishouCooldownError
from ....models.media.audio_format_model import AudioFormat
from ....models.media.video_format_model import VideoFormat
from ....models.media.video_quality_model import VideoQuality
from ....models.recording.recording_model import RECORDING_STRATEGIES
from ....utils import utils
from ....utils.logger import logger


def parse_batch_recording_line(line: str) -> tuple[str, str, str]:
    qualities = {"0": "OD", "1": "UHD", "2": "HD", "3": "SD", "4": "LD"}
    fields = [part.strip() for part in line.replace("，", ",").split(",")]
    quality = "OD"
    if len(fields) > 1 and fields[0] in qualities:
        quality = qualities[fields.pop(0)]
    if len(fields) == 2:
        url = utils.extract_url(fields[0])
        if url and url == fields[0].replace(r"\://", "://") and not utils.extract_url(fields[1]):
            return url, quality, fields[1]
    return utils.extract_url(line), quality, ""


class RecordingDialog:
    def __init__(self, app, on_confirm_callback=None, recording=None):
        self.app = app
        self.page = self.app.page
        self.on_confirm_callback = on_confirm_callback
        self.recording = recording
        self.app.language_manager.add_observer(self)
        self._ = {}
        self.load()

    def load(self):
        language = self.app.language_manager.language
        for key in ("recording_dialog", "recordings_page", "base", "video_quality"):
            self._.update(language.get(key, {}))

    async def show_dialog(self):
        """Show a dialog for adding or editing a recording."""
        if self.app.active_recording_dialog is not None:
            return
        initial_values = self.recording.to_dict() if self.recording else {}

        config = RecordingConfig(initial_values, self.app.settings.user_config)
        default_record_format = config.get_value("record_format", "video_format", VideoFormat.TS).upper()
        default_record_type = "video" if default_record_format in VideoFormat.get_formats() else "audio"
        default_record_quality = config.get_value("quality", "record_quality", VideoQuality.OD)
        default_video_bitrate = initial_values.get("video_bitrate")
        segment_record = config.get_value("segment_record", "segmented_recording_enabled", False)
        segment_time = config.get_value("segment_time", "video_segment_time", 1800)
        only_notify_no_record = config.get_value("only_notify_no_record", default=False)
        flv_use_direct_download = config.get_value("flv_use_direct_download", default=False)
        submitting = False
        previous_url_value = initial_values.get("url") or ""

        async def on_url_change(e):
            nonlocal previous_url_value
            if submitting or not dialog.open:
                return
            if e.control is url_field or e.control is batch_input:
                e.control.error_text = None
            if tabs.selected_index == 0:
                value = url_field.value or ""
                url = utils.extract_url(value)
                if e.control is url_field:
                    # Leave a single typed character in place while the user is still composing a URL.
                    typing = len(value) == len(previous_url_value) + 1 and value.startswith(previous_url_value)
                    if url and url != value and not typing:
                        url_field.value = url
                    previous_url_value = url_field.value or ""
            else:
                url = utils.extract_url(batch_input.value or "")
            dialog.actions[1].disabled = not url
            self.page.update()

        async def update_format_options(e):
            if e.control.value == "video":
                record_format_field.options = [ft.dropdown.DropdownOption(i) for i in VideoFormat.get_formats()]
            else:
                record_format_field.options = [ft.dropdown.DropdownOption(i) for i in AudioFormat.get_formats()]
            record_format_field.value = record_format_field.options[0].key
            video_bitrate_field.visible = e.control.value == "video"
            record_format_field.update()
            video_bitrate_field.update()

        url_field = ft.TextField(
            label=self._["input_live_link"],
            read_only=bool(self.recording and self.app.record_manager.link_locked(self.recording)),
            hint_text=self._["example"] + "：https://www.example.com/xxxxxx",
            border_radius=5,
            filled=False,
            expand=True,
            value=initial_values.get("url"),
            on_change=on_url_change,
        )
        self.url_field = url_field

        streamer_name_field = ft.TextField(
            label=self._["input_anchor_name"],
            hint_text=self._["default_input"],
            border_radius=5,
            filled=False,
            expand=True,
            value=initial_values.get("streamer_name", ""),
        )
        media_type_dropdown = ft.Dropdown(
            label=self._["select_media_type"],
            options=[
                ft.dropdown.DropdownOption("video", text=self._["video"]),
                ft.dropdown.DropdownOption("audio", text=self._["audio"]),
            ],
            width=245,
            value=default_record_type,
            on_select=update_format_options,
        )

        if default_record_type == "video":
            record_formats = VideoFormat.get_formats()
        else:
            record_formats = AudioFormat.get_formats()
        record_format_field = ft.Dropdown(
            label=self._["select_record_format"],
            options=[ft.dropdown.DropdownOption(i) for i in record_formats],
            border_radius=5,
            filled=False,
            value=default_record_format,
            width=245,
            menu_height=200,
        )

        quality_dropdown = ft.Dropdown(
            label=self._["select_resolution"],
            options=[ft.dropdown.DropdownOption(i, text=self._[i]) for i in VideoQuality.get_qualities()],
            border_radius=5,
            filled=False,
            value=default_record_quality,
            width=245,
        )

        video_bitrate_field = ft.TextField(
            label=self._["custom_video_bitrate"],
            hint_text=self._["custom_video_bitrate_hint"],
            border_radius=5,
            filled=False,
            keyboard_type=ft.KeyboardType.NUMBER,
            value=str(default_video_bitrate) if default_video_bitrate else "",
            width=500,
            visible=default_record_type == "video",
        )

        flv_use_direct_download_dropdown = ft.Dropdown(
            label=self._["flv_use_direct_download"],
            options=[
                ft.dropdown.DropdownOption("true", self._["yes"]),
                ft.dropdown.DropdownOption("false", self._["no"]),
            ],
            border_radius=5,
            filled=False,
            value="true" if flv_use_direct_download else "false",
            width=245,
            tooltip=self._["flv_use_direct_download_tip"],
        )

        if self.app.is_mobile:
            media_type_dropdown.width = 500
            record_format_field.width = 500
            flv_use_direct_download_dropdown.width = 500
            quality_dropdown.width = 500
            format_row = ft.Column([media_type_dropdown, record_format_field], expand=True)
            quality_row = ft.Column([quality_dropdown, flv_use_direct_download_dropdown], expand=True)
        else:
            format_row = ft.Row([media_type_dropdown, record_format_field], expand=True)
            quality_row = ft.Row([quality_dropdown, flv_use_direct_download_dropdown], expand=True)

        recording_dir_field = ft.TextField(
            label=self._["input_save_path"],
            hint_text=self._["default_input"],
            border_radius=5,
            filled=False,
            expand=True,
            value=initial_values.get("recording_dir"),
        )

        strategy_dropdown = ft.Dropdown(
            label=self._["recording_strategy"],
            options=[
                ft.dropdown.DropdownOption(key, text=self._[f"strategy_{key}"])
                for key in ("inherit", *RECORDING_STRATEGIES)
            ],
            value=initial_values.get("recording_strategy", "inherit"),
            border_radius=5,
            filled=False,
            width=500,
        )

        async def on_segment_setting_change(e):
            selected_value = e.control.value
            segment_input.visible = selected_value == self._["yes"]
            self.page.update()

        segment_setting_dropdown = ft.Dropdown(
            label=self._["is_segment_enabled"],
            options=[
                ft.dropdown.DropdownOption(self._["yes"]),
                ft.dropdown.DropdownOption(self._["no"]),
            ],
            border_radius=5,
            filled=False,
            value=self._["yes"] if segment_record else self._["no"],
            on_select=on_segment_setting_change,
            width=500,
        )

        segment_input = ft.TextField(
            label=self._["segment_record_time"],
            hint_text=self._["input_segment_time"],
            border_radius=5,
            filled=False,
            expand=True,
            value=segment_time,
            visible=segment_record,
        )

        scheduled_recording = initial_values.get("scheduled_recording", False)
        scheduled_start_time = initial_values.get("scheduled_start_time", "") or ""
        monitor_hours = initial_values.get("monitor_hours", "5") or ""
        message_push_enabled = initial_values.get("enabled_message_push", True)

        time_slots = 2
        time_inputs = []
        hour_inputs = []
        time_buttons = []
        time_picker_handlers = []

        time_values = str(scheduled_start_time).split(",")
        time_values = (time_values + [""] * time_slots)[:time_slots]

        hour_values = str(monitor_hours).split(",")
        hour_values = (hour_values + [""] * time_slots)[:time_slots]
        if self.recording:
            initial_values.update(
                record_format=default_record_format,
                scheduled_start_time=",".join(time_values),
                monitor_hours=",".join(hour_values),
            )

        def create_time_picker_handler(index):
            async def pick_time(_):
                async def handle_change(e):
                    picked = e.control.value
                    time_inputs[index].value = picked.strftime("%H:%M:%S") if picked else ""
                    time_inputs[index].update()

                time_picker = ft.TimePicker(
                    confirm_text=self._["confirm"],
                    cancel_text=self._["cancel"],
                    error_invalid_text=self._["time_out_of_range"],
                    help_text=self._["pick_time_slot"],
                    hour_label_text=self._["hour_label_text"],
                    minute_label_text=self._["minute_label_text"],
                    on_change=handle_change,
                )
                self.page.show_dialog(time_picker)

            return pick_time

        for i in range(time_slots):
            time_input = ft.TextField(
                label=self._["scheduled_start_time"],
                hint_text=self._["example"] + "：18:30:00",
                border_radius=5,
                filled=False,
                value=time_values[i],
            )
            time_inputs.append(time_input)

            hour_input = ft.TextField(
                label=self._["monitor_hours"],
                hint_text=self._["example"] + "：5",
                border_radius=5,
                filled=False,
                value=hour_values[i],
                keyboard_type=ft.KeyboardType.NUMBER,
                visible=scheduled_recording,
            )
            hour_inputs.append(hour_input)

            handler = create_time_picker_handler(i)
            time_picker_handlers.append(handler)

            button = ft.Button(
                self._["pick_time"], icon=ft.Icons.TIME_TO_LEAVE, on_click=handler, tooltip=self._["pick_time_tip"]
            )
            time_buttons.append(button)

        async def on_scheduled_setting_change(e):
            selected_value = e.control.value
            for i in range(time_slots):
                time_rows[i].visible = selected_value == "true"
                hour_inputs[i].visible = selected_value == "true"
            self.page.update()

        scheduled_setting_dropdown = ft.Dropdown(
            label=self._["scheduled_recording"],
            options=[
                ft.dropdown.DropdownOption("true", self._["yes"]),
                ft.dropdown.DropdownOption("false", self._["no"]),
            ],
            border_radius=5,
            filled=False,
            value="true" if scheduled_recording else "false",
            on_select=on_scheduled_setting_change,
            width=500,
        )

        time_rows = []
        for i in range(time_slots):
            row = ft.Row(
                [
                    ft.Container(content=time_inputs[i], expand=True),
                    ft.Container(content=hour_inputs[i], expand=True),
                    ft.Container(content=time_buttons[i]),
                ],
                spacing=10,
                visible=scheduled_recording,
            )
            time_rows.append(row)

        message_push_dropdown = ft.Dropdown(
            label=self._["enable_message_push"],
            options=[
                ft.dropdown.DropdownOption("true", self._["yes"]),
                ft.dropdown.DropdownOption("false", self._["no"]),
            ],
            border_radius=5,
            filled=False,
            value="true" if message_push_enabled else "false",
            width=500,
        )

        no_record_dropdown = ft.Dropdown(
            label=self._["only_notify_no_record"],
            options=[
                ft.dropdown.DropdownOption("true", self._["yes"]),
                ft.dropdown.DropdownOption("false", self._["no"]),
            ],
            border_radius=5,
            filled=False,
            value="true" if only_notify_no_record else "false",
            width=500,
        )

        hint_text_dict = {
            "en": "Example:\n0，https://v.douyin.com/AbcdE，nickname1\n0，https://v.douyin.com/EfghI，nickname2\n\nPS: "
            "0=original image or Blu ray, 1=ultra clear, 2=high-definition, 3=standard definition, 4=smooth\n",
            "zh_CN": "示例:\n0，https://v.douyin.com/AbcdE，主播名1\n0，https://v.douyin.com/EfghI，主播名2"
            "\n\n其中0=原画或者蓝光，1=超清，2=高清，3=标清，4=流畅",
        }

        # Batch input field
        batch_input = ft.TextField(
            label=self._["batch_input_tip"],
            multiline=True,
            min_lines=15,
            max_lines=20,
            border_radius=5,
            filled=False,
            visible=True,
            hint_style=ft.TextStyle(
                size=14,
                color=ft.Colors.GREY_500,
                font_family="Arial",
            ),
            on_change=on_url_change,
            hint_text=hint_text_dict.get(self.app.language_code, hint_text_dict["zh_CN"]),
        )

        single_input = ft.Container(
            content=ft.Column(
                [
                    ft.Container(margin=ft.Margin.only(top=10)),
                    url_field,
                    streamer_name_field,
                    format_row,
                    quality_row,
                    video_bitrate_field,
                    recording_dir_field,
                    strategy_dropdown,
                    segment_setting_dropdown,
                    segment_input,
                    scheduled_setting_dropdown,
                    *time_rows,
                    message_push_dropdown,
                    no_record_dropdown,
                ],
                tight=True,
                spacing=10,
                scroll=ft.ScrollMode.AUTO,
            ),
            height=500 if self.recording else None,
        )
        tabs = ft.Tabs(
            selected_index=0,
            on_change=on_url_change,
            animation_duration=300,
            content=ft.Column(
                [
                    ft.TabBar(
                        tabs=[
                            ft.Tab(label=self._["single_input"]),
                            ft.Tab(label=self._["batch_input"]),
                        ]
                    ),
                    ft.TabBarView(
                        controls=[
                            single_input,
                            ft.Container(content=batch_input, margin=ft.Margin.only(top=15)),
                        ],
                        expand=True,
                    ),
                ],
                height=500,
                expand=True,
            ),
            length=2,
        )

        async def not_supported(url):
            logger.warning(f"This platform does not support recording: {url}")
            await self.app.snack_bar.show_snack_bar(self._["platform_not_supported_tip"], duration=3000)

        async def prepare_recording_url(url):
            url = url.strip()
            if self.recording and url != initial_values.get("url") and url.startswith(
                ("https://v.kuaishou.com/", "https://live.kuaishou.com/profile/")
            ):
                proxy = None
                if self.app.settings.user_config.get("enable_proxy"):
                    proxy = self.app.proxy_manager.get_status_check_proxy()
                try:
                    return await self.app.record_manager.kuaishou_monitor.resolve_profile(url, proxy)
                except KuaishouCooldownError as exc:
                    field = url_field if tabs.selected_index == 0 else batch_input
                    field.error_text = str(exc)
                    if dialog.open:
                        field.update()
                    return None
                except ValueError as exc:
                    await self.app.snack_bar.show_snack_bar(str(exc), duration=4000)
                    return None
            if not get_platform_info(url)[0]:
                await not_supported(url)
                return None
            profile_url = initial_values.get("kuaishou_profile_url") if url == initial_values.get("url") else None
            return url, profile_url

        async def submit_recordings_info(event, recordings_info):
            if not self.recording:
                await self.on_confirm_callback(recordings_info, on_saved=lambda: close_dialog(event))
                return

            info = recordings_info[0]
            changes = {
                key: info[key]
                for key in (
                    "quality", "video_bitrate", "record_format", "segment_record",
                    "segment_time", "recording_strategy", "scheduled_recording", "scheduled_start_time",
                    "monitor_hours", "recording_dir", "enabled_message_push", "only_notify_no_record",
                    "flv_use_direct_download",
                )
                if str(info[key] or "") != str(initial_values.get(key) or "")
            }
            name = (streamer_name_field.value or "").strip()
            if name != (initial_values["streamer_name"] or ""):
                changes.update(streamer_name=info["streamer_name"], custom_name=bool(name))
            if "recording_dir" in changes:
                changes["custom_dir"] = bool(info["recording_dir"])
            if info["url"] != initial_values["url"]:
                changes.update(
                    url=info["url"], live_url=info.get("live_url"), kuaishou_profile_url=info["kuaishou_profile_url"]
                )

            error = await self.app.record_manager.update_recording_card(self.recording, changes)
            if error == "recording_link_locked":
                url_field.value = self.recording.url
                url_field.read_only = True
                url_field.error_text = self._[error]
                url_field.update()
            elif error:
                await self.app.snack_bar.show_snack_bar(self._[error], bgcolor=ft.Colors.ERROR)
            else:
                await close_dialog(event)

        async def submit(e):

            if tabs.selected_index == 0:
                video_bitrate = None
                bitrate_value = (
                    (video_bitrate_field.value or "").strip() if media_type_dropdown.value == "video" else ""
                )
                if bitrate_value:
                    try:
                        video_bitrate = int(bitrate_value)
                        if video_bitrate <= 0:
                            raise ValueError
                    except ValueError:
                        video_bitrate_field.error_text = self._["custom_video_bitrate_invalid"]
                        video_bitrate_field.update()
                        return

                quality_info = self._[quality_dropdown.value]

                anchor_name = (streamer_name_field.value or "").strip() or self._["live_room"]
                title = f"{anchor_name} - {quality_info}"

                display_title = title
                rec_id = self.recording.rec_id if self.recording else None
                url = url_field.value or ""
                if url != initial_values.get("url"):
                    url = utils.extract_url(url)
                if not url:
                    return
                if self.recording and url == initial_values["url"]:
                    prepared = url, initial_values.get("kuaishou_profile_url")
                else:
                    prepared = await prepare_recording_url(url)
                if not prepared or not dialog.open:
                    return
                live_url, profile_url = prepared

                recordings_info = [
                    {
                        "rec_id": rec_id,
                        "url": url,
                        **({"live_url": live_url} if live_url != url else {}),
                        "kuaishou_profile_url": profile_url,
                        "streamer_name": anchor_name,
                        "record_format": record_format_field.value,
                        "quality": quality_dropdown.value,
                        "video_bitrate": video_bitrate,
                        "quality_info": quality_info,
                        "title": title,
                        "speed": "X KB/s",
                        "segment_record": segment_input.visible,
                        "recording_strategy": strategy_dropdown.value,
                        "segment_time": segment_input.value,
                        "monitor_status": initial_values.get("monitor_status", True),
                        "display_title": display_title,
                        "scheduled_recording": scheduled_setting_dropdown.value == "true",
                        "scheduled_start_time": ",".join([str(i.value) for i in time_inputs]),
                        "monitor_hours": ",".join([str(i.value) for i in hour_inputs]),
                        "recording_dir": (recording_dir_field.value or "").strip() or None,
                        "enabled_message_push": message_push_dropdown.value == "true",
                        "only_notify_no_record": no_record_dropdown.value == "true",
                        "flv_use_direct_download": flv_use_direct_download_dropdown.value == "true",
                    }
                ]

                await submit_recordings_info(e, recordings_info)

            elif tabs.selected_index == 1:  # Batch entry
                lines = batch_input.value.splitlines()
                recordings_info = []
                for line in lines:
                    url, quality, streamer_name = parse_batch_recording_line(line)
                    if not url:
                        continue
                    prepared = await prepare_recording_url(url)
                    if not dialog.open:
                        return
                    if not prepared:
                        continue
                    url, profile_url = prepared

                    title = f"{streamer_name} - {self._[quality]}"
                    display_title = title
                    if not streamer_name:
                        streamer_name = self._["live_room"]
                        display_title = streamer_name + url.split("?")[0] + "... - " + self._[quality]

                    recording_info = {
                        "url": url.strip(),
                        "kuaishou_profile_url": profile_url,
                        "streamer_name": streamer_name,
                        "quality": quality,
                        "quality_info": self._[quality],
                        "title": title,
                        "display_title": display_title,
                    }
                    recordings_info.append(recording_info)

                if recordings_info:
                    await submit_recordings_info(e, recordings_info)

        async def on_confirm(e):
            nonlocal submitting
            if submitting or not dialog.open:
                return
            submitting = True
            dialog.actions[1].disabled = True
            self.page.update()
            try:
                await submit(e)
            finally:
                submitting = False
                await on_url_change(e)

        async def close_dialog(_):
            if dialog.open:
                dialog.open = False
                dialog.update()

        async def on_dismiss(_):
            self.app.active_recording_dialog = None
            self.url_field = None

        close_button = ft.IconButton(
            icon=ft.Icons.CLOSE, icon_color=ft.Colors.PRIMARY, tooltip=self._["close"], on_click=close_dialog
        )

        title_text = self._["edit_record"] if self.recording else self._["add_record"]
        dialog = ft.AlertDialog(
            modal=True,
            on_dismiss=on_dismiss,
            title=ft.Row(
                [
                    ft.Text(title_text, size=16, theme_style=ft.TextThemeStyle.TITLE_LARGE),
                    ft.Container(width=10),
                    close_button,
                ],
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                width=500,
            ),
            content=single_input if self.recording else tabs,
            actions=[
                ft.TextButton(content=self._["cancel"], on_click=close_dialog),
                ft.TextButton(content=self._["sure"], on_click=on_confirm, disabled=self.recording is None),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
            shape=ft.RoundedRectangleBorder(radius=10),
        )

        self.page.show_dialog(dialog)
        self.app.active_recording_dialog = self


class RecordingConfig:
    def __init__(self, initial_values, user_config):
        self.initial_values = initial_values
        self.user_config = user_config

    def get_value(self, key, user_config_key=None, default=None):
        return self.initial_values.get(key, self.user_config.get(user_config_key or key, default))
