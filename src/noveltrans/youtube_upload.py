"""Upload rendered part-videos to YouTube by driving YouTube Studio in a real browser.

The Video tab already writes everything an upload needs next to each part
(`<name>.mp4`, `.title.txt`, `.txt` description, `.tags.txt`, `.jpg` thumbnail) —
each part in its own subfolder precisely so one video can be uploaded without
hunting through the others. This module is the last mile: it fills Studio's upload
form with those files instead of the user doing it by hand.

Design choices (see changes/033-VIDEO-UPLOAD-AUTOMATION):
  * **Browser automation, not the Data API.** No OAuth app, no client secret, no
    10 000-unit daily quota (an API upload costs 1600 — six videos a day and you're
    done). The trade is fragility: Studio's DOM is A/B tested and localized, so every
    selector lives in the constants block below, grouped by step, ready to retune.
  * Playwright drives a *dedicated, persistent* profile — separate from the user's
    everyday browser — that they sign into once via `open_login()`. Google's login
    flow is far more hostile to automation than Discord's, so the sign-in is always
    manual in a visible window; we only ever *reuse* the resulting session.
  * `upload_batch` opens ONE browser for a whole run of parts. Studio's bot checks
    notice a login-upload-quit cycle repeated per video, and the launch itself costs
    seconds.

`update_thumbnail_batch` (feature 034) is the one flow that does *not* upload: it drives
Studio's standalone **video edit page** to replace the cover of a video that is already
on the channel, for when the cover is re-cut after publishing. It is also the one flow
where a missing thumbnail input is fatal rather than a shrug — see `_send_thumbnail`.

**Never double-publish.** A part's upload state is a sidecar next to its `.mp4`
(`<name>.upload.json`), written *before* the file is handed to Studio and updated as
soon as the draft's video id is known. Anything already `published` is skipped. See
`read_upload_state` for the state machine and the failure window that remains.

Note: automating Studio is against YouTube's ToS on paper, the same way
`discord_unlock` is against Discord's. Keep runs human-paced and low-frequency.

Playwright is an optional dependency (`pip install 'noveltrans[browser]'` then
`playwright install chromium`); it is imported lazily so the core app runs without it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from noveltrans.browser import BrowserUnavailableError
from noveltrans.browser import close as _close_browser
from noveltrans.browser import launch_persistent_context, require_playwright
from noveltrans.storage.library import DEFAULT_LIBRARY_DIR

# -- Studio selectors ---------------------------------------------------------
#
# Kept here, grouped by the step that uses them, so they're easy to retune when
# Studio's DOM drifts — which it does, constantly. Two rules held throughout:
#   1. Prefer `#id` on Studio's own `ytcp-*` / `tp-yt-paper-*` custom elements.
#      Those ids are wired to Polymer bindings and survive redesigns and — the part
#      that matters here — are the SAME whether Studio renders in Vietnamese or
#      English. Playwright's CSS engine pierces their open shadow roots for free.
#   2. Where only text will do, match Vietnamese *and* English: we don't control
#      the account's Studio language and can't assume the app's own locale matches.

# `?hl=vi` pins Studio's UI language. That collapses the localisation problem to one
# known language *and* one known date format, which matters most for the schedule
# pickers. It's a request, not a guarantee — an account-level language setting can win —
# so `_page_is_vietnamese` still reads the truth off the DOM rather than trusting this.
_UPLOAD_URL = "https://www.youtube.com/upload?hl=vi"  # redirects into Studio's dialog
_STUDIO_HOME = "https://studio.youtube.com/?hl=vi"
# Google bounces a logged-out profile to accounts.google.com (sometimes via a
# youtube.com/signin hop).
_LOGGED_OUT_URL_RE = re.compile(r"accounts\.google\.com|youtube\.com/signin")
_LOGGED_IN_URL_RE = re.compile(r"studio\.youtube\.com/channel/")

# step 1 — file + details
_DIALOG_SEL = "ytcp-uploads-dialog"
# Studio stamps the dialog with the pane it is showing: SELECT_FILES → DETAILS →
# MONETIZATION/CHECKS/VISIBILITY. A language-independent enum straight from Studio's own
# state machine, and the only honest way to tell "the file was accepted" from "still on
# the drop pane" — the dialog element itself is a zero-size wrapper that Playwright
# always reports as hidden, so visibility says nothing.
_DIALOG_STEP_ATTR = "workflow-step"
_STEP_SELECT_FILES = "SELECT_FILES"
# Tried in order, widest-net last. `input[type=file]` is plain HTML and cannot be
# renamed or shadowed away, so it is the one that always works — the narrower forms are
# only there to avoid grabbing an unrelated input if Studio ever ships two.
# (An over-specific selector here is what made the first live run stall on the empty
# "Drag and drop video files" dialog: the element names had drifted.)
_FILE_INPUT_SELS = (
    "ytcp-uploads-dialog input[type='file']",
    "ytcp-uploads-file-picker input[type='file']",
    "input[type='file']",
)
# Fallback path: click Studio's own button and catch the OS file chooser Playwright
# intercepts. Slower and text-dependent, but it doesn't care where the input hides.
_SELECT_FILES_SEL = "ytcp-button#select-files-button, #select-files-button"
_SELECT_FILES_TEXTS = ("Chọn tệp", "Select files")
_TITLE_SEL = "#title-textarea #textbox"
_DESCRIPTION_SEL = "#description-textarea #textbox"
# The dialog holds several file inputs (video, thumbnail, subtitles); scope to the
# thumbnail editor or we'd hand the .jpg to the video uploader.
_THUMBNAIL_INPUT_SEL = "ytcp-thumbnails-compact-editor input[type='file'], #file-loader"

# step 1 — playlist
_PLAYLIST_TRIGGER_SEL = "ytcp-video-metadata-playlists ytcp-text-dropdown-trigger"
_PLAYLIST_SEARCH_SEL = "#search-input input, ytcp-playlist-dialog #search-input input"
_PLAYLIST_ITEM_SEL = "ytcp-checkbox-group ytcp-ve, #items ytcp-checkbox-group ytcp-ve"
_PLAYLIST_NEW_SEL = "ytcp-playlist-dialog #create-playlist-button, #create-playlist-button"
_PLAYLIST_NEW_TITLE_SEL = "#create-playlist-form #title-input textarea, #playlist-title-input textarea"
_PLAYLIST_NEW_CREATE_TEXTS = ("Tạo", "Create")
_PLAYLIST_NEW_TEXTS = ("New playlist", "Danh sách phát mới", "Tạo danh sách phát mới")
_PLAYLIST_DONE_TEXTS = ("Xong", "Done")
# `_set_playlist` is best-effort (see its docstring) and each of its lookups used to wait
# the full `_STEP_WAIT_MS` (30s). Stacked across several sequential lookups (trigger,
# search box, new-playlist button, title box), a picker whose DOM has drifted could sit
# for well over a minute before silently giving up — which is what a human watching the
# run sees as it "freezing" on the playlist step. A shorter, dedicated timeout here fails
# fast instead; the trade is only relevant when Studio itself is unusually slow to render,
# and this feature is expendable (a video with no playlist) if that costs an occasional
# false skip.
_PLAYLIST_STEP_WAIT_MS = 10_000

# step 1 — audience + the "Hiện thêm" panel (tags, language)
_MADE_FOR_KIDS_NO_SEL = "tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']"
_SHOW_MORE_SEL = "#toggle-button, ytcp-button#toggle-button"
_TAGS_INPUT_SEL = "#tags-container #text-input, ytcp-form-input-container#tags-container input"
_LANGUAGE_TRIGGER_SEL = "#language-container ytcp-text-dropdown-trigger, #language-container"
_LANGUAGE_SEARCH_SEL = "#search-input input, tp-yt-paper-dialog #search-input input"
# `tp-yt-paper-icon-item` measured live; the plain `paper-item` forms are kept for the
# upload dialog, which may still use them.
_LANGUAGE_ITEM_SEL = (
    "tp-yt-paper-icon-item, tp-yt-paper-item, ytcp-text-menu tp-yt-paper-item"
)
# Studio lists the language under its *own* name in a Vietnamese UI and under the
# English name otherwise; accept either.
_VIETNAMESE_TEXTS = ("Tiếng Việt", "Vietnamese")

# step 2/3/4 — navigation
_NEXT_SEL = "#next-button"
_NEXT_TEXTS = ("Tiếp", "Tiếp theo", "Next")

# step 2/3 — monetization + ad suitability (feature 117)
# Only YPP channels get these panes. The pane is told apart by `workflow-step` first; the
# heading text is the fallback when the enum is empty or one we have not seen. The
# monetization controls are probed (below); the ad-suitability pane is still UNVERIFIED
# (see changes/117-YOUTUBE-MONETIZATION).
_STEP_VISIBILITY_RE = re.compile(r"VISIBILITY|REVIEW", re.IGNORECASE)
_STEP_MONETIZATION_RE = re.compile(r"MONETI", re.IGNORECASE)
_STEP_AD_SUITABILITY_RE = re.compile(r"RATING|SUITAB|QUESTIONNAIRE|SELF_CERT", re.IGNORECASE)
_MONETIZATION_HEADING_TEXTS = ("Kiếm tiền", "Monetization", "Monetisation")
_AD_SUITABILITY_HEADING_TEXTS = ("Mức độ phù hợp với quảng cáo", "Ad suitability")
# Probed live 2026-11-30 (video edit page, same component as the upload wizard):
#   ytcp-video-metadata-monetization > ytcp-form-input-container#m10n-container
#     > div#outer > div#child-input > ytcp-video-monetization  (reads "Off"/"On")
# Clicking it opens ytcp-video-monetization-edit-dialog with tp-yt-paper-radio-button
# #radio-on[name=ON] / #radio-off[name=OFF] and ytcp-button#save-button "Done" (disabled
# until the choice changes) / #cancel-button. `#child-input` is the PARENT of
# ytcp-video-monetization — the first guess had it the other way round and matched nothing.
_MONETIZATION_TRIGGER_SEL = (
    "ytcp-video-metadata-monetization #child-input, #m10n-container #child-input, "
    "ytcp-video-monetization"
)
_MONETIZATION_ON_SEL = (
    "ytcp-video-monetization-edit-dialog #radio-on, tp-yt-paper-radio-button#radio-on, "
    "tp-yt-paper-radio-button[name='ON']"
)
# Exact-match only (`:text-is`): "Bật" and "On" are substrings of far too many labels.
_MONETIZATION_ON_TEXTS = ("Bật", "On")
_MONETIZATION_DONE_SEL = "ytcp-video-monetization-edit-dialog #save-button, #save-button"
_MONETIZATION_DONE_TEXTS = ("Xong", "Done")
# Read-back of the trigger's label once the popup has closed.
_MONETIZATION_ON_RE = re.compile(r"^\s*(bật|on)\b", re.IGNORECASE)
_AD_NONE_OF_ABOVE_TEXTS = (
    "Không có nội dung nào ở trên", "Không có mục nào ở trên", "None of the above",
)
_AD_SUBMIT_SEL = "#submit-questionnaire-button, ytcp-button#submit-questionnaire-button"
_AD_SUBMIT_TEXTS = ("Gửi điểm xếp hạng", "Gửi xếp hạng", "Submit rating")
_WIZARD_MAX_STEPS = 6
_PANE_MONETIZATION = "monetization"
_PANE_AD_SUITABILITY = "ad_suitability"
_PANE_VISIBILITY = "visibility"
_PANE_OTHER = "other"

# step 4 — visibility
_VISIBILITY_RADIOS = {
    "public": "tp-yt-paper-radio-button[name='PUBLIC']",
    "unlisted": "tp-yt-paper-radio-button[name='UNLISTED']",
    "private": "tp-yt-paper-radio-button[name='PRIVATE']",
}
_SCHEDULE_RADIO_SEL = "#schedule-radio-button, tp-yt-paper-radio-button[name='SCHEDULE']"
_DATE_TRIGGER_SEL = "#datepicker-trigger, ytcp-datetime-picker #datepicker-trigger"
_DATE_INPUT_SEL = "ytcp-date-picker tp-yt-paper-input input, #datepicker-trigger input"
_TIME_INPUT_SEL = "#time-of-day-container input, ytcp-time-of-day-picker input"
# Members-only → public lives in Studio's "Schedule" accordion, under the visibility step
# (probed live 2026-11-20). The header is labelled 'Schedule' (en) or 'Lên lịch' (vi).
_SCHEDULE_HEADER_TEXTS = ("Lên lịch", "Schedule")
_PUBLISH_FROM_MEMBERS_SEL = "tp-yt-paper-radio-button[name='PUBLISH_FROM_SPONSORS_ONLY']"
_DONE_SEL = "#done-button"
_PUBLISH_TEXTS = ("Xuất bản", "Lên lịch", "Lưu", "Publish", "Schedule", "Save")
# What Studio puts up after a successful publish — either the share sheet or the
# "still processing" notice, depending on how far encoding got.
_CONFIRM_DIALOG_SEL = (
    "ytcp-video-share-dialog, ytcp-uploads-still-processing-dialog, "
    "ytcp-uploads-video-processed-dialog"
)
# A different gate, BEFORE publish even takes: if YouTube's automatic copyright/policy
# scan hasn't cleared yet, clicking Xuất bản/Publish puts up "We're still checking your
# content" instead of committing. Left unhandled, the upload dialog just sits there until
# _finish's wait loop times out. Matched by heading text, not a component selector, since
# this dialog's markup isn't worth pinning to a fragile Studio class name. English heading
# only: the Vietnamese heading was never observed, so the gate is detected through the
# bilingual "Publish anyway" button as well (see `_gate_showing`).
# `:visible` keeps hidden copies of the text elsewhere in the DOM out of the match.
_STILL_CHECKING_GATE_SEL = ':text("still checking your content"):visible'
# The button that pushes the publish through the gate. Matched by exact label, never by
# DOM position: the dialog also carries "Got it", which only dismisses it without
# publishing. Clicking that instead is what made the run stall (feature 110).
_PUBLISH_ANYWAY_SEL = (
    ':text-is("Publish anyway"):visible, :text-is("Vẫn xuất bản"):visible, '
    ':text-is("Cứ xuất bản"):visible'
)
# The Members→public gate offers only this button, and clicking it lets that publish
# continue (seen live 2026-11-20). Used only as the fallback when the gate has no
# "Publish anyway", so the public gate is still never dismissed by it.
_GOT_IT_SEL = ':text-is("Got it"):visible, :text-is("Đã hiểu"):visible'
# After "Publish anyway", how long the gate may linger before it counts as re-shown.
# Studio can keep the heading mounted while the publish request is still processing.
_GATE_CLEAR_WAIT_MS = 10_000

# the draft's public link, available minutes before processing finishes
_VIDEO_URL_SEL = "#share-url, ytcp-video-info a[href*='youtu.be'], a.video-url-fadeable"
_VIDEO_ID_RE = re.compile(r"(?:youtu\.be/|watch\?v=|/video/)([A-Za-z0-9_-]{11})")

# Studio's own progress line ("Đang tải lên 45%…" / "Uploading 45%…" / "Đã xử lý xong").
_PROGRESS_SEL = ".progress-label, ytcp-video-upload-progress .progress-label"
# Bytes still moving. Anything about *processing* or *checks* happens after the transfer,
# so those mean the file is safely on YouTube and we may publish and move on.
_UPLOADING_RE = re.compile(r"đang tải lên|uploading", re.IGNORECASE)
_TRANSFER_DONE_RE = re.compile(
    r"tải lên xong|đã tải lên|tải lên hoàn tất|đang xử lý|đã xử lý|kiểm tra|"
    r"upload complete|uploaded|processing|checks",
    re.IGNORECASE,
)
_PERCENT_RE = re.compile(r"(\d+)\s*%")

# -- video edit page (feature 034: replace the thumbnail of a published video) --
#
# A different Studio surface from the upload dialog: the standalone edit page, chosen
# because it has an explicit save affordance. `#save` is disabled while there is nothing
# to save, which makes it a language-independent TWO-WAY signal — it going *enabled*
# proves Studio took the image, it going *disabled* proves the save landed. The
# thumbnail control inside the upload dialog has no save of its own; it only commits
# when the whole dialog does, which no longer exists once the video is published.
#
# Like the upload selectors above, NONE of these have been verified against a live
# channel. They are written so that drift stops the run and names the step, never so
# that it quietly reports success: this flow's only output is the thumbnail, so a
# skipped step would be a lie.
_EDIT_URL = "https://studio.youtube.com/video/{video_id}/edit?hl=vi"

# -- subtitles surface (044) ---------------------------------------------------
#
# The THIRD Studio surface this module drives, and unverified like the others. Two lessons
# from 039 are built in from the start rather than after three failed live runs:
#   * several URL shapes are tried and the DOM decides, because a wrong Studio URL renders
#     an error page rather than failing the navigation;
#   * nothing gates on a guessed container element. The gate is the file input, which is
#     what the step actually needs and is plain HTML that cannot be renamed away.
# The plain form first: measured live, `?hl=vi` does NOT localise this page (it rendered
# in English regardless), so it adds a variable and buys nothing.
_SUBTITLE_URLS = (
    "https://studio.youtube.com/video/{video_id}/translations",
    "https://studio.youtube.com/video/{video_id}/translations?hl=vi",
    "https://studio.youtube.com/video/{video_id}/subtitles",
)
# Getting from the page to a file chooser. Studio nests this behind a language row, an
# "Add"/"Thêm" affordance and an "Upload file" menu item, and the exact shape differs by
# whether the video already has a track. Each is tried and a miss is not fatal on its own —
# only failing to reach a file input is.
# MEASURED on the post-gate page (see scripts/diagnose_subtitles.py):
#   labels present -> "Edit subtitles | Upload manual | Add language"
# "Upload file" — what four rounds of guessing assumed — does not exist.
_SUB_ADD_TEXTS = ("Add language", "Thêm ngôn ngữ", "Thêm", "Add")
_SUB_UPLOAD_TEXTS = (
    "Upload manual", "Tải lên thủ công", "Tải tệp lên", "Tải file lên", "Upload file",
)
# The dialog "Upload manual" opens: a timing choice, then Continue, then a file input.
# Our .srt carries timings, so "With timing" is the correct branch — "Without timing"
# would make YouTube re-align the text by speech recognition and discard the exact
# boundaries feature 040 went to some trouble to capture.
_SUB_WITH_TIMING_TEXTS = ("With timing", "Có mã thời gian", "Có thời gian")
_SUB_CONTINUE_TEXTS = ("Continue", "Tiếp tục")
_SUB_VIETNAMESE_TEXTS = ("Tiếng Việt", "Vietnamese")
# The gate seen on the first live run: a video with no language set shows a "Set language"
# dropdown and a Confirm button INSTEAD of the subtitles table. Nothing can be uploaded
# until it is answered, and it is a dropdown rather than a button — so the click-through
# ladder had nothing to hit and reported "no file input" for a page that was working fine.
# MEASURED against a live channel (scripts/diagnose_subtitles.py), not guessed:
#   :text("Set language") -> span.dropdown-trigger-text < div.left-container
#                            < ytcp-dropdown-trigger < ytcp-text-dropdown-trigger#trigger
_SUB_LANG_GATE_SEL = (
    "ytcp-text-dropdown-trigger#trigger, ytcp-text-dropdown-trigger, "
    "#video-language-select, ytcp-form-select#language, #language-select"
)
_SUB_LANG_GATE_TEXTS = ("Set language", "Đặt ngôn ngữ", "Video language", "Ngôn ngữ video")
_SUB_CONFIRM_TEXTS = ("Confirm", "Xác nhận")
# The one structural handle on the whole flow: an `input[type=file]` is plain HTML.
# All four are scoped to the DIALOG. The page-wide `input[type=file]` that used to close
# this list was the first live hang: Studio's app shell carries its own file inputs, a
# page-wide match landed on one of those, `set_input_files` succeeded silently against the
# wrong element, and the flow walked on to Continue believing the file was in.
_SUB_FILE_INPUT_SELS = (
    "ytcp-uploads-file-picker input[type='file']",
    "tp-yt-paper-dialog input[type='file']",
    "ytcp-dialog input[type='file']",
    "[role='dialog'] input[type='file']",
)
# How long to hold the file-chooser interception open around the Continue click. Only the
# fallback path pays this, and it must not be `_STEP_WAIT_MS`: a run that already fed the
# input directly would sit here for 30s per part waiting for a window that never opens.
_SUB_CHOOSER_WAIT_MS = 15_000
# MEASURED live: the upload leaves a DRAFT and Studio toasts "Vietnamese subtitles
# uploaded". Publishing is a second surface reached through the row's "Edit subtitles".
_SUB_EDIT_TEXTS = ("Edit subtitles", "Chỉnh sửa phụ đề", "Sửa phụ đề", "Edit")
# One row per language. `tr` / `[role=row]` are plain HTML/ARIA and outlive renames.
_SUB_ROW_SEL = "ytcp-video-row, ytcp-table-row, tr, [role='row']"
# Publish first, always: "Lưu"/"Save" in the caption editor keeps the draft a draft.
_SUB_PUBLISH_TEXTS = ("Xuất bản", "Publish", "Lưu", "Save", "Xong", "Done")
# MEASURED live: Publish on a still-loading editor publishes an EMPTY track and Studio
# answers "no subtitles". Long, because being slow here costs a minute and being early
# costs the track. A loaded editor has a text box and two timestamp boxes per cue, so three
# filled fields is well under one cue and far above the list page's zero.
_SUB_EDITOR_WAIT_MS = 60_000
_SUB_EDITOR_MIN_FIELDS = 3
_SUB_EDITOR_SETTLE_MS = 2_000
# Studio shows the track's state in the subtitles table. "Đã xuất bản"/"Published" is the
# only value that means a viewer can turn the captions on.
_SUB_PUBLISHED_TEXTS = ("Đã xuất bản", "Published")
# Same rows as `_SUB_ROW_SEL`: the state is a cell inside the language row, and a check
# that misses it fails a part whose captions are already live.
_SUB_STATE_SEL = f"{_SUB_ROW_SEL}, #status, .status"

_SUBTITLE_PAGE_WAIT_MS = 45_000
_BETWEEN_SUBTITLES_MS = 5_000
# The metadata editor mounting is how we know the id resolved to a real video on this
# channel — a deleted or foreign id bounces to the video list instead.
_EDIT_PAGE_SEL = "ytcp-video-metadata-editor, #metadata-container, ytcp-uploads-details"
# Same component the upload dialog renders (see `_THUMBNAIL_INPUT_SEL`), widest net
# last — the first live run of 033 stalled because only narrow `ytcp-*` forms were tried.
_EDIT_THUMBNAIL_INPUT_SELS = (
    "ytcp-thumbnails-compact-editor input[type='file']",
    "ytcp-video-thumbnail-editor input[type='file']",
    "#file-loader",
    "ytcp-video-metadata-editor input[type='file']",
)
_EDIT_THUMBNAIL_BUTTON_SEL = (
    "#still-picker-upload-button, ytcp-thumbnails-compact-editor #upload-button"
)
_EDIT_THUMBNAIL_TEXTS = ("Tải file lên", "Tải tệp lên", "Upload file", "Upload thumbnail")
_SAVE_SEL = "#save, ytcp-button#save, ytcp-button#save-button"
# The title box on the edit page. Same `#title-textarea` the upload dialog uses; the
# `ytcp-video-title` form is the one some Studio builds mount on the edit page instead.
_EDIT_TITLE_SEL = "#title-textarea #textbox, ytcp-video-title #textbox"
_MAX_TITLE_CHARS = 100  # YouTube's hard limit
_SAVE_TEXTS = ("Lưu", "Save")
# Studio's post-save toast. Secondary confirmation only: the primary one is `#save`
# going back to disabled, which needs no text matching at all.
_TOAST_SEL = "ytcp-toast, tp-yt-paper-toast, ytcp-snackbar, #notification-text"
_SAVED_RE = re.compile(r"đã lưu|lưu thay đổi|saved|changes saved", re.IGNORECASE)
_SAVE_ERROR_RE = re.compile(
    r"không thể|thất bại|lỗi|quá lớn|không hợp lệ|error|failed|too large|invalid",
    re.IGNORECASE,
)
# Navigating away with an unsaved change puts up Studio's own confirmation. In a batch
# that lands between parts, so it must be cleared or one failed part blocks every
# remaining one behind a modal nobody sees.
_DISCARD_DIALOG_SEL = "ytcp-confirmation-dialog, tp-yt-paper-dialog#dialog"
_DISCARD_TEXTS = ("Loại bỏ", "Bỏ thay đổi", "Discard", "Discard changes")

# -- timings ------------------------------------------------------------------
# Studio is slow and network-bound; these are deliberately generous. A part-video is
# often > 1 GB, so the *upload* wait is measured in tens of minutes, not seconds.
_DIALOG_WAIT_MS = 60_000  # upload dialog to appear after navigating
_STEP_WAIT_MS = 30_000  # any single control to become interactive
_UPLOAD_WAIT_MS = 4 * 3600_000  # file bytes to finish going up (4h ceiling)
_UPLOAD_POLL_MS = 2_000
_TYPE_DELAY_MS = 8  # for short fields; long text goes in via insert_text (see _fill_box)
_SETTLE_MS = 600  # let Polymer re-render between steps
# How far ahead of "now" the first scheduled publish must sit. A part is often several
# GB; by the time it has transferred, a 5-minute lead is in the past and YouTube refuses.
_MIN_SCHEDULE_LEAD = timedelta(minutes=15)
# Members-only → public: part k (1-based) goes public this many days × k after launch.
PUBLIC_SWITCH_DAYS = 3
# The switch lands at this fixed local time every day, not at the launch's clock time.
PUBLIC_SWITCH_HOUR = 19
# Between parts in a batch: cheap, and the main thing separating "automation" from
# "hammering" in the eyes of whatever watches for it.
_BETWEEN_PARTS_MS = 20_000
# Grace period before tearing the browser down at the end of a run.
_SETTLE_BEFORE_CLOSE_MS = 5_000

# thumbnail update (034). Much cheaper than an upload — a page load, not a transfer.
_EDIT_PAGE_WAIT_MS = 45_000  # the edit page to mount
_THUMB_ACCEPT_MS = 20_000  # Studio to register the new image (save becomes enabled)
_SAVE_CONFIRM_MS = 60_000  # the save to land (a 2 MB image + Studio round-trip)
_BETWEEN_THUMBNAILS_MS = 8_000  # human pacing, shorter than `_BETWEEN_PARTS_MS`
_MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # YouTube's hard limit
_THUMBNAIL_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".bmp"}

# -- the channel's playlists (039) --------------------------------------------
#
# Unverified against a live channel, same as every selector block since 033. The stakes
# are higher here than anywhere else in this module: `_clear_playlist` REMOVES things, so
# a drifted selector can empty a playlist viewers are watching. That is why the clear is
# gated behind a verify-empty check and can never fall through into the add phase.
# Studio moves its content sub-pages between URL shapes, and a wrong one does NOT 404 —
# it renders "Oops, something went wrong", which looks exactly like a page that is merely
# slow to mount. So we try the known shapes in order and let the DOM decide which worked,
# rather than betting the feature on one guessed path.
# (`/channel/<id>/playlists` was the first guess and returns the error page.)
_PLAYLISTS_URLS = (
    # CONFIRMED against a live channel (2026-07-29): this is the one Studio uses.
    "https://studio.youtube.com/channel/{channel_id}/content/playlists",
    "https://studio.youtube.com/channel/{channel_id}/videos/playlists",
    "https://studio.youtube.com/channel/{channel_id}/playlists",
    # youtube.com proper, not Studio: a different, more stable surface, kept as a last
    # resort precisely because it is not subject to Studio's reshuffles.
    "https://www.youtube.com/feed/playlists",
)
# Rows are found with a WIDE net and the page is never gated on a container element.
# That gate is what broke the first live run: `/content/playlists` loaded correctly, no
# `ytcp-playlist-section` existed to match, and the code walked away from a working page.
# Gate on what is actually known — the URL loaded and is not the error page — and let
# extraction be the step that can fail, with the DOM attached when it does.
_PLAYLIST_ROW_SELS = (
    "ytcp-playlist-row",
    "ytcp-video-row",
    "#playlists-table ytcp-table-row",
    "ytcp-table-row",
    "ytd-grid-playlist-renderer",
    "ytd-playlist-renderer",
    "yt-lockup-view-model",
)
# Studio links each row at the playlist it opens; youtube.com uses ?list=. Anchors are the
# most structural handle on this page — they survive component renames that ids don't.
_PLAYLIST_LINK_SEL = "a[href*='/playlist/'], a[href*='list=']"
_STUDIO_ERROR_TEXTS = ("Oops, something went wrong", "Rất tiếc, đã xảy ra sự cố")
_PLAYLIST_TITLE_SEL = "#playlist-title, #title, .playlist-title, #video-title"

# One playlist's own page: its entries, and the per-row menu that removes one.
_PLAYLIST_OPEN_URL = "https://studio.youtube.com/playlist/{playlist_id}/videos?hl=vi"
_PLAYLIST_ENTRY_SEL = "ytcp-video-row, #video-list ytcp-table-row"
_PLAYLIST_ENTRY_TITLE_SEL = "#video-title, #title"
_PLAYLIST_ROW_MENU_SEL = "#menu-button, ytcp-button#menu-button, #overflow-menu-button"
_PLAYLIST_REMOVE_TEXTS = (
    "Xóa khỏi danh sách phát", "Xoá khỏi danh sách phát", "Remove from playlist",
)
_PLAYLIST_ID_RE = re.compile(r"(?:playlist/|list=)([A-Za-z0-9_-]{10,})")

# Every row on the playlists page carries several strings, and only one of them is the
# title. Live run 3 picked the video-count cell and offered "No videos / 75 videos /
# 31 videos / 10 episodes" as playlist names. These are the shapes to refuse: counts,
# visibility labels, dates and bare numbers, in both languages Studio may render.
_PLAYLIST_METADATA_RES = (
    re.compile(r"^\d+\s*(videos?|episodes?|video|tập|bài|mục)$", re.IGNORECASE),
    re.compile(r"^(no|không có)\s*(videos?|video)$", re.IGNORECASE),
    re.compile(r"^(công khai|riêng tư|không công khai|public|private|unlisted)$", re.I),
    re.compile(r"^[\d\s./:-]+$"),  # bare numbers and dates
    re.compile(r"^(danh sách phát|playlists?|xem tất cả|view all)$", re.IGNORECASE),
)


def _is_playlist_metadata(text: str) -> bool:
    """True for a row string that is decoration rather than the playlist's name."""
    text = (text or "").strip()
    return not text or any(r.match(text) for r in _PLAYLIST_METADATA_RES)

_PLAYLIST_PAGE_WAIT_MS = 45_000
# Studio keeps long-poll connections open, so networkidle rarely fires; this is a
# short settle after navigation, not a load gate.
_SETTLE_AFTER_NAV_MS = 4_000
_CLEAR_ROW_WAIT_MS = 10_000
# A long playlist is a lot of menu interactions; keep them human-paced but not glacial.
_BETWEEN_PLAYLIST_OPS_MS = 1_500
# A runaway guard: if removing a row never reduces the count, stop rather than loop until
# the browser is killed. Generous enough for any real serialised novel.
_MAX_PLAYLIST_ENTRIES = 500


class YouTubeUploadError(Exception):
    """An upload could not be completed.

    `needs_login` marks the recoverable case where the dedicated profile has no valid
    Google session — the fix is the one-time login, not a retry. `video_id` is set when
    the failure happened *after* Studio accepted the file, so the caller can tell the
    user exactly which draft to go look at instead of leaving them guessing.
    """

    def __init__(self, message: str, *, needs_login: bool = False, video_id: str = ""):
        super().__init__(message)
        self.needs_login = needs_login
        self.video_id = video_id


class UploadCancelled(Exception):
    """The user cancelled the run. Carries the draft id if one was already created."""

    def __init__(self, message: str = "Đã huỷ tải lên.", *, video_id: str = ""):
        super().__init__(message)
        self.video_id = video_id


def profile_dir() -> Path:
    """Dedicated browser profile holding the channel's Google login.

    Lives inside the library data dir (hidden) so it travels with the user's data and
    stays out of their normal browser profiles — and, unlike the Discord profile, this
    one holds a session for an account the user actually cares about, which is the
    other reason it must never be the everyday profile.
    """
    return DEFAULT_LIBRARY_DIR / ".youtube-profile"


# -- what to upload -----------------------------------------------------------

VISIBILITIES = ("public", "unlisted", "private", "schedule", "members_then_public")


@dataclass
class UploadRequest:
    """One part's worth of upload inputs, all read from the sidecars beside the .mp4.

    The description is clamped to YouTube's 5000-character cap on construction — see
    `__post_init__` — so `_fill_box` can never overflow Studio's description box.
    """

    video: Path
    title: str
    description: str = ""
    tags: str = ""  # comma-joined, as written to `<name>.tags.txt`
    thumbnail: Path | None = None
    playlist: str = ""  # "" → don't touch the playlist picker
    visibility: str = "private"
    publish_at: datetime | None = None  # required when visibility == "schedule"
    # required when visibility == "members_then_public": when the video goes public
    public_at: datetime | None = None
    label: str = ""  # human name for progress lines, e.g. "Phần 3"
    # Posted as a comment and pinned after publish, only for COMMENT_VISIBILITIES.
    # "" means off (feature 111).
    comment: str = ""
    # Turn monetization On in the wizard (feature 117). False leaves Studio's default.
    monetize: bool = False

    def __post_init__(self) -> None:
        """Clamp the description to YouTube's 5000 characters — the single choke point.

        Not redundant with the builders in `tts.description`: `description` is usually read
        straight off a `.txt` sidecar, which may have been written by a version of this app
        that predates the cap. Every project with already-rendered oversized parts is
        exactly the population this cap exists for, and re-rendering them just to shorten a
        description is not something to ask of the user.

        Clamping rather than raising, and here rather than in `validate()`: refusing an
        upload over a too-long description would be a worse regression than sending a
        shortened one.
        """
        from noveltrans.tts.description import clamp_description

        self.description = clamp_description(self.description)

    def validate(self) -> None:
        """Reject a request that can't succeed, before any browser is launched."""
        if not self.video.is_file():
            raise YouTubeUploadError(f"Không tìm thấy file video: {self.video}")
        if not self.title.strip():
            raise YouTubeUploadError(f"{self.label or self.video.stem}: thiếu tiêu đề.")
        if self.visibility not in VISIBILITIES:
            raise YouTubeUploadError(f"Chế độ hiển thị không hợp lệ: {self.visibility}")
        if self.visibility == "schedule" and self.publish_at is None:
            raise YouTubeUploadError("Chọn hẹn giờ đăng nhưng chưa có thời điểm đăng.")
        if self.visibility == "members_then_public":
            if self.public_at is None:
                raise YouTubeUploadError("Chưa có thời điểm chuyển sang công khai.")
            if self.publish_at is not None:
                raise YouTubeUploadError("Chế độ hội viên → công khai không dùng hẹn giờ đăng.")
        elif self.public_at is not None:
            raise YouTubeUploadError("Thời điểm chuyển sang công khai chỉ dùng cho chế độ hội viên.")
        if self.thumbnail is not None and not Path(self.thumbnail).is_file():
            # Not fatal on its own, but silently uploading without the cover the user
            # spent time on is worse than saying so.
            raise YouTubeUploadError(f"Không tìm thấy ảnh bìa: {self.thumbnail}")


@dataclass
class UploadResult:
    video_id: str
    url: str
    visibility: str
    publish_at: datetime | None = None
    public_at: datetime | None = None
    skipped: bool = False  # already published; nothing was sent this run
    # Why the comment or pin did not happen, "" when it did or none was asked for.
    # Never fails the publish: the video is already live by then.
    comment_note: str = ""
    # Why monetization was not turned on, "" when it was or was not asked for (117).
    monetization_note: str = ""


@dataclass
class ThumbnailRequest:
    """One part's thumbnail replacement: an already-uploaded video + the new image.

    `video` is only the identity key for the `<name>.upload.json` record — unlike
    `UploadRequest`, the .mp4 itself need not still exist. The video lives on YouTube
    now, and someone who deleted the local render to reclaim disk should still be able
    to push a new cover.
    """

    video: Path
    thumbnail: Path
    video_id: str = ""  # "" → resolved from the record in `update_thumbnail_one`
    label: str = ""  # human name for progress lines, e.g. "Phần 3"

    def validate(self) -> None:
        """Reject a request that can't succeed, before any browser is launched.

        Every check here is local and free, so a file YouTube would refuse costs zero
        seconds of Chrome — the same discipline as `UploadRequest.validate()`.
        """
        thumbnail = Path(self.thumbnail)
        name = self.label or Path(self.video).stem
        if not thumbnail.is_file():
            raise YouTubeUploadError(f"Không tìm thấy ảnh bìa: {thumbnail}")
        size = thumbnail.stat().st_size
        if not size:
            raise YouTubeUploadError(f"{name}: ảnh bìa rỗng — hãy tạo lại ảnh bìa.")
        if size > _MAX_THUMBNAIL_BYTES:
            raise YouTubeUploadError(
                f"{name}: ảnh bìa nặng {size / 1024 / 1024:.1f} MB, YouTube chỉ nhận "
                "tối đa 2 MB."
            )
        if thumbnail.suffix.lower() not in _THUMBNAIL_SUFFIXES:
            raise YouTubeUploadError(
                f"{name}: YouTube không nhận định dạng “{thumbnail.suffix}”. "
                "Dùng .jpg, .png, .gif hoặc .bmp."
            )


@dataclass
class TitleRequest:
    """One already-uploaded part's new title (e.g. after switching the title order).

    `video` is only the identity key for the `<name>.upload.json` record, as in
    `ThumbnailRequest`.
    """

    video: Path
    title: str
    video_id: str = ""  # "" → resolved from the record in `update_title_one`
    label: str = ""

    def validate(self) -> None:
        name = self.label or Path(self.video).stem
        title = (self.title or "").strip()
        if not title:
            raise YouTubeUploadError(f"{name}: thiếu tiêu đề.")
        if len(title) > _MAX_TITLE_CHARS:
            raise YouTubeUploadError(
                f"{name}: tiêu đề dài {len(title)} ký tự, YouTube chỉ nhận tối đa "
                f"{_MAX_TITLE_CHARS}."
            )
        if "<" in title or ">" in title:
            raise YouTubeUploadError(f"{name}: YouTube không nhận dấu “<” hoặc “>” trong tiêu đề.")


@dataclass
class ThumbnailResult:
    video_id: str
    url: str
    updated_at: str


# -- schedule arithmetic (pure, tested) ---------------------------------------


def schedule_times(start: datetime, count: int, spacing_days: int = 1) -> list[datetime]:
    """Publish times for `count` parts: part 1 at `start`, each next `spacing_days` later.

    The headline use case is a serialized audio novel released one part a day. Uses
    `timedelta(days=…)` deliberately: the user picks a wall-clock hour ("20:00 every
    day") and expects that hour to stick, which naive date arithmetic gives them.
    A spacing of 0 puts every part at the same instant — allowed, since YouTube does.
    """
    if count < 0:
        raise ValueError("count must be >= 0")
    if spacing_days < 0:
        raise ValueError("spacing_days must be >= 0")
    return [start + timedelta(days=spacing_days * i) for i in range(count)]


def public_switch_times(
    launch: datetime, count: int, days: int = PUBLIC_SWITCH_DAYS
) -> list[datetime]:
    """When each of `count` members-only parts goes public: part k (1-based) on the day
    launch + days·k, at PUBLIC_SWITCH_HOUR:00 local time.
    """
    if count < 0:
        raise ValueError("count must be >= 0")
    if days < 1:
        raise ValueError("days must be >= 1")
    return [
        (launch + timedelta(days=days * (i + 1))).replace(
            hour=PUBLIC_SWITCH_HOUR, minute=0, second=0, microsecond=0
        )
        for i in range(count)
    ]


# -- members schedule chain (feature 112) -------------------------------------


def _as_naive_local(value: datetime) -> datetime:
    """Naive local time. State files mix naive and aware timestamps; comparing them raises."""
    if value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def members_schedule_anchor(now: datetime, last: datetime | None) -> datetime:
    """When the first Members→public part of a new batch goes public.

    `last` is when this novel's previous part went (or goes) public — see
    `last_release_at`. The next part follows PUBLIC_SWITCH_DAYS later, on that day at
    PUBLIC_SWITCH_HOUR:00, so the chain continues. If there is none, or that slot is
    already too close or past (the chain has lapsed), start at the latest
    PUBLIC_SWITCH_HOUR:00 that is still within the next PUBLIC_SWITCH_DAYS from now. A
    `last` that is recent or in the future is never reset.
    """
    now = _as_naive_local(now)
    window = timedelta(days=PUBLIC_SWITCH_DAYS)
    if last is not None:
        chained = (_as_naive_local(last) + window).replace(
            hour=PUBLIC_SWITCH_HOUR, minute=0, second=0, microsecond=0
        )
        if chained - now >= _MIN_SCHEDULE_LEAD:
            return chained
    ceiling = now + window
    anchor = ceiling.replace(hour=PUBLIC_SWITCH_HOUR, minute=0, second=0, microsecond=0)
    if anchor > ceiling:
        anchor -= timedelta(days=1)
    return anchor


def members_chain_times(now: datetime, last: datetime | None, count: int) -> list[datetime]:
    """Switch times for `count` Members parts uploaded in one batch, each PUBLIC_SWITCH_DAYS
    after the previous one, starting from `members_schedule_anchor`."""
    if count < 0:
        raise ValueError("count must be >= 0")
    first = members_schedule_anchor(now, last)
    return [first + timedelta(days=PUBLIC_SWITCH_DAYS * i) for i in range(count)]


def last_release_at(states) -> datetime | None:
    """When the latest of these parts went (or goes) public, or None.

    A Members part counts from its switch to public (`public_at`), a scheduled one from
    its publish time (`publish_at`) — both only once past the publish click (committed or
    published), so a booked slot is never handed out twice — and a part published as
    Public from when it was published (`published_at`). Private and unlisted parts never
    went public, so they do not count. Unreadable records are skipped, not fatal.
    """
    latest: datetime | None = None
    booked = (STATE_COMMITTED, STATE_PUBLISHED)
    for state in states:
        if not isinstance(state, dict):
            continue
        visibility, status = state.get("visibility"), state.get("status")
        if visibility == "members_then_public" and status in booked:
            raw = state.get("public_at")
        elif visibility == "schedule" and status in booked:
            raw = state.get("publish_at")
        elif visibility == "public" and status == STATE_PUBLISHED:
            raw = state.get("published_at")
        else:
            continue
        try:
            when = _as_naive_local(datetime.fromisoformat(raw or ""))
        except (TypeError, ValueError):
            continue
        if latest is None or when > latest:
            latest = when
    return latest


def project_release_last(project_path: Path) -> datetime | None:
    """`last_release_at` of one novel's parts: the members chain is per novel, so each
    novel keeps its own 3-day rhythm whatever the others have booked.

    Walks the project's video folder, which holds both the per-part folders and the older
    flat layout. Unreadable records are skipped.
    """
    from noveltrans.storage.project import EXPORTS_DIR, VIDEO_DIR

    video_dir = Path(project_path) / EXPORTS_DIR / VIDEO_DIR
    if not video_dir.is_dir():
        return None
    states = []
    for record in video_dir.rglob("*.upload.json"):
        try:
            states.append(json.loads(record.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return last_release_at(states)


def validate_schedule_start(start: datetime, *, now: datetime | None = None) -> None:
    """Reject a first publish time YouTube would refuse. Raises, or returns silently.

    YouTube rejects a schedule in the past outright, and a batch of multi-GB parts takes
    real time to upload — "in five minutes" is reliably in the past by the time part one
    finishes transferring. The margin is deliberately generous for that reason.
    """
    now = now or datetime.now()
    if start <= now:
        raise YouTubeUploadError(
            f"Thời điểm đăng ({start:%d/%m/%Y %H:%M}) đã ở quá khứ. YouTube không nhận "
            "lịch đăng trong quá khứ — chọn thời điểm sau."
        )
    if start - now < _MIN_SCHEDULE_LEAD:
        raise YouTubeUploadError(
            "Thời điểm đăng quá gần hiện tại. Video nặng vài GB nên mất thời gian tải "
            f"lên; chọn ít nhất {int(_MIN_SCHEDULE_LEAD.total_seconds() // 60)} phút nữa."
        )


def _format_date(when: datetime, *, vietnamese: bool) -> str:
    """Studio's date box as the picker's own locale writes it.

    Vietnamese Studio renders "27 thg 7, 2026"; English renders "Jul 27, 2026". The
    box parses what it renders, so we have to match the UI language rather than pick
    one format — hence `_page_is_vietnamese` deciding this per session.
    """
    if vietnamese:
        return f"{when.day} thg {when.month}, {when.year}"
    return f"{when:%b} {when.day}, {when.year}"


def _format_time(when: datetime, *, vietnamese: bool) -> str:
    """Studio's time box: 24-hour in Vietnamese, 12-hour AM/PM in English."""
    if vietnamese:
        return f"{when:%H:%M}"
    return f"{when.hour % 12 or 12}:{when:%M} {'AM' if when.hour < 12 else 'PM'}"


# -- upload state sidecar (pure, tested) --------------------------------------
#
# The state machine. Write points are chosen so the local record is always AT LEAST as
# committed as reality on YouTube: we may claim a video exists when it doesn't, never
# the reverse. The reverse is what publishes an episode twice on a public channel.
#
#   (no file)  → nothing has been attempted. The ONLY auto-uploadable state.
#   started    → written BEFORE the .mp4 is handed to Studio. Finding this later means a
#                previous attempt died before we learned the draft id; a draft MAY exist.
#   draft      → Studio accepted the file and told us the video id. Not published yet.
#   committed  → written BEFORE the publish click. Finding this later means the click
#                may or may not have landed — from here we genuinely cannot tell, so it
#                is never downgraded to a retryable state.
#   published  → the publish/schedule click was confirmed. Always skipped from then on.
#   unknown    → the state file exists but is unreadable. Treated exactly like `started`:
#                "I can't tell" must never be mistaken for "never uploaded".
#
# Remaining window: a crash between YouTube committing the publish and us writing
# `published` leaves the part as `committed`. Unavoidable without a second source of
# truth, and it fails *safe* — the user is told to check the channel, and nothing is
# re-uploaded behind their back. Deleting the sidecar is the deliberate escape hatch.

_STATE_EXT = ".upload.json"

STATE_STARTED = "started"
STATE_DRAFT = "draft"
STATE_COMMITTED = "committed"
STATE_PUBLISHED = "published"
STATE_UNKNOWN = "unknown"

# Every state that means "a human has to look at this". Note `committed` is here and
# `published` is not: published is a settled outcome, committed is an open question.
_UNRESOLVED = {STATE_STARTED, STATE_DRAFT, STATE_COMMITTED, STATE_UNKNOWN}


def upload_state_path(video: Path) -> Path:
    """`<name>.upload.json`, beside the .mp4 like every other sidecar."""
    video = Path(video)
    return video.parent / (video.stem + _STATE_EXT)


def read_upload_state(video: Path) -> dict:
    """The part's recorded upload state, or `{}` if it was never attempted.

    A corrupt or half-written file reads as `unknown` — **never** as `{}`. Those two
    are the most dangerous pair in this module to confuse: `{}` means "safe to upload",
    and a truncated JSON file is precisely the situation where that is least true.
    """
    path = upload_state_path(video)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        return {"status": STATE_UNKNOWN, "error": f"không đọc được trạng thái: {exc}"}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {"status": STATE_UNKNOWN, "error": f"file trạng thái hỏng: {exc}"}
    if not isinstance(data, dict):
        return {"status": STATE_UNKNOWN, "error": "file trạng thái sai định dạng"}
    return data


def write_upload_state(video: Path, **fields) -> dict:
    """Merge `fields` into the part's state file and return the merged dict.

    Merges rather than overwrites so a later `published` write keeps the `video_id` an
    earlier `draft` write recorded.

    Written atomically (temp file → `os.replace`) because this runs immediately before
    an irreversible click: a torn write here produces a truncated file, and the whole
    point of `read_upload_state` treating that as `unknown` is that we never have to
    find out what a half-written record would have meant.
    """
    state = read_upload_state(video)
    state.update(fields)
    path = upload_state_path(video)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic on POSIX and on Windows for same-directory replaces
    return state


def is_published(video: Path) -> bool:
    """True if this part was already published — the check that prevents duplicates."""
    return read_upload_state(video).get("status") == STATE_PUBLISHED


def needs_attention(video: Path) -> bool:
    """True for a part whose last attempt didn't reach a settled outcome.

    These are the ones a human has to look at; we will not touch them again.
    """
    return read_upload_state(video).get("status") in _UNRESOLVED


def clear_upload_state(video: Path) -> bool:
    """Forget a part's upload record so it can be queued again. True if one existed.

    The deliberate escape hatch out of `started` / `draft` / `committed` / `unknown` —
    the states the app refuses to touch on its own because it cannot tell whether a
    video exists on the channel. Only a human can answer that, so only a human may
    call this.

    Callers must warn first, and the warning depends on `has_remote_draft()`: a record
    with no video id means nothing ever reached YouTube and clearing is free, while one
    with an id means there IS something on the channel and re-uploading would duplicate
    it.
    """
    path = upload_state_path(video)
    if not path.is_file():
        return False
    path.unlink()
    return True


def mark_uploaded_by_hand(video: Path) -> dict:
    """Record that the user uploaded this part themselves, so batches skip it.

    `marked_by_hand` distinguishes it from a record this app wrote: there is no video id
    and never was, so nothing downstream should treat it as a link to a real video.
    """
    return write_upload_state(
        video, status=STATE_PUBLISHED, published_at=_now_iso(), marked_by_hand=True
    )


def has_remote_draft(video: Path) -> bool:
    """True if the record names a video that exists on YouTube.

    The difference between "clearing this is harmless" and "clearing this can create a
    duplicate" — an interrupted run that died before the file was ever sent has no id.
    """
    state = read_upload_state(video)
    return bool(state.get("video_id")) and state.get("status") != STATE_PUBLISHED


def uploaded_video_id(video: Path) -> str:
    """The YouTube video id recorded for this part, or "" if there isn't one.

    Eligibility for a thumbnail update, and deliberately status-blind where
    `is_uploadable` is paranoid: `draft`, `committed` and `published` all name a video
    that exists on the channel and whose thumbnail is editable. Replacing a thumbnail
    cannot duplicate anything, so the rule that protects against double-publishing has
    nothing to protect here.

    A `marked_by_hand` record has no id and never had one, so it is excluded for free —
    which is the point: we must never push a cover at a video we can't identify.
    """
    return str(read_upload_state(video).get("video_id") or "")


def thumbnail_is_current(video: Path, thumbnail: Path) -> bool:
    """True if the recorded thumbnail push is at least as new as the image on disk.

    Advisory only — it feeds the confirmation dialog's "these N are already up to date"
    line, and must never be used to skip work silently. Anything unreadable or
    unparseable reads as *stale*, so the safe answer is always "offer to push it".
    """
    updated = read_upload_state(video).get("thumbnail_updated_at")
    if not updated:
        return False
    try:
        pushed_at = datetime.fromisoformat(str(updated))
        made_at = datetime.fromtimestamp(Path(thumbnail).stat().st_mtime)
    except (ValueError, OSError):
        return False
    if pushed_at.tzinfo is not None:  # `_now_iso` is tz-aware; st_mtime is naive local
        pushed_at = pushed_at.astimezone().replace(tzinfo=None)
    return pushed_at >= made_at


def is_uploadable(video: Path) -> bool:
    """True only when starting an upload cannot possibly duplicate an existing video.

    That is: no record at all. Erring toward "skip" costs the user a manual upload;
    erring the other way publishes the same episode twice on a public channel.
    """
    return not read_upload_state(video)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# -- browser plumbing ---------------------------------------------------------


def _require_playwright():
    """Import Playwright's sync API, or raise a message that says how to install it."""
    try:
        return require_playwright()
    except BrowserUnavailableError as exc:
        raise YouTubeUploadError(
            "Chưa cài Playwright cho tính năng tự tải lên YouTube. Chạy:\n"
            "  pip install 'noveltrans[browser]'\n"
            "  playwright install chromium"
        ) from exc


def _launch_context(sync_playwright, *, headless: bool):
    """Open the dedicated profile in the user's real Chrome (bundled Chromium if not).

    Google's sign-in and Studio's bot checks routinely refuse Playwright's bundled
    Chromium — a different build with a headless-ish fingerprint — so we drive the
    *installed* Chrome. Same dedicated profile either way.
    """
    # Reclaims what an earlier run left behind — a crash, or a version without the prune
    # in `_close`. A no-op when another run still holds the profile.
    prune_profile_caches()
    try:
        return launch_persistent_context(sync_playwright, profile_dir(), headless=headless)
    except BrowserUnavailableError as exc:
        raise YouTubeUploadError(
            "Không mở được trình duyệt để tải lên YouTube. Cài Google Chrome, hoặc "
            "chạy:  playwright install chromium"
        ) from exc


def _page_is_vietnamese(page) -> bool:
    """Whether Studio is rendering in Vietnamese, for the date/time boxes.

    Reads `<html lang>`, which Studio sets from the *account's* language — not the OS
    and not our app's locale, so it has to be sniffed per session rather than assumed.
    """
    try:
        return (page.locator("html").get_attribute("lang") or "").lower().startswith("vi")
    except Exception:
        return False


def _first_present(page, selector: str, *, timeout_ms: int = _STEP_WAIT_MS, state: str = "visible"):
    """Wait for the first element matching a (possibly comma-joined) selector.

    Every selector constant above lists fallbacks for exactly this: when Studio's A/B
    variant renames one hook, the other still matches and the run survives.

    `state="attached"` is for Studio's `ytcp-*` wrapper elements. Several of them are
    zero-size containers whose content is projected into an overlay, so Playwright
    computes them as *hidden* even while the user is looking straight at the dialog —
    waiting for "visible" on one of those hangs forever. Real controls (contenteditable
    boxes, radios, buttons) are genuinely visible and keep the default.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    locator = page.locator(selector).first
    try:
        locator.wait_for(state=state, timeout=timeout_ms)
    except PlaywrightTimeoutError:
        return None
    return locator


def _dialog_step(page) -> str:
    """Studio's own `workflow-step` on the upload dialog, e.g. "SELECT_FILES".

    The single most useful signal in the whole flow: it says which pane the dialog is
    showing, in a language-independent enum, without inferring anything from what
    happens to be visible. Used to tell "the file was accepted" from "still sitting on
    the drop pane", and quoted in errors so a failure report says exactly where it stopped.
    """
    try:
        return (
            page.locator(_DIALOG_SEL).first.get_attribute(_DIALOG_STEP_ATTR, timeout=3_000) or ""
        )
    except Exception:
        return ""


def _click_by_text(page, texts, *, timeout_ms: int = _STEP_WAIT_MS) -> bool:
    """Click the first Studio button whose label matches any of `texts`. False if none.

    Only for controls with no stable id. `has-text` is a substring match, so "Tiếp"
    also catches "Tiếp theo" — intended.
    """
    for text in texts:
        selector = (
            f'ytcp-button:has-text("{text}"), tp-yt-paper-button:has-text("{text}"), '
            f'button:has-text("{text}")'
        )
        locator = page.locator(selector).first
        try:
            if locator.is_visible(timeout=timeout_ms // len(texts) or 1_000):
                locator.click()
                return True
        except Exception:
            continue
    return False


def _click_any(page, selector: str, texts=(), *, timeout_ms: int = _STEP_WAIT_MS) -> bool:
    """Click by id first, fall back to label text. The house pattern for every button."""
    locator = _first_present(page, selector, timeout_ms=timeout_ms)
    if locator is not None:
        try:
            locator.click()
            return True
        except Exception:
            pass
    return _click_by_text(page, texts, timeout_ms=timeout_ms) if texts else False


def _fill_box(page, selector: str, text: str, *, timeout_ms: int = _STEP_WAIT_MS) -> None:
    """Replace the contents of one of Studio's contenteditable boxes (title/description).

    Three things this has to get right:

    * They're `contenteditable` divs behind a Polymer wrapper, not `<input>`s, so
      `fill()` silently no-ops on some builds. Click and drive the keyboard instead.
    * Studio pre-fills the title with the *filename*. The select-all + delete is
      mandatory, not defensive: without it every title becomes "slug-0001-0010Tên
      truyện - Phần 1".
    * `insert_text` rather than `type()`. A part description is the whole chapter
      timestamp table — several KB — and per-keystroke typing would take the better
      part of a minute and drop characters along the way. `insert_text` still fires the
      input events the Polymer binding listens for, so the value is committed.

    The description arrives pre-clamped to 5000 characters (`UploadRequest.__post_init__`),
    so nothing sent here can overflow Studio's box and get cut at a place of its choosing.
    """
    box = _first_present(page, selector, timeout_ms=timeout_ms)
    if box is None:
        raise YouTubeUploadError(
            "Không tìm thấy ô nhập trong YouTube Studio (giao diện có thể đã thay đổi)."
        )
    box.click()
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.press("Backspace")
    if text:
        page.keyboard.insert_text(text)


def _check_cancel(should_cancel, *, video_id: str = "") -> None:
    if should_cancel is not None and should_cancel():
        raise UploadCancelled(video_id=video_id)


def _report(on_progress, message: str) -> None:
    if on_progress is not None:
        on_progress(message)


# -- one-time login -----------------------------------------------------------


def clear_profile() -> bool:
    """Delete the dedicated profile, signing the app out of YouTube. True if one existed.

    The reliable way to change channel. YouTube's own switcher only moves between brand
    channels *within* one Google account, so it can't fix "signed in as the wrong
    account" — and its DOM is one more thing to keep working. Dropping the profile
    resets both cases at the cost of one 30-second sign-in.

    Only ever removes `profile_dir()` itself, and only when it looks like a browser
    profile: this deletes a directory tree, so it verifies what it is aiming at first.
    """
    import shutil

    path = profile_dir()
    if not path.is_dir():
        return False
    # A persistent Chromium profile always has these. If neither is present we are not
    # looking at what we think we are, and deleting recursively would be reckless.
    if not any((path / name).exists() for name in ("Default", "Local State")):
        raise YouTubeUploadError(
            f"Thư mục {path} không giống profile trình duyệt — không xoá để tránh mất "
            "dữ liệu. Hãy kiểm tra và xoá thủ công."
        )
    shutil.rmtree(path)
    return True


# Profile subtrees that only ever hold disposable data. Studio copies every file handed to
# its upload input into its IndexedDB (resumable uploads) and never reclaims it once the
# browser closes right after the upload — measured at 12 GB for 12 videos. The origin goes
# whole, .blob and .leveldb together, so no metadata is left pointing at deleted blobs;
# Studio keeps only upload drafts there. The login lives in `Cookies`, untouched.
_DISPOSABLE_PROFILE_PATHS = (
    ("Default", "IndexedDB", "https_studio.youtube.com_0.indexeddb.blob"),
    ("Default", "IndexedDB", "https_studio.youtube.com_0.indexeddb.leveldb"),
    ("Default", "Cache"),
    ("Default", "Code Cache"),
)
# Chrome's "profile in use" markers: a symlink to `host-pid` on macOS/Linux, a file on Windows.
_PROFILE_LOCK_NAMES = ("SingletonLock", "lockfile")


def _profile_in_use(path: Path) -> bool:
    # `lexists`, not `exists`: SingletonLock is a symlink to a target that never exists as a
    # file, so following it would always report "free".
    return any(os.path.lexists(path / name) for name in _PROFILE_LOCK_NAMES)


def prune_profile_caches(path: Path | None = None) -> int:
    """Delete Studio's upload copies and the browser caches. Returns the bytes freed.

    Runs on every launch and close of the YouTube browser, so it must never raise into an
    upload: every failure means "freed nothing". Skips a profile a browser still holds,
    refuses a directory that does not look like a profile (same check as `clear_profile`),
    and only removes the fixed `_DISPOSABLE_PROFILE_PATHS` — never a symlink, never
    anything that resolves outside the profile.
    """
    import shutil

    try:
        path = path or profile_dir()
        if not path.is_dir():
            return 0
        if not any((path / name).exists() for name in ("Default", "Local State")):
            return 0
        if _profile_in_use(path):
            return 0
        root = path.resolve()
        freed = 0
        for rel in _DISPOSABLE_PROFILE_PATHS:
            target = path.joinpath(*rel)
            if target.is_symlink() or not target.is_dir():
                continue
            if not target.resolve().is_relative_to(root):
                continue
            freed += sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
            shutil.rmtree(target, ignore_errors=True)
        return freed
    except Exception:
        return 0


def _close(context, playwright) -> None:
    """Close the browser, then drop what the session cached. Never raises."""
    _close_browser(context, playwright)
    prune_profile_caches()


def _current_channel(page) -> tuple[str, str]:
    """(channel id, channel name) for the session on `page`; either may be "".

    Shown back to the user after a login so they can confirm they landed on the channel
    they meant — the whole failure mode this exists for is signing into the wrong one
    and not finding out until a video is public on it.
    """
    match = re.search(r"/channel/(UC[\w-]+)", page.url or "")
    channel_id = match.group(1) if match else ""
    for selector in (
        "ytcp-account-section #account-name",
        "#account-name",
        "ytcp-header #entity-name",
        "yt-formatted-string#account-name",
    ):
        try:
            name = (page.locator(selector).first.inner_text(timeout=3_000) or "").strip()
        except Exception:
            continue
        if name:
            return channel_id, name
    return channel_id, ""


def open_login(timeout_ms: int = 300_000, *, switch: bool = False) -> tuple[str, str]:
    """Open a visible Studio window so the channel's account can log in once.

    Blocks (run me in a worker thread) until Studio finishes loading a channel — either
    immediately (session still valid) or after the user signs in — then closes. The
    session is saved in the persistent profile for later uploads. Returns
    `(channel_id, channel_name)` so the caller can show *which* channel got connected.

    `switch=True` drops the existing profile first, so the sign-in starts from scratch
    on Google's account chooser. Without it, an already-valid session matches
    immediately and the window closes before the user can change anything — which is
    exactly the trap someone who signed into the wrong channel falls into.

    Headless is never an option here: Google's sign-in throws captchas and new-device
    checks that a human has to clear, and a headless fingerprint invites more of them.
    """
    if switch:
        clear_profile()
    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=False)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(_STUDIO_HOME, wait_until="domcontentloaded")
        page.wait_for_url(_LOGGED_IN_URL_RE, timeout=timeout_ms)
        return _current_channel(page)
    except Exception as exc:  # window closed early, timeout, etc.
        raise YouTubeUploadError(f"Đăng nhập YouTube chưa hoàn tất: {exc}") from exc
    finally:
        _close(context, playwright)


# -- the Studio upload flow, step by step -------------------------------------


def _open_upload_dialog(page, *, timeout_ms: int):
    """Navigate to the upload page and wait for the metadata dialog to mount."""
    page.goto(_UPLOAD_URL, wait_until="domcontentloaded")
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass  # Studio keeps long-poll connections open; networkidle often never fires

    if _LOGGED_OUT_URL_RE.search(page.url):
        raise YouTubeUploadError(
            "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube” để "
            "đăng nhập kênh một lần.",
            needs_login=True,
        )
    # `attached`, never `visible`: the dialog is a zero-size wrapper around an overlay,
    # so Playwright reports it hidden even while it fills the screen. Waiting for
    # visibility here is what made the first live runs hang until the user killed Chrome.
    dialog = _first_present(page, _DIALOG_SEL, timeout_ms=_DIALOG_WAIT_MS, state="attached")
    if dialog is None:
        raise YouTubeUploadError(
            "Không mở được hộp thoại tải lên của YouTube Studio. Thử đăng nhập lại, "
            "hoặc tải lên thủ công."
        )
    return dialog


def _send_file(page, video: Path) -> None:
    """Hand the .mp4 to Studio, then confirm Studio actually took it.

    Two strategies, because this is the single step with no alternative — nothing else
    in the flow matters if the file never goes in:

    1. Set the `<input type=file>` directly. Preferred: no text matching, no OS dialog,
       works while the element is hidden (hence `state="attached"`, not `"visible"`).
    2. Click Studio's own "Select files" button inside `expect_file_chooser`, which
       intercepts the chooser before the OS shows it. Text-dependent and slower, but it
       doesn't care where the input lives.

    Then verify: the dialog must move off the drag-and-drop pane. Without that check a
    silent no-op sails on and fails ten steps later with a confusing message about the
    title box — which is exactly how the first live run presented.
    """
    for selector in _FILE_INPUT_SELS:
        locator = page.locator(selector).first
        try:
            locator.wait_for(state="attached", timeout=5_000)
            locator.set_input_files(str(video))
        except Exception:
            continue
        if _file_accepted(page):
            return

    try:
        with page.expect_file_chooser(timeout=_STEP_WAIT_MS) as chooser_info:
            if not _click_any(
                page, _SELECT_FILES_SEL, _SELECT_FILES_TEXTS, timeout_ms=10_000
            ):
                raise YouTubeUploadError(
                    "Không tìm thấy nút chọn file trong hộp thoại tải lên của YouTube "
                    "Studio (giao diện có thể đã thay đổi)."
                )
        chooser_info.value.set_files(str(video))
    except YouTubeUploadError:
        raise
    except Exception as exc:
        raise YouTubeUploadError(
            "Không đưa được file video vào YouTube Studio — giao diện Studio có thể đã "
            "thay đổi. Hãy tải lên thủ công lần này và báo lỗi để cập nhật selector."
        ) from exc

    if not _file_accepted(page):
        raise YouTubeUploadError(
            "Đã chọn file nhưng YouTube Studio không bắt đầu tải lên (vẫn ở bước "
            f"“{_dialog_step(page) or 'không rõ'}”). Hãy thử tải lên thủ công lần này."
        )


def _file_accepted(page, *, timeout_ms: int = 15_000) -> bool:
    """True once Studio has left the drag-and-drop pane for the metadata form.

    Primary signal is Studio's own `workflow-step` leaving `SELECT_FILES`. The title box
    and progress label are the fallback: both only exist after a file is taken, so
    either appearing is also proof the upload started.
    """
    deadline = timeout_ms
    while deadline > 0:
        step = _dialog_step(page)
        if step and step != _STEP_SELECT_FILES:
            return True
        if _first_present(page, _TITLE_SEL, timeout_ms=1_000) is not None:
            return True
        if _first_present(page, _PROGRESS_SEL, timeout_ms=1_000) is not None:
            return True
        deadline -= 2_000
    return False


def _grab_video_id(page, *, timeout_ms: int = _STEP_WAIT_MS) -> str:
    """The draft's video id, which Studio shows within seconds of the upload starting.

    Grabbed as early as possible and recorded before anything else can fail: knowing
    the id is what turns "something might be half-uploaded on your channel" into "go
    look at this exact video".
    """
    locator = _first_present(page, _VIDEO_URL_SEL, timeout_ms=timeout_ms)
    if locator is None:
        return ""
    for getter in (lambda: locator.get_attribute("href"), locator.inner_text):
        try:
            match = _VIDEO_ID_RE.search(getter() or "")
        except Exception:
            continue
        if match:
            return match.group(1)
    return ""


def transfer_state(text: str) -> tuple[bool, int | None]:
    """Read Studio's progress line: `(transfer finished?, percent or None)`. Pure.

    Studio writes things like "Uploading 17%…", "Đang tải lên 17%…", "Upload complete.
    Now processing…", "Processing up to HD", "Checks complete. No issues found." The
    transfer is finished once the line stops saying *uploading* — anything about
    processing or checks happens after the bytes are in.

    **This is the gate that decides when it is safe to move to the next part**, so it is
    pure and tested rather than inferred from the DOM. Getting it wrong queues every
    upload at once and then kills them all by closing the browser, which is exactly what
    happened when the gate was "the publish button is enabled": Studio does *not* disable
    that button during a transfer, so it was always true and nothing ever waited.
    """
    text = (text or "").strip()
    if not text:
        return False, None
    match = _PERCENT_RE.search(text)
    percent = int(match.group(1)) if match else None
    if _UPLOADING_RE.search(text):
        # Still transferring — unless it is sitting at a full 100%.
        return (percent is not None and percent >= 100), percent
    if _TRANSFER_DONE_RE.search(text):
        return True, percent
    # A line that mentions neither is unrecognised; treat it as still going rather than
    # assume completion. Erring this way costs time; erring the other way loses uploads.
    return False, percent


def _wait_for_bytes_uploaded(page, *, on_progress, should_cancel, video_id: str) -> None:
    """Block until Studio has all of this part's bytes, reporting progress meanwhile.

    We wait for the *bytes*, never for *processing*. YouTube processes a multi-hour video
    for hours, publishing is allowed while that runs, and the video becomes available as
    it finishes. Waiting for processing would turn a 12-part batch into a multi-day job.

    But the transfer itself we must wait for: the browser closes at the end of the run,
    and anything still in flight dies with it.
    """
    waited = 0
    last = ""
    seen_label = False
    while waited < _UPLOAD_WAIT_MS:
        _check_cancel(should_cancel, video_id=video_id)
        try:
            text = (page.locator(_PROGRESS_SEL).first.inner_text() or "").strip()
        except Exception:
            text = ""
        if text:
            seen_label = True
            if text != last:
                _report(on_progress, text)
                last = text
            finished, _percent = transfer_state(text)
            if finished:
                return
        page.wait_for_timeout(_UPLOAD_POLL_MS)
        waited += _UPLOAD_POLL_MS

    if not seen_label:
        # Never found the progress line at all. Publishing now would be a guess, and a
        # wrong guess abandons the transfer — so stop and say so.
        raise YouTubeUploadError(
            "Không đọc được tiến độ tải lên của YouTube Studio (giao diện có thể đã "
            f"thay đổi; bước hiện tại: “{_dialog_step(page) or 'không rõ'}”). Dừng lại "
            "để không bỏ dở video đang tải.",
            video_id=video_id,
        )
    raise YouTubeUploadError(
        f"Quá thời gian chờ YouTube nhận file (dừng ở “{last}”). Kiểm tra mạng rồi thử lại.",
        video_id=video_id,
    )


def _norm_title(text: str) -> str:
    return " ".join(text.split()).casefold()


_TITLE_SEPARATORS = (",", ":", "|", "-", "–", "(", "[")


def pick_playlist_index(titles: list[str], name: str) -> int | None:
    """Which picker row is the playlist `name` means, or None.

    Exact title first (case and spacing ignored). Failing that, a single row whose title
    *extends* the name ("Cho Cậu Học Ở Trường Quý Tộc, Vậy Mà …") is taken, because the
    novel's saved playlist name is often the short form of Studio's full title. Two or
    more extensions is ambiguous, so none is picked rather than the wrong one.
    """
    target = _norm_title(name)
    if not target:
        return None
    for i, text in enumerate(titles):
        if any(_norm_title(line) == target for line in text.splitlines()):
            return i
    extensions: dict[str, int] = {}  # normalised full title -> first row index
    for i, text in enumerate(titles):
        first = next((line for line in text.splitlines() if line.strip()), "")
        head = _norm_title(first)
        if head.startswith(target) and (
            head == target or head[len(target):].lstrip().startswith(_TITLE_SEPARATORS)
        ):
            extensions.setdefault(head, i)
    # Studio can render one playlist twice (e.g. after a search), so identical titles are
    # one playlist; only *different* titles make the short name ambiguous.
    return next(iter(extensions.values())) if len(extensions) == 1 else None


def _set_playlist(
    page, name: str, *, created_playlists: set | None = None, on_progress=None
) -> None:
    """Tick `name` in the playlist picker, creating the playlist if it doesn't exist.

    Best-effort by design: a playlist is organisational, and failing the whole upload
    over it would be a bad trade. Anything unexpected leaves the picker closed and the
    video in no playlist — but it's reported via `on_progress` rather than swallowed
    silently, so a run that skipped the playlist says so instead of just looking stuck.

    Each lookup uses `_PLAYLIST_STEP_WAIT_MS` (shorter than the usual `_STEP_WAIT_MS`):
    if Studio's picker DOM has drifted, failing fast beats stacking several 30s waits
    back to back, which is what reads as the whole run "freezing" on this step.

    `created_playlists` carries the names this *session* already created. If one of them
    isn't found on a later part, that's a flaky search, not a missing playlist — and
    creating it again would leave two identically-named playlists on the channel. We
    skip instead, which costs one part its playlist entry and nothing else.
    """
    if not _click_any(page, _PLAYLIST_TRIGGER_SEL, timeout_ms=_PLAYLIST_STEP_WAIT_MS):
        _report(on_progress, f"⚠️ Không mở được bảng chọn danh sách phát — bỏ qua “{name}”.")
        return
    page.wait_for_timeout(_SETTLE_MS)

    search = _first_present(page, _PLAYLIST_SEARCH_SEL, timeout_ms=_PLAYLIST_STEP_WAIT_MS)
    if search is not None:
        search.click()
        page.keyboard.type(name, delay=_TYPE_DELAY_MS)
        page.wait_for_timeout(_SETTLE_MS)

    # Exact title first, then a single extension of it (see `pick_playlist_index`).
    # A plain substring match would tick "Phần 1" for "Phần 10".
    matched = False
    try:
        items = page.locator(_PLAYLIST_ITEM_SEL)
        titles = items.all_inner_texts()
        index = pick_playlist_index(titles, name)
        if index is not None:
            items.nth(index).click()
            matched = True
    except Exception:
        matched = False

    already_created = created_playlists is not None and name in created_playlists
    if not matched and already_created:
        _report(
            on_progress,
            f"⚠️ Không thấy danh sách phát “{name}” (đã tạo trong phiên này) — bỏ qua.",
        )
    elif not matched:
        if _click_any(page, _PLAYLIST_NEW_SEL, _PLAYLIST_NEW_TEXTS, timeout_ms=_PLAYLIST_STEP_WAIT_MS):
            page.wait_for_timeout(_SETTLE_MS)
            title_box = _first_present(
                page, _PLAYLIST_NEW_TITLE_SEL, timeout_ms=_PLAYLIST_STEP_WAIT_MS
            )
            if title_box is not None:
                title_box.click()
                page.keyboard.type(name, delay=_TYPE_DELAY_MS)
                _click_by_text(page, _PLAYLIST_NEW_CREATE_TEXTS)
                page.wait_for_timeout(_SETTLE_MS)
                if created_playlists is not None:
                    created_playlists.add(name)
            else:
                _report(
                    on_progress, f"⚠️ Không tạo được danh sách phát mới “{name}” — bỏ qua."
                )
        else:
            _report(
                on_progress,
                f"⚠️ Không tìm thấy danh sách phát “{name}” và không mở được nút tạo mới "
                "— bỏ qua.",
            )

    _click_by_text(page, _PLAYLIST_DONE_TEXTS)
    page.wait_for_timeout(_SETTLE_MS)


def _set_language(page) -> None:
    """Set the video language to Vietnamese. Best-effort, like the playlist."""
    if not _click_any(page, _LANGUAGE_TRIGGER_SEL):
        return
    page.wait_for_timeout(_SETTLE_MS)
    search = _first_present(page, _LANGUAGE_SEARCH_SEL, timeout_ms=5_000)
    if search is not None:
        search.click()
        page.keyboard.type(_VIETNAMESE_TEXTS[0], delay=_TYPE_DELAY_MS)
        page.wait_for_timeout(_SETTLE_MS)
    for text in _VIETNAMESE_TEXTS:
        item = page.locator(f'{_LANGUAGE_ITEM_SEL}:has-text("{text}")').first
        try:
            if item.is_visible(timeout=3_000):
                item.click()
                page.wait_for_timeout(_SETTLE_MS)
                return
        except Exception:
            continue
    page.keyboard.press("Escape")  # leave no dropdown covering the Next button


def _set_details(page, request: UploadRequest, *, on_progress, created_playlists=None) -> None:
    """Fill step 1: title, description, thumbnail, playlist, audience, tags, language."""
    _report(on_progress, "Điền tiêu đề và mô tả…")
    _fill_box(page, _TITLE_SEL, request.title)
    if request.description:
        _fill_box(page, _DESCRIPTION_SEL, request.description)

    if request.thumbnail is not None:
        _report(on_progress, "Tải ảnh bìa…")
        thumb = page.locator(_THUMBNAIL_INPUT_SEL).first
        try:
            thumb.wait_for(state="attached", timeout=_STEP_WAIT_MS)
            thumb.set_input_files(str(request.thumbnail))
            page.wait_for_timeout(_SETTLE_MS)
        except Exception:
            # A channel without thumbnail privileges (unverified) has no such input.
            _report(on_progress, "Bỏ qua ảnh bìa (kênh chưa được phép đặt ảnh bìa).")

    if request.playlist:
        _report(on_progress, "Thêm vào danh sách phát…")
        _set_playlist(
            page, request.playlist, created_playlists=created_playlists, on_progress=on_progress
        )

    # Mandatory: Studio refuses to publish until the made-for-kids question is answered.
    _report(on_progress, "Chọn “không dành cho trẻ em”…")
    kids = _first_present(page, _MADE_FOR_KIDS_NO_SEL)
    if kids is None:
        raise YouTubeUploadError(
            "Không tìm thấy mục “Video này có dành cho trẻ em không?”. YouTube bắt buộc "
            "trả lời mục này — hãy tải lên thủ công lần này."
        )
    kids.click()

    # Tags and language live behind "Hiện thêm"/"Show more".
    _click_any(page, _SHOW_MORE_SEL, ("Hiện thêm", "Show more"))
    page.wait_for_timeout(_SETTLE_MS)

    if request.tags:
        _report(on_progress, "Điền tags…")
        tags_box = _first_present(page, _TAGS_INPUT_SEL, timeout_ms=10_000)
        if tags_box is not None:
            tags_box.click()
            # Studio turns each comma into a chip, so the comma-joined string from
            # `<name>.tags.txt` can go in as-is.
            page.keyboard.type(request.tags, delay=_TYPE_DELAY_MS)

    _report(on_progress, "Đặt ngôn ngữ video…")
    _set_language(page)


def _wizard_pane(page) -> str:
    """Which wizard pane is showing: monetization, ad suitability, visibility or other.

    Studio's `workflow-step` enum decides when it is recognisable; the pane heading is
    only consulted when the enum is empty or unknown, since the headings also appear in
    the dialog's step bar on every pane.
    """
    step = _dialog_step(page)
    if _STEP_VISIBILITY_RE.search(step):
        return _PANE_VISIBILITY
    if _STEP_AD_SUITABILITY_RE.search(step):
        return _PANE_AD_SUITABILITY
    if _STEP_MONETIZATION_RE.search(step):
        return _PANE_MONETIZATION
    if step and step in ("DETAILS", "CHECKS", _STEP_SELECT_FILES):
        return _PANE_OTHER
    if _text_is_visible(page, _AD_SUITABILITY_HEADING_TEXTS, timeout_ms=1_000):
        return _PANE_AD_SUITABILITY
    if _text_is_visible(page, _MONETIZATION_HEADING_TEXTS, timeout_ms=1_000):
        return _PANE_MONETIZATION
    return _PANE_OTHER


def _click_exact_text(page, texts, *, timeout_ms: int = _STEP_WAIT_MS) -> bool:
    """`_click_text_anywhere`, but only an element whose whole text is one of `texts`.

    For short labels like "Bật"/"On", where a substring match would click "Bật thông báo"
    or a help link instead.
    """
    for text in texts:
        locator = page.locator(f':text-is("{text}")').last
        try:
            if locator.is_visible(timeout=max(1_000, timeout_ms // max(1, len(texts)))):
                locator.click()
                return True
        except Exception:
            continue
    return False


def _set_monetization(page, *, on_progress) -> str:
    """Choose "Bật"/On on the Monetization pane. Returns a warning, "" on success.

    Never raises: the video uploads either way, and the user can switch it on in Studio.
    """
    _report(on_progress, "Bật kiếm tiền…")
    manual = " — video vẫn được tải lên, hãy bật thủ công trên YouTube Studio."
    try:
        if not _click_any(page, _MONETIZATION_TRIGGER_SEL, timeout_ms=10_000):
            return "Không bật được kiếm tiền (không thấy mục Kiếm tiền)" + manual
        page.wait_for_timeout(_SETTLE_MS)
        if not (
            _click_any(page, _MONETIZATION_ON_SEL, timeout_ms=5_000)
            or _click_exact_text(page, _MONETIZATION_ON_TEXTS, timeout_ms=5_000)
        ):
            return "Không bật được kiếm tiền (không thấy nút Bật)" + manual
        page.wait_for_timeout(_SETTLE_MS)
        _click_any(page, _MONETIZATION_DONE_SEL, _MONETIZATION_DONE_TEXTS, timeout_ms=5_000)
        page.wait_for_timeout(_SETTLE_MS)
        trigger = _first_present(page, _MONETIZATION_TRIGGER_SEL, timeout_ms=3_000)
        label = trigger.inner_text(timeout=3_000) if trigger is not None else ""
        if not _MONETIZATION_ON_RE.search(label or ""):
            return "Không bật được kiếm tiền (Studio vẫn hiện Tắt)" + manual
    except Exception as exc:  # warn-only step: any Studio hiccup becomes a note
        return f"Không bật được kiếm tiền ({exc.__class__.__name__})" + manual
    return ""


def _submit_ad_suitability(page, *, on_progress) -> str:
    """Tick "None of the above" and submit the rating. Returns a warning, "" on success."""
    _report(on_progress, "Khai báo mức độ phù hợp với quảng cáo…")
    manual = " — hãy khai báo thủ công trên YouTube Studio."
    try:
        if not _click_exact_text(page, _AD_NONE_OF_ABOVE_TEXTS, timeout_ms=10_000):
            return "Không chọn được “Không có nội dung nào ở trên”" + manual
        page.wait_for_timeout(_SETTLE_MS)
        if not _click_any(page, _AD_SUBMIT_SEL, _AD_SUBMIT_TEXTS, timeout_ms=10_000):
            return "Không gửi được mức độ phù hợp với quảng cáo" + manual
        page.wait_for_timeout(_SETTLE_MS * 2)
    except Exception as exc:
        return f"Không gửi được mức độ phù hợp với quảng cáo ({exc.__class__.__name__})" + manual
    return ""


def _advance_to_visibility(
    page, request: UploadRequest | None = None, *, on_progress=None, video_id: str = ""
) -> tuple[str, str, str]:
    """Click through the Monetisation / Ad-suitability / Checks panes to Visibility.

    Studio shows a different number of panes depending on the channel (monetised or not),
    so this walks pane by pane until Visibility rather than clicking a fixed number of
    times. With `request.monetize`, the Monetization pane is set to On and the
    ad-suitability questionnaire is answered on the way (feature 117), warn-only.

    Returns `(note, monetization, ad_rating)`: the warning to show ("" if none),
    "on"/"off"/"unavailable"/"failed", and "submitted"/"failed"/"" for the rating.
    Raises only when a Next click lands but the pane does not change, a wizard stuck
    mid-way that the visibility step would otherwise fail on less clearly.
    """
    monetize = bool(request is not None and request.monetize)
    notes: list[str] = []
    monetization = "off"
    ad_rating = ""
    saw_monetization = False
    stuck = 0
    seen: list[str] = []  # workflow-step values passed, quoted when monetization is missed
    for _ in range(_WIZARD_MAX_STEPS):
        pane = _wizard_pane(page) if monetize else _PANE_OTHER
        if monetize:
            step_now = _dialog_step(page) or "?"
            if not seen or seen[-1] != step_now:
                seen.append(step_now)
        if pane == _PANE_VISIBILITY:
            break
        if pane == _PANE_MONETIZATION and not saw_monetization:
            saw_monetization = True
            note = _set_monetization(page, on_progress=on_progress)
            monetization = "failed" if note else "on"
            if note:
                notes.append(note)
                _report(on_progress, f"Chẩn đoán kiếm tiền — nút trên trang: {_page_actions(page)}")
        elif pane == _PANE_AD_SUITABILITY and not ad_rating:
            note = _submit_ad_suitability(page, on_progress=on_progress)
            ad_rating = "failed" if note else "submitted"
            if note:
                notes.append(note)
                _report(on_progress, f"Chẩn đoán quảng cáo — nút trên trang: {_page_actions(page)}")
        before = _dialog_step(page)
        if not _click_any(page, _NEXT_SEL, _NEXT_TEXTS, timeout_ms=10_000):
            break
        page.wait_for_timeout(_SETTLE_MS)
        after = _dialog_step(page)
        # One unchanged pane can be Studio re-rendering slowly; twice in a row is stuck.
        stuck = stuck + 1 if before and after == before else 0
        if stuck >= 2 and not _STEP_VISIBILITY_RE.search(after):
            raise YouTubeUploadError(
                f"Không qua được bước “{before}” của hộp thoại tải lên YouTube Studio.",
                video_id=video_id,
            )
        if _STEP_VISIBILITY_RE.search(after):
            break
    if monetize and not saw_monetization:
        monetization = "unavailable"
        notes.append(
            "Kênh chưa bật kiếm tiền (không có bước Kiếm tiền) — bỏ qua. "
            f"Các bước đã qua: {', '.join(seen) or '?'}."
        )
    return " ".join(notes), monetization, ad_rating


def _set_visibility(page, request: UploadRequest, *, on_progress) -> None:
    """Pick public/unlisted/private, fill the schedule date+time, or set members → public."""
    if request.visibility == "members_then_public":
        _set_members_then_public(page, request, on_progress=on_progress)
        return
    if request.visibility != "schedule":
        _report(on_progress, "Đặt chế độ hiển thị…")
        radio = _first_present(page, _VISIBILITY_RADIOS[request.visibility])
        if radio is None:
            raise YouTubeUploadError(
                "Không tìm thấy mục chế độ hiển thị trong YouTube Studio."
            )
        radio.click()
        page.wait_for_timeout(_SETTLE_MS)
        return

    when = request.publish_at
    _report(on_progress, f"Hẹn giờ đăng: {when:%d/%m/%Y %H:%M}…")
    if not _click_any(page, _SCHEDULE_RADIO_SEL, ("Lên lịch", "Schedule")):
        raise YouTubeUploadError("Không tìm thấy mục hẹn giờ đăng trong YouTube Studio.")
    page.wait_for_timeout(_SETTLE_MS)
    _fill_date_time(page, when)


def _open_schedule_accordion(page) -> None:
    """Expand Studio's 'Schedule' panel. Its header shares a label with the bottom
    'Schedule' button (#done-button), so anything inside that button is skipped:
    clicking it would schedule the video instead of opening the panel."""
    handle = page.evaluate_handle(
        """(labels) => {
            for (const el of document.querySelectorAll('*')) {
                if (el.closest('#done-button')) continue;
                if (el.children.length) continue;
                const t = (el.textContent || '').trim();
                if (labels.includes(t) && el.offsetParent !== null) return el;
            }
            return null;
        }""",
        list(_SCHEDULE_HEADER_TEXTS),
    )
    element = handle.as_element()
    if element is None:
        raise YouTubeUploadError(
            "Không tìm thấy mục Lên lịch trong YouTube Studio (giao diện có thể đã thay đổi)."
        )
    element.click()
    page.wait_for_timeout(_SETTLE_MS * 2)


def _fill_date_time(page, when: datetime) -> None:
    """Type the date and time into Studio's date/time picker, which must already be open."""
    vietnamese = _page_is_vietnamese(page)
    _click_any(page, _DATE_TRIGGER_SEL, timeout_ms=10_000)
    page.wait_for_timeout(_SETTLE_MS)

    date_box = _first_present(page, _DATE_INPUT_SEL, timeout_ms=10_000)
    if date_box is None:
        raise YouTubeUploadError(
            "Không tìm thấy ô chọn ngày đăng. Hãy hẹn giờ thủ công cho phần này."
        )
    date_box.click()
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.type(_format_date(when, vietnamese=vietnamese), delay=_TYPE_DELAY_MS)
    page.keyboard.press("Enter")
    page.wait_for_timeout(_SETTLE_MS)

    time_box = _first_present(page, _TIME_INPUT_SEL, timeout_ms=10_000)
    if time_box is not None:
        time_box.click()
        page.keyboard.press("ControlOrMeta+A")
        page.keyboard.type(_format_time(when, vietnamese=vietnamese), delay=_TYPE_DELAY_MS)
        page.keyboard.press("Enter")
        page.wait_for_timeout(_SETTLE_MS)


# The members → public date is NOT a typed box: it is a dropdown ("Nov 21, 2026 ⌄") that
# opens a calendar. Its trigger is zero-sized and its label is a nested text node, so
# we click the visible label by coordinates, then the day cell inside the month block.
_VISIBLE_DATE_LABEL_JS = """() => {
    const walk = (root, out) => { for (const e of root.querySelectorAll('*')) {
        out.push(e); if (e.shadowRoot) walk(e.shadowRoot, out); } return out; };
    const trig = document.getElementById('datepicker-trigger');
    if (!trig) return null;
    // The trigger itself is zero-sized; its visible label is a leaf with the same text.
    const label = (trig.textContent || '').trim();
    if (!label) return null;
    for (const e of walk(document, [])) {
        if (e.children.length || (e.textContent || '').trim() !== label) continue;
        const r = e.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    }
    return null;
}"""

# The time box is a plain input inside #time-of-day-container (shadow DOM), visible once
# the calendar has closed. Click it by coordinates, like the date label.
_VISIBLE_TIME_INPUT_JS = """() => {
    const walk = (root, out) => { for (const e of root.querySelectorAll('*')) {
        out.push(e); if (e.shadowRoot) walk(e.shadowRoot, out); } return out; };
    for (const e of walk(document, [])) {
        if (e.tagName !== 'INPUT') continue;
        const box = e.closest('#time-of-day-container');
        if (!box) continue;
        const r = e.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    }
    return null;
}"""

# The calendar popup has a typeable date box at its top ("21 thg 11, 2026" / "Nov 21, 2026").
# Preferred over clicking a day cell: it takes the same text `_format_date` already writes.
_POPUP_DATE_INPUT_JS = """() => {
    const walk = (root, out) => { for (const e of root.querySelectorAll('*')) {
        out.push(e); if (e.shadowRoot) walk(e.shadowRoot, out); } return out; };
    for (const e of walk(document, [])) {
        if (e.tagName !== 'YTCP-DATE-PICKER') continue;
        for (const i of walk(e, [])) {
            if (i.tagName !== 'INPUT') continue;
            const r = i.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) return {x: r.x + r.width / 2, y: r.y + r.height / 2};
        }
    }
    return null;
}"""

_CALENDAR_DAY_JS = """(args) => {
    const walk = (root, out) => { for (const e of root.querySelectorAll('*')) {
        out.push(e); if (e.shadowRoot) walk(e.shadowRoot, out); } return out; };
    const months = walk(document, []).filter(e => e.classList && e.classList.contains('calendar-month'));
    const month = months[args.index];
    if (!month) return {error: 'month', count: months.length};
    for (const e of walk(month, [])) {
        if (e.children.length || (e.textContent || '').trim() !== String(args.day)) continue;
        const r = e.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return {x: r.x + r.width / 2, y: r.y + r.height / 2};
    }
    return {error: 'day', count: months.length};
}"""


def _fill_members_date_time(page, when: datetime) -> None:
    """Pick the switch date in Studio's calendar, then type the time.

    Months in the calendar start at the current month, so the target month is an offset
    from today. Works for any date within the months Studio lists.
    """
    now = datetime.now()
    index = (when.year - now.year) * 12 + (when.month - now.month)
    if index < 0:
        raise YouTubeUploadError("Thời điểm chuyển sang công khai đã qua.")

    label = page.evaluate(_VISIBLE_DATE_LABEL_JS)
    if label is None:
        raise YouTubeUploadError(
            "Không tìm thấy ô chọn ngày chuyển sang công khai trong YouTube Studio."
        )
    page.mouse.click(label["x"], label["y"])
    page.wait_for_timeout(_SETTLE_MS * 2)

    box = page.evaluate(_POPUP_DATE_INPUT_JS)
    if box is not None:
        vietnamese = _page_is_vietnamese(page)
        page.mouse.click(box["x"], box["y"])
        page.keyboard.press("ControlOrMeta+A")
        page.keyboard.type(_format_date(when, vietnamese=vietnamese), delay=_TYPE_DELAY_MS)
        page.keyboard.press("Enter")
        page.wait_for_timeout(_SETTLE_MS * 2)
    else:
        # Fallback: click the day cell in the calendar.
        cell = page.evaluate(_CALENDAR_DAY_JS, {"index": index, "day": when.day})
        if "x" not in cell:
            raise YouTubeUploadError(
                f"Không tìm thấy ngày {when.day} trong lịch của YouTube Studio "
                f"({cell.get('error')})."
            )
        page.mouse.click(cell["x"], cell["y"])
        page.wait_for_timeout(_SETTLE_MS)

    point = page.evaluate(_VISIBLE_TIME_INPUT_JS)
    if point is None:
        raise YouTubeUploadError("Không tìm thấy ô giờ chuyển sang công khai.")
    vietnamese = _page_is_vietnamese(page)
    page.mouse.click(point["x"], point["y"])
    page.keyboard.press("ControlOrMeta+A")
    page.keyboard.type(_format_time(when, vietnamese=vietnamese), delay=_TYPE_DELAY_MS)
    page.keyboard.press("Enter")
    page.wait_for_timeout(_SETTLE_MS)


def _set_members_then_public(page, request: UploadRequest, *, on_progress) -> None:
    """Members-only now, switching to public at `public_at`, using Studio's own schedule.

    The probe showed the 'Schedule' panel's 'From members-only to public' option, which
    sets both the audience (members) and the switch time. Studio's default audience is
    'All channel members', left as is. The time zone is Studio's (account) default.
    """
    when = request.public_at
    _report(on_progress, f"Hội viên → công khai lúc {when:%d/%m/%Y %H:%M}…")
    _open_schedule_accordion(page)

    option = _first_present(page, _PUBLISH_FROM_MEMBERS_SEL)
    if option is None:
        raise YouTubeUploadError(
            "Không tìm thấy tùy chọn “Từ chỉ dành cho hội viên thành công khai” trong "
            "YouTube Studio."
        )
    option.click()
    page.wait_for_timeout(_SETTLE_MS * 2)
    _fill_members_date_time(page, when)


def _is_visible(page, selector: str, *, timeout_ms: int = 500) -> bool:
    """True if `selector` is visible right now. Never raises."""
    try:
        return bool(page.locator(selector).first.is_visible(timeout=timeout_ms))
    except Exception:
        return False


def _click_gate_button(page) -> bool:
    """Click the gate's way through, by exact label. False if the gate can't be passed.

    "Publish anyway" is the public gate's publish-through. "Got it" is what the Members gate
    offers alone, so it is clicked only when "Publish anyway" is not on screen. If
    "Publish anyway" is there but its click fails, "Got it" is NOT tried: it would dismiss
    the public gate without publishing (the feature-110 stall).
    """
    if _is_visible(page, _PUBLISH_ANYWAY_SEL):
        try:
            page.locator(_PUBLISH_ANYWAY_SEL).first.click()
        except Exception:
            return False
        return True
    try:
        page.locator(_GOT_IT_SEL).first.click()
    except Exception:
        return False
    return True


def _gate_showing(page) -> bool:
    """True while YouTube's "still checking your content" gate is up, in any language.

    The button is checked too: the English heading is the only text matched directly, and
    the button is what carries the bilingual label.
    """
    return _is_visible(page, _PUBLISH_ANYWAY_SEL) or _is_visible(page, _STILL_CHECKING_GATE_SEL)


def _wait_gate_clear(page, *, budget_ms: int = _GATE_CLEAR_WAIT_MS) -> None:
    """Give the gate up to `budget_ms` to dismiss after "Publish anyway". Returns early."""
    waited = 0
    while waited < budget_ms and _gate_showing(page):
        page.wait_for_timeout(1_000)
        waited += 1_000


def _finish(page, *, video_id: str) -> None:
    """Commit: click Xuất bản / Lên lịch / Lưu, and make sure it actually took."""
    if not _click_any(page, _DONE_SEL, _PUBLISH_TEXTS):
        raise YouTubeUploadError(
            "Không bấm được nút xuất bản. Video đang là bản nháp trên kênh — hãy kiểm "
            "tra và xuất bản thủ công.",
            video_id=video_id,
        )
    # Confirmation is the upload dialog going away, or Studio's post-publish share /
    # still-processing dialog appearing. NOT the dialog becoming "hidden": it is a
    # zero-size wrapper that reads as hidden from the moment it mounts, so that check
    # passed instantly and would have reported every publish a success without looking.
    waited = 0
    gate_clicks = 0
    gate_lingered = False
    while waited < _STEP_WAIT_MS:
        # "We're still checking your content" gates the publish itself (see the constant's
        # docstring above). Click "Publish anyway" once, by label, then give the gate time to
        # clear. If it is still up afterwards, the publish may still be going through, so
        # keep waiting for the real confirmation rather than failing early. Never click again:
        # retrying would keep pressing publish blindly.
        if _gate_showing(page):
            if gate_clicks == 0:
                if not _click_gate_button(page):
                    raise YouTubeUploadError(
                        "YouTube Studio hiện cảnh báo “We're still checking your content” "
                        "nhưng không tìm thấy nút “Publish anyway” hoặc “Got it”. Chưa xác "
                        "nhận đã xuất bản — kiểm tra trên Studio.",
                        video_id=video_id,
                    )
                gate_clicks += 1
                _wait_gate_clear(page)
                continue
            gate_lingered = True
        if _first_present(page, _DIALOG_SEL, timeout_ms=1_000, state="detached") is not None:
            return
        if _first_present(page, _CONFIRM_DIALOG_SEL, timeout_ms=1_000, state="attached") is not None:
            return
        page.wait_for_timeout(1_000)
        waited += 3_000
    gate_note = (
        " Cảnh báo “We're still checking your content” vẫn hiện sau khi bấm “Publish anyway”."
        if gate_lingered
        else ""
    )
    raise YouTubeUploadError(
        "Đã bấm xuất bản nhưng YouTube Studio không xác nhận (hộp thoại vẫn mở ở bước "
        f"“{_dialog_step(page) or 'không rõ'}”) — có thể còn mục bắt buộc chưa điền."
        f"{gate_note} Kiểm tra bản nháp trên kênh.",
        video_id=video_id,
    )


# -- the Studio edit page: replacing a published video's thumbnail ------------


def _open_edit_page(page, video_id: str, *, timeout_ms: int = _EDIT_PAGE_WAIT_MS):
    """Navigate to a video's edit page and confirm the metadata editor mounted.

    Three distinct failures get three distinct messages, because their fixes differ:
    not logged in (the one-time sign-in), Studio bouncing us away from the video (it
    was deleted, or the profile is on a different channel now), and the editor never
    mounting (DOM drift).
    """
    page.goto(_EDIT_URL.format(video_id=video_id), wait_until="domcontentloaded")
    try:
        page.wait_for_load_state("networkidle", timeout=5_000)
    except Exception:
        pass  # Studio keeps long-poll connections open; networkidle often never fires

    if _LOGGED_OUT_URL_RE.search(page.url or ""):
        raise YouTubeUploadError(
            "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube” để "
            "đăng nhập kênh một lần.",
            needs_login=True,
            video_id=video_id,
        )
    if video_id not in (page.url or ""):
        raise YouTubeUploadError(
            f"Không mở được trang chỉnh sửa video {video_id} "
            f"(https://youtu.be/{video_id}). Video có thể đã bị xoá, thuộc kênh khác, "
            "hoặc phiên đăng nhập đã đổi kênh.",
            video_id=video_id,
        )
    # `attached`, never `visible` — the same zero-size `ytcp-*` wrapper trait that hung
    # the first live runs of the upload flow applies to every Studio container.
    editor = _first_present(page, _EDIT_PAGE_SEL, timeout_ms=timeout_ms, state="attached")
    if editor is None:
        raise YouTubeUploadError(
            "Trang chỉnh sửa video của YouTube Studio không mở ra (giao diện có thể đã "
            "thay đổi). Hãy đổi ảnh bìa thủ công lần này và báo lỗi để cập nhật selector.",
            video_id=video_id,
        )
    return editor


def _toast_text(page) -> str:
    """Whatever Studio's toast says right now, or "". Never raises."""
    try:
        return (page.locator(_TOAST_SEL).first.inner_text(timeout=1_000) or "").strip()
    except Exception:
        return ""


def _save_button_disabled(page) -> bool:
    """True when Studio's Save button is disabled — i.e. there is nothing left to save."""
    locator = _first_present(page, _SAVE_SEL, timeout_ms=2_000, state="attached")
    if locator is None:
        return False
    try:
        return locator.get_attribute("disabled") is not None
    except Exception:
        return False


def _edit_accepted(page, *, timeout_ms: int = _THUMB_ACCEPT_MS) -> bool:
    """True once Save has become enabled — Studio's own "there is an unsaved change" bit.

    Used for every edit-page change (a new thumbnail, a new title), not just images.

    The counterpart to `_file_accepted`, and it exists for the same reason:
    `set_input_files` against a selector that matched the wrong element is a silent
    no-op, and without this check the run would sail on and report a successful save
    of nothing.
    """
    waited = 0
    while waited < timeout_ms:
        text = _toast_text(page)
        if text and _SAVE_ERROR_RE.search(text):
            return False  # Studio rejected the image; the caller quotes the toast
        if _first_present(page, _SAVE_SEL, timeout_ms=1_000, state="attached") is not None:
            if not _save_button_disabled(page):
                return True
        page.wait_for_timeout(1_000)
        waited += 2_000
    return False


def _send_thumbnail(page, image: Path, *, video_id: str) -> None:
    """Hand the image to the edit page's thumbnail editor, then prove Studio took it.

    Two strategies, the same ladder as `_send_file` and for the same reason — this is
    the step with no alternative. Set the input directly first (works while it's
    hidden); click Studio's own upload button inside `expect_file_chooser` second.

    **Unlike `_set_details`, a missing input is fatal here.** There the thumbnail is one
    field of an upload that must still finish, so a channel without thumbnail privileges
    should still get its video up. Here it *is* the job: continuing would report
    "đã cập nhật ảnh bìa" while the channel still shows the old cover.
    """
    for selector in _EDIT_THUMBNAIL_INPUT_SELS:
        locator = page.locator(selector).first
        try:
            locator.wait_for(state="attached", timeout=5_000)
            locator.set_input_files(str(image))
        except Exception:
            continue
        if _edit_accepted(page):
            return

    try:
        with page.expect_file_chooser(timeout=_STEP_WAIT_MS) as chooser_info:
            if not _click_any(
                page, _EDIT_THUMBNAIL_BUTTON_SEL, _EDIT_THUMBNAIL_TEXTS, timeout_ms=10_000
            ):
                raise YouTubeUploadError(
                    "Không tìm thấy chỗ tải ảnh bìa trên trang chỉnh sửa video. Kênh có "
                    "thể chưa được phép đặt ảnh bìa tuỳ chỉnh (cần xác minh số điện "
                    "thoại), hoặc giao diện Studio đã thay đổi.",
                    video_id=video_id,
                )
        chooser_info.value.set_files(str(image))
    except YouTubeUploadError:
        raise
    except Exception as exc:
        # Quote Studio's own message when it has one: a rejection ("Ảnh quá lớn") names
        # the real problem, while the generic text sends the user hunting for a selector
        # bug that isn't there.
        said = _toast_text(page)
        raise YouTubeUploadError(
            "Không đưa được ảnh bìa vào YouTube Studio"
            + (f" — Studio báo: “{said}”." if said else " — giao diện có thể đã thay đổi.")
            + " Hãy đổi ảnh bìa thủ công lần này và báo lỗi để cập nhật selector.",
            video_id=video_id,
        ) from exc

    if not _edit_accepted(page):
        said = _toast_text(page)
        raise YouTubeUploadError(
            "Đã chọn ảnh bìa nhưng YouTube Studio không ghi nhận thay đổi (nút “Lưu” "
            "vẫn tắt)."
            + (f" Studio báo: “{said}”." if said else "")
            + " Ảnh có thể sai định dạng, hoặc kênh chưa được phép đặt ảnh bìa tuỳ chỉnh.",
            video_id=video_id,
        )


def _save_edits(page, *, video_id: str, what: str = "ảnh bìa") -> None:
    """Click Lưu / Save and require Studio to confirm it. Raises otherwise.

    Two accepted proofs, in order of trustworthiness: Save going back to *disabled*
    (Polymer's own "no unsaved changes" state), or a toast matching `_SAVED_RE`.

    Mirrors `_finish` — and its bug. Never confirm on a state that was already true
    before the click: `#save` is disabled on arrival, so "disabled" means nothing on its
    own. It only counts because `_edit_accepted` already saw it enabled.
    """
    if not _click_any(page, _SAVE_SEL, _SAVE_TEXTS):
        raise YouTubeUploadError(
            "Không bấm được nút “Lưu” trên trang chỉnh sửa video (giao diện có thể đã "
            f"thay đổi). {what.capitalize()} chưa được đổi.",
            video_id=video_id,
        )
    waited = 0
    while waited < _SAVE_CONFIRM_MS:
        text = _toast_text(page)
        if text and _SAVE_ERROR_RE.search(text):
            raise YouTubeUploadError(
                f"YouTube Studio báo lỗi khi lưu {what}: “{text}”.", video_id=video_id
            )
        if text and _SAVED_RE.search(text):
            return
        if _save_button_disabled(page):
            return
        page.wait_for_timeout(1_000)
        waited += 1_000
    raise YouTubeUploadError(
        f"Đã bấm “Lưu” nhưng YouTube Studio không xác nhận đã lưu {what}. "
        f"Kiểm tra video trên kênh: https://youtu.be/{video_id}",
        video_id=video_id,
    )


def _dismiss_unsaved_changes(page) -> None:
    """Clear Studio's "bỏ thay đổi?" guard so the next part can navigate. Never raises.

    Only appears when a part failed *after* its image went in. Without this, one failed
    part in a batch blocks every remaining part behind a modal nobody can see.
    """
    try:
        if _first_present(page, _DISCARD_DIALOG_SEL, timeout_ms=2_000, state="attached") is None:
            return
        _click_by_text(page, _DISCARD_TEXTS, timeout_ms=5_000)
        page.wait_for_timeout(_SETTLE_MS)
    except Exception:
        pass


# -- the channel's playlists: reading, clearing, filling (039) ----------------


@dataclass
class PlaylistSyncRequest:
    """One part to place in a playlist. `video` is the key to its `.upload.json`."""

    video: Path
    video_id: str = ""  # "" → resolved from the record
    label: str = ""

    def resolve(self) -> str:
        self.video_id = self.video_id or uploaded_video_id(Path(self.video))
        return self.video_id

    def validate(self) -> None:
        if not self.resolve():
            raise YouTubeUploadError(
                f"{self.label or Path(self.video).stem}: chưa có video trên YouTube nên "
                "không thêm vào danh sách phát được."
            )


def _page_shows_studio_error(page) -> bool:
    """True if Studio rendered its generic "Oops, something went wrong" page.

    Uses `:text()`, which matches the SMALLEST element containing the string, and then
    checks that element's visibility.

    The obvious `body:has-text(...)` is WRONG here and was measured to be: `has-text`
    matches when the string appears anywhere in the subtree, and Studio pre-renders a
    hidden error component (`ytcp-permanent-operational-error-manager`) on every page. So
    `body` matched on a perfectly good page — and `body` is always visible, making the
    visibility check meaningless. Every page read as an error page, every URL candidate was
    rejected, and the flow reported "Không mở được trang phụ đề" for a page that had loaded.
    """
    for text in _STUDIO_ERROR_TEXTS:
        try:
            if page.locator(f':text("{text}")').last.is_visible(timeout=1_500):
                return True
        except Exception:
            continue
    return False


def _browser_gone(exc: Exception) -> bool:
    """True if this exception means the browser/page went away — usually the user closed it."""
    return "TargetClosedError" in type(exc).__name__ or "has been closed" in str(exc)


def _goto_playlists_page(page, channel_id: str) -> str:
    """Navigate to a page listing the channel's playlists. Returns the URL that worked.

    Tries each known URL shape and lets the DOM decide, because a wrong Studio path
    renders an error page rather than failing the navigation. Cheap: a wrong candidate is
    rejected in a second or two by the error-text check, not by the 45s page wait.
    """
    tried: list[str] = []
    for template in _PLAYLISTS_URLS:
        url = template.format(channel_id=channel_id)
        tried.append(url)
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            if _browser_gone(exc):
                raise YouTubeUploadError(
                    "Cửa sổ trình duyệt đã bị đóng trước khi đọc xong danh sách phát."
                ) from exc
            continue
        if _LOGGED_OUT_URL_RE.search(page.url or ""):
            raise YouTubeUploadError(
                "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube”.",
                needs_login=True,
            )
        if _page_shows_studio_error(page):
            continue  # wrong shape for this Studio build; try the next
        # No container check. Studio renders this page from components whose names we do
        # not reliably know, and requiring one is what made the first live run walk away
        # from a URL that had loaded perfectly. "It loaded and it isn't the error page" is
        # the strongest claim the DOM actually supports here.
        try:
            page.wait_for_load_state("networkidle", timeout=_SETTLE_AFTER_NAV_MS)
        except Exception:
            pass
        return page.url or url
    raise YouTubeUploadError(
        "Không mở được trang danh sách phát trên YouTube. Đã thử:\n  "
        + "\n  ".join(tried)
        + "\n\nBạn vẫn có thể gõ tên danh sách phát bằng tay — ô này cho phép nhập tự do."
    )


def _dom_inventory(page, limit: int = 25) -> str:
    """The distinct custom-element tags on the page, most common first.

    Attached to extraction failures so the next report *names the components* instead of
    saying "giao diện có thể đã thay đổi". Studio's element names are the one thing this
    module cannot know in advance and the one thing it always needs when something drifts.
    """
    try:
        tags = page.evaluate(
            """() => {
                const counts = {};
                for (const el of document.querySelectorAll('*')) {
                    const t = el.tagName.toLowerCase();
                    if (t.includes('-')) counts[t] = (counts[t] || 0) + 1;
                }
                return Object.entries(counts)
                    .sort((a, b) => b[1] - a[1])
                    .map(([t, n]) => `${t}×${n}`);
            }"""
        )
    except Exception:
        return "(không đọc được cấu trúc trang)"
    return ", ".join(list(tags)[:limit]) or "(trang không có component nào)"


def _row_titles(page, row_sel: str, title_sel: str) -> list[str]:
    """The visible title of every row matching `row_sel`. Never raises."""
    titles: list[str] = []
    try:
        rows = page.locator(row_sel)
        for i in range(min(rows.count(), _MAX_PLAYLIST_ENTRIES)):
            row = rows.nth(i)
            try:
                text = (row.locator(title_sel).first.inner_text(timeout=2_000) or "").strip()
            except Exception:
                text = ""
            if not text:
                try:
                    text = (row.inner_text(timeout=2_000) or "").strip().splitlines()[0]
                except Exception:
                    text = ""
            if text:
                titles.append(text)
    except Exception:
        return titles
    return titles


def _best_title(texts) -> str:
    """The likeliest playlist name among the strings found in one row.

    Longest non-metadata string wins. A title is the substantive text in a row; the other
    cells are counts, a visibility label and a date, all of which are short and all of
    which `_is_playlist_metadata` already refuses. Length is the tie-breaker that stops a
    stray one-word cell from beating a real name.
    """
    candidates = [t.strip() for t in texts if not _is_playlist_metadata(t)]
    return max(candidates, key=len) if candidates else ""


def _titles_by_playlist_link(page) -> list[str]:
    """Titles read via the anchors on the page, grouped by the playlist each points at.

    Grouping by the id in the `href` is what makes this reliable: a row links to the same
    playlist from its thumbnail, its title and its video count, so the id says which
    strings belong together and `_best_title` picks the name out of them. Live run 3 read
    each anchor independently and offered the count cells as playlist names.
    """
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    try:
        links = page.locator(_PLAYLIST_LINK_SEL)
        count = min(links.count(), _MAX_PLAYLIST_ENTRIES)
    except Exception:
        return []
    for i in range(count):
        link = links.nth(i)
        try:
            href = link.get_attribute("href") or ""
            text = (link.inner_text(timeout=2_000) or "").strip()
        except Exception:
            continue
        match = _PLAYLIST_ID_RE.search(href)
        if not match:
            continue
        key = match.group(1)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].extend(text.splitlines())
    titles = [_best_title(groups[k]) for k in order]
    return list(dict.fromkeys(t for t in titles if t))


def _extract_playlist_titles(page) -> list[str]:
    """Playlist titles off whatever this page turned out to be. [] -> nothing recognised.

    Each row shape is tried first, then the anchor pass. Both feed every string in a row
    through `_best_title` rather than trusting position: taking the row's first line is
    what produced a dropdown of "No videos / 75 videos / 31 videos".
    """
    for row_sel in _PLAYLIST_ROW_SELS:
        try:
            rows = page.locator(row_sel)
            count = min(rows.count(), _MAX_PLAYLIST_ENTRIES)
        except Exception:
            continue
        titles = []
        for i in range(count):
            try:
                text = rows.nth(i).inner_text(timeout=2_000) or ""
            except Exception:
                continue
            best = _best_title(text.splitlines())
            if best:
                titles.append(best)
        if titles:
            return list(dict.fromkeys(titles))
    return _titles_by_playlist_link(page)


def fetch_playlists(*, headless: bool = False) -> list[str]:
    """Every playlist title on the logged-in channel, in Studio's own order.

    Titles rather than ids, because the upload picker searches by title — a title is the
    one identifier the rest of this flow can actually act on. Duplicates collapse: if a
    channel really has two playlists of the same name, neither this nor the picker it
    feeds can tell them apart, and pretending otherwise would be worse than saying so.
    """
    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=headless)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(_STEP_WAIT_MS)
        page.goto(_STUDIO_HOME, wait_until="domcontentloaded")
        if _LOGGED_OUT_URL_RE.search(page.url or ""):
            raise YouTubeUploadError(
                "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube”.",
                needs_login=True,
            )
        channel_id, _name = _current_channel(page)
        if not channel_id:
            raise YouTubeUploadError(
                "Không xác định được kênh đang đăng nhập — thử “Đăng nhập YouTube” lại."
            )
        landed = _goto_playlists_page(page, channel_id)
        titles = _extract_playlist_titles(page)
        if not titles:
            raise YouTubeUploadError(
                f"Mở được trang danh sách phát ({landed}) nhưng không đọc được tên danh "
                "sách phát nào — giao diện YouTube đã đổi tên component.\n\n"
                f"Component trên trang: {_dom_inventory(page)}\n\n"
                "Gửi dòng trên để cập nhật selector. Trong lúc đó bạn vẫn gõ tên danh "
                "sách phát bằng tay được."
            )
        return titles
    except YouTubeUploadError:
        raise
    except Exception as exc:
        # Closing the window mid-run is a normal thing for a person to do; it should read
        # as one sentence, not a Playwright traceback.
        if _browser_gone(exc):
            raise YouTubeUploadError(
                "Cửa sổ trình duyệt đã bị đóng trước khi đọc xong danh sách phát."
            ) from exc
        raise
    finally:
        _close(context, playwright)


def _open_playlist_page(page, playlist: str) -> None:
    """Navigate to `playlist`'s own page, found by title on the channel's playlist list."""
    page.goto(_STUDIO_HOME, wait_until="domcontentloaded")
    if _LOGGED_OUT_URL_RE.search(page.url or ""):
        raise YouTubeUploadError(
            "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube”.",
            needs_login=True,
        )
    channel_id, _name = _current_channel(page)
    _goto_playlists_page(page, channel_id)
    # Exact title match only, and the same wide net the reader uses. A substring match
    # here would open "Phần 1" for "Phần 10" — and the next thing this code does is empty
    # whatever it opened, so an approximate match is not a cosmetic bug.
    for row_sel in (*_PLAYLIST_ROW_SELS, _PLAYLIST_LINK_SEL):
        try:
            rows = page.locator(row_sel)
            count = min(rows.count(), _MAX_PLAYLIST_ENTRIES)
        except Exception:
            continue
        for i in range(count):
            row = rows.nth(i)
            try:
                title = (row.inner_text(timeout=2_000) or "").strip().splitlines()
            except Exception:
                continue
            if title and title[0].strip() == playlist:
                row.click()
                page.wait_for_timeout(_SETTLE_MS)
                return
    raise YouTubeUploadError(
        f"Không tìm thấy danh sách phát “{playlist}” trên kênh.\n\n"
        f"Component trên trang: {_dom_inventory(page)}\n\n"
        "Bấm “Tải danh sách…” để xem danh sách hiện có, hoặc tạo nó trên YouTube trước."
    )


def _playlist_entries(page) -> list[str]:
    """Titles currently in the open playlist.

    Captured BEFORE clearing. Clearing is destructive and per-row, so if it fails halfway
    this list is the only thing that turns "your playlist is broken" into something the
    user can act on — and it is the one thing that cannot be recovered afterwards.
    """
    return _row_titles(page, _PLAYLIST_ENTRY_SEL, _PLAYLIST_ENTRY_TITLE_SEL)


def _remove_first_entry(page) -> bool:
    """Remove the playlist's first entry. False if there was nothing to remove."""
    rows = page.locator(_PLAYLIST_ENTRY_SEL)
    try:
        if rows.count() == 0:
            return False
    except Exception:
        return False
    row = rows.first
    try:
        row.locator(_PLAYLIST_ROW_MENU_SEL).first.click(timeout=_CLEAR_ROW_WAIT_MS)
    except Exception:
        return False
    page.wait_for_timeout(_SETTLE_MS)
    if not _click_by_text(page, _PLAYLIST_REMOVE_TEXTS, timeout_ms=_CLEAR_ROW_WAIT_MS):
        page.keyboard.press("Escape")  # leave no menu covering the next row
        return False
    page.wait_for_timeout(_BETWEEN_PLAYLIST_OPS_MS)
    return True


def _clear_playlist(page, *, on_progress=None, should_cancel=None) -> int:
    """Remove every entry from the open playlist. Returns how many went.

    Loops on "remove the first row" rather than iterating a snapshot: the DOM re-renders
    after each removal, so held row handles go stale. The count guard is a runaway stop —
    if a removal silently no-ops, the count stops falling and we raise instead of
    hammering Studio until someone kills the browser.
    """
    def _count() -> int:
        try:
            return page.locator(_PLAYLIST_ENTRY_SEL).count()
        except Exception:
            return 0

    removed = 0
    stalled = 0
    while removed < _MAX_PLAYLIST_ENTRIES:
        _check_cancel(should_cancel)
        before = _count()
        if not before:
            return removed
        _remove_first_entry(page)
        after = _count()
        # The COUNT is the only thing trusted here, never the click's return value. A menu
        # item can be found and clicked and still not remove anything — and treating that
        # as progress resets the stall counter, which turns this guard from "give up after
        # 3" into "hammer Studio 500 times". Measured: that is exactly what happened.
        if after < before:
            removed += before - after
            stalled = 0
            _report(on_progress, f"Đã gỡ {removed} video khỏi danh sách phát…")
        else:
            stalled += 1
        if stalled >= 3:
            raise YouTubeUploadError(
                f"Không gỡ được video khỏi danh sách phát (đã gỡ {removed}, còn {after}). "
                "Giao diện Studio có thể đã thay đổi — kiểm tra danh sách phát trên kênh."
            )
    raise YouTubeUploadError(
        f"Danh sách phát có quá {_MAX_PLAYLIST_ENTRIES} video — dừng để an toàn."
    )


def _playlist_is_empty(page) -> bool:
    try:
        return page.locator(_PLAYLIST_ENTRY_SEL).count() == 0
    except Exception:
        return False


def _add_to_playlist(page, video_id: str, playlist: str, *, on_progress=None) -> None:
    """Add one already-uploaded video to `playlist` via its edit page.

    The same surface 034 uses to replace a thumbnail — proven navigation and save
    confirmation — driving the picker DOM `_set_playlist` already knows.
    """
    _open_edit_page(page, video_id)
    _set_playlist(page, playlist, on_progress=on_progress)
    page.wait_for_timeout(_SETTLE_MS)
    _save_edits(page, video_id=video_id)


def sync_playlist_batch(
    playlist: str,
    requests,
    *,
    headless: bool = False,
    on_progress=None,
    on_part_done=None,
    should_cancel=None,
    on_checkpoint=None,
) -> dict:
    """Empty `playlist`, then add every request's video in order. ONE browser session.

    Phased deliberately, and the phases do not overlap: the clear must finish AND verify
    empty before a single video is added. A half-cleared playlist that then receives a
    partial re-add is worse than either end state and impossible to reason about
    afterwards — so a clear that doesn't verify raises, and nothing is added.

    Returns `{"had": [...titles...], "removed": n, "added": [...labels...]}` so the caller
    can tell the user what was in there, which matters most when something went wrong.
    """
    requests = list(requests)
    playlist = (playlist or "").strip()
    if not playlist:
        raise YouTubeUploadError("Chưa chọn danh sách phát.")
    if not requests:
        raise YouTubeUploadError("Không có phần nào đã tải lên để thêm vào danh sách phát.")
    for request in requests:  # fail fast, before the browser costs anything
        request.validate()

    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=headless)
    had: list[str] = []
    removed = 0
    added: list[str] = []
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(_STEP_WAIT_MS)

        _report(on_progress, f"Mở danh sách phát “{playlist}”…")
        _open_playlist_page(page, playlist)
        had = _playlist_entries(page)

        _report(on_progress, f"Xoá {len(had)} video khỏi danh sách phát…")
        removed = _clear_playlist(page, on_progress=on_progress, should_cancel=should_cancel)
        if not _playlist_is_empty(page):
            raise YouTubeUploadError(
                f"Danh sách phát “{playlist}” chưa trống sau khi xoá (đã gỡ {removed}/"
                f"{len(had)}). Dừng lại — không thêm video vào một danh sách dở dang. "
                "Kiểm tra trên YouTube rồi thử lại."
            )

        for index, request in enumerate(requests):
            _check_cancel(should_cancel)
            if on_checkpoint is not None:
                on_checkpoint()  # pause holds BETWEEN parts, never mid-transfer
            label = request.label or Path(request.video).stem
            if index:
                page.wait_for_timeout(_BETWEEN_PLAYLIST_OPS_MS)
            _report(on_progress, f"{label}: thêm vào danh sách phát…")
            try:
                _add_to_playlist(page, request.resolve(), playlist, on_progress=on_progress)
            except UploadCancelled:
                raise
            except YouTubeUploadError as exc:
                if on_part_done is not None:
                    on_part_done(index, None, str(exc))
                if exc.needs_login:
                    raise
                continue
            added.append(label)
            if on_part_done is not None:
                on_part_done(index, label, "")
    finally:
        _close(context, playwright)
    return {"had": had, "removed": removed, "added": added}


# -- uploading a subtitle track (044) -----------------------------------------


@dataclass
class SubtitleRequest:
    """One part's `.srt` and the video it belongs on."""

    video: Path  # the .mp4 — key to <stem>.upload.json and to <stem>.srt
    subtitle: Path
    video_id: str = ""
    label: str = ""

    def resolve(self) -> str:
        self.video_id = self.video_id or uploaded_video_id(Path(self.video))
        return self.video_id

    def validate(self) -> None:
        name = self.label or Path(self.video).stem
        if not self.resolve():
            raise YouTubeUploadError(
                f"{name}: chưa có video trên YouTube nên không tải phụ đề lên được."
            )
        srt = Path(self.subtitle)
        if not srt.is_file():
            raise YouTubeUploadError(f"{name}: không tìm thấy file phụ đề {srt.name}.")
        if not srt.stat().st_size:
            raise YouTubeUploadError(f"{name}: file phụ đề rỗng.")


def _open_subtitles_page(page, video_id: str) -> str:
    """Navigate to a video's subtitles surface. Returns the URL that worked.

    Tries each known shape and lets the DOM decide, because a wrong Studio URL renders an
    error page rather than failing the navigation — the 039 lesson, applied up front.
    Deliberately does NOT wait for a container element: 039 spent two rounds walking away
    from a page that had loaded because a guessed `ytcp-*` wrapper wasn't there.
    """
    tried: list[str] = []
    for template in _SUBTITLE_URLS:
        url = template.format(video_id=video_id)
        tried.append(url)
        try:
            page.goto(url, wait_until="domcontentloaded")
        except Exception as exc:
            if _browser_gone(exc):
                raise YouTubeUploadError(
                    "Cửa sổ trình duyệt đã bị đóng khi đang tải phụ đề lên.",
                    video_id=video_id,
                ) from exc
            continue
        if _LOGGED_OUT_URL_RE.search(page.url or ""):
            raise YouTubeUploadError(
                "Profile YouTube chưa đăng nhập. Vào Settings → “Đăng nhập YouTube”.",
                needs_login=True, video_id=video_id,
            )
        if _page_shows_studio_error(page):
            continue
        try:
            page.wait_for_load_state("networkidle", timeout=_SETTLE_AFTER_NAV_MS)
        except Exception:
            pass
        return page.url or url
    raise YouTubeUploadError(
        f"Không mở được trang phụ đề của video {video_id}. Đã thử:\n  "
        + "\n  ".join(tried),
        video_id=video_id,
    )


def _click_text_anywhere(page, texts, *, timeout_ms: int = _STEP_WAIT_MS) -> bool:
    """Click whatever element actually shows `text`, whatever tag it happens to be.

    `_click_by_text` only looks at `ytcp-button` / `tp-yt-paper-button` / `button`, which is
    right for buttons and useless for anything else. The live failure was a *dropdown*
    reading "Set language": not a button, so both the id guesses and the button-text search
    missed it, and the run sat on a page whose control was plainly visible.

    Playwright's `:text()` matches the SMALLEST element containing the text, so this lands
    on the control itself rather than a wrapper that happens to contain it — and it needs
    no knowledge of Studio's component names, which is the part that keeps being wrong.
    """
    for text in texts:
        locator = page.locator(f':text("{text}")').last
        try:
            if locator.is_visible(timeout=max(1_000, timeout_ms // max(1, len(texts)))):
                locator.click()
                return True
        except Exception:
            continue
    return False


def _text_is_visible(page, texts, *, timeout_ms: int = 2_000) -> bool:
    """True if any of `texts` is on screen. The read-only half of `_click_text_anywhere`.

    Used to decide whether a control is there *before* clicking it, which matters when the
    click has a side effect that cannot be undone — a Continue that opens an OS file window
    being the one that hung a live run.
    """
    for text in texts:
        try:
            if page.locator(f':text("{text}")').last.is_visible(timeout=timeout_ms):
                return True
        except Exception:
            continue
    return False


def _page_actions(page, limit: int = 30) -> str:
    """The visible clickable labels on the page, deduped.

    A click ladder fails because the label it wants isn't there — so the diagnostic that
    actually resolves it is the list of labels that ARE. `_dom_inventory` names components
    and answers a different question (which selectors exist); this answers "what could I
    have clicked".
    """
    try:
        labels = page.evaluate(
            r"""() => {
                const out = [];
                const sel = 'button, ytcp-button, tp-yt-paper-button, [role=button],'
                          + ' ytcp-text-dropdown-trigger, ytcp-form-select, a';
                const walk = (root) => {
                    for (const el of root.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 2 || r.height < 2) continue;
                        const t = (el.innerText || el.getAttribute('aria-label') || '')
                                    .trim().split('\n')[0];
                        if (t) out.push(t.slice(0, 60));
                    }
                    for (const el of root.querySelectorAll('*'))
                        if (el.shadowRoot) walk(el.shadowRoot);
                };
                walk(document);
                return [...new Set(out)];
            }"""
        )
    except Exception as exc:
        # Report the reason: a diagnostic that fails silently is worse than none, and this
        # one did exactly that on its first real use.
        return f"(không đọc được các nút trên trang: {exc!r})"
    return " | ".join(list(labels)[:limit]) or "(trang không có nút nào)"


def _subtitle_language_gate(page) -> bool:
    """True if the page is showing the "Set language" gate rather than the subtitles table.

    Detected by its Confirm button, which the subtitles table does not have. Reading the
    gate rather than assuming it away is the whole point: the first live run hit it, found
    no file input (correctly — there is none until it is answered) and blamed the selectors.
    """
    for text in _SUB_CONFIRM_TEXTS:
        try:
            if page.locator(
                f'ytcp-button:has-text("{text}"), button:has-text("{text}")'
            ).first.is_visible(timeout=2_000):
                return True
        except Exception:
            continue
    return False


def _pick_vietnamese(page) -> bool:
    """Choose Vietnamese in an open language dropdown.

    MEASURED live (scripts/diagnose_subtitles.py): the list renders in ENGLISH even with
    `?hl=vi`, so `:text("Tiếng Việt")` matches nothing while `:text("Vietnamese")` matches
    and is visible. The previous version typed the Vietnamese name into the dropdown's
    search box *before* looking — filtering an English list down to nothing, then correctly
    finding nothing. That is why the run sat on the Languages page with Confirm greyed out.

    So: look for the item FIRST, and fall back to the search box only for a list long enough
    to need it — typing the same name that is then looked for, never a different one.
    """
    for text in _VIETNAMESE_TEXTS:
        if _click_text_anywhere(page, (text,), timeout_ms=4_000):
            return True

    search = _first_present(page, _LANGUAGE_SEARCH_SEL, timeout_ms=3_000)
    if search is None:
        return False
    for text in _VIETNAMESE_TEXTS:
        try:
            search.click()
            page.keyboard.press("ControlOrMeta+A")
            page.keyboard.type(text, delay=_TYPE_DELAY_MS)
        except Exception:
            return False
        page.wait_for_timeout(_SETTLE_MS)
        if _click_text_anywhere(page, (text,), timeout_ms=4_000):
            return True
    return False


def _answer_subtitle_language_gate(page) -> bool:
    """Set the video's language to Vietnamese and confirm. False if the gate is still up.

    The "Make this the default for my channel" checkbox is left exactly as YouTube presents
    it (ticked). Changing a channel-level default is not this feature's business, and
    unticking it would make every later video hit this same gate again.
    """
    opened = _click_any(
        page, _SUB_LANG_GATE_SEL, _SUB_LANG_GATE_TEXTS, timeout_ms=10_000
    ) or _click_text_anywhere(page, _SUB_LANG_GATE_TEXTS, timeout_ms=10_000)
    if not opened:
        return False
    page.wait_for_timeout(_SETTLE_MS)

    if not _pick_vietnamese(page):
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(_SETTLE_MS)

    if not _click_by_text(page, _SUB_CONFIRM_TEXTS, timeout_ms=_STEP_WAIT_MS):
        _click_text_anywhere(page, _SUB_CONFIRM_TEXTS, timeout_ms=8_000)
    page.wait_for_timeout(_SETTLE_MS)
    return not _subtitle_language_gate(page)


def _input_takes_subtitles(locator) -> bool:
    """False when a file input plainly wants something other than a caption file.

    `set_input_files` does not care what an input is *for*: hand the .srt to Studio's
    video-upload input and the browser starts uploading a caption file as a video. The
    dialog scoping in `_SUB_FILE_INPUT_SELS` is the first guard against that; this is the
    second, and it asks the element itself — `accept` is the input's own statement of what
    it wants. Silence is not treated as a refusal: plenty of Studio inputs carry no
    `accept` at all, and the scoping already covers those.
    """
    try:
        accept = (locator.get_attribute("accept", timeout=1_000) or "").lower()
    except Exception:
        return True
    return not ("video" in accept or "image" in accept)


def _choose_with_timing(page) -> bool:
    """Tick the "With timing" branch of the file-type dialog — never the other one.

    Worth its own function because the tag-agnostic click cannot be trusted here.
    Playwright's `:text()` is a case-insensitive SUBSTRING match and `_click_text_anywhere`
    takes `.last`, so on a Vietnamese-rendered dialog `:text("Có mã thời gian")` also
    matches "**Không** có mã thời gian" — the *Without timing* radio, which is the last of
    the two and would therefore win. That branch hands the file to speech recognition and
    discards the exact boundaries feature 040 measured out of the TTS run.

    `:text-is()` is the exact-match form and is tried first; the substring form stays as a
    fallback for a label with trailing markup, with an explicit "is this the other radio?"
    read on whatever it lands on.
    """
    for text in _SUB_WITH_TIMING_TEXTS:
        for selector in (f':text-is("{text}")', f':text("{text}")'):
            locator = page.locator(selector).first
            try:
                if not locator.is_visible(timeout=2_000):
                    continue
                label = (locator.inner_text(timeout=1_500) or "").lower()
            except Exception:
                continue
            if "without" in label or "không" in label:
                continue  # the other radio, caught by the substring match
            try:
                locator.click()
                return True
            except Exception:
                continue
    return False


def _send_subtitle_file(page, srt: Path, *, video_id: str) -> None:
    """Drive the "Upload manual" dialog and hand it the .srt.

    The whole sequence is measured, not guessed:
        page ->  "Upload manual"  ->  [ With timing | Without timing ]  ->  Continue
    and an `input[type=file]` exists inside that dialog.

    **Continue is only ever clicked inside `expect_file_chooser`.** That single rule is what
    the shape of this function is for. Studio's Continue calls `.click()` on the picker's
    input, which opens the operating system's file window; Playwright can only intercept
    that while an expectation is armed, and an un-intercepted native window blocks the whole
    browser with no exception and no timeout. The first live run hung exactly there — the
    macOS file table on screen, the run waiting forever — because the old loop set an input
    directly and then clicked Continue unguarded.

    The direct set still comes first: it needs no OS window at all. It is no longer treated
    as proof of anything, because `set_input_files` against the wrong element is a silent
    no-op — the guarded Continue below is what covers that case.
    """
    if not _click_text_anywhere(page, _SUB_UPLOAD_TEXTS, timeout_ms=10_000):
        raise YouTubeUploadError(
            "Không tìm thấy nút tải phụ đề lên trên trang phụ đề.\n\n"
            f"Nút trên trang: {_page_actions(page)}\n"
            f"Component: {_dom_inventory(page)}",
            video_id=video_id,
        )
    page.wait_for_timeout(_SETTLE_MS)

    # Our file has timings; the other branch throws them away.
    _choose_with_timing(page)
    page.wait_for_timeout(_SETTLE_MS)

    sent_directly = False
    for selector in _SUB_FILE_INPUT_SELS:
        locator = page.locator(selector).first
        try:
            locator.wait_for(state="attached", timeout=5_000)
            if not _input_takes_subtitles(locator):
                continue
            locator.set_input_files(str(srt))
        except Exception:
            continue
        sent_directly = True
        page.wait_for_timeout(_SETTLE_MS)
        break

    # Dialog gone after the direct set: the file was taken and there is nothing to press.
    if not _text_is_visible(page, _SUB_CONTINUE_TEXTS):
        if sent_directly:
            return
        raise YouTubeUploadError(
            "Hộp thoại tải phụ đề không hiện nút tiếp tục, và không có ô nhận file.\n\n"
            f"Nút trên trang: {_page_actions(page)}\n"
            f"Component: {_dom_inventory(page)}",
            video_id=video_id,
        )

    try:
        with page.expect_file_chooser(timeout=_SUB_CHOOSER_WAIT_MS) as chooser:
            _click_text_anywhere(page, _SUB_CONTINUE_TEXTS, timeout_ms=10_000)
        chooser.value.set_files(str(srt))
    except Exception as exc:
        # No OS window opened. If the input already has the file that is the *expected*
        # outcome — Studio moved on without asking. If it does not, this is a real failure.
        if sent_directly:
            return
        raise YouTubeUploadError(
            "Không đưa được file phụ đề vào hộp thoại tải lên.\n\n"
            f"Nút trên trang: {_page_actions(page)}\n"
            f"Component: {_dom_inventory(page)}",
            video_id=video_id,
        ) from exc


def _click_subtitle_edit(page) -> bool:
    """Open the caption editor for the track that was just uploaded.

    Scoped to the Vietnamese row first. The page lists one row per language and
    `_click_text_anywhere` takes `.last`, so on a video that already carries other tracks
    the page-wide click would open somebody else's row. The scoping uses row selectors that
    are plain HTML/ARIA (`tr`, `[role=row]`) alongside the Studio ones, for the same reason
    the file input is the gate in `_send_subtitle_file`: those cannot be renamed away.

    A single-row video — the common case here — needs no scoping at all, so failing to find
    a row is not a failure; it falls through to the page-wide click.
    """
    for lang in _SUB_VIETNAMESE_TEXTS:
        for text in _SUB_EDIT_TEXTS:
            try:
                row = page.locator(f'{_SUB_ROW_SEL}:has-text("{lang}")').first
                target = row.locator(f':text("{text}")').first
                if target.is_visible(timeout=2_000):
                    target.click()
                    return True
            except Exception:
                continue
    return _click_text_anywhere(page, _SUB_EDIT_TEXTS, timeout_ms=15_000)


def _cue_probe(srt: Path) -> str:
    """A short piece of the .srt's first spoken line, for finding it on screen later.

    The editor is loaded when it is showing *our* track, and the only thing that proves
    that is our own text. Index numbers and `-->` timing lines are skipped; what comes back
    is a snippet short enough to survive the editor's own wrapping and free of the double
    quotes and backslashes that would break the `:text("…")` selector it goes into.

    Empty when the file offers nothing usable — the caller has a structural fallback.
    """
    try:
        lines = srt.read_text(encoding="utf-8").splitlines()
    except Exception:
        return ""
    for line in lines:
        text = line.strip()
        if not text or text.isdigit() or "-->" in text:
            continue
        snippet = text[:24].split('"')[0].split("\\")[0].strip()
        return snippet if len(snippet) >= 4 else ""
    return ""


def _editor_caption_fields(page) -> int:
    """How many filled text fields are on screen.

    The structural half of `_wait_for_subtitle_editor`, used when the .srt yields no probe
    text. A loaded caption editor is dense with them — a text box plus two timestamp boxes
    per cue — while the translations list it was opened from has none. That gap is wide
    enough to read without naming a single Studio component, which is the point.
    """
    try:
        return int(
            page.evaluate(
                r"""() => {
                    let n = 0;
                    const walk = (root) => {
                        for (const el of root.querySelectorAll(
                                'textarea, input, [contenteditable]')) {
                            const raw = el.value !== undefined ? el.value : el.innerText;
                            if ((raw || '').trim()) n++;
                        }
                        for (const el of root.querySelectorAll('*'))
                            if (el.shadowRoot) walk(el.shadowRoot);
                    };
                    walk(document);
                    return n;
                }"""
            )
        )
    except Exception:
        return 0


def _wait_for_subtitle_editor(page, srt: Path, *, timeout_ms: int = _SUB_EDITOR_WAIT_MS) -> bool:
    """Block until the caption editor is actually showing the track.

    MEASURED live: **Publish pressed on a still-loading editor fails with "no subtitles".**
    Studio publishes what is on screen, and for a second or two after "Edit subtitles" that
    is nothing at all. This is the one step in the flow where being early is worse than
    being slow — the click is not a no-op, it is a publish of an empty track.

    Two independent signals, either of which is enough:

    * our own first cue appears on screen — proof the editor loaded *this* track, not just
      that some editor mounted;
    * failing that (a file whose first line is too short to search for), enough filled text
      fields to be a caption table rather than the list we came from.
    """
    probe = _cue_probe(srt)
    waited = 0
    while waited < timeout_ms:
        if probe and _text_is_visible(page, (probe,), timeout_ms=1_000):
            return True
        if _editor_caption_fields(page) >= _SUB_EDITOR_MIN_FIELDS:
            return True
        page.wait_for_timeout(1_000)
        waited += 2_000
    return False


def _publish_subtitle_track(page, srt: Path, *, video_id: str) -> bool:
    """Publish the draft that the upload created.

    MEASURED live, on the run that finally got the file in: sending the .srt only produces a
    **draft**. Studio says so itself — "Vietnamese subtitles uploaded" — and the track stays
    unpublished, which means no viewer can turn the captions on. The upload and the publish
    are two different surfaces:

        translations page -> "Edit subtitles" -> [ editor loads the cues ] -> "Publish"

    Before this, the flow pressed Publish on the translations page, where there is nothing
    of that name to press; `_subtitle_is_published` then correctly refused to confirm and
    the part failed with the file sitting in Studio as a draft.

    The wait between the two clicks is not politeness. An editor that has not finished
    loading publishes nothing and reports "no subtitles", so this raises rather than press
    a button that would replace a good draft with an empty track.
    """
    if _click_subtitle_edit(page):
        page.wait_for_timeout(_SETTLE_MS)
    if not _wait_for_subtitle_editor(page, srt):
        raise YouTubeUploadError(
            "Trình chỉnh sửa phụ đề không tải xong nội dung, nên không bấm Publish "
            "(bấm sớm sẽ xuất bản một bản phụ đề rỗng).\n\n"
            f"Nút trên trang: {_page_actions(page)}\n"
            f"Component: {_dom_inventory(page)}\n\n"
            f"File .srt vẫn nằm trong Studio ở dạng bản nháp: mở "
            f"https://studio.youtube.com/video/{video_id}/translations, bấm "
            "'Edit subtitles', đợi phụ đề hiện ra rồi bấm 'Publish'.",
            video_id=video_id,
        )
    # Even with the cues on screen, Studio keeps wiring the editor up for a moment.
    page.wait_for_timeout(_SUB_EDITOR_SETTLE_MS)
    # `_click_by_text` first: the editor's Publish is a Studio button, and the button-scoped
    # search cannot land on a stray row label that happens to read "Published".
    if _click_by_text(page, _SUB_PUBLISH_TEXTS, timeout_ms=_STEP_WAIT_MS):
        return True
    return _click_text_anywhere(page, _SUB_PUBLISH_TEXTS, timeout_ms=10_000)


def _subtitle_is_published(page, *, timeout_ms: int = _STEP_WAIT_MS) -> bool:
    """True once the subtitles table reports a published track.

    The confirmation, and the reason this flow can claim success at all. Same posture as
    034's save gate: never report a track uploaded because a click was made — report it
    because Studio says the track exists.
    """
    waited = 0
    while waited < timeout_ms:
        for text in _SUB_PUBLISHED_TEXTS:
            try:
                if page.locator(f'{_SUB_STATE_SEL}:has-text("{text}")').first.is_visible(
                    timeout=1_500
                ):
                    return True
            except Exception:
                continue
        page.wait_for_timeout(1_000)
        waited += 2_500
    return False


def upload_subtitle_one(page, request: SubtitleRequest, *, on_progress=None) -> str:
    """Upload one part's `.srt` to its video. Returns the video id.

    Nothing is recorded until Studio shows a published track, so a failure leaves the
    record untouched — a subtitle upload cannot duplicate or destroy anything, which is
    what makes this the least dangerous of the three Studio flows.
    """
    request.validate()
    video_id = request.resolve()

    _report(on_progress, "Mở trang phụ đề…")
    _open_subtitles_page(page, video_id)

    if _subtitle_language_gate(page):
        _report(on_progress, "Đặt ngôn ngữ video…")
        if not _answer_subtitle_language_gate(page):
            raise YouTubeUploadError(
                "Video này chưa đặt ngôn ngữ, và không đặt tự động được.\n\n"
                f"Nút trên trang: {_page_actions(page)}\n"
                f"Component: {_dom_inventory(page)}\n\n"
                "Gửi hai dòng trên để cập nhật selector. Trong lúc đó: mở "
                f"https://studio.youtube.com/video/{video_id}/translations, chọn ngôn ngữ "
                "rồi bấm Confirm, sau đó chạy lại.",
                video_id=video_id,
            )

    _report(on_progress, "Gửi file phụ đề…")
    _send_subtitle_file(page, Path(request.subtitle), video_id=video_id)
    page.wait_for_timeout(_SETTLE_MS)

    _report(on_progress, "Mở trình chỉnh sửa & xuất bản phụ đề…")
    _publish_subtitle_track(page, Path(request.subtitle), video_id=video_id)
    if not _subtitle_is_published(page):
        raise YouTubeUploadError(
            "Đã gửi file phụ đề nhưng YouTube Studio không xác nhận đã xuất bản — phụ đề "
            "có thể đang ở dạng bản nháp.\n\n"
            f"Nút trên trang: {_page_actions(page)}\n"
            f"Component: {_dom_inventory(page)}\n\n"
            f"Mở https://studio.youtube.com/video/{video_id}/translations, bấm "
            "'Edit subtitles' rồi 'Publish' để xuất bản thủ công.",
            video_id=video_id,
        )
    write_upload_state(
        Path(request.video),
        subtitle_uploaded_at=_now_iso(),
        subtitle_file=Path(request.subtitle).name,
    )
    return video_id


def upload_subtitle_batch(
    requests, *, headless: bool = False, on_progress=None,
    on_part_done=None, should_cancel=None,
    on_checkpoint=None,
) -> list:
    """Upload every request's `.srt` through ONE browser session.

    Same contract as the other batches: headed, one failing part does not abort the run,
    `needs_login` does.
    """
    requests = list(requests)
    for request in requests:  # fail fast, before the browser costs anything
        request.validate()

    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=headless)
    done: list = []
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(_STEP_WAIT_MS)
        for index, request in enumerate(requests):
            _check_cancel(should_cancel)
            if on_checkpoint is not None:
                on_checkpoint()  # pause holds BETWEEN parts, never mid-transfer
            label = request.label or Path(request.video).stem
            if index:
                page.wait_for_timeout(_BETWEEN_SUBTITLES_MS)
            try:
                upload_subtitle_one(
                    page, request,
                    on_progress=lambda m, lbl=label: _report(on_progress, f"{lbl}: {m}"),
                )
            except UploadCancelled:
                raise
            except YouTubeUploadError as exc:
                if on_part_done is not None:
                    on_part_done(index, "", str(exc))
                if exc.needs_login:
                    raise
                continue
            done.append(label)
            if on_part_done is not None:
                on_part_done(index, label, "")
    finally:
        _close(context, playwright)
    return done


def _parse_iso(value: str) -> datetime | None:
    """A stored ISO timestamp, or None for an absent/empty/garbled one."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# -- public entry points ------------------------------------------------------


# -- per-video comment, posted and pinned after publish (feature 111) ----------

# Used until a novel saves its own text. The bank number in it is posted publicly under
# every video that gets the comment, so it is public by design.
DEFAULT_UPLOAD_COMMENT = (
    "Các bác bơm tí lúa mình có động lực làm video sớm nhé!\n"
    "19038324284018\n"
    "Techcombank"
)
# Visibilities where a viewer can comment. `private` is skipped. The scheduled and
# members-first ones may not be public yet, so the comment can fail there; that is a
# warning, never a failed publish.
COMMENT_VISIBILITIES = ("public", "unlisted", "schedule", "members_then_public")

# Studio's comments page for the video, opened straight after publish. Probe-confirmed on
# 2nirnSM10vk: the comment row is `ytcp-comment-thread`, and the box is `ytcp-commentbox`
# with a `ytcp-comment-button` labelled "Comment". Studio shows English without `hl`.
# Still UNVERIFIED: the ⋮ menu button and the pin labels (no comment on that video to open a menu on). A wrong selector only produces a warning.
_STUDIO_COMMENTS_URL = "https://studio.youtube.com/video/{video_id}/comments"
_COMMENT_BOX_SEL = (
    "ytcp-commentbox textarea, ytcp-commentbox #contenteditable-root, "
    "ytcp-commentbox [contenteditable='true']"
)
# Scoped to the "Comment" label: the same button row also holds "Cancel", and a bare
# `button` match could cancel the comment instead of posting it (seen live 2026-11-27).
_COMMENT_SUBMIT_SEL = (
    'ytcp-comment-button button:text-is("Comment"), '
    'ytcp-comment-button button:text-is("Bình luận")'
)
_COMMENT_SUBMIT_TEXTS = ("Comment", "Bình luận")
_COMMENT_THREAD_SEL = "ytcp-comment-thread"
# The X on the "Response status" filter chip (probe-confirmed 2026-11-27).
_FILTER_CHIP_X_SEL = "ytcp-icon-button[aria-label*='Remove' i]"
# Searched from inside a thread (`thread.locator`), so no thread prefix here. Probe-confirmed
# 2026-11-27: `ytcp-icon-button#action-menu-button`, aria-label "Action menu".
_COMMENT_MENU_SEL = (
    "ytcp-icon-button#action-menu-button, ytcp-icon-button[aria-label*='action' i]"
)
# Menu items are matched by their whole text, in Python (see `_click_menu_item`). Probe
# 2026-11-27: the item reads "Pin\n", which Playwright's `:text-is` does not match, and a
# substring match would also catch "Unpin" / "Bỏ ghim", which un-pin the comment.
_PIN_MENU_ITEM_SEL = "tp-yt-paper-item"
_PIN_LABELS = ("Pin", "Pin comment", "Ghim", "Ghim bình luận")
# Picking the menu item opens "Pin this comment? … Cancel / Pin" (probe 2026-11-27). The
# dialog's Pin button is the one that pins; "Cancel" never matches.
_PIN_CONFIRM_SEL = "ytcp-button, tp-yt-paper-button, button"
_PIN_CONFIRM_LABELS = ("Pin", "Ghim")
# Studio's toast after a pin lands ("Comment pinned"). Pinned is recorded only once it shows.
_PIN_TOAST_SEL = "ytcp-toast, tp-yt-paper-toast, [role='alert']"
# "Pin this comment?" shows its buttons before it is ready: a click right away was lost
# (seen live 2026-11-27). Wait this long after the dialog appears before clicking Pin.
_PIN_DIALOG_LOAD_MS = 2_000
# After Studio confirms the pin, keep the tab open this long so the pin request lands
# before the caller closes it.
_PIN_LAND_MS = 3_000
# A Pin click that left the dialog open did not register: click it again, up to this many times.
_PIN_CLICK_ATTEMPTS = 3
# How long the comment menu and the confirmation dialog get to appear.
_PIN_APPEAR_MS = 10_000


def _should_comment(request: UploadRequest) -> bool:
    """True if this part should get a comment: text set and visibility allows comments."""
    return bool(request.comment.strip()) and request.visibility in COMMENT_VISIBILITIES


def _find_menu_item(page, selector: str, labels):
    """The first visible item whose whole text is one of `labels`, or None. Never raises.

    Exact whole-text match on purpose: see `_PIN_MENU_ITEM_SEL`.
    """
    items = page.locator(selector)
    try:
        count = items.count()
    except Exception:
        return None
    for index in range(count):
        item = items.nth(index)
        try:
            text = (item.inner_text(timeout=1_000) or "").strip()
            if text in labels and item.is_visible(timeout=500):
                return item
        except Exception:
            continue
    return None


def _click_menu_item(page, selector: str, labels) -> bool:
    """Click the first visible menu item whose whole text is one of `labels`. False if none."""
    item = _find_menu_item(page, selector, labels)
    if item is None:
        return False
    try:
        item.click()
    except Exception:
        return False
    return True


def _wait_menu_item(page, selector: str, labels, timeout_ms: int = _PIN_APPEAR_MS) -> bool:
    """True once an item `_find_menu_item` accepts is on screen. Polls, never raises."""
    waited = 0
    while _find_menu_item(page, selector, labels) is None:
        if waited >= timeout_ms:
            return False
        page.wait_for_timeout(500)
        waited += 500
    return True


def _clear_comment_filter(page) -> None:
    """Remove Studio's "Response status: Unresponded" filter if it is on.

    The comments list opens filtered, and that filter hides a comment the channel has just
    posted: the pin step then finds no thread (probe 2026-11-27). Clicks only the filter
    chip's X. Nothing to do when the filter is already off.
    """
    chip_x = page.locator(_FILTER_CHIP_X_SEL).first
    try:
        if chip_x.is_visible(timeout=2_000):
            chip_x.click(timeout=5_000)
            page.wait_for_timeout(_SETTLE_MS)
    except Exception:
        pass


def _toast_says_pinned(page) -> bool:
    """True if any toast on the page reads as a pin confirmation. Never raises.

    Checks every match: the first one can be an empty toast container, and reading only
    that one missed a real "Comment pinned" (seen live 2026-11-27).
    """
    toasts = page.locator(_PIN_TOAST_SEL)
    try:
        count = toasts.count()
    except Exception:
        return False
    for index in range(count):
        try:
            text = (toasts.nth(index).inner_text(timeout=500) or "").lower()
        except Exception:
            continue
        if "pinned" in text or "ghim" in text:
            return True
    return False


def _wait_pin_toast(page, timeout_ms: int = 10_000) -> bool:
    """True once Studio shows its "Comment pinned" toast. Polls, never raises."""
    waited = 0
    while waited < timeout_ms:
        if _toast_says_pinned(page):
            return True
        page.wait_for_timeout(500)
        waited += 500
    return False


def _pin_newest_comment(page) -> None:
    """Open the menu on the first comment thread and pick Pin. Raises if any step is missing.

    Every step waits for Studio: the menu and the "Pin this comment?" dialog get time to
    appear, the dialog gets `_PIN_DIALOG_LOAD_MS` to finish loading before Pin is clicked,
    and once "Comment pinned" shows the tab stays open another `_PIN_LAND_MS`.
    """
    _clear_comment_filter(page)
    thread = _first_present(page, _COMMENT_THREAD_SEL, timeout_ms=_STEP_WAIT_MS)
    if thread is None:
        raise YouTubeUploadError("không thấy bình luận vừa đăng")
    try:
        thread.locator(_COMMENT_MENU_SEL).first.click()
    except Exception as exc:
        raise YouTubeUploadError("không mở được menu của bình luận") from exc
    if not _wait_menu_item(page, _PIN_MENU_ITEM_SEL, _PIN_LABELS):
        raise YouTubeUploadError("không có mục Ghim trong menu bình luận")
    page.wait_for_timeout(_SETTLE_MS)
    if not _click_menu_item(page, _PIN_MENU_ITEM_SEL, _PIN_LABELS):
        raise YouTubeUploadError("không có mục Ghim trong menu bình luận")
    # The menu item only opens a confirmation. Nothing is pinned until its Pin button is clicked.
    if not _wait_menu_item(page, _PIN_CONFIRM_SEL, _PIN_CONFIRM_LABELS):
        raise YouTubeUploadError("đã chọn Ghim nhưng không thấy nút xác nhận “Pin”")
    for _ in range(_PIN_CLICK_ATTEMPTS):
        page.wait_for_timeout(_PIN_DIALOG_LOAD_MS)  # the dialog is drawn before it is ready
        if not _click_menu_item(page, _PIN_CONFIRM_SEL, _PIN_CONFIRM_LABELS):
            break  # the dialog closed on its own: an earlier click went through
        # Pinned only once Studio confirms it. Closing the browser before the request lands
        # leaves the comment unpinned, so wait for the toast, then a little longer.
        if _wait_pin_toast(page):
            page.wait_for_timeout(_PIN_LAND_MS)
            return
        if _find_menu_item(page, _PIN_CONFIRM_SEL, _PIN_CONFIRM_LABELS) is None:
            break  # the dialog closed but the toast was missed: don't click blindly again
    page.wait_for_timeout(_PIN_LAND_MS)
    if _toast_says_pinned(page):
        return
    raise YouTubeUploadError("đã bấm Ghim nhưng không thấy xác nhận “Comment pinned”")


def _post_and_pin_comment(page, video: Path, *, video_id: str, text: str) -> str:
    """Post `text` on the published video, then pin it. Returns a note, "" on success.

    Warn-only: the video is already published and recorded, so every failure comes back as
    a note instead of an exception. The `.upload.json` record keeps the steps, so a re-run
    never posts twice:

      comment_status: "posting" just before the Post click, then "posted", or "failed"
                      if the click never happened.
      pinned:         True once the pin click succeeded.

    "posting" with no "posted" means the click may or may not have landed, so nothing is
    re-posted automatically.
    """
    state = read_upload_state(video)
    if state.get("pinned"):
        return ""
    status = state.get("comment_status", "")
    if status == "posting":
        return "Không rõ bình luận đã đăng chưa (gián đoạn khi đang đăng) — kiểm tra kênh, không đăng lại tự động."
    if status == "posted":
        return "Đã bình luận nhưng chưa ghim — hãy ghim thủ công trên YouTube."

    try:
        page.goto(_STUDIO_COMMENTS_URL.format(video_id=video_id), wait_until="domcontentloaded")
        if _LOGGED_OUT_URL_RE.search(page.url or ""):
            return "Profile YouTube chưa đăng nhập — không đăng được bình luận."
        _fill_box(page, _COMMENT_BOX_SEL, text)
        write_upload_state(video, comment_status="posting")
        if not _click_any(page, _COMMENT_SUBMIT_SEL, _COMMENT_SUBMIT_TEXTS):
            write_upload_state(video, comment_status="failed")
            return "Không tìm thấy nút đăng bình luận."
        write_upload_state(video, comment_status="posted")
    except Exception as exc:
        if _browser_gone(exc):
            return "Trình duyệt đã đóng trước khi đăng bình luận."
        # Failed before the Post click: nothing was posted, so a re-run may try again.
        if read_upload_state(video).get("comment_status") != "posting":
            write_upload_state(video, comment_status="failed")
        return f"Không đăng được bình luận: {exc}"

    try:
        _pin_newest_comment(page)
    except Exception as exc:
        if _browser_gone(exc):
            return "Đã bình luận, nhưng trình duyệt đóng trước khi ghim."
        return f"Đã bình luận nhưng không ghim được ({exc}) — hãy ghim thủ công."
    write_upload_state(video, pinned=True)
    return ""


def _comment_after_publish(page, video: Path, *, video_id: str, text: str) -> str:
    """Post and pin the comment in its own tab, leaving the upload page where it is.

    A batch reuses one page for every part, so navigating that page to the comments page
    here would strand the next part on the wrong screen. The comment gets a tab of its
    own, closed afterwards. Returns a note, "" on success, like `_post_and_pin_comment`.
    """
    try:
        comment_page = page.context.new_page()
    except Exception as exc:
        if _browser_gone(exc):
            return "Trình duyệt đã đóng trước khi đăng bình luận."
        return f"Không mở được tab để đăng bình luận: {exc}"
    try:
        # A new tab opens in the background, and Chrome does not draw a background tab, so
        # Studio's toast never appears there. Bring it forward before posting and pinning.
        try:
            comment_page.bring_to_front()
        except Exception:
            pass
        return _post_and_pin_comment(comment_page, video, video_id=video_id, text=text)
    finally:
        try:
            comment_page.close()
        except Exception:
            pass


def upload_one(
    page,
    request: UploadRequest,
    *,
    on_progress=None,
    should_cancel=None,
    created_playlists: set | None = None,
) -> UploadResult:
    """Run the whole Studio flow for one part on an already-open page.

    Split out from `upload_batch` so a batch can reuse a single browser, and so the
    flow is drivable from a test with a fake page. Records upload state as it goes;
    see the state-machine notes above.
    """
    request.validate()
    video = Path(request.video)

    if is_published(video):
        state = read_upload_state(video)
        return UploadResult(
            video_id=state.get("video_id", ""),
            url=state.get("url", ""),
            visibility=state.get("visibility", request.visibility),
            public_at=_parse_iso(state.get("public_at", "")),
            skipped=True,
        )
    if needs_attention(video):
        state = read_upload_state(video)
        raise YouTubeUploadError(
            f"{request.label or video.stem}: lần tải trước bị gián đoạn"
            + (f" (video {state['video_id']})" if state.get("video_id") else "")
            + ". Kiểm tra kênh rồi xoá file .upload.json nếu muốn tải lại — ứng dụng "
            "không tự tải lại để tránh đăng trùng.",
            video_id=state.get("video_id", ""),
        )

    _check_cancel(should_cancel)
    # Written BEFORE the bytes go out: if we die during the upload, the next run must
    # find evidence that something was attempted rather than cheerfully re-uploading.
    write_upload_state(video, status=STATE_STARTED, started_at=_now_iso(), title=request.title)

    _report(on_progress, "Mở hộp thoại tải lên…")
    _open_upload_dialog(page, timeout_ms=_STEP_WAIT_MS)

    _report(on_progress, "Gửi file video…")
    _send_file(page, video)

    # Studio reveals youtu.be/<id> while the bytes are still going up. Recording it here
    # is what turns "something might be half-uploaded on your channel" into "go look at
    # this exact video", so it happens before anything else can fail.
    video_id = _grab_video_id(page)
    if video_id:
        write_upload_state(
            video, status=STATE_DRAFT, video_id=video_id, url=f"https://youtu.be/{video_id}"
        )

    _set_details(page, request, on_progress=on_progress, created_playlists=created_playlists)
    _check_cancel(should_cancel, video_id=video_id)

    # Visibility lives on the last step, and so does the publish button we use as the
    # "transfer finished" signal — so advance first, then wait.
    monetization_note, monetization, ad_rating = _advance_to_visibility(
        page, request, on_progress=on_progress, video_id=video_id
    )
    if monetization_note:
        _report(on_progress, f"⚠ {monetization_note}")
    _set_visibility(page, request, on_progress=on_progress)
    _check_cancel(should_cancel, video_id=video_id)

    _report(on_progress, "Chờ YouTube nhận đủ file…")
    _wait_for_bytes_uploaded(
        page, on_progress=on_progress, should_cancel=should_cancel, video_id=video_id
    )

    if not video_id:  # last chance before the dialog closes and the link goes away
        video_id = _grab_video_id(page, timeout_ms=5_000)

    # Past this fence cancellation is ignored and the state never goes backwards:
    # aborting mid-publish would produce exactly the "we don't know if it's live" state
    # this whole design exists to avoid.
    write_upload_state(
        video,
        status=STATE_COMMITTED,
        video_id=video_id,
        visibility=request.visibility,
        publish_at=request.publish_at.isoformat() if request.publish_at else "",
        public_at=request.public_at.isoformat() if request.public_at else "",
        monetization=monetization,
        ad_rating=ad_rating,
    )

    _report(on_progress, "Xuất bản…")
    _finish(page, video_id=video_id)

    url = f"https://youtu.be/{video_id}" if video_id else ""
    write_upload_state(
        video,
        status=STATE_PUBLISHED,
        video_id=video_id,
        url=url,
        visibility=request.visibility,
        published_at=_now_iso(),
        publish_at=request.publish_at.isoformat() if request.publish_at else "",
        public_at=request.public_at.isoformat() if request.public_at else "",
    )

    # Past the publish fence: the video is live and recorded, so this step can only warn.
    # No cancel checks here either, for the same reason.
    comment_note = ""
    if _should_comment(request):
        if not video_id:
            comment_note = "Không có ID video để bình luận."
        else:
            _report(on_progress, "Đăng và ghim bình luận…")
            comment_note = _comment_after_publish(
                page, video, video_id=video_id, text=request.comment
            )
        if comment_note:
            _report(on_progress, f"⚠ {comment_note}")
    return UploadResult(
        video_id=video_id,
        url=url,
        visibility=request.visibility,
        publish_at=request.publish_at,
        public_at=request.public_at,
        comment_note=comment_note,
        monetization_note=monetization_note,
    )


def upload_batch(
    requests,
    *,
    headless: bool = False,
    on_progress=None,
    on_part_done=None,
    should_cancel=None,
    on_checkpoint=None,
) -> list:
    """Upload every request in order through ONE browser session. Returns the results.

    Runs headed by default, for the same reason `discord_unlock.run_unlock` does:
    Google challenges this profile hard, and a headless session invites a mid-run
    re-challenge that would read as a failure. The window is visible and the UI tells
    the user to leave it alone.

    A part that fails does NOT abort the run — the rest still upload, and the failure
    is reported per part via `on_part_done(index, result, error)`. One bad sidecar
    shouldn't cost the user the other nine uploads.
    """
    requests = list(requests)
    for request in requests:  # fail fast, before the browser costs anything
        request.validate()
    starts = [r.publish_at for r in requests if r.publish_at is not None]
    if starts:
        validate_schedule_start(min(starts))
    switches = [r.public_at for r in requests if r.public_at is not None]
    if switches:  # the members→public switch is a schedule too: same 15-minute lead rule
        validate_schedule_start(min(switches))

    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=headless)
    results: list = []
    created_playlists: set = set()
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(_STEP_WAIT_MS)
        for index, request in enumerate(requests):
            label = request.label or Path(request.video).stem
            _check_cancel(should_cancel)
            if on_checkpoint is not None:
                on_checkpoint()  # pause holds BETWEEN parts, never mid-transfer
            if index:
                # Human pacing between parts. Cheap, and the main thing separating
                # "automation" from "hammering".
                page.wait_for_timeout(_BETWEEN_PARTS_MS)
            try:
                result = upload_one(
                    page,
                    request,
                    on_progress=lambda msg, lbl=label: _report(on_progress, f"{lbl}: {msg}"),
                    should_cancel=should_cancel,
                    created_playlists=created_playlists,
                )
            except UploadCancelled:
                raise
            except YouTubeUploadError as exc:
                results.append(None)
                if on_part_done is not None:
                    on_part_done(index, None, str(exc))
                if exc.needs_login:
                    raise  # every remaining part would fail the same way
                continue
            results.append(result)
            if on_part_done is not None:
                on_part_done(index, result, "")
        # Closing the context kills anything the tab is still doing. Every part waited
        # for its own transfer before publishing, so nothing should be in flight — but
        # YouTube commits the publish asynchronously, and a couple of seconds here costs
        # nothing next to re-uploading a multi-GB part.
        try:
            page.wait_for_timeout(_SETTLE_BEFORE_CLOSE_MS)
        except Exception:
            pass
    finally:
        _close(context, playwright)
    return results


def update_thumbnail_one(
    page,
    request: ThumbnailRequest,
    *,
    on_progress=None,
    should_cancel=None,
) -> ThumbnailResult:
    """Replace one already-uploaded video's thumbnail, on an already-open page.

    Split from the batch for the same two reasons `upload_one` is: a batch reuses one
    browser, and the flow has to be drivable from a test with a fake page.

    Nothing is written to the record until Studio confirms the save, so a failure leaves
    the sidecar exactly as it was. There is no half-state to reason about here — which
    is what makes this action so much cheaper than an upload, and why it needs none of
    the write-before-the-irreversible-click machinery around publishing.
    """
    request.validate()
    video = Path(request.video)
    video_id = request.video_id or uploaded_video_id(video)
    if not video_id:
        raise YouTubeUploadError(
            f"{request.label or video.stem}: chưa có video trên YouTube cho phần này "
            "(hoặc phần này chỉ được đánh dấu thủ công), nên không biết đổi ảnh bìa của "
            "video nào."
        )

    _check_cancel(should_cancel)
    _report(on_progress, "Mở trang chỉnh sửa video…")
    _open_edit_page(page, video_id)

    _report(on_progress, "Gửi ảnh bìa mới…")
    _send_thumbnail(page, Path(request.thumbnail), video_id=video_id)

    # Last cancellation point. Past the save click there is nothing to abort, and
    # stopping between "YouTube took it" and "we recorded it" costs one redundant
    # re-push — cheap, unlike the publish fence in `upload_one`.
    _check_cancel(should_cancel, video_id=video_id)
    _report(on_progress, "Lưu thay đổi…")
    _save_edits(page, video_id=video_id)

    updated_at = _now_iso()
    # Merge-only, and deliberately narrow: `status`, `video_id` and `published_at` are
    # untouched. A thumbnail push cannot move the publication state machine, so writing
    # one here would be a lie the rest of the app would then act on.
    write_upload_state(
        video,
        thumbnail_updated_at=updated_at,
        thumbnail_file=Path(request.thumbnail).name,
    )
    return ThumbnailResult(
        video_id=video_id, url=f"https://youtu.be/{video_id}", updated_at=updated_at
    )


def update_title_one(
    page,
    request: TitleRequest,
    *,
    on_progress=None,
    should_cancel=None,
) -> ThumbnailResult:
    """Replace one already-uploaded video's title, on an already-open page.

    The sibling of `update_thumbnail_one`: same page, same Save gate, same "write the
    record only after Studio confirms" rule. On success the record's `title` becomes the
    new one — it is the app's only note of what the video is called on YouTube.
    """
    request.validate()
    video = Path(request.video)
    title = request.title.strip()
    video_id = request.video_id or uploaded_video_id(video)
    if not video_id:
        raise YouTubeUploadError(
            f"{request.label or video.stem}: chưa có video trên YouTube cho phần này "
            "(hoặc phần này chỉ được đánh dấu thủ công), nên không biết đổi tiêu đề của "
            "video nào."
        )

    _check_cancel(should_cancel)
    _report(on_progress, "Mở trang chỉnh sửa video…")
    _open_edit_page(page, video_id)

    _report(on_progress, "Điền tiêu đề mới…")
    _fill_box(page, _EDIT_TITLE_SEL, title)
    if not _edit_accepted(page):
        said = _toast_text(page)
        raise YouTubeUploadError(
            "Đã điền tiêu đề nhưng YouTube Studio không ghi nhận thay đổi (nút “Lưu” vẫn "
            "tắt) — có thể video đã mang đúng tiêu đề này, hoặc giao diện Studio đã thay đổi."
            + (f" Studio báo: “{said}”." if said else ""),
            video_id=video_id,
        )

    _check_cancel(should_cancel, video_id=video_id)
    _report(on_progress, "Lưu thay đổi…")
    _save_edits(page, video_id=video_id, what="tiêu đề")

    updated_at = _now_iso()
    write_upload_state(video, title=title, title_updated_at=updated_at)
    return ThumbnailResult(
        video_id=video_id, url=f"https://youtu.be/{video_id}", updated_at=updated_at
    )


def _edit_batch(
    requests,
    edit_one,
    *,
    headless: bool,
    on_progress,
    on_part_done,
    should_cancel,
    on_checkpoint,
) -> list:
    """Run `edit_one(page, request, ...)` for every request through ONE browser session.

    Same contract as `upload_batch`: headed by default (Google challenges this profile
    hard, and a headless session invites a mid-run re-challenge), `on_part_done(index,
    result, error)` per part, and a failing part does NOT abort the run — except
    `needs_login`, where every remaining part would fail identically.

    Between parts it clears any leftover "bỏ thay đổi?" guard and paces itself. The
    pacing is shorter than an upload's because the work per part is a page load rather
    than a multi-GB transfer, but it is still there: this is a second automated Studio
    surface on the same profile.
    """
    requests = list(requests)
    for request in requests:  # fail fast, before the browser costs anything
        request.validate()

    sync_playwright = _require_playwright()
    playwright, context = _launch_context(sync_playwright, headless=headless)
    results: list = []
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(_STEP_WAIT_MS)
        for index, request in enumerate(requests):
            label = request.label or Path(request.video).stem
            _check_cancel(should_cancel)
            if on_checkpoint is not None:
                on_checkpoint()  # pause holds BETWEEN parts, never mid-transfer
            if index:
                _dismiss_unsaved_changes(page)
                page.wait_for_timeout(_BETWEEN_THUMBNAILS_MS)
            try:
                result = edit_one(
                    page,
                    request,
                    on_progress=lambda msg, lbl=label: _report(on_progress, f"{lbl}: {msg}"),
                    should_cancel=should_cancel,
                )
            except UploadCancelled:
                raise
            except YouTubeUploadError as exc:
                results.append(None)
                if on_part_done is not None:
                    on_part_done(index, None, str(exc))
                if exc.needs_login:
                    raise  # every remaining part would fail the same way
                continue
            results.append(result)
            if on_part_done is not None:
                on_part_done(index, result, "")
    finally:
        _close(context, playwright)
    return results


def update_thumbnail_batch(
    requests,
    *,
    headless: bool = False,
    on_progress=None,
    on_part_done=None,
    should_cancel=None,
    on_checkpoint=None,
) -> list:
    """Update every request's thumbnail through ONE browser session. See `_edit_batch`."""
    return _edit_batch(
        requests,
        # looked up per call, so a test can swap `update_thumbnail_one`
        lambda *a, **k: update_thumbnail_one(*a, **k),
        headless=headless, on_progress=on_progress, on_part_done=on_part_done,
        should_cancel=should_cancel, on_checkpoint=on_checkpoint,
    )


def update_title_batch(
    requests,
    *,
    headless: bool = False,
    on_progress=None,
    on_part_done=None,
    should_cancel=None,
    on_checkpoint=None,
) -> list:
    """Update every request's title through ONE browser session. See `_edit_batch`."""
    return _edit_batch(
        requests,
        lambda *a, **k: update_title_one(*a, **k),
        headless=headless, on_progress=on_progress, on_part_done=on_part_done,
        should_cancel=should_cancel, on_checkpoint=on_checkpoint,
    )
