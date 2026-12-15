import asyncio

import flet as ft

from ..base_page import PageBase


class LogsPage(PageBase):
    page_name = "logs"
    batch_size = 60

    async def load(self):
        language = self.app.language_manager.language
        self._ = language["recording_card"] | language["logs_page"]
        self.log = self.app.record_manager.log
        self.errors = ft.Checkbox(label=self._["errors_only"], value=False, on_change=self.show_latest)
        self.latest = ft.TextButton(
            self._["new_entries"], icon=ft.Icons.ARROW_UPWARD, visible=False, on_click=self.show_latest
        )
        self.rows = ft.ListView(expand=True, divider_thickness=1, on_scroll=self.on_scroll)
        self.empty = ft.Container(ft.Text(color=ft.Colors.ON_SURFACE_VARIANT), padding=16)
        self.panel = ft.Column(
            [
                ft.Row(
                    [
                        ft.Text(self._["title"], size=20, weight=ft.FontWeight.W_600),
                        self.latest,
                        self.errors,
                    ],
                    wrap=True,
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                ),
                ft.Text(self._["scope"], size=12, color=ft.Colors.ON_SURFACE_VARIANT),
                ft.Divider(height=1),
                self.empty,
                self.rows,
            ],
            expand=True,
            spacing=6,
        )
        self.content_area.controls = [ft.Container(self.panel, padding=16, expand=True)]
        self.at_top = True
        self.entries = []
        self.refresh()
        self.content_area.update()
        self.page.run_task(self.watch, self.rows)

    async def watch(self, rows):
        while True:
            await asyncio.sleep(0.5)
            if (
                self.app.current_page is not self
                or self.rows is not rows
                or not self.content_area.controls
                or self.app not in self.app.services.snapshot_bridges()
            ):
                return
            if self.revision != self.log.revision and not self.latest.visible:
                self.refresh()
                self.panel.update()

    def refresh(self):
        self.revision, entries = self.log.snapshot(self.errors.value)
        if not self.at_top:
            self.latest.visible = bool(entries and (not self.entries or entries[0] is not self.entries[0]))
            return
        self.latest.visible = False
        previous = self.entries
        self.entries = entries
        self.empty.content.value = self._["no_errors" if self.errors.value else "empty"]
        self.empty.visible = not entries
        cached = dict(zip(previous, self.rows.controls))
        self.rows.controls = [cached.get(entry) or self.row(entry) for entry in entries[: self.batch_size]]

    async def show_latest(self, _):
        self.at_top = True
        self.refresh()
        self.panel.update()
        await self.rows.scroll_to(offset=0)

    async def on_scroll(self, event):
        if event.control is not self.rows:
            return
        self.at_top = event.pixels <= 1
        if self.at_top and self.latest.visible:
            self.refresh()
            self.panel.update()
        elif event.max_scroll_extent - event.pixels < 300 and len(self.rows.controls) < len(self.entries):
            start = len(self.rows.controls)
            self.rows.controls.extend(self.row(entry) for entry in self.entries[start : start + self.batch_size])
            self.rows.update()

    def row(self, entry):
        color = {
            "live": ft.Colors.TEAL,
            "started": ft.Colors.GREEN,
            "resumed": ft.Colors.BLUE,
            "paused": ft.Colors.ORANGE,
            "complete": ft.Colors.TEAL,
            "error": ft.Colors.ERROR,
            "check_error": ft.Colors.ERROR,
        }.get(entry.event, ft.Colors.ON_SURFACE_VARIANT)
        details = []
        if entry.reason:
            details.append(self._.get(entry.reason, self._["LIVE_STATUS_CHECK_ERROR"]).format(detail=entry.detail))
        if entry.seconds is not None:
            minutes, seconds = divmod(entry.seconds, 60)
            hours, minutes = divmod(minutes, 60)
            details.append(f"{self._['total']} {hours:02}:{minutes:02}:{seconds:02}")
        name = entry.name or self._["unknown"]
        identity = f"{name} · {entry.platform}" if entry.platform else name
        heading = ft.Row(
            [
                ft.Container(
                    ft.Text(self._[entry.event], size=12, weight=ft.FontWeight.W_600),
                    bgcolor=ft.Colors.with_opacity(0.15, color),
                    padding=ft.Padding.symmetric(horizontal=8, vertical=3),
                    border_radius=6,
                ),
                ft.Text(identity, size=14, weight=ft.FontWeight.W_600, selectable=True, expand=True),
            ]
        )
        body = ft.Column([heading], spacing=5, expand=True)
        if details:
            body.controls.append(
                ft.Text("  ·  ".join(details), size=13, color=ft.Colors.ON_SURFACE_VARIANT, selectable=True)
            )
        return ft.Container(
            ft.Row(
                [
                    ft.Column(
                        [
                            ft.Text(entry.time.strftime("%H:%M:%S"), size=13, weight=ft.FontWeight.W_500),
                            ft.Text(entry.time.strftime("%m-%d"), size=11, color=ft.Colors.ON_SURFACE_VARIANT),
                        ],
                        spacing=2,
                        width=64,
                    ),
                    body,
                ],
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
            padding=ft.Padding.symmetric(vertical=10, horizontal=4),
        )
