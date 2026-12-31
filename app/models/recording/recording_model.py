import asyncio
from datetime import date, datetime, timedelta

RECORDING_STRATEGIES = ("full", "minutes_30", "minutes_60", "hourly")


class Recording:
    def __init__(
        self,
        rec_id,
        url,
        streamer_name,
        record_format,
        quality,
        segment_record,
        segment_time,
        monitor_status,
        scheduled_recording,
        scheduled_start_time,
        monitor_hours,
        recording_dir,
        enabled_message_push,
        only_notify_no_record,
        flv_use_direct_download,
        video_bitrate=None,
        platform_user_id=None,
    ):
        """
        Initialize a recording object.

        :param rec_id: Unique identifier for the recording task.
        :param url: URL address of the live stream.
        :param streamer_name: Name of the streamer.
        :param record_format: Format of the recorded file, e.g., 'mp4', 'ts', 'mkv'.
        :param quality: Quality of the recorded video, e.g., 'OD', 'UHD', 'HD'.
        :param segment_record: Whether to enable segmented recording.
        :param segment_time: Time interval (in seconds) for segmented recording if enabled.
        :param monitor_status: Monitoring status, whether the live room is being monitored.
        :param scheduled_recording: Whether to enable scheduled recording.
        :param scheduled_start_time: Scheduled start time for recording (string format like '18:30:00').
        :param monitor_hours: Number of hours to monitor from the scheduled recording start time, e.g., 3.
        :param recording_dir: Directory path where the recorded files will be saved.
        :param enabled_message_push: Whether to enable message push.
        :param only_notify_no_record: Whether to only notify when no record is made.
        :param flv_use_direct_download: Whether to use direct downloader to cache FLV stream.
        :param video_bitrate: Custom output video bitrate in kbps, or None to copy the source video stream.
        """

        self.rec_id = rec_id
        self.url = url
        self.quality = quality
        self.record_format = record_format
        self.monitor_status = monitor_status
        self.skip_recording_date = None
        self.segment_record = segment_record
        self.segment_time = segment_time
        self.recording_strategy = "inherit"
        self.strategy_state = {}
        self.settings_lock = asyncio.Lock()
        self.custom_name = False
        self.custom_dir = False
        self.streamer_name = streamer_name
        self.scheduled_recording = scheduled_recording
        self.scheduled_start_time = scheduled_start_time
        self.monitor_hours = monitor_hours
        self.recording_dir = recording_dir
        self.enabled_message_push = enabled_message_push
        self.only_notify_no_record = only_notify_no_record
        self.flv_use_direct_download = flv_use_direct_download
        self.video_bitrate = video_bitrate
        self.platform_user_id = platform_user_id
        self.douyin_sec_uid = None
        self.kuaishou_profile_url = None
        self.kuaishou_wait_reason = None
        self.duplicate_names = []
        self.scheduled_time_range = None
        self.title = f"{streamer_name} - {self.quality}"
        self.speed = "X KB/s"
        self.is_live = False
        self.is_recording = False
        self.start_time = None
        self.manually_stopped = False
        self.force_stop = False
        self.stopping_in_progress = False
        self.stop_requested = False
        self.platform = None
        self.platform_key = None
        self.notified_live_start = False
        self.notified_live_end = False

        self.cumulative_duration = timedelta()  # Accumulated recording time
        self.last_duration = timedelta()  # Save the total time of the last recording
        self.display_title = self.title
        self.selected = False
        self.is_checking = False
        self.showed_checking_status = False
        self.status_info = None
        self.last_failure = None
        self.account_status = None
        self.account_banned_date = None
        self.live_title = None
        self.live_url = None
        self.detection_time = None
        self.loop_time_seconds = None
        self.use_proxy = None
        self.record_url = None
        self.preview_url = None

    @property
    def paused_today(self) -> bool:
        return self.skip_recording_date == date.today().isoformat()

    @property
    def banned_today(self) -> bool:
        return self.account_status == "user_banned" and self.account_banned_date == date.today().isoformat()

    @property
    def account_check_blocked(self) -> bool:
        return self.account_status == "user_deleted" or self.banned_today

    @property
    def has_pending_recording(self) -> bool:
        return self.strategy_state.get("url") == self.url or (self.is_live and bool(self.cumulative_duration))

    def next_detection_at(self, default_interval):
        now = datetime.now()
        started = datetime.combine(now.date(), self.detection_time) if self.detection_time else now
        if started > now:
            started -= timedelta(days=1)
        return started + timedelta(seconds=max(1, self.loop_time_seconds or default_interval))

    def to_dict(self):
        """Convert the Recording instance to a dictionary for saving."""
        return {
            "rec_id": self.rec_id,
            "url": self.url,
            "streamer_name": self.streamer_name,
            **({"custom_name": True} if self.custom_name else {}),
            **({"custom_dir": True} if self.custom_dir else {}),
            "record_format": self.record_format,
            "quality": self.quality,
            "segment_record": self.segment_record,
            "segment_time": self.segment_time,
            "recording_strategy": self.recording_strategy,
            **({"strategy_state": self.strategy_state} if self.strategy_state else {}),
            "monitor_status": self.monitor_status,
            "skip_recording_date": self.skip_recording_date,
            "scheduled_recording": self.scheduled_recording,
            "scheduled_start_time": self.scheduled_start_time,
            "monitor_hours": self.monitor_hours,
            "recording_dir": self.recording_dir,
            "enabled_message_push": self.enabled_message_push,
            "platform": self.platform,
            "platform_key": self.platform_key,
            "platform_user_id": self.platform_user_id,
            **({"douyin_sec_uid": self.douyin_sec_uid} if self.douyin_sec_uid else {}),
            **({"kuaishou_profile_url": self.kuaishou_profile_url} if self.kuaishou_profile_url else {}),
            "live_url": self.live_url,
            "account_status": self.account_status,
            **({"account_banned_date": self.account_banned_date} if self.account_banned_date else {}),
            "only_notify_no_record": self.only_notify_no_record,
            "flv_use_direct_download": self.flv_use_direct_download,
            "video_bitrate": self.video_bitrate,
        }

    @classmethod
    def from_dict(cls, data):
        """Create a Recording instance from a dictionary."""
        recording = cls(
            data.get("rec_id"),
            data.get("url"),
            data.get("streamer_name"),
            data.get("record_format"),
            data.get("quality"),
            data.get("segment_record"),
            data.get("segment_time"),
            data.get("monitor_status"),
            data.get("scheduled_recording"),
            data.get("scheduled_start_time"),
            data.get("monitor_hours"),
            data.get("recording_dir"),
            data.get("enabled_message_push"),
            data.get("only_notify_no_record"),
            data.get("flv_use_direct_download"),
            data.get("video_bitrate"),
            data.get("platform_user_id"),
        )
        recording.title = data.get("title", recording.title)
        recording.display_title = data.get("display_title", recording.title)
        recording.last_duration_str = data.get("last_duration")
        recording.platform = data.get("platform")
        recording.douyin_sec_uid = data.get("douyin_sec_uid")
        recording.kuaishou_profile_url = data.get("kuaishou_profile_url")
        recording.platform_key = data.get("platform_key")
        recording.live_url = data.get("live_url")
        recording.account_status = data.get("account_status")
        if recording.account_status == "user_deleted":
            recording.monitor_status = False
        elif recording.account_status == "user_banned":
            recording.account_banned_date = data.get("account_banned_date")
        recording.skip_recording_date = data.get("skip_recording_date")
        recording.recording_strategy = data.get("recording_strategy", "inherit")
        recording.strategy_state = data.get("strategy_state") or {}
        recording.custom_name = data.get("custom_name", False)
        recording.custom_dir = data.get("custom_dir", False)
        if recording.last_duration_str is not None:
            recording.last_duration = timedelta(seconds=float(recording.last_duration_str))
        return recording

    def fill_missing_identity(self, identity):
        changed = False
        for field in ("platform_user_id", "douyin_sec_uid"):
            if identity.get(field) and not getattr(self, field):
                setattr(self, field, identity[field])
                changed = True
        return changed

    def update_title(self, quality_info, prefix=None):
        """Helper method to update the title."""
        self.title = f"{self.streamer_name} - {quality_info}"
        self.display_title = f"{prefix or ''}{self.title}"

    def update(self, updated_info: dict):
        """Update the recording object with new information."""
        for attr, value in updated_info.items():
            if hasattr(self, attr):
                setattr(self, attr, value)
