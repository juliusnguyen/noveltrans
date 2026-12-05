import json

from noveltrans.storage.state import AppState, OpenTab


class TestAppState:
    def test_fresh_state(self, tmp_path):
        state = AppState(tmp_path / ".noveltrans")
        assert state.last_project == ""
        assert state.recent == []
        assert state.valid_last_project() == ""

    def test_touch_and_reload(self, tmp_path):
        state_dir = tmp_path / ".noveltrans"
        proj = tmp_path / "lib" / "novel-abc"
        proj.mkdir(parents=True)
        (proj / "meta.json").write_text("{}")

        state = AppState(state_dir)
        state.touch_project(str(proj))

        reloaded = AppState(state_dir)
        assert reloaded.last_project == str(proj)
        assert reloaded.recent == [str(proj)]
        assert reloaded.valid_last_project() == str(proj)

    def test_recent_dedup_and_order(self, tmp_path):
        state = AppState(tmp_path / ".noveltrans")
        state.touch_project("/a")
        state.touch_project("/b")
        state.touch_project("/a")
        assert state.recent == ["/a", "/b"]
        assert state.last_project == "/a"

    def test_deleted_project_not_valid(self, tmp_path):
        state = AppState(tmp_path / ".noveltrans")
        state.touch_project(str(tmp_path / "gone"))
        assert state.valid_last_project() == ""

    def test_corrupt_state_file_ignored(self, tmp_path):
        state_dir = tmp_path / ".noveltrans"
        state_dir.mkdir()
        (state_dir / "state.json").write_text("{not json")
        state = AppState(state_dir)
        assert state.last_project == ""


# --- feature 126: open tabs survive a restart ---------------------------------------------


def _project(root, name):
    path = root / "lib" / name
    path.mkdir(parents=True)
    (path / "meta.json").write_text("{}")
    return str(path)


class TestOpenTabs:
    def test_round_trip(self, tmp_path):
        a, b = _project(tmp_path, "a"), _project(tmp_path, "b")
        state = AppState(tmp_path / "s")
        state.set_open_tabs([OpenTab(a, 1), OpenTab(b, 3)], 1)
        reloaded = AppState(tmp_path / "s")
        assert reloaded.open_tabs == [OpenTab(a, 1), OpenTab(b, 3)]
        assert reloaded.current_tab == 1
        assert reloaded.restorable_tabs() == ([OpenTab(a, 1), OpenTab(b, 3)], 1)

    def test_a_state_file_from_before_has_no_tabs(self, tmp_path):
        (tmp_path / "s").mkdir()
        (tmp_path / "s" / "state.json").write_text(json.dumps({"last_project": "/x", "recent": []}))
        state = AppState(tmp_path / "s")
        assert state.open_tabs is None
        assert state.restorable_tabs() is None

    def test_touch_project_keeps_the_tabs(self, tmp_path):
        """save() rewrites the whole file — it must carry open_tabs along."""
        a = _project(tmp_path, "a")
        state = AppState(tmp_path / "s")
        state.set_open_tabs([OpenTab(a)], 0)
        state.touch_project(a)
        assert AppState(tmp_path / "s").open_tabs == [OpenTab(a)]

    def test_blank_tabs_are_never_stored(self, tmp_path):
        a = _project(tmp_path, "a")
        state = AppState(tmp_path / "s")
        state.set_open_tabs([OpenTab(""), OpenTab(a, 2), OpenTab("")], 2)
        reloaded = AppState(tmp_path / "s")
        assert reloaded.open_tabs == [OpenTab(a, 2)]
        assert reloaded.current_tab == 0

    def test_all_blank_saves_an_empty_list_not_none(self, tmp_path):
        """Closing every novel means "restore nothing", not "fall back to last_project"."""
        state = AppState(tmp_path / "s")
        state.set_open_tabs([OpenTab("")], 0)
        assert AppState(tmp_path / "s").restorable_tabs() == ([], 0)

    def test_duplicates_keep_the_first(self, tmp_path):
        a, b = _project(tmp_path, "a"), _project(tmp_path, "b")
        state = AppState(tmp_path / "s")
        state.open_tabs = [OpenTab(a, 1), OpenTab(b), OpenTab(a, 4)]
        state.current_tab = 2
        assert state.restorable_tabs() == ([OpenTab(a, 1), OpenTab(b)], 1)

    def test_vanished_projects_are_dropped_and_the_selection_follows(self, tmp_path):
        a, c = _project(tmp_path, "a"), _project(tmp_path, "c")
        gone = str(tmp_path / "lib" / "gone")
        state = AppState(tmp_path / "s")
        state.open_tabs = [OpenTab(a), OpenTab(gone), OpenTab(c)]
        state.current_tab = 1  # the vanished one → nearest survivor before it
        assert state.restorable_tabs() == ([OpenTab(a), OpenTab(c)], 0)
        state.current_tab = 2
        assert state.restorable_tabs() == ([OpenTab(a), OpenTab(c)], 1)

    def test_selection_with_nothing_before_it_is_the_first(self, tmp_path):
        a = _project(tmp_path, "a")
        state = AppState(tmp_path / "s")
        state.open_tabs = [OpenTab(str(tmp_path / "gone")), OpenTab(a)]
        state.current_tab = 0
        assert state.restorable_tabs() == ([OpenTab(a)], 0)

    def test_malformed_entries_are_tolerated(self, tmp_path):
        a = _project(tmp_path, "a")
        (tmp_path / "s").mkdir()
        (tmp_path / "s" / "state.json").write_text(
            json.dumps(
                {
                    "open_tabs": [a, 7, None, {"path": a, "step": "x"}, {"step": 2}, {"path": ""}],
                    "current_tab": "nope",
                }
            )
        )
        state = AppState(tmp_path / "s")
        assert state.open_tabs == [OpenTab(a), OpenTab(a)]
        assert state.current_tab == 0
        assert state.restorable_tabs() == ([OpenTab(a)], 0)

    def test_open_tabs_that_is_not_a_list_counts_as_never_saved(self, tmp_path):
        (tmp_path / "s").mkdir()
        (tmp_path / "s" / "state.json").write_text(json.dumps({"open_tabs": "a"}))
        assert AppState(tmp_path / "s").open_tabs is None

    def test_unchanged_tabs_do_not_rewrite_the_file(self, tmp_path, monkeypatch):
        a = _project(tmp_path, "a")
        state = AppState(tmp_path / "s")
        state.set_open_tabs([OpenTab(a)], 0)
        writes = []
        monkeypatch.setattr(state, "save", lambda: writes.append(1))
        state.set_open_tabs([OpenTab(a)], 0)
        assert writes == []
        state.set_open_tabs([OpenTab(a, 2)], 0)
        assert writes == [1]

    def test_the_write_is_atomic(self, tmp_path):
        state = AppState(tmp_path / "s")
        state.touch_project("/a")
        assert not (tmp_path / "s" / "state.json.tmp").exists()
        assert json.loads((tmp_path / "s" / "state.json").read_text())["last_project"] == "/a"
