import flet as ft

from ....models.recording.recording_model import Recording
from ....models.recording.recording_status_model import CardStateType, RecordingStatus


class RecordingCardState:
    ERROR_STATUSES = [
        RecordingStatus.RECORDING_ERROR, RecordingStatus.LIVE_STATUS_CHECK_ERROR,
        RecordingStatus.NOT_RECORDING_SPACE,
        RecordingStatus.KUAISHOU_LOGIN_REQUIRED, RecordingStatus.KUAISHOU_TIMEOUT,
        RecordingStatus.KUAISHOU_RATE_LIMITED,
    ]

    @staticmethod
    def get_card_state(recording: Recording) -> CardStateType:
        if recording.paused_today or recording.account_check_blocked or not recording.monitor_status:
            return CardStateType.STOPPED
        if recording.is_recording:
            return CardStateType.RECORDING
        elif recording.status_info in (
            RecordingStatus.KUAISHOU_QUEUED, RecordingStatus.KUAISHOU_CDP_LOGIN,
            RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED,
        ):
            return CardStateType.MONITORING
        elif recording.status_info in RecordingCardState.ERROR_STATUSES:
            return CardStateType.ERROR
        elif recording.is_checking:
            return CardStateType.CHECKING
        elif recording.status_info == RecordingStatus.AWAITING_ROOM_STATUS:
            return CardStateType.MONITORING
        elif recording.status_info == RecordingStatus.NOT_IN_SCHEDULED_CHECK:
            return CardStateType.STOPPED
        elif recording.is_live or recording.status_info == RecordingStatus.KUAISHOU_LIVE_WAIT:
            return CardStateType.LIVE
        return CardStateType.OFFLINE

    @staticmethod
    def get_border_color(recording: Recording) -> ft.Colors:
        state = RecordingCardState.get_card_state(recording)
        color_map = {
            CardStateType.RECORDING: ft.Colors.GREEN,
            CardStateType.ERROR: ft.Colors.RED,
            CardStateType.LIVE: ft.Colors.BLUE,
            CardStateType.OFFLINE: ft.Colors.AMBER,
            CardStateType.MONITORING: ft.Colors.AMBER,
            CardStateType.STOPPED: ft.Colors.GREY_200,
            CardStateType.CHECKING: ft.Colors.PURPLE,
        }
        return color_map.get(state, ft.Colors.TRANSPARENT)

    @staticmethod
    def get_status_label_config(recording: Recording, language_dict: dict) -> dict:
        if recording.paused_today or (recording.banned_today and recording.monitor_status):
            return {
                "text": language_dict.get("paused_today"),
                "bgcolor": ft.Colors.ORANGE,
                "text_color": ft.Colors.WHITE,
            }
        state = RecordingCardState.get_card_state(recording)

        configs = {
            CardStateType.RECORDING: {
                "text": language_dict.get("recording"),
                "bgcolor": ft.Colors.GREEN,
                "text_color": ft.Colors.WHITE,
            },
            CardStateType.ERROR: {
                "text": language_dict.get("recording_error"),
                "bgcolor": ft.Colors.RED,
                "text_color": ft.Colors.WHITE,
            },
            CardStateType.LIVE: {
                "text": language_dict.get("live_broadcasting"),
                "bgcolor": ft.Colors.BLUE,
                "text_color": ft.Colors.WHITE,
            },
            CardStateType.OFFLINE: {
                "text": language_dict.get("offline"),
                "bgcolor": ft.Colors.AMBER,
                "text_color": ft.Colors.BLACK,
            },
            CardStateType.MONITORING: {
                "text": language_dict.get("AWAITING_ROOM_STATUS"),
                "bgcolor": ft.Colors.AMBER,
                "text_color": ft.Colors.BLACK,
            },
            CardStateType.STOPPED: {
                "text": language_dict.get("no_monitor"),
                "bgcolor": ft.Colors.GREY,
                "text_color": ft.Colors.WHITE,
            },
            CardStateType.CHECKING: {
                "text": language_dict.get("checking"),
                "bgcolor": ft.Colors.PURPLE,
                "text_color": ft.Colors.WHITE,
            },
        }

        config = configs.get(state, {})
        if state == CardStateType.LIVE and recording.status_info in (
            RecordingStatus.STRATEGY_PAUSED, RecordingStatus.STRATEGY_COMPLETE
        ):
            config["text"] = language_dict[recording.status_info]
            config["width"] = None
        elif state == CardStateType.LIVE and recording.status_info == RecordingStatus.KUAISHOU_LIVE_WAIT:
            config["text"] = language_dict["kuaishou_live_wait_label"]
            config["tooltip"] = RecordingCardState.status_message(recording, language_dict)
            config["width"] = None
        elif state == CardStateType.MONITORING and recording.status_info in (
            RecordingStatus.KUAISHOU_CDP_LOGIN, RecordingStatus.KUAISHOU_QUEUED,
            RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED,
        ):
            config["text"] = language_dict[recording.status_info]
            if recording.status_info == RecordingStatus.KUAISHOU_CDP_LOGIN:
                config["tooltip"] = language_dict["kuaishou_scan_login"]
            elif recording.status_info == RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED:
                config["bgcolor"] = ft.Colors.ORANGE
                config["text_color"] = ft.Colors.WHITE
            config["width"] = None
        elif state == CardStateType.ERROR and recording.status_info == RecordingStatus.KUAISHOU_RATE_LIMITED:
            config["text"] = language_dict["request_limited_label"]
            config["tooltip"] = language_dict[recording.status_info]
            config["width"] = None
        elif state == CardStateType.ERROR and recording.status_info in (
            RecordingStatus.KUAISHOU_LOGIN_REQUIRED, RecordingStatus.KUAISHOU_TIMEOUT
        ):
            config["text"] = language_dict[recording.status_info]
            config["width"] = None
        elif state == CardStateType.ERROR:
            failure = recording.last_failure
            reason = failure.reason if failure else ""
            if recording.status_info == RecordingStatus.LIVE_STATUS_CHECK_ERROR:
                key = {
                    "room_entry_failed": "room_entry_label",
                    "timeout": "check_timeout_label",
                    "stream_unavailable": "stream_failed_label",
                }.get(reason, "check_failed_label")
                if reason == "http" and failure.detail in ("444", "429"):
                    key = "request_limited_label"
            elif reason == "directory":
                key = "directory_failed_label"
            elif reason == "disk" or recording.status_info == RecordingStatus.NOT_RECORDING_SPACE:
                key = "disk_full_label"
            else:
                key = "recording_error"
            config["text"] = language_dict[key]
            config["width"] = None
            config["tooltip"] = RecordingCardState.status_message(recording, language_dict)
        return config

    @staticmethod
    def status_message(recording: Recording, language_dict: dict) -> str:
        if recording.status_info in (
            RecordingStatus.LIVE_STATUS_CHECK_ERROR, RecordingStatus.RECORDING_ERROR,
            RecordingStatus.NOT_RECORDING_SPACE,
        ):
            failure = recording.last_failure
            if recording.status_info == RecordingStatus.LIVE_STATUS_CHECK_ERROR:
                lines = [language_dict["check_failed_title"].format(platform=recording.platform or "")]
                if failure:
                    lines.append(failure.description(language_dict["logs_page"]))
                if recording.monitor_status and not recording.paused_today:
                    lines.append(language_dict["check_retry"])
                return "\n".join(lines)
            if failure:
                return failure.description(language_dict["logs_page"])
        if recording.status_info == RecordingStatus.KUAISHOU_LIVE_WAIT and recording.kuaishou_wait_reason:
            reason = language_dict[recording.kuaishou_wait_reason]
            return f"{language_dict['kuaishou_live_wait_label']}\n{reason}"
        return language_dict[recording.status_info]

    @staticmethod
    def get_display_title(recording: Recording, language_dict: dict) -> str:
        status_prefix = ""
        if recording.paused_today:
            status_prefix = f"[{language_dict.get('paused_today')}] "
        elif not recording.monitor_status:
            status_prefix = f"[{language_dict.get('monitor_stopped')}] "
        return f"{status_prefix}{recording.title}"

    @staticmethod
    def get_title_color(recording: Recording):
        if recording.account_status == "user_deleted" or recording.streamer_name.strip() == "账号已注销":
            return ft.Colors.RED
        return None

    @staticmethod
    def get_title_weight(recording: Recording) -> ft.FontWeight:
        return ft.FontWeight.BOLD if recording.is_recording or recording.is_live or recording.is_checking else None

    @staticmethod
    def get_recording_icon(recording: Recording) -> ft.IconData:
        return ft.Icons.STOP_CIRCLE if recording.is_recording else ft.Icons.PLAY_CIRCLE

    @staticmethod
    def get_monitor_icon(recording: Recording) -> ft.IconData:
        if recording.paused_today:
            return ft.Icons.VISIBILITY_OFF
        return ft.Icons.VISIBILITY if recording.monitor_status else ft.Icons.VISIBILITY_OFF
