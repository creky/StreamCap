from ..base import FFmpegCommandBuilder

STREAMABLE_MP4_MOVFLAGS = "+frag_keyframe+empty_moov+default_base_moof"


class MP4CommandBuilder(FFmpegCommandBuilder):
    def build_command(self) -> list[str]:
        # Keep decode timestamps for B-frames and fill audio gaps while the stream is still available.
        command = self._get_basic_ffmpeg_command(input_flags="+discardcorrupt+genpts")
        command.extend([
            "-map", "0:v:0", "-map", "0:a:0?", *self._get_video_codec_options(),
            "-c:a", "aac", "-ac", "2", "-af", "aresample=48000:async=1:first_pts=0,apad",
            "-shortest", "-flags", "+global_header",
        ])
        if self.segment_record:
            command.extend([
                "-f", "segment",
                "-segment_time", str(self.segment_time),
                "-segment_format", "mp4",
                # Flush complete fragments even if a blocked HLS reader prevents a clean shutdown.
                "-segment_format_options",
                f"movflags={STREAMABLE_MP4_MOVFLAGS}:video_track_timescale=90000:flush_packets=1",
                "-reset_timestamps", "1",
            ])
        else:
            command.extend(["-f", "mp4", "-movflags", STREAMABLE_MP4_MOVFLAGS, "-video_track_timescale", "90000"])
        command.append(self.full_path)
        return command
