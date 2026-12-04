import asyncio

from textual.widgets import Button, Footer, OptionList, TabbedContent

import time

from tickytickertextual.app import (
    AlgorithmSettings, ChargeScanScreen, DatasetTicState, FileViewerApp, HelpScreen,
    IDLE_TIMEOUT_SECONDS, IDLE_WARNING_SECONDS, IdleWarningScreen, SessionTimedOutScreen,
    SettingsScreen, adapt_charge_scan_result,
)
from test_fileviewer import _fake_charge_result, _fake_tic_result
from test_multi_hela import make_dataset


def test_estimate_button_and_help_replace_footers(tmp_path):
    hela = make_dataset(tmp_path, 'hela.d', 'HeLa')
    sample = make_dataset(tmp_path, 'sample.d', 'Sample')
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test(size=(190, 50)) as pilot:
            assert not app.query(Footer)
            assert app.query_one('#estimate-split', Button).disabled
            app.selected_paths = [hela, sample]
            app.hela_paths = {hela}
            app._refresh_selected_pane(highlighted=1)
            await pilot.pause()
            assert app.query_one('#estimate-split', Button).disabled
            app.query_one('#selected-pane', OptionList).highlighted = 0
            await pilot.pause()
            assert not app.query_one('#estimate-split', Button).disabled
            await pilot.click('#estimate-split')
            assert isinstance(app.screen, SettingsScreen)
            assert len(app.screen_stack) == 2
            assert app._pending_reference == hela and not app._analysis_running
            await pilot.press('escape')
            await pilot.click('#show-help')
            assert isinstance(app.screen, HelpScreen)
            assert 'Left/Right' in app.screen.HELP_TEXT and 'Ctrl+Down' in app.screen.HELP_TEXT
            await pilot.press('escape')
            app._analysis_running = True
            app._update_analysis_actions()
            assert app.query_one('#estimate-split', Button).disabled
            app._analysis_running = False
    asyncio.run(exercise())


def test_review_download_cooldown_survives_tab_changes(tmp_path, monkeypatch):
    hela = make_dataset(tmp_path, 'hela.d', 'HeLa')
    calls = []
    monkeypatch.setattr(FileViewerApp, 'open_review_plot', lambda *args, **kwargs: calls.append(1))
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test(size=(190, 50)) as pilot:
            settings = AlgorithmSettings()
            screen = ChargeScanScreen(hela, settings=settings, metadata=app._dataset_metadata(hela))
            app.push_screen(screen)
            await pilot.pause()
            screen.show_result(adapt_charge_scan_result(_fake_charge_result(settings), settings), 'memory')
            await pilot.pause()
            assert not screen.query(Footer)
            button = screen.query_one('#scan-download', Button)
            await pilot.click('#scan-download')
            assert button.disabled and len(calls) == 1
            screen.on_button_pressed(Button.Pressed(button))
            screen.query_one('#scan-tabs', TabbedContent).active = 'scan-histogram'
            await pilot.pause()
            assert button.disabled and len(calls) == 1
            await pilot.pause(1.05)
            assert not button.disabled
            await pilot.click('#scan-download')
            assert len(calls) == 2
    asyncio.run(exercise())


def test_tic_progress_stays_in_active_row_and_preserves_selection(tmp_path):
    from textual.widgets import Static
    from tickytickertextual.app import DatasetTicState
    from test_fileviewer import _fake_tic_result
    hela = make_dataset(tmp_path, 'hela.d', 'HeLa')
    sample = make_dataset(tmp_path, 'sample.d', 'Sample')
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test(size=(190, 50)) as pilot:
            app.selected_paths = [hela, sample]
            app.hela_paths = {hela}
            app._tic_running = True
            app.tic_states = {path: DatasetTicState(status="queued") for path in app.selected_paths}
            app._refresh_selected_pane(highlighted=1)
            await pilot.pause()
            selected = app.query_one('#selected-pane', OptionList)
            assert abs(app.query_one('#current-region').size.height - app.query_one('#selected-region').size.height) <= 1
            assert 'Queued' in selected.get_option_at_index(0).prompt.plain
            app._set_tic_running(hela)
            app._set_tic_progress(hela, 'Processed 25 MS1 frames')
            await pilot.pause()
            cells = selected.get_option_at_index(0).prompt.plain.split(' │ ')
            assert cells[4].strip() == '25 frames'
            assert 'Queued' in selected.get_option_at_index(1).prompt.plain
            assert selected.highlighted == 1
            assert '25' not in str(app.query_one('#status-bar', Static).render())
            assert app._selected_export_rows()[0][4] == ''
            app._set_tic_result(hela, _fake_tic_result(app.algorithm_settings, below=12345, above=100), None)
            assert selected.get_option_at_index(0).prompt.plain.split(' │ ')[4].strip() == '12345'
            app._tic_running = False
    asyncio.run(exercise())


def test_accept_paints_before_slow_tic_start_and_keeps_ui_responsive(tmp_path, monkeypatch):
    import threading
    import time
    from tickytickertextual import app as a
    from test_fileviewer import _fake_tic_result
    hela = make_dataset(tmp_path, 'hela.d', 'HeLa')
    started, release = threading.Event(), threading.Event()
    painted = []
    calls = []
    display = FileViewerApp._display
    def capture_display(self, screen, renderable):
        if renderable is not None:
            if isinstance(screen, ChargeScanScreen) and screen.state == 'accepted':
                painted.append('accepted')
            elif self._tic_running and len(self.screen_stack) == 1:
                painted.append('main')
        return display(self, screen, renderable)
    monkeypatch.setattr(FileViewerApp, '_display', capture_display)
    def slow_tic(dataset, **kwargs):
        calls.append((dataset, list(painted)))
        started.set()
        release.wait(5)
        return _fake_tic_result(AlgorithmSettings())
    monkeypatch.setattr(a.charge_regions, 'analyse_line_tic', slow_tic)
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test(size=(190, 50)) as pilot:
            app.selected_paths = [hela]
            app.hela_paths = {hela}
            app._refresh_selected_pane()
            fit = adapt_charge_scan_result(_fake_charge_result(app.algorithm_settings), app.algorithm_settings)
            screen = ChargeScanScreen(hela, settings=app.algorithm_settings, metadata=app._dataset_metadata(hela))
            app.push_screen(screen, lambda result: app._handle_scan_review(hela, result))
            await pilot.pause()
            screen.show_result(fit, 'memory')
            await pilot.pause()
            try:
                before = time.monotonic()
                await pilot.click('#scan-yes')
                async with asyncio.timeout(1):
                    while not started.is_set():
                        await asyncio.sleep(.01)
                assert time.monotonic() - before < 1
                assert calls[0][1][0] == 'accepted' and 'main' in calls[0][1]
                assert len(app.screen_stack) == 1 and app.accepted_fit is fit
                # A repeated click/decline while acceptance is pending cannot dismiss twice.
                screen.action_confirm()
                screen.action_decline()
                await pilot.pause(1.2)
                row = app.query_one('#selected-pane', OptionList).get_option_at_index(0).prompt.plain
                assert 'Starting 1s' in row
                app.action_show_help()
                await pilot.pause()
                assert isinstance(app.screen, HelpScreen)
                await pilot.press('escape')
            finally:
                release.set()
            async with asyncio.timeout(3):
                while app._tic_running:
                    await asyncio.sleep(.01)
            assert len(calls) == 1
            assert app.tic_states[hela].status == 'complete'
    asyncio.run(exercise())


def test_idle_warning_is_shown_and_dismissed_by_activity(tmp_path):
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._last_activity = time.monotonic() - (IDLE_WARNING_SECONDS + 60)
            app._check_idle_timeout()
            await pilot.pause()
            assert isinstance(app.screen, IdleWarningScreen)
            assert app._idle_warning_shown

            await pilot.press('j')
            await pilot.pause()
            assert not isinstance(app.screen, IdleWarningScreen)
            assert not app._idle_warning_shown
    asyncio.run(exercise())


def test_busy_session_never_warns_or_times_out(tmp_path):
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._tic_running = True
            app._last_activity = time.monotonic() - (IDLE_TIMEOUT_SECONDS + 60)
            app._check_idle_timeout()
            await pilot.pause()
            assert not isinstance(app.screen, (IdleWarningScreen, SessionTimedOutScreen))
            assert time.monotonic() - app._last_activity < 1
    asyncio.run(exercise())


def test_idle_timeout_shows_completed_results_then_exits(tmp_path):
    hela = make_dataset(tmp_path, 'hela.d', 'HeLa QC')

    async def exercise():
        settings = AlgorithmSettings()
        app = FileViewerApp(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.selected_paths = [hela]
            app.tic_states[hela] = DatasetTicState(
                status='complete', tic_below_line=176340, tic_above_line=4100,
                result=_fake_tic_result(settings),
            )
            app._refresh_selected_pane()
            await pilot.pause()

            app._last_activity = time.monotonic() - (IDLE_TIMEOUT_SECONDS + 5)
            app._check_idle_timeout()
            await pilot.pause()
            assert isinstance(app.screen, SessionTimedOutScreen)
            body = str(app.screen.query_one('#timeout-body').render())
            assert 'hela.d' in body and '176340' in body

            async with asyncio.timeout(15):
                while app.is_running:
                    await asyncio.sleep(.1)
    asyncio.run(exercise())


def test_idle_timeout_with_no_results_shows_plain_message(tmp_path):
    async def exercise():
        app = FileViewerApp(tmp_path)
        async with app.run_test() as pilot:
            await pilot.pause()
            app._last_activity = time.monotonic() - (IDLE_TIMEOUT_SECONDS + 5)
            app._check_idle_timeout()
            await pilot.pause()
            assert isinstance(app.screen, SessionTimedOutScreen)
            assert 'Reconnect' in str(app.screen.query_one('#timeout-body').render())
    asyncio.run(exercise())
