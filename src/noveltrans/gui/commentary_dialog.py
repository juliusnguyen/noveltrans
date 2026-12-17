"""Preview and edit a video part's intro, channel commentary and notes between chapters
before rendering (140).

Shows the cached chapter summaries the AI works from, both scripts in editors (with a
length estimate against the 30–60 s / 2–3 min targets), and lets the user write them
with AI, rewrite one, re-summarise chapters, save hand edits and listen to either in the
part's own voice. Everything lands in the part's sidecars, which the next "Tạo video"
reuses as they are: a saved edit is never overwritten by the AI.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from noveltrans.tts import chapter_notes as N
from noveltrans.tts import commentary as C
from noveltrans.tts.commentary_pipeline import cached_summaries, read_scripts, save_script

# (key, heading, target seconds) — the targets the user chose for feature 140
PIECES = (
    ("intro", "Lời giới thiệu (đầu video)", (30, 60)),
    ("outro", "Bình luận của kênh (cuối video)", (120, 180)),
)


def length_note(text: str, target: tuple[int, int], speed: float = 1.0) -> str:
    """"1234 ký tự · ~1:22 (mục tiêu 2–3 phút)" for an editor's status line."""
    chars = len(text.strip())
    seconds = chars / (C.CHARS_PER_SECOND * (speed or 1.0))
    lo, hi = target
    goal = f"{lo}–{hi} giây" if hi < 120 else f"{lo // 60}–{hi // 60} phút"
    mark = "" if not chars or lo * 0.8 <= seconds <= hi * 1.2 else " ⚠️"
    return f"{chars} ký tự · ~{int(seconds) // 60}:{int(seconds) % 60:02d} (mục tiêu {goal}){mark}"


class CommentaryDialog(QDialog):
    """One part's intro / commentary: summaries, editors, AI and listen buttons."""

    def __init__(self, project, chapters, out_path: Path, *, title: str, novel_title: str,
                 channel: str, part_num: int | None, ai_params: dict, voice: str,
                 tts_settings: dict, notes_every: int = 0, with_commentary: bool = True,
                 notes_target: tuple[int, int] | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Lời giới thiệu & bình luận — {title}")
        self.resize(1100, 760)
        self.project = project
        self.chapters = list(chapters)
        self.out_path = Path(out_path)
        self.novel_title = novel_title
        self.channel = channel
        self.part_num = part_num
        self.ai_params = ai_params
        self.voice = voice
        self.tts_settings = tts_settings
        # the notes between chapters (0 = option off): the same groups the render plans
        self.notes_every = int(notes_every or 0)
        self.notes_target = N.clamp_target(notes_target or N.NOTE_TARGET_SECONDS)
        self.with_commentary = with_commentary
        self.notes_skip_last = with_commentary
        self.note_plan = [
            (N.note_key(g[0].index + 1, g[-1].index + 1),
             N.note_title(g[0].index + 1, g[-1].index + 1))
            for g in N.plan_groups(self.chapters, self.notes_every,
                                   skip_last=self.notes_skip_last)
        ] if self.notes_every else []
        self._worker = None
        self._closing = False
        self._saved: dict[str, str] = {}

        intro = QLabel(
            f"AI viết từ <b>tóm tắt các chương</b> bên trái. Sửa thoải mái rồi bấm "
            f"<b>Lưu</b> — bản đã lưu được giữ nguyên khi “Tạo video”, AI không viết đè. "
            f"Giọng đọc: <b>{_voice_name(voice)}</b>."
        )
        intro.setWordWrap(True)

        # -- summaries
        self.summary_table = QTableWidget(0, 2)
        self.summary_table.setHorizontalHeaderLabels(["Chương", "Tóm tắt"])
        self.summary_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents)
        self.summary_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Stretch)
        self.summary_table.verticalHeader().setVisible(False)
        self.summary_table.setWordWrap(True)
        self.summary_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.summary_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.resummarise_button = QPushButton("Tóm tắt lại chương đã chọn")
        self.resummarise_button.setToolTip(
            "Nhờ AI tóm tắt lại các chương đang chọn (khi bản tóm tắt chưa đúng). "
            "Sau đó bấm “Viết lại” để lời bình dùng bản tóm tắt mới.")
        self.resummarise_button.clicked.connect(self._resummarise)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("<b>Tóm tắt từng chương</b>"))
        left_layout.addWidget(self.summary_table, 1)
        left_layout.addWidget(self.resummarise_button)

        # -- editors
        self.editors: dict[str, QPlainTextEdit] = {}
        self.notes: dict[str, QLabel] = {}
        self.targets: dict[str, tuple[int, int]] = {}
        self.rewrite_buttons: dict[str, QPushButton] = {}
        self.listen_buttons: dict[str, QPushButton] = {}
        pieces = QWidget()
        pieces_layout = QVBoxLayout(pieces)
        pieces_layout.setContentsMargins(0, 0, 0, 0)
        for key, heading, target in PIECES:
            self._add_editor(pieces_layout, key, heading, target,
                             stretch=1 if key == "intro" else 2)
        if self.note_plan:
            notes_box = QWidget()
            notes_layout = QVBoxLayout(notes_box)
            for key, heading in self.note_plan:
                self._add_editor(notes_layout, key, heading, self.notes_target,
                                 height=130)
            notes_layout.addStretch(1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(notes_box)
            right = QTabWidget()
            right.addTab(pieces, "Giới thiệu & bình luận cuối")
            right.addTab(scroll, f"Bình luận chương ({len(self.note_plan)})")
            if not self.with_commentary:
                right.setCurrentIndex(1)
            self.tabs = right
        else:
            right = pieces
            self.tabs = None

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([420, 680])

        # -- bottom
        self.write_button = QPushButton("✨ Viết bằng AI")
        self.write_button.setToolTip(
            "Tóm tắt các chương còn thiếu và viết những đoạn chưa có (đoạn đã có thì giữ).")
        self.write_button.clicked.connect(lambda: self._run_scripts())
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.save_button = QPushButton("Lưu")
        self.save_button.clicked.connect(self._save)
        self.close_button = QPushButton("Đóng")
        self.close_button.clicked.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(self.write_button)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.save_button)
        bottom.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(splitter, 1)
        layout.addLayout(bottom)

        self._player = QMediaPlayer(self)
        self._output = QAudioOutput(self)
        self._player.setAudioOutput(self._output)
        self._player.playbackStateChanged.connect(lambda _s: self._update_state())
        self._playing: str = ""

        self._load_summaries()
        self._load_scripts()
        self._update_state()

    def _add_editor(self, layout, key: str, heading: str, target, *, stretch: int = 0,
                    height: int | None = None) -> None:
        edit = QPlainTextEdit()
        if height:
            edit.setMinimumHeight(height)
        note = QLabel("")
        rewrite = QPushButton("✨ Viết lại")
        rewrite.setToolTip("Nhờ AI viết lại đoạn này từ các bản tóm tắt.")
        rewrite.clicked.connect(lambda _=False, k=key: self._run_scripts(rewrite=(k,)))
        listen = QPushButton("🔊 Nghe thử")
        listen.setToolTip("Lưu rồi đọc đoạn này bằng giọng của truyện (lần đầu phải "
                          "tải model giọng, mất một lúc).")
        listen.clicked.connect(lambda _=False, k=key: self._listen(k))
        edit.textChanged.connect(lambda k=key, t=target: self._on_text_changed(k, t))
        row = QHBoxLayout()
        row.addWidget(note, 1)
        row.addWidget(rewrite)
        row.addWidget(listen)
        layout.addWidget(QLabel(f"<b>{heading}</b>"))
        layout.addWidget(edit, stretch)
        layout.addLayout(row)
        self.editors[key], self.notes[key], self.targets[key] = edit, note, target
        self.rewrite_buttons[key], self.listen_buttons[key] = rewrite, listen

    # ------------------------------------------------------------------ state

    def _load_summaries(self) -> None:
        rows = cached_summaries(self.project, self.chapters)
        self.summary_table.setRowCount(len(rows))
        for r, (idx, label, summary) in enumerate(rows):
            head = QTableWidgetItem(label)
            head.setData(Qt.ItemDataRole.UserRole, idx)
            self.summary_table.setItem(r, 0, head)
            self.summary_table.setItem(r, 1, QTableWidgetItem(
                summary if summary else "— chưa tóm tắt —"))
        self.summary_table.resizeRowsToContents()

    def _load_scripts(self) -> None:
        scripts = read_scripts(self.out_path)
        for key, _heading in self.note_plan:
            path = C.sidecar(self.out_path, f".{key}.txt")
            scripts[key] = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        self._saved = dict(scripts)
        for key, edit in self.editors.items():
            edit.setPlainText(scripts[key])

    def _dirty(self, key: str) -> bool:
        return self.editors[key].toPlainText().strip() != self._saved.get(key, "")

    def _on_text_changed(self, key: str, target) -> None:
        text = self.editors[key].toPlainText()
        speed = float(self.tts_settings.get("speed") or 1.0)
        note = length_note(text, target, speed) if text.strip() else "Chưa có — bấm “Viết bằng AI”."
        self.notes[key].setText(note + (" · chưa lưu" if self._dirty(key) else ""))
        self._update_state()

    def _update_state(self) -> None:
        busy = self._worker is not None
        playing = self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        for key in self.editors:
            has = bool(self.editors[key].toPlainText().strip())
            self.rewrite_buttons[key].setEnabled(not busy)
            self.listen_buttons[key].setEnabled(not busy and has)
            self.listen_buttons[key].setText(
                "⏹ Dừng" if playing and self._playing == key else "🔊 Nghe thử")
            self.editors[key].setReadOnly(busy)
        self.write_button.setEnabled(not busy)
        self.resummarise_button.setEnabled(not busy)
        self.save_button.setEnabled(not busy and any(self._dirty(k) for k in self.editors))

    # ------------------------------------------------------------------ actions

    def _save(self) -> bool:
        for key, edit in self.editors.items():
            text = edit.toPlainText().strip()
            if text and self._dirty(key):
                save_script(self.out_path, key, text)
                self._saved[key] = text
        for key, target in self.targets.items():
            self._on_text_changed(key, target)
        self.status.setText("✅ Đã lưu — lần “Tạo video” tới sẽ dùng đúng nội dung này.")
        return True

    def _start(self, worker) -> None:
        self._player.stop()
        self._worker = worker
        worker.progress.connect(self.status.setText)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_worker_finished)
        self._update_state()
        worker.start()

    def _common(self) -> dict:
        return dict(
            novel_title=self.novel_title, channel=self.channel, part_num=self.part_num,
            ai_params=self.ai_params, voice=self.voice, tts_settings=self.tts_settings,
            with_commentary=self.with_commentary, notes_every=self.notes_every,
            notes_skip_last=self.notes_skip_last, notes_target=self.notes_target,
        )

    def _run_scripts(self, rewrite: tuple[str, ...] = (), refresh: tuple[int, ...] = ()) -> None:
        from noveltrans.gui.workers import CommentaryPreviewWorker

        for key in rewrite:
            if self._dirty(key) and QMessageBox.question(
                self, "Viết lại", "Đoạn này có chỉnh sửa chưa lưu — bỏ chúng và để AI "
                "viết lại?") != QMessageBox.StandardButton.Yes:
                return
        # Saved hand edits stay unless rewritten; unsaved ones elsewhere are saved first
        # so a reload after the AI run does not lose them.
        for key in self.editors:
            if key not in rewrite and self._dirty(key) and self.editors[key].toPlainText().strip():
                save_script(self.out_path, key, self.editors[key].toPlainText())
                self._saved[key] = self.editors[key].toPlainText().strip()
        self.status.setText("✨ Đang nhờ AI…")
        worker = CommentaryPreviewWorker(
            self.project.path, [c.index for c in self.chapters], self.out_path,
            job="scripts", rewrite=rewrite, refresh_chapters=refresh, parent=self,
            **self._common(),
        )
        worker.scripts_ready.connect(self._on_scripts_ready)
        self._start(worker)

    def _resummarise(self) -> None:
        rows = sorted({i.row() for i in self.summary_table.selectedIndexes()})
        if not rows:
            self.status.setText("Chọn (bôi đen) các chương cần tóm tắt lại trước.")
            return
        refresh = tuple(self.summary_table.item(r, 0).data(Qt.ItemDataRole.UserRole)
                        for r in rows)
        self._run_scripts(refresh=refresh)

    def _listen(self, key: str) -> None:
        from noveltrans.gui.workers import CommentaryPreviewWorker

        if (self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                and self._playing == key):
            self._player.stop()
            return
        text = self.editors[key].toPlainText().strip()
        if not text:
            return
        if self._dirty(key):
            save_script(self.out_path, key, text)
            self._saved[key] = text
            self._on_text_changed(key, self.targets[key])
        self.status.setText("🎙️ Đang đọc…")
        worker = CommentaryPreviewWorker(
            self.project.path, [c.index for c in self.chapters], self.out_path,
            job="narrate", key=key, parent=self, **self._common(),
        )
        worker.audio_ready.connect(self._on_audio_ready)
        self._start(worker)

    # ------------------------------------------------------------------ results

    def _on_scripts_ready(self, scripts: dict) -> None:
        self._load_summaries()
        for key, text in scripts.items():
            if key in self.editors:
                self._saved[key] = (text or "").strip()
                self.editors[key].setPlainText(self._saved[key])
        self.status.setText("✅ Xong. Đọc lại, sửa nếu cần rồi bấm Lưu, hoặc “🔊 Nghe thử”.")

    def _on_audio_ready(self, key: str, wav: str) -> None:
        self.status.setText("🔊 Đang phát…")
        self._playing = key
        self._player.setSource(QUrl.fromLocalFile(wav))
        self._player.play()

    def _on_failed(self, message: str) -> None:
        if not self._closing:
            self._load_summaries()  # the chapters summarised before the failure
            self.status.setText(f"⚠️ {message}")

    def _on_worker_finished(self) -> None:
        self._worker = None
        if self._closing:
            super().reject()
            return
        self._update_state()

    def reject(self) -> None:
        self._player.stop()
        if self._worker is not None:
            # never destroy a running thread: ask it to stop, close once it reports back
            self._closing = True
            self._worker.cancel()
            self.status.setText("Đang dừng…")
            self.close_button.setEnabled(False)
            return
        if any(self._dirty(k) and self.editors[k].toPlainText().strip() for k in self.editors):
            answer = QMessageBox.question(
                self, "Chưa lưu", "Có chỉnh sửa chưa lưu. Lưu trước khi đóng?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            if answer == QMessageBox.StandardButton.Save:
                self._save()
        super().reject()


def _voice_name(voice: str) -> str:
    try:
        from noveltrans.gui.widgets import voice_display_name

        return voice_display_name(voice)
    except Exception:  # noqa: BLE001 — a label only
        return voice
