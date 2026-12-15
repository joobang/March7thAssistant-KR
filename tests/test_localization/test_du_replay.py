import inspect
import importlib.util
import json
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tools.localization import du_recognition as du
from tools.localization.du_replay import replay


def test_forge_station_uses_dedicated_route():
    assert du.stage_route("forge") == "forge"
    assert du.stage_route("event") == "event"


def test_legacy_station_id_recognizes_korean_station_names():
    assert du.legacy_station_id("4/13|제1차원|보스") == "boss"
    assert du.legacy_station_id("사건 안내") == "event"


def row(text, x=105, y=68, confidence=0.99, width=100):
    return {
        "text": text,
        "confidence": confidence,
        "box": [[x, y], [x + width, y], [x + width, y + 15], [x, y + 15]],
    }


def frame(name, *rows):
    return {"image": name, "resolution": [1920, 1080], "language": "ko_KR",
            "screen_id": "unknown", "ocr_results": list(rows)}


def write_jsonl(path, frames):
    path.write_text("".join(json.dumps(frame, ensure_ascii=False) + "\n" for frame in frames),
                    encoding="utf-8")


def approve(registry, group, label_id, text=None):
    labels = (du.PLANES + du.STATIONS) if group == "stage" else du.PROBES[group].labels
    label = next(label for label in labels if label.id == label_id)
    registry[f"du.{group}.{label_id}"] = {
        "status": "verified", "zh_CN": label.zh, "ko_KR": text or label.candidate,
    }


def test_replay_uses_collector_schema_and_reports_ambiguity(tmp_path):
    ocr = [
        frame("spacing.png", row("방정식을　선택하세요")),
        frame("joined.png", row("방정식을선택하세요")),
        frame("talent.png", row("인재 관리 단계")),
        frame("wrong-area.png", row("방정식을 선택하세요", x=60, y=22)),
        frame("short.png", row("사건")),
        frame("ambiguous.png", row("방정식을선택하세요"), row("일반 적 처치! 축복 1회 선택 가능")),
        frame("low.png", row("방정식을선택하세요", confidence=0.79)),
        frame("longer.png", row("방정식을선택하세요방법")),
        frame("progress.png", row("• （ 5 / 13 ）제 2 차원 — 전투", x=72, y=19, width=160)),
        frame("both-modes.png", row("일반연산", x=470, y=325), row("주기연산", x=470, y=420)),
        frame("normal-mode-icons.png", row("++일반연산", x=470, y=325)),
    ]
    write_jsonl(tmp_path / "ocr.jsonl", ocr)
    write_jsonl(tmp_path / "events.jsonl", [*ocr, frame("no-ocr.png")])

    report = replay(tmp_path, data=tmp_path)
    assert report["missing_ocr"] == ["no-ocr.png"]
    decisions = {item["image"]: item["decisions"] for item in report["frames"]}
    for image in ("spacing.png", "joined.png"):
        assert decisions[image]["title"]["hits"] == [{"id": "equation", "row": 0, "status": "matched"}]
    assert decisions["talent.png"]["title"]["hits"] == [{"id": "talent", "row": 0, "status": "matched"}]
    assert decisions["wrong-area.png"]["title"]["outside_crop"][0]["id"] == "equation"
    assert decisions["wrong-area.png"]["title"]["status"] == "missing"
    assert decisions["short.png"]["title"]["status"] == "unsafe_label"
    assert decisions["ambiguous.png"]["title"]["status"] == "ambiguous"
    assert decisions["low.png"]["title"]["status"] == "low_confidence"
    assert decisions["longer.png"]["title"]["status"] == "missing"
    assert decisions["progress.png"]["stage"]["hits"] == [
        {"status": "matched", "row": 0, "current": 5, "total": 13, "plane": 2,
         "station": "battle", "route": "battle"}
    ]
    assert decisions["both-modes.png"]["mode.normal"]["status"] == "matched"
    assert decisions["both-modes.png"]["mode.cycle"]["status"] == "matched"
    assert decisions["normal-mode-icons.png"]["mode.normal"]["status"] == "matched"


def test_korean_wish_confirm_probe_covers_right_button_in_letterboxed_view(task):
    from PIL import Image, ImageDraw

    _obj, auto, _registry = task
    image = Image.new("RGB", (1024, 1280), "black")
    ImageDraw.Draw(image).rectangle((0, 256, 1023, 1023), fill="#333333")
    auto.screenshot = image
    title_box = [[430, 343], [594, 343], [594, 360], [430, 360]]
    confirm_box = [[600, 944], [631, 944], [631, 960], [600, 960]]
    auto.ocr_result = [
        (title_box, ("당신의 기적을 선택하세요", 0.99)),
        (confirm_box, ("확인", 0.99)),
    ]

    confirmation = du.KoreanFrame(auto, capture=False).find("wish_confirm", "confirm")

    assert confirmation == ("confirm", (confirm_box[0], confirm_box[2]))


def test_korean_route_confirmation_probe_covers_visible_bottom_confirm_button(task):
    from PIL import Image

    _obj, auto, registry = task
    approve(registry, "title", "next_station")
    approve(registry, "station_confirm", "confirm")
    auto.screenshot = Image.new("RGB", (1024, 768), "black")
    title_box = [[40, 45], [180, 45], [180, 60], [40, 60]]
    confirm_box = [[610, 680], [645, 680], [645, 697], [610, 697]]
    auto.ocr_result = [
        (title_box, ("다음 행선지 선택", 0.99)),
        (confirm_box, ("확인", 0.99)),
    ]

    confirmation = du.KoreanFrame(auto, capture=False).route_confirmation()

    assert confirmation == ("문구", (confirm_box[0], confirm_box[2]))


def test_korean_route_confirmation_finds_yellow_button_in_visible_bottom_bar(task):
    from PIL import Image, ImageDraw

    _obj, auto, registry = task
    approve(registry, "title", "next_station")
    auto.screenshot = Image.new("RGB", (1024, 768), "#333333")
    ImageDraw.Draw(auto.screenshot).rounded_rectangle((515, 675, 735, 706), radius=12,
                                                     fill="#e6df4a")
    title_box = [[40, 45], [180, 45], [180, 60], [40, 60]]
    auto.ocr_result = [(title_box, ("다음 행선지 선택", 0.99))]

    confirmation = du.KoreanFrame(auto, capture=False).route_confirmation()

    assert confirmation is not None
    assert confirmation[1] == ((515, 675), (736, 707))


@pytest.fixture
def task(monkeypatch, tmp_path):
    auto = Mock()
    auto.screenshot = SimpleNamespace(size=(1920, 1080))
    auto.ocr_result = []
    auto.calculate_text_position.side_effect = lambda box, relative: (box[0], box[2])
    for name, exports in {
        "module.automation": {"auto": auto},
        "module.automation.automation": {"screenshot_retry_timeout": lambda _: nullcontext()},
        "utils.screenshot_util": {"save_error_screenshot": Mock()},
        "module.config": {"cfg": SimpleNamespace(
            divergent_station_priority_enable=False, game_title_name="test game",
            get_game_hotkey=lambda _name, default: default, weekly_divergent_stable_mode=False,
        )},
        "module.config.platform": {"get_control_backend": lambda cfg: "native"},
        "module.game": {"get_game_controller": lambda: SimpleNamespace(
            get_window_handle=lambda: 42, switch_to_game=lambda force=False: True,
        )},
        "module.screen": {"screen": Mock()},
        "module.logger": {"log": Mock()},
        "module.automation.screenshot": {"Screenshot": Mock()},
        "module.notification.notification": {"NotificationLevel": Mock()},
        "tasks.base.base": {"Base": Mock()},
        "tasks.base.task_steps": {"optional_reward": Mock()},
        "tasks.power.power": {"Power": Mock()},
        "tasks.weekly.weekly_reward": {"claim_weekly_reward": Mock()},
    }.items():
        stub = ModuleType(name)
        vars(stub).update(exports)
        monkeypatch.setitem(sys.modules, name, stub)
    win32gui = ModuleType("win32gui")
    win32gui.GetForegroundWindow = lambda: 42
    monkeypatch.setitem(sys.modules, "win32gui", win32gui)

    path = Path(__file__).resolve().parents[2] / "tasks/weekly/divergent_universe.py"
    spec = importlib.util.spec_from_file_location("_test_du_replay_task", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "KOREAN_STAGE_TIMER_FILE", tmp_path / "korean_stage_timer.json")
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=Mock(), monotonic=time.monotonic, time=time.time))
    registry = {}
    monkeypatch.setattr(du, "strings", lambda: registry)
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    return module.DivergentUniverse(), auto, registry


def test_korean_repeat_starts_next_exploration_with_fresh_state(task, monkeypatch):
    obj, _, _ = task
    universe = type(obj)
    runs = []

    def run_korean(current):
        runs.append(current)
        return len(runs) < 3

    monkeypatch.setattr(universe, "run_korean", run_korean)

    assert universe.repeat_korean() is False
    assert len(set(runs)) == 3


def test_korean_repeat_stops_after_three_confirmed_defeats(task, monkeypatch):
    obj, _, _ = task
    universe = type(obj)
    results = iter([False, True, False, False, False])
    runs = []

    def run_korean(current):
        current.result = next(results)
        current._korean_settlement_returned = True
        runs.append(current.result)
        return current.result

    monkeypatch.setattr(universe, "run_korean", run_korean)

    assert universe.repeat_korean() is False
    assert runs == [False, True, False, False, False]


def test_korean_repeat_obeys_stop_before_next_exploration(task, monkeypatch):
    from utils.pause import RunStopRequested, pause_ctl

    obj, _, _ = task
    universe = type(obj)
    run_korean = Mock(return_value=True)
    monkeypatch.setattr(universe, "run_korean", run_korean)
    monkeypatch.setattr(pause_ctl, "checkpoint", Mock(side_effect=[None, RunStopRequested]))

    with pytest.raises(RunStopRequested):
        universe.repeat_korean()

    run_korean.assert_called_once_with()


@pytest.mark.parametrize("transition", [True, False])
def test_expired_battle_exit_requires_observed_transition(task, transition):
    obj, _, _ = task
    stage = du.Stage(2, 13, 1, "elite")
    frame = Mock()
    frame.world_enemy.return_value = None
    door = ((401, 200), (573, 446))
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=True)
    after = Mock()
    after.is_route_selection.return_value = transition
    after.is_report.return_value = False
    after.find.return_value = None
    after.stage.return_value = stage
    obj.korean_frame = Mock(return_value=after)
    obj._korean_navigation_stage_started_at = 10.0

    assert obj.try_korean_battle_exit(frame, stage) is transition
    assert obj._korean_navigation_stage_started_at == 10.0
    obj.process_random_door.assert_called_once_with(timeout=8, initial_result=door)
    assert obj._korean_battle_exit_rejected_progress == (stage.progress if not transition else None)


def test_failed_battle_exit_candidate_is_not_repeated_in_the_same_room(task):
    obj, _, _ = task
    stage = du.Stage(7, 13, 2, "battle")
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.has_sleeping_door.return_value = False
    door = ((337, 412), (581, 814))
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=False)

    assert obj.try_korean_battle_exit(frame, stage) is False
    assert obj.try_korean_battle_exit(frame, stage) is None
    obj.detect_random_door.assert_called_once_with(threshold=0.30)
    obj.process_random_door.assert_called_once_with(timeout=8, initial_result=door)


def test_failed_battle_exit_candidate_is_retried_after_a_bounded_delay(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(7, 13, 2, "battle")
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.has_sleeping_door.return_value = False
    door = ((337, 412), (581, 814))
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=False)
    clock = obj.try_korean_battle_exit.__func__.__globals__["time"]
    now = [10.0]
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])

    assert obj.try_korean_battle_exit(frame, stage) is False
    now[0] = 189.0
    assert obj.try_korean_battle_exit(frame, stage) is None
    now[0] = 190.0
    assert obj.try_korean_battle_exit(frame, stage) is False
    assert obj.detect_random_door.call_count == 2


def test_failed_battle_exit_candidate_is_reconsidered_after_enemy_appears(task):
    obj, _, _ = task
    stage = du.Stage(7, 13, 2, "battle")
    obj._korean_battle_exit_rejected_progress = stage.progress
    frame = Mock()
    frame.world_enemy.return_value = ("enemy", 0.5)

    assert obj.try_korean_battle_exit(frame, stage) is None
    assert obj._korean_battle_exit_rejected_progress is None


def test_failed_battle_exit_candidate_is_reconsidered_after_boundary_route_clears(task):
    obj, _, _ = task
    stage = du.Stage(7, 13, 2, "battle")
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.has_sleeping_door.return_value = False
    obj.detect_random_door = Mock(return_value=((337, 412), (581, 814)))

    def route_cleared(**_kwargs):
        obj._korean_boundary_route_cleared_at = 1.0
        return False

    obj.process_random_door = Mock(side_effect=route_cleared)
    obj._korean_boundary_route_cleared_at = 0.0

    assert obj.try_korean_battle_exit(frame, stage) is False
    assert obj._korean_battle_exit_rejected_progress is None


@pytest.mark.parametrize("confirmed", [True, False])
def test_expired_battle_exit_can_confirm_the_next_room_without_a_prior_stage_key(task, confirmed):
    obj, _, _ = task
    frame = Mock()
    frame.world_enemy.return_value = None
    stage = du.Stage(2, 13, 1, "elite")
    next_stage = du.Stage(3, 13, 1, "battle")
    obj.detect_random_door = Mock(return_value=((401, 200), (573, 446)))
    obj.process_random_door = Mock(return_value=True)
    after = Mock()
    after.is_route_selection.return_value = False
    after.is_report.return_value = False
    after.find.return_value = None
    after.stage.return_value = next_stage
    header = Mock()
    header.stage.return_value = next_stage if confirmed else stage
    obj.korean_frame = Mock(side_effect=[after, header])
    obj._korean_navigation_stage_started_at = 10.0

    assert obj.try_korean_battle_exit(frame, stage) is confirmed
    assert obj.current_stage == ""
    header.stage.assert_called_once_with(expected_progress=(3, 13))


def test_battle_exit_waits_for_a_delayed_mask_level_popup(task):
    obj, _, _ = task
    stage = du.Stage(5, 13, 2, "battle")
    before = Mock()
    before.world_enemy.return_value = None
    pending = Mock()
    pending.stage.return_value = stage
    pending.is_report.return_value = False
    pending.is_route_selection.return_value = False
    pending.find.return_value = None
    level_up = Mock()
    level_up.is_report.return_value = False
    level_up.is_route_selection.return_value = False
    level_up.find.side_effect = lambda group, only: (
        ("level_up", None) if (group, only) == ("mask_level_popup", "level_up") else None
    )
    obj.korean_frame = Mock(side_effect=[pending, pending, level_up])
    obj.detect_random_door = Mock(return_value=((400, 200), (575, 450)))
    obj.process_random_door = Mock(return_value=True)

    assert obj.try_korean_battle_exit(before, stage, timeout=25)
    assert obj.korean_frame.call_count == 3


def set_ocr(auto, *rows):
    auto.ocr_result = [(r["box"], (r["text"], r["confidence"])) for r in rows]


def test_korean_saved_cycle_panel_closes_without_settling(task):
    obj, auto, _ = task
    frame = Mock()
    frame.is_equation_archive.return_value = False
    frame.find.side_effect = lambda group, *args: ("header", None) if group == "du_header" else None
    frame.stage.return_value = None
    frame.station_card_replacement_kind = None
    frame.is_route_selection.return_value = False
    frame.mask_confirmation.return_value = None
    frame.is_event.return_value = False
    frame.in_area.return_value = [(None, ("차분화 우주: 주기 연산", 0.99)), (None, ("나가기", 0.99)), (None, ("종료 및 결산", 0.99))]
    obj.pending_korean_event_confirmation = Mock(return_value=False)
    auto.click_element.return_value = True

    assert obj.check_title(frame)
    auto.click_element.assert_called_once_with("나가기", "text", max_retries=2, include=True)


def test_korean_battle_approach_handles_route_selection_instead_of_scanning_saved_boss(task, monkeypatch):
    obj, auto, _registry = task
    route = Mock()
    route.is_route_selection.return_value = True
    obj.korean_frame = Mock(return_value=route)
    obj.check_title = Mock(return_value=True)
    obj.check_korean_navigation_watchdog = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=42), Mock(), station="boss",
        expected_station="boss", expected_progress=(4, 13),
    )

    obj.check_title.assert_called_once_with(route)
    obj.korean_frame.assert_called_once()
    assert du.n150_area(0, 0, 490, 124) in obj.korean_frame.call_args.kwargs["areas"]

def test_task_title_dispatch_only_for_verified_unique_in_crop(task):
    obj, auto, registry = task
    obj.process_korean_title = Mock()
    set_ocr(auto, row("방정식을선택하세요", confidence=0.78))
    assert not obj.check_title()
    set_ocr(auto, row("방정식을선택하세요", x=1400))
    assert not obj.check_title()
    set_ocr(auto, row("방정식을선택하세요"), row("일반적처치!축복1회선택가능"))
    assert not obj.check_title()
    obj.process_korean_title.assert_not_called()

    set_ocr(auto, row("방정식을선택하세요"))
    assert obj.check_title()
    assert obj.process_korean_title.call_args.args[0] == "equation"

    obj.process_korean_title.reset_mock()
    set_ocr(auto, row("축복을 선택하세요"))
    assert obj.check_title()
    assert obj.process_korean_title.call_args.args[0] == "blessing"


def equation_archive_rows():
    return (
        row("차분화 우주", x=54, y=42, width=80),
        row("전개 완료 3", x=92, y=90, width=68),
        row("미전개 1", x=184, y=90, width=52),
        row("전개한 방정식", x=92, y=125, width=88),
        row("미전개 방정식", x=810, y=125, width=92),
    )


def test_korean_equation_archive_requires_its_distinctive_layout(task):
    _obj, auto, _registry = task
    from PIL import Image

    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, *equation_archive_rows())
    archive = du.KoreanFrame(auto, capture=False)

    assert archive.is_equation_archive()

    set_ocr(auto, row("방정식을 선택하세요"))
    selection = du.KoreanFrame(auto, capture=False)
    assert not selection.is_equation_archive()


def test_check_title_closes_equation_archive_and_keeps_run_open(task):
    obj, auto, _registry = task
    from PIL import Image

    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, *equation_archive_rows())
    archive = du.KoreanFrame(auto, capture=False)
    after = Mock()
    after.is_equation_archive.return_value = False
    obj.korean_frame = Mock(return_value=after)
    auto.click_element.return_value = True

    assert obj.check_title(archive)

    auto.click_element.assert_called_once_with(
        du.n150_area(983, 44, 22, 22), "crop", take_screenshot=False
    )
    obj.korean_frame.assert_called_once_with()


def test_talent_management_title_dispatches_to_korean_handler(task):
    obj, auto, _registry = task
    obj.process_korean_talent_management = Mock()
    set_ocr(auto, row("인재 관리 단계"))

    assert obj.check_title()

    obj.process_korean_talent_management.assert_called_once_with()


def test_korean_talent_management_selects_middle_card_and_confirms(task):
    obj, auto, _registry = task
    from PIL import Image

    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("인재 관리 단계", x=54, y=42, width=90),
            row("확인", x=495, y=685, width=32))
    assert not du.rows_in_area(auto.ocr_result, auto.screenshot.size, du.n150_area(551, 635, 405, 82))
    replay_frame = du.KoreanFrame(auto, capture=False)
    confirmation = replay_frame.find("talent_confirm", "confirm")
    assert confirmation is not None
    assert confirmation[0] == "confirm"
    assert tuple(confirmation[1][0]) == (495, 685)

    confirmation_frame = Mock()
    confirmation_frame.find.return_value = confirmation
    obj.korean_frame = Mock(return_value=confirmation_frame)
    auto.click_element.return_value = True
    auto.click_element_with_pos.return_value = True

    obj.process_korean_talent_management()

    auto.click_element.assert_called_once_with(du.n150_area(445, 142, 134, 370), "crop",
                                               take_screenshot=False)
    confirmation_frame.find.assert_called_once_with("talent_confirm", "confirm")
    auto.click_element_with_pos.assert_called_once_with(confirmation[1])


def test_mode_click_uses_requested_id_and_blocks_collisions(task):
    _, auto, registry = task
    approve(registry, "mode", "normal")
    approve(registry, "mode", "cycle")
    normal = row("일반연산", x=470, y=325)
    cycle = row("※주기 연산", x=470, y=420)
    set_ocr(auto, normal, cycle)

    assert du.click_text(auto, None, "mode", "cycle")
    auto.click_element_with_pos.assert_called_once_with((cycle["box"][0], cycle["box"][2]))

    auto.click_element_with_pos.reset_mock()
    approve(registry, "mode", "normal", "주기연산")
    assert not du.click_text(auto, None, "mode", "cycle")
    auto.click_element_with_pos.assert_not_called()


def test_generic_verified_button_never_clicks(task):
    _, auto, registry = task
    approve(registry, "equation_confirm", "confirm")
    set_ocr(auto, row("확인", x=1680, y=955, width=50))
    assert not du.click_text(auto, None, "equation_confirm", "confirm")
    auto.click_element_with_pos.assert_not_called()


def test_stage_routing_requires_verified_full_progress(task):
    obj, auto, registry = task
    obj.process_battle_stage = Mock()
    obj.process_event_stage = Mock()
    auto.find_element.side_effect = lambda target, *_args, **_kwargs: target.endswith("/stage.png")
    assert not obj.current_stage
    for text in ("전투", "(99/13) 제2차원-전투", "(5/13) 제2차원-전", "(5/13) 전투",
                 "(5/13) 제2차원-미확인"):
        set_ocr(auto, row(text, x=72, y=19, width=170))
        obj.check_stage()
        assert not obj.current_stage
    obj.process_battle_stage.assert_not_called()

    set_ocr(auto, row("( 5 / 13 ) 제 2 차원 - 전 투", x=72, y=19, width=170))
    obj.check_stage()
    obj.process_battle_stage.assert_called_once()
    obj.process_event_stage.assert_not_called()


@pytest.mark.parametrize(("text", "expected"), [("탐사성공", True), ("탐사 중단", False)])
def test_settlement_result_stays_unknown_on_conflict(task, text, expected):
    obj, auto, registry = task
    approve(registry, "settlement_result", "success")
    approve(registry, "settlement_result", "interrupted")
    set_ocr(auto, row(text, x=330, y=431))
    obj._check_battle_result()
    assert obj.result is expected

    set_ocr(auto, row("탐사성공", x=330, y=431), row("탐사 중단", x=330, y=470))
    obj._check_battle_result()
    assert obj.result is None


def test_korean_cleared_report_accepts_the_level_arrow_and_returns_to_main(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("적합레벨>", x=204, y=267, width=53),
            row("차분화우주구축내용", x=360, y=266, width=124),
            row("탐사성공", x=176, y=314, width=117),
            row("메인화면으로돌아가기", x=354, y=688, width=125))
    assert obj.check_korean_settlement(du.KoreanFrame(auto))
    assert obj.result is True
    auto.click_element_with_pos.assert_called_once()


def test_success_report_reward_summary_is_evidence_only_with_multiple_amounts(task):
    _obj, auto, _registry = task
    from PIL import Image

    auto.screenshot = Image.new("RGB", (1024, 768))
    rows = (
        row("적합 레벨>", x=204, y=267, width=53),
        row("차분화 우주 구축 내용", x=360, y=266, width=124),
        row("탐사 성공", x=176, y=314, width=117),
        row("획득한 기물", x=230, y=390, width=70),
        row("9", x=312, y=390, width=12),
        row("획득한 축복", x=230, y=420, width=70),
        row("25", x=312, y=420, width=18),
    )
    set_ocr(auto, *rows)
    report = du.KoreanFrame(auto, capture=False)

    assert report.is_report()
    assert report.has_reported_rewards()

    set_ocr(auto, row("적합 레벨>", x=204, y=267, width=53),
            row("차분화 우주 구축 내용", x=360, y=266, width=124),
            row("탐사 성공", x=176, y=314, width=117),
            row("획득한 기물", x=230, y=390, width=70),
            row("0", x=312, y=390, width=12))
    no_rewards = du.KoreanFrame(auto, capture=False)
    assert not no_rewards.has_reported_rewards()


def test_korean_settlement_emits_reward_evidence_from_report_summary(task, monkeypatch):
    obj, auto, _registry = task
    from PIL import Image

    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto,
            row("적합 레벨>", x=204, y=267, width=53),
            row("차분화 우주 구축 내용", x=360, y=266, width=124),
            row("탐사 성공", x=176, y=314, width=117),
            row("메인 화면으로 돌아가기", x=354, y=688, width=125),
            row("획득한 기물", x=230, y=390, width=70),
            row("9", x=312, y=390, width=12),
            row("획득한 축복", x=230, y=420, width=70),
            row("25", x=312, y=420, width=18))
    observer = obj.check_korean_settlement.__globals__["du_observer"]
    emit = Mock()
    monkeypatch.setattr(observer, "emit", emit)

    assert obj.check_korean_settlement(du.KoreanFrame(auto))

    assert [call.args[0] for call in emit.call_args_list] == [
        "settled", "reward_received",
    ]
    assert emit.call_args_list[1].kwargs["source"] == "settlement_reward_summary"


def test_legacy_zh_dispatch_and_progress(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "zh_CN")
    obj.process_blessing = Mock()
    auto.matched_text = "选择祝福"
    assert obj.check_title()
    obj.process_blessing.assert_called_once()
    assert du.zh_stage("（5/13）第三位面-战斗") == ("5", "13", 2, "战斗")
    assert du.zh_progress("( 7 / 17 )") == (7, 17)
    assert du.zh_progress("( 99 / 17 )") is None


def test_task_station_dispatch_skips_ambiguous_card(task):
    obj, auto, registry = task
    approve(registry, "title", "next_station")
    approve(registry, "station_1", "boss")
    approve(registry, "station_2", "battle", "전투 구역")
    approve(registry, "station_confirm", "confirm", "구역 선택 확정")
    auto.click_element.return_value = False
    boss = row("우두머리", x=740, y=700, width=80)
    battle = row("전투구역", x=950, y=700)
    confirm = row("구역선택확정", x=1120, y=960)
    set_ocr(auto, row("다음행선지선택"), boss, row("우두머리", x=740, y=722), battle, confirm)

    assert obj.check_title()
    assert not obj.stage_finish
    assert [call.args[0] for call in auto.click_element_with_pos.call_args_list] == [
        (battle["box"][0], battle["box"][2]),
        (confirm["box"][0], confirm["box"][2]),
    ]


def test_navigation_graph_calls_du_actions():
    path = Path(__file__).resolve().parents[2] / "assets/config/screens.json"
    screens = json.loads(path.read_text(encoding="utf-8"))
    calls = [
        command
        for screen in screens
        for action in screen.get("actions", [])
        for command in action.get("actions_list", [])
        if command.startswith("auto.click_divergent_text(")
    ]
    assert calls == [
        "auto.click_divergent_text('guide_entry', 'open')",
        "auto.click_divergent_text('guide_participate', 'participate')",
        "auto.click_divergent_text('mode', 'normal')",
        "auto.click_divergent_text('mode', 'cycle')",
    ]


def test_replay_reports_pending_weekly_points_without_marking_claimed(tmp_path):
    incomplete = row("９０００ ／ １８０００", x=204, y=980, width=130)
    capped = row("18000/18000", x=204, y=1000, width=130)
    mailing = row("보상이우편으로발송되었습니다", x=60, y=926, width=240)
    write_jsonl(tmp_path / "ocr.jsonl", [
        frame("incomplete.png", incomplete),
        frame("capped.png", capped),
        frame("conflict.png", capped, incomplete),
        frame("over-limit.png", row("19000/18000", x=204, y=980)),
        frame("mail.png", mailing),
    ])

    report = replay(tmp_path, data=tmp_path)
    decisions = {item["image"]: item["decisions"] for item in report["frames"]}
    for image, state in (("incomplete.png", "points_remaining"), ("capped.png", "quota_reached")):
        score = decisions[image]["weekly_score"]
        assert score["status"] == "candidate"
        assert score["hits"][0]["state"] == state
    assert decisions["conflict.png"]["weekly_score"]["status"] == "ambiguous"
    assert decisions["over-limit.png"]["weekly_score"]["status"] == "missing"
    assert decisions["mail.png"]["weekly_reward_mail"]["status"] == "candidate"


def test_legacy_weekly_score_still_marks_only_the_exact_limit(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "zh_CN")
    cfg = obj.check_divergent_universe_score.__func__.__globals__["cfg"]
    cfg.save_timestamp = Mock()
    auto.find_element.return_value = None
    auto.get_single_line_text.side_effect = ["9000/18000", "18000/18000"]

    assert not obj.check_divergent_universe_score()
    cfg.save_timestamp.assert_not_called()
    assert obj.check_divergent_universe_score()
    cfg.save_timestamp.assert_called_once_with("weekly_divergent_timestamp")


def test_sample_letterbox_keeps_full_window_click_coordinates(task):
    from PIL import Image

    _, auto, registry = task
    approve(registry, "mode", "cycle")
    screenshot = Image.new("RGB", (1024, 1280), "black")
    screenshot.paste("white", (0, 256, 1024, 1024))
    auto.screenshot = screenshot
    cycle = row("※주기 연산", x=270, y=586, width=96)
    set_ocr(auto, cycle)

    assert du.click_text(auto, None, "mode", "cycle")
    auto.click_element_with_pos.assert_called_once_with((cycle["box"][0], cycle["box"][2]))

    screenshot.paste("white", (0, 0, 1024, 256))
    assert du.korean_viewport(screenshot) == (0, 0, 1, 1)


def test_portrait_game_window_detects_centered_43_viewport():
    from PIL import Image

    screenshot = Image.new("RGB", (1050, 1680), "black")
    viewport_height = round(1050 * 3 / 4)
    top = (1680 - viewport_height) // 2
    screenshot.paste("white", (0, top, 1050, top + viewport_height))

    assert du.korean_viewport(screenshot) == (
        0, top / 1680, 1, viewport_height / 1680,
    )


def test_portrait_game_window_detects_viewport_shifted_by_window_chrome():
    from PIL import Image

    screenshot = Image.new("RGB", (1050, 1680), "black")
    top, viewport_height = 477, 788
    screenshot.paste((48, 48, 48), (0, top, 1050, top + viewport_height))

    assert du.korean_viewport(screenshot) == (
        0, top / 1680, 1, viewport_height / 1680,
    )


def test_portrait_viewport_detection_keeps_a_dark_sky_above_the_hud():
    from PIL import Image

    screenshot = Image.new("RGB", (1050, 1680), "black")
    top, viewport_height = 477, 788
    screenshot.paste((3, 3, 3), (0, top, 1050, top + 45))
    screenshot.paste((48, 48, 48), (0, top + 45, 1050, top + viewport_height))

    assert du.korean_viewport(screenshot) == (
        0, top / 1680, 1, viewport_height / 1680,
    )


def test_question_marker_uses_shifted_game_viewport_and_returns_window_coordinates():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1050, 1680), "black")
    top, viewport_height = 477, 788
    screenshot.paste((48, 48, 48), (0, top, 1050, top + viewport_height))
    draw = ImageDraw.Draw(screenshot)
    draw.ellipse((279, top + 191, 550, top + 448), fill=(255, 220, 100))
    draw.ellipse((310, top + 220, 520, top + 420), fill=(32, 32, 40))

    assert du.korean_question_marker(screenshot) == (
        (279, top + 191), (551, top + 449),
    )

    screenshot = Image.new("RGB", (1024, 768), "black")
    ImageDraw.Draw(screenshot).ellipse((465, 205, 605, 345), fill=(220, 172, 176))
    assert du.korean_question_marker(screenshot) is None


def test_question_marker_rejects_fixed_top_right_hud_icon():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), (35, 35, 45))
    draw = ImageDraw.Draw(screenshot)
    # The real 2/13 capture produced a 100x82 yellow candidate centered just
    # left of the old HUD cutoff, over the fixed top-right icon row.
    draw.ellipse((738, 4, 834, 86), fill=(255, 220, 100))
    draw.ellipse((759, 19, 813, 72), fill=(38, 38, 48))

    assert du.korean_question_marker(screenshot) is None


def test_question_marker_rejects_elongated_gold_decoration():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    # A bright gold sign/door trim can pass the old size and fill checks even
    # though its tall, narrow shape is unlike the round world-event marker.
    ImageDraw.Draw(screenshot).rectangle((244, 79, 295, 153), fill=(255, 220, 100))

    assert du.korean_question_marker(screenshot) is None


def test_question_marker_rejects_round_orange_wall_decoration():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    # The orange cat mural in the captured 2/13 room passes the old hue,
    # size, and fill checks despite not being an interactable world marker.
    ImageDraw.Draw(screenshot).ellipse((497, 193, 579, 260), fill=(245, 150, 55))

    assert du.korean_question_marker(screenshot) is None


def test_korean_boundary_detects_centered_striped_laser_but_ignores_side_beam():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), (182, 166, 176))
    draw = ImageDraw.Draw(screenshot)
    for index, y in enumerate(range(212, 233)):
        x = 480 if index % 2 == 0 else 512
        draw.rectangle((x, y, x + 9, y), fill=(245, 20, 18))

    assert du.korean_boundary_ahead(screenshot)

    # A red strip just outside the tracked target lane must not block it.
    side_beam = Image.new("RGB", (1024, 768), (182, 166, 176))
    side_beam.paste((255, 35, 25), (580, 324, 900, 330))
    assert not du.korean_boundary_ahead(side_beam, target_x=560)


def test_question_marker_rejects_small_round_color_mass_clipped_at_left_edge():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    # A small yellow blob touching the viewport edge is not enough evidence
    # for a world marker; only the stricter large clipped-orb path may accept it.
    ImageDraw.Draw(screenshot).ellipse((-15, 441, 107, 542), fill=(255, 220, 100))

    assert du.korean_question_marker(screenshot) is None


def test_portrait_stage_retries_ocr_on_upscaled_hud_crop(task):
    from PIL import Image

    _, auto, registry = task
    approve(registry, "stage", "plane_3", "제3차원")
    approve(registry, "stage", "forge", "주조")
    screenshot = Image.new("RGB", (1050, 1680), "black")
    auto.screenshot = screenshot
    set_ocr(auto)

    def recognize():
        if auto.screenshot is screenshot:
            set_ocr(auto)
        else:
            assert auto.screenshot.width >= 700
            set_ocr(auto, row("[11/13]제3차원주조", confidence=0.99))

    auto.perform_ocr.side_effect = recognize
    frame = du.KoreanFrame(auto)

    assert frame.stage() == du.Stage(11, 13, 3, "forge")
    assert auto.screenshot is screenshot


def test_cropped_43_viewport_also_retries_ocr_on_upscaled_stage_hud(task):
    from PIL import Image

    _, auto, registry = task
    approve(registry, "stage", "plane_2", "제2차원")
    approve(registry, "stage", "event", "사건")
    screenshot = Image.new("RGB", (1024, 768), "black")
    auto.screenshot = screenshot
    set_ocr(auto)

    def recognize():
        if auto.screenshot is screenshot:
            set_ocr(auto)
        else:
            assert auto.screenshot.width > 360
            set_ocr(auto, row("[5/13]제2차원사건", confidence=0.99))

    auto.perform_ocr.side_effect = recognize
    frame = du.KoreanFrame(auto)

    assert frame.stage() == du.Stage(5, 13, 2, "event")
    assert auto.screenshot is screenshot


def test_verified_combat_stage_can_skip_expensive_enlarged_hud_retry(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), "black")
    set_ocr(auto)
    frame = du.KoreanFrame(auto)

    assert frame.stage(expected_progress=(1, 13), retry_enlarged=False) is None
    auto.perform_ocr.assert_called_once()
    assert auto.screenshot.size == (1024, 768)


def test_server_disconnect_replays_separately_from_settlement(tmp_path):
    capture = frame("disconnect.png", row(
        "서버와 연결이 끊겼습니다 다시 로그인해 주세요",
        x=725, y=520, width=400,
    ))
    write_jsonl(tmp_path / "ocr.jsonl", [capture])

    decisions = replay(tmp_path, data=tmp_path)["frames"][0]["decisions"]

    assert decisions["disconnect"]["status"] == "matched"
    assert decisions["settlement_result"]["status"] == "missing"


def test_live_probe_reports_mission_and_preserves_letterbox_coordinates():
    from PIL import Image
    from tools.localization.du_probe import inspect

    screenshot = Image.new("RGB", (1024, 1280), "black")
    screenshot.paste("white", (0, 256, 1024, 1024))
    anchor = row("안정적 배열", x=54, y=297, width=60)
    objective = row("메인 운명의 길이 기억인 3성 방정식 1회 전개", x=260, y=395, width=315)
    status = row("진행 중", x=920, y=397, width=45)
    rows = [(r["box"], (r["text"], r["confidence"])) for r in (anchor, objective, status)]

    report = inspect(screenshot, rows)

    assert report["viewport"] == (0, 0.2, 1, 0.6)
    assert report["missions"] == [
        {"objective": objective["text"], "state": "in_progress",
         "confidence_status": "candidate", "goal": "expand_equation"}
    ]
    assert inspect(screenshot, rows[1:])["missions"] == []


def test_korean_start_uses_measured_menu_and_validates_difficulty(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    cfg = obj.start_korean_war.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "weekly_divergent_level", 5, raising=False)
    auto.find_element.return_value = None
    auto.click_element.return_value = True
    lobby_click = Mock(wraps=obj.click_korean_lobby_start)
    monkeypatch.setattr(obj, "click_korean_lobby_start", lobby_click)
    frames = iter([
        [row("게임시작", x=810, y=677, width=74)],
        [row("모드선택", x=51, y=51, width=57), row("-+주기연산", x=269, y=367, width=99)],
        [row("[차분화우주]가동", x=842, y=681, width=113)],
        [row("차분화우주:낙원만필|난이도V", x=584, y=87, width=197),
         row("캐릭터다운로드", x=589, y=626, width=82),
         row("[차분화우주]가동", x=842, y=681, width=113)],
        [row("[차분화우주]가동", x=842, y=681, width=113)],
    ])
    auto.perform_ocr.side_effect = lambda: set_ocr(auto, *next(frames))

    assert obj.start_korean_war("cycle")
    lobby_click.assert_called_once()
    assert [call.args[0][0] for call in auto.click_element_with_pos.call_args_list] == [
        [810, 677], [269, 367], [842, 681],
    ]


def test_korean_lobby_start_rechecks_after_out_of_client_click(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 788))
    lobby = Mock()
    lobby.find.side_effect = lambda group: ("start", ((830, 680), (905, 720))) if group == "lobby_start" else None
    refreshed_lobby = Mock()
    refreshed_lobby.find.side_effect = lambda group: ("start", ((831, 680), (906, 720))) if group == "lobby_start" else None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=refreshed_lobby))
    monkeypatch.setattr(obj.click_korean_lobby_start.__func__.__globals__["time"], "sleep", lambda _seconds: None)
    auto.click_element_with_pos.side_effect = [False, True]

    obj.click_korean_lobby_start(lobby)

    assert [call.args[0] for call in auto.click_element_with_pos.call_args_list] == [
        ((830, 680), (905, 720)), ((831, 680), (906, 720)),
    ]


def test_korean_launch_recognizes_star_rank_entry_button_in_portrait_viewport(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1280), "black")
    auto.screenshot.paste((220, 220, 220), (0, 256, 1024, 1024))
    set_ocr(auto, row("스타 랭크 모드 진입", x=797, y=943, width=193))

    assert du.KoreanFrame(auto).find("launch", "start") == ("start", ([797, 943], [990, 958]))


def test_korean_launch_falls_back_to_the_distinct_teal_button_when_ocr_misses(task):
    from PIL import Image, ImageDraw

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), (48, 48, 58))
    ImageDraw.Draw(auto.screenshot).rounded_rectangle(
        (815, 690, 1015, 724), radius=17, fill=(235, 250, 250),
        outline=(180, 210, 210), width=2,
    )
    ImageDraw.Draw(auto.screenshot).line((819, 707, 1009, 707), fill=(48, 178, 185), width=8)
    auto.ocr_result = []

    assert du.KoreanFrame(auto).find("launch", "start") == ("start", (914, 708))


def test_korean_launch_visual_fallback_rejects_screens_without_the_button(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), (48, 48, 58))
    auto.ocr_result = []

    assert du.KoreanFrame(auto).find("launch", "start") is None


@pytest.mark.parametrize("ocr_label", ["-+일반연산", "--일반연산", "++-일반연산"])
def test_korean_start_recognizes_misread_normal_mode_label(task, monkeypatch, ocr_label):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    cfg = obj.start_korean_war.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "weekly_divergent_level", 5, raising=False)
    auto.find_element.return_value = None
    auto.click_element.return_value = True
    frames = iter([
        [row("게임시작", x=810, y=677, width=74)],
        [row("모드선택", x=51, y=51, width=57), row(ocr_label, x=269, y=367, width=99)],
        [row("[차분화우주]가동", x=842, y=681, width=113)],
        [row("차분화우주:낙원만필|난이도V", x=584, y=87, width=197),
         row("캐릭터다운로드", x=589, y=626, width=82),
         row("[차분화우주]가동", x=842, y=681, width=113)],
        [row("[차분화우주]가동", x=842, y=681, width=113)],
    ])
    auto.perform_ocr.side_effect = lambda: set_ocr(auto, *next(frames))

    assert obj.start_korean_war("normal")
    assert [call.args[0][0] for call in auto.click_element_with_pos.call_args_list] == [
        [810, 677], [269, 367], [842, 681],
    ]


def test_korean_start_checks_the_selected_difficulty_when_ocr_drops_the_numeral(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), (48, 48, 58))
    auto.screenshot.paste((240, 240, 240), (55, 334, 82, 361))
    title = row("차분화우주:낙원만필|난이도", x=585, y=89, width=178)
    launch = row("[차분화우주]가동", x=842, y=681, width=113)
    set_ocr(auto, title, launch)
    assert du.KoreanFrame(auto).difficulty(5)
    assert not du.KoreanFrame(auto).difficulty(4)
    auto.screenshot.paste((240, 240, 240), (55, 276, 82, 303))
    assert not du.KoreanFrame(auto).difficulty(5)


def test_korean_difficulty_uses_selected_button_when_ocr_mangles_roman_four(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), (48, 48, 58))
    auto.screenshot.paste((240, 240, 240), (55, 276, 82, 303))
    set_ocr(auto, row("차분화우주:낙원만필|난이도I!", x=585, y=89, width=197),
            row("[차분화우주]가동", x=842, y=681, width=113))
    frame = du.KoreanFrame(auto)

    assert frame.difficulty(4)
    assert not frame.difficulty(1)


def test_korean_start_preserves_existing_exploration(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    cfg = obj.start_korean_war.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "weekly_divergent_level", 5, raising=False)
    set_ocr(auto, row("모드선택", x=52, y=54, width=56),
            row("진도계속하기", x=276, y=492, width=76))

    with pytest.raises(RuntimeError, match="진행 중인 탐사"):
        obj.start_korean_war("cycle")
    auto.click_element.assert_not_called()
    auto.click_element_with_pos.assert_not_called()


def test_korean_report_does_not_count_unverified_success(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    result = row("탐사 성공", x=172, y=299, width=130)
    main = row("메인화면으로돌아가기", x=454, y=685, width=125)
    set_ocr(auto, result, main)
    assert not obj.check_korean_settlement(du.KoreanFrame(auto))

    set_ocr(auto, row("탐사 완료", x=172, y=299, width=130), main, row("적합레벨", x=206, y=263, width=62),
            row("차분화우주구축내용", x=362, y=262, width=121))
    assert obj.check_korean_settlement(du.KoreanFrame(auto))
    assert obj.result is None


def test_korean_disconnect_stops_before_clicking_dialog(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("서버와연결이끊겼습니다다시로그인해주세요", x=387, y=369, width=250),
            row("확인", x=486, y=443, width=53))
    with pytest.raises(RuntimeError, match="서버 연결이 끊겼습니다"):
        obj.korean_frame()
    auto.click_element_with_pos.assert_not_called()


@pytest.mark.parametrize("allow_server_disconnect", [False, True])
def test_korean_other_device_login_stops_before_clicking_dialog(task, allow_server_disconnect):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("계정이다른기기에서로그인되어해당기기의접속을강제종료합니다",
                     x=335, y=369, width=354),
            row("확인", x=486, y=443, width=53))

    with pytest.raises(RuntimeError, match="다른 기기에서 로그인"):
        obj.korean_frame(allow_server_disconnect=allow_server_disconnect)
    auto.click_element_with_pos.assert_not_called()


def test_korean_reconnect_returns_to_saved_stage(task):
    from PIL import Image

    obj, auto, _ = task
    obj.current_stage = "8/13|第二位面|事件"
    auto.screenshot = Image.new("RGB", (1024, 768))
    confirm = row("확인", x=485, y=443, width=45)
    start = row("게임 시작", x=460, y=632, width=105)
    connect = row("클릭하여 접속", x=470, y=726, width=100)
    frames = iter([
        (row("서버와 연결이 끊겼습니다 다시 로그인해 주세요", x=380, y=369, width=265), confirm),
        (start,),
        (start,),
        (start,),
        (start, row("로그아웃", x=949, y=152, width=44)),
        (connect, row("로그아무", x=949, y=210, confidence=0.871, width=44)),
        (row("(8/13) 제2차원-사건", x=30, y=10, width=170),),
    ])
    auto.perform_ocr.side_effect = lambda **kwargs: set_ocr(auto, *next(frames))

    obj.reconnect_korean_stage()

    assert [click.args[0] for click in auto.click_element_with_pos.call_args_list] == [
        (button["box"][0], button["box"][2]) for button in (confirm, start, connect)
    ]
    assert obj.current_stage == "8/13|第二位面|事件"


def test_korean_reconnect_accepts_saved_route_selection_without_stage_header(task):
    from PIL import Image

    obj, auto, _ = task
    obj.current_stage = "6/13|第二位面|재물"
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto,
            row("다음행선지선택", x=46, y=17, width=96),
            row("현재경로보기", x=784, y=10, width=74),
            row("구역설명", x=690, y=9, width=54),
            row("다시뽑기2", x=357, y=644, width=70))

    obj.reconnect_korean_stage()

    auto.click_element_with_pos.assert_not_called()


def test_korean_reconnect_rejects_different_stage(task):
    from PIL import Image

    obj, auto, _ = task
    obj.current_stage = "8/13|第二位面|事件"
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("(3/13) 제1차원-사건", x=30, y=10, width=170))

    with pytest.raises(RuntimeError, match="다른 탐사 구역"):
        obj.reconnect_korean_stage()

    auto.click_element_with_pos.assert_not_called()


def test_korean_run_reconnects_to_interrupted_exploration(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    obj.current_stage = "8/13|第二位面|事件"
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda cfg: "local")
    monkeypatch.setattr(sys.modules["module.automation.automation"], "capture_viewport", lambda _: nullcontext(), raising=False)
    frame = Mock()
    frame.find.return_value = False
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.stage.return_value = None
    frame.truncated_boss_progress.return_value = None
    frame.mask_confirmation.return_value = None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.run = Mock(side_effect=services["KoreanDisconnect"]("disconnect"))
    obj.reconnect_korean_stage = Mock()
    obj.loop = Mock(return_value=True)

    assert obj.run_korean("normal")
    obj.run.assert_called_once_with("normal")
    obj.reconnect_korean_stage.assert_called_once_with()
    obj.loop.assert_called_once_with(resume=True)


def test_new_korean_run_does_not_treat_mask_screen_as_saved_progress(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda cfg: "local")
    monkeypatch.setattr(
        sys.modules["module.automation.automation"], "capture_viewport",
        lambda _: nullcontext(), raising=False,
    )
    frame = Mock()
    frame.find.return_value = False
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.stage.return_value = None
    frame.truncated_boss_progress.return_value = None
    frame.mask_confirmation.return_value = ("confirm", (500, 500))
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.run = Mock(return_value=True)

    assert obj.run_korean("normal")
    obj.run.assert_called_once_with("normal")


@pytest.mark.parametrize("verify_saved", [False, True])
def test_harness_saved_mode_uses_existing_worker_resume(task, monkeypatch, tmp_path, verify_saved):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    monkeypatch.setenv("M7A_N150_GUI_SESSION_DIR", str(tmp_path))
    monkeypatch.setenv("M7A_N150_VERIFY_SAVED", "1" if verify_saved else "0")
    monkeypatch.setitem(obj.run_korean.__func__.__globals__, "get_control_backend", lambda _cfg: "local")
    monkeypatch.setattr(sys.modules["module.automation.automation"], "capture_viewport",
                        lambda _viewport: nullcontext(), raising=False)
    frame = Mock()
    frame.find.return_value = None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.prepare_korean_fresh_exploration = Mock()
    obj.run = Mock(return_value=True)
    obj.loop = Mock(return_value=True)

    assert obj.run_korean("normal")
    if verify_saved:
        obj.loop.assert_called_once_with(resume=True)
        obj.prepare_korean_fresh_exploration.assert_not_called()
        obj.run.assert_not_called()
    else:
        obj.prepare_korean_fresh_exploration.assert_called_once_with()
        obj.run.assert_called_once_with("normal")
        obj.loop.assert_not_called()


def test_korean_startup_resumes_saved_run_on_wish_selection(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda _cfg: "local")
    monkeypatch.setattr(
        sys.modules["module.automation.automation"], "capture_viewport",
        lambda _viewport: nullcontext(), raising=False,
    )
    frame = Mock()
    frame.find.side_effect = lambda group, label=None: ("wish", (1, 1)) if (group, label) == ("title", "wish") else None
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.stage.return_value = None
    frame.truncated_boss_progress.return_value = None
    frame.mask_confirmation.return_value = None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.has_korean_saved_stage_timer = Mock(return_value=True)
    obj.loop = Mock(return_value=True)
    obj.run = Mock()

    assert obj.run_korean("normal")

    obj.loop.assert_called_once_with(resume=True)
    obj.run.assert_not_called()


@pytest.mark.parametrize("saved", [False, True])
def test_single_run_opens_only_verified_world_entry_before_lobby_check(task, monkeypatch, saved):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda _cfg: "local")
    observer = Mock()
    observer.enabled.return_value = True
    observer.verify_room_once.return_value = False
    observer.verify_saved.return_value = False
    monkeypatch.setitem(services, "du_observer", observer)
    monkeypatch.setenv("M7A_N150_FRESH_ONCE", "1")
    monkeypatch.setattr(sys.modules["module.automation.automation"], "capture_viewport",
                        lambda _: nullcontext(), raising=False)
    field, lobby = Mock(), Mock()
    field.find.side_effect = lambda group: ("open", (1, 1)) if group == "world_entry" else None
    lobby.find.side_effect = lambda group: ("start", (1, 1)) if group == "lobby_start" else None
    obj.korean_frame = Mock(return_value=field)
    obj.wait_korean = Mock(return_value=lobby)
    obj.has_korean_saved_run_progress = Mock(return_value=saved)
    obj.has_korean_saved_stage_timer = Mock(return_value=False)
    obj.run = Mock(return_value=True)
    obj.prepare_korean_fresh_exploration = Mock()
    auto.press_key.return_value = True

    assert obj.run_korean("normal") is (not saved)
    auto.press_key.assert_called_once_with("f")
    obj.wait_korean.assert_called_once_with("lobby_start", timeout=60)
    obj.prepare_korean_fresh_exploration.assert_not_called()
    if saved:
        obj.run.assert_not_called()
    else:
        obj.run.assert_called_once_with("normal")


def test_single_run_marks_fresh_only_after_saved_mode_check(task, monkeypatch):
    obj, auto, _ = task
    services = obj.start_korean_war.__func__.__globals__
    monkeypatch.setattr(services["cfg"], "weekly_divergent_level", 5, raising=False)
    observer = Mock()
    monkeypatch.setitem(services, "du_observer", observer)
    monkeypatch.setenv("M7A_N150_FRESH_ONCE", "1")
    frame = Mock()
    frame.find.side_effect = lambda group, *_: ("found", (1, 1)) if group == "mode_page" else None
    obj.korean_frame = Mock(return_value=frame)
    with pytest.raises(RuntimeError, match="설정한 연산 모드"):
        obj.start_korean_war("normal")
    observer.emit.assert_called_once_with("fresh_ready", image=auto.screenshot)

    observer.reset_mock()
    frame.find.side_effect = lambda group, *_: ("found", (1, 1)) if group in {"mode_page", "continue_run"} else None
    with pytest.raises(RuntimeError, match="진행 중인 탐사"):
        obj.start_korean_war("normal")
    observer.emit.assert_not_called()


def test_korean_startup_ignores_stale_timer_on_fresh_mode_page(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda _cfg: "local")
    monkeypatch.setattr(
        sys.modules["module.automation.automation"], "capture_viewport",
        lambda _viewport: nullcontext(), raising=False,
    )
    frame = Mock()
    frame.find.side_effect = lambda group, *_: ("mode", (1, 1)) if group == "mode_page" else None
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.stage.return_value = None
    frame.truncated_boss_progress.return_value = None
    frame.mask_confirmation.return_value = None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.has_korean_saved_stage_timer = Mock(return_value=True)
    obj.run = Mock(return_value=True)

    assert obj.run_korean("normal")

    obj.run.assert_called_once_with("normal")


@pytest.mark.parametrize("detected_on_first_frame", [True, False])
def test_korean_takeover_reconnects_when_launched_on_disconnect_dialog(task, monkeypatch, detected_on_first_frame):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda cfg: "local")
    module = sys.modules["module.automation.automation"]
    monkeypatch.setattr(module, "capture_viewport", lambda _: nullcontext(), raising=False)
    frame = Mock()
    frame.find.side_effect = lambda group: detected_on_first_frame and group == "disconnect"
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.reconnect_korean_stage = Mock()
    obj.loop = Mock(return_value=True)
    if not detected_on_first_frame:
        obj.loop.side_effect = [services["KoreanDisconnect"]("disconnect"), True]

    assert obj.run_korean(resume=True)
    obj.reconnect_korean_stage.assert_called_once_with()
    assert obj.loop.call_count == (1 if detected_on_first_frame else 2)


def test_korean_startup_settlement_finishes_existing_success_screen(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda cfg: "local")
    module = sys.modules["module.automation.automation"]
    monkeypatch.setattr(module, "capture_viewport", lambda _: nullcontext(), raising=False)
    frame = Mock()
    frame.find.return_value = False
    frame.is_report.return_value = True
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=frame))
    obj.check_korean_settlement = Mock(return_value=True)
    obj.finish_korean_run = Mock(return_value=True)
    obj.run = Mock()

    assert obj.run_korean("normal")
    obj.check_korean_settlement.assert_called_once_with(frame)
    obj.finish_korean_run.assert_called_once_with()
    obj.run.assert_not_called()


def test_korean_difficulty_accepts_actual_level_one_ocr(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (763, 707))
    set_ocr(auto, row("차분화우주:낙원만필|난이도1", x=350, y=69, width=194),
            row("균형레벨이현재난이도를대폭초과하여개방재료적합값및점수를획득할수없습니다",
                x=349, y=90, width=390))
    frame = du.KoreanFrame(auto)
    assert frame.difficulty(1)
    assert not frame.difficulty(2)

    set_ocr(auto, row("차분화 우주: 낙원 만필 | 난이도 V", x=350, y=69, width=194))
    frame = du.KoreanFrame(auto)
    assert frame.difficulty(5)
    assert not frame.difficulty(1)


def test_saved_settlement_confirmation_requires_explicit_progress_reset(task):
    universe, *_ = task
    match = universe.korean_saved_settlement_confirmation
    warning = "[차분화우주주기연산]을종료하면보상을결산하고진도가리셋됩니다"
    assert match({"알림", warning, "8취소", "확인"})
    assert not match({"알림", warning, "8취소"})
    assert not match({"알림", "아이템구매", "확인"})

    ocr_miss = "[차분화우주일반연산]을종료하면보삼을결산하고진도가리셋됩니다"
    assert match({"알림", ocr_miss, "8취소", "확인"})


def test_korean_entry_confirmation_requires_the_no_points_warning(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    confirm = row("확인", x=623, y=443, width=28)
    unrelated = row("이전 진행 기록을 삭제하시겠습니까?", x=288, y=367, width=270)
    warning = row("균형레벨이현재난이도를대폭초과하여개방재료적합값및점수를획득할수없습니다",
                  x=288, y=367, width=455)

    set_ocr(auto, unrelated, confirm)
    assert not du.KoreanFrame(auto).find("entry_confirm", "confirm")
    set_ocr(auto, warning, row("확인", x=410, y=443, width=28))
    assert not du.KoreanFrame(auto).find("entry_confirm", "confirm")
    set_ocr(auto, warning, confirm)
    assert du.KoreanFrame(auto).find("entry_confirm", "confirm") == (
        "confirm", (confirm["box"][0], confirm["box"][2]),
    )


def test_korean_mask_confirmation_works_without_a_visible_title(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    deck = row("초기덱보기", x=598, y=669, width=68)
    effect = row("가면효과", x=615, y=448, width=60)
    confirm = row("확인", x=817, y=669, width=28)

    set_ocr(auto, deck, confirm)
    assert not obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, deck, effect, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_korean_mask_title_falls_back_to_visible_confirm_button(task):
    obj, auto, _ = task
    frame = Mock()
    frame.mask_confirmation.return_value = None
    frame.find.side_effect = lambda group, label=None: (
        ("confirm", (840, 955)) if group == "mask_action" and label == "confirm" else None
    )

    obj.process_korean_title("mask", frame)

    auto.click_element_with_pos.assert_called_once_with((840, 955))


def test_korean_mask_confirmation_survives_low_ocr_confidence(task):
    _, auto, _ = task
    auto.screenshot = __import__("PIL.Image", fromlist=["Image"]).new("RGB", (1024, 768))
    deck = row("초기덱보기", x=598, y=669, width=68, confidence=0.45)
    effect = row("가면효과", x=615, y=448, width=60, confidence=0.45)
    confirm = row("확인", x=817, y=669, width=28, confidence=0.45)
    set_ocr(auto, deck, effect, confirm)

    assert du.KoreanFrame(auto).mask_confirmation() == (
        "confirm", (confirm["box"][0], confirm["box"][2]),
    )


def test_korean_equation_selects_card_before_confirmation_is_enabled(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.resolution = (1024, 768)
    box = ((180, 360), (330, 360), (330, 380), (180, 380))
    frame.in_area.return_value = [(box, ("주사위로 빚은 인생", 0.99))]
    frame.find.return_value = None
    refreshed = Mock()
    refreshed.find.return_value = None
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=refreshed))

    obj.process_korean_title("equation", frame)

    auto.click_element_with_pos.assert_called_once_with((box[0], box[2]))
    assert obj._n150_card_selected_title == "equation"

    auto.click_element_with_pos.reset_mock()
    obj._korean_selection = ("equation", time.monotonic())
    obj.process_korean_title("equation", frame)
    auto.click_element_with_pos.assert_not_called()


def test_korean_unknown_stage_door_needs_interaction_prompt_and_battle_attempt_is_bounded(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("어디로나문", x=511, y=394, width=74))
    stage = du.Stage(1, 13, 1, "battle")
    obj._korean_door_attempts = (stage.progress, 0)
    obj.interact_prompt = Mock(return_value=False)
    frame = du.KoreanFrame(auto)

    assert not obj.open_korean_door(frame, None)
    auto.press_key.assert_not_called()
    assert not obj.open_korean_door(frame, stage)
    assert auto.press_key.call_args_list == [call("f"), call("w", 1.5), call("w", 1.5)]
    assert obj._korean_door_attempts == (stage.progress, 1)

    auto.press_key.reset_mock()
    assert not obj.open_korean_door(frame, stage)
    auto.press_key.assert_not_called()
    assert obj._korean_door_locked


def test_korean_door_uses_visual_f_prompt_only_with_centered_non_event_door(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: "g"
    obj.interact_prompt = Mock(return_value=("G", (1, 1)))
    frame = Mock()
    frame.find.return_value = None
    stage = du.Stage(3, 13, 1, "shop")

    assert not obj.open_korean_door(frame, stage)
    auto.press_key.assert_not_called()

    assert not obj.open_korean_door(frame, stage, door_candidate=((450, 300), (700, 900)))
    auto.press_key.assert_not_called()

    frame.is_route_selection.return_value = False
    frame.stage.return_value = stage
    obj.korean_frame = Mock(return_value=frame)
    obj.korean_player_model_false_door = Mock(return_value=False)
    assert not obj.open_korean_door(frame, stage, door_candidate=((880, 500), (1040, 800)))
    obj.interact_prompt.assert_called_once_with("g", compact=True, threshold=0.55)
    auto.press_key.assert_called_once_with("g")
    assert obj._korean_door_locked


def test_korean_event_counter_does_not_lock_a_detected_door(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.world_event_progress.return_value = (2, 3)
    frame.find.return_value = None
    obj.interact_prompt = Mock(return_value=True)

    assert not obj.open_korean_door(frame, du.Stage(5, 13, 2, "event"))
    assert not getattr(obj, "_korean_door_locked", False)
    auto.press_key.assert_not_called()


def test_korean_forge_prioritizes_visible_exit_prompt_without_reading_equation_count(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.world_event_progress.return_value = (2, 4)
    frame.find.return_value = None
    obj.interact_prompt = Mock(return_value=False)

    assert not obj.open_korean_door(frame, du.Stage(11, 13, 3, "forge"))
    assert not getattr(obj, "_korean_door_locked", False)
    frame.world_event_progress.assert_not_called()
    auto.press_key.assert_not_called()


def test_korean_door_prompt_can_be_used_before_event_counter_completes(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(10, 13, 3, "event")
    frame = Mock()
    frame.world_event_progress.return_value = (4, 5)
    frame.find.return_value = ("open", ((640, 400), (720, 440)))
    obj.interact_prompt = Mock(return_value=False)
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, stage)
    auto.press_key.assert_called_once_with("f")


def test_korean_door_input_records_dispatch_against_its_source_frame(task):
    obj, auto, _ = task
    stage = du.Stage(6, 13, 2, "battle")
    obj.korean_navigation_diagnostic = Mock(return_value="du-00056-1797133737505936100")
    auto.press_key.return_value = True

    assert obj.korean_door_input("f", stage, "door_prompt") is True

    assert obj.korean_navigation_diagnostic.call_count == 2
    before, result = obj.korean_navigation_diagnostic.call_args_list
    assert before.args[0] == "door_interaction_input"
    assert before.kwargs["key"] == "f"
    assert before.kwargs["progress"] == (6, 13)
    assert result.args[0] == "door_interaction_result"
    assert result.kwargs["frame_id"] == "du-00056-1797133737505936100"
    assert result.kwargs["input_frame_id"] == "du-00056-1797133737505936100"
    assert result.kwargs["dispatched"] is True
    auto.press_key.assert_called_once_with("f")


def test_forge_door_prompt_overrides_ocr_missed_complete_one_of_one_counter(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(2, 13, 1, "forge")
    frame = Mock()
    frame.world_event_progress.return_value = None
    frame.find.return_value = ("open", ((640, 400), (720, 440)))
    obj.interact_prompt = Mock(return_value=True)
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, stage)
    obj.interact_prompt.assert_not_called()
    auto.press_key.assert_called_once_with("f")


def test_forge_markers_do_not_start_generic_event_search(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.check_stage.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.search_korean_forge_exit = Mock(return_value=False)
    obj.process_event_stage = Mock()
    obj.open_korean_world_event = Mock()

    obj.check_stage(du.Stage(11, 13, 3, "forge"))

    obj.process_event_stage.assert_not_called()
    obj.open_korean_world_event.assert_not_called()


def test_forge_approach_repeats_while_the_same_stage_is_active(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.check_stage.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.current_stage = "11/13|第三位面|铸造"
    obj.search_korean_forge_exit = Mock(return_value=False)

    obj.check_stage(du.Stage(11, 13, 3, "forge"))

    obj.search_korean_forge_exit.assert_called_once_with("f")


def test_forge_exit_search_sweeps_periodically_without_repeating_every_loop(task):
    obj, _, _ = task
    obj.scan_korean_battle_exit = Mock(return_value=False)
    obj.approach_korean_forge = Mock(return_value=([], None))

    assert not obj.search_korean_forge_exit("f")
    assert not obj.search_korean_forge_exit("f")

    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    assert obj.approach_korean_forge.call_count == 2


def test_resumed_room_can_open_completed_door_when_stage_header_ocr_fails(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.find.return_value = ("open", ((640, 400), (720, 440)))
    frame.world_event_progress.return_value = (1, 1)
    obj.interact_prompt = Mock(return_value=True)
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, None)
    auto.press_key.assert_called_once_with("f")


@pytest.mark.parametrize(("enemy", "sleeping_door", "open_door", "expected"), [
    (None, False, False, "combat"),
    (None, False, True, "exit"),
    (("Lv79명부무관", 0.5), False, True, "combat"),
    (None, True, True, "combat"),
])
def test_saved_battle_resume_uses_enemy_and_door_prompts(task, enemy, sleeping_door, open_door, expected):
    obj, _, _ = task
    stage = du.Stage(5, 13, 2, "battle")

    assert obj.korean_saved_battle_resume_action(
        stage, enemy, sleeping_door, open_door,
    ) == expected


def test_korean_rest_exit_ignores_four_of_five_hud_counter(task):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.world_event_progress.return_value = (4, 5)
    frame.find.return_value = ("open", ((640, 400), (720, 440)))
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, du.Stage(12, 13, 3, "rest"))
    frame.world_event_progress.assert_not_called()
    auto.press_key.assert_called_once_with("f")


def test_korean_successful_settlement_finishes_at_world_entry(task, tmp_path):
    obj, _, _ = task
    obj.result = True
    frame = Mock()
    frame.find.side_effect = lambda group: ("open", None) if group == "world_entry" else None
    obj.korean_frame = Mock(return_value=frame)
    obj.record_completed_run = Mock()
    timer = tmp_path / "korean_stage_timer.json"
    timer.touch()

    assert obj.finish_korean_run()
    assert not timer.exists()
    obj.record_completed_run.assert_called_once_with()


def test_locked_door_candidate_does_not_interrupt_camera_event_search(task):
    obj, _, _ = task
    door = ((598, 754), (667, 1104))
    obj._korean_last_door_candidate = door

    def locked_exit(**kwargs):
        obj._korean_door_locked = True
        return False

    obj.process_random_door = Mock(side_effect=locked_exit)

    before = time.monotonic()
    assert obj.follow_korean_door_candidate() == (False, False)
    obj.process_random_door.assert_called_once_with(initial_result=door)
    assert obj._korean_last_door_candidate is None
    assert obj._korean_event_door_retry_at >= before + 19


def test_locked_door_candidate_is_suppressed_during_objective_search(task):
    obj, _, _ = task
    door = ((598, 754), (667, 1104))
    obj._korean_last_door_candidate = door
    obj._korean_event_door_retry_at = time.monotonic() + 20
    obj.process_random_door = Mock()

    assert obj.follow_korean_door_candidate() == (False, False)
    obj.process_random_door.assert_not_called()


def test_reward_door_is_tried_before_pending_event_search(task):
    obj, _, _ = task
    obj.current_stage = "8/13|2|reward"
    obj._korean_last_door_candidate = ((880, 820), (1010, 1080))
    obj.process_random_door = Mock(side_effect=lambda **_kwargs: setattr(obj, "_korean_door_locked", True) or False)

    assert obj.follow_korean_door_candidate() == (False, False)
    obj.process_random_door.assert_called_once_with(initial_result=((880, 820), (1010, 1080)))
    assert obj._korean_last_door_candidate is None


def test_korean_player_model_door_candidate_is_rejected_but_distant_exit_is_kept(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1311))
    auto.screenshot_pos = (0, 0, 1024, 1311)
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(du, "korean_viewport", lambda _image: (0, 0.218, 1, 0.586))

    assert obj.korean_player_model_false_door(((520, 780), (714, 1026)))
    assert obj.korean_player_model_false_door(((434, 847), (504, 950)))
    assert not obj.korean_player_model_false_door(((520, 500), (640, 620)))
    assert not obj.korean_player_model_false_door(((120, 780), (300, 1026)))


def test_korean_player_model_door_filter_catches_mid_viewport_overlap(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680))
    auto.screenshot_pos = (0, 0, 1050, 1680)
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(du, "korean_viewport", lambda _image: (0, 445 / 1680, 1, 788 / 1680))

    # The saved 8/13 candidate is centered at 53% of the viewport and its
    # lower edge reaches the character's lower body; the previous 58% center
    # cutoff let this player-overlapping false door through.
    assert obj.korean_player_model_false_door(((521, 796), (619, 924)))


def test_detect_random_door_saves_first_sleeping_marker_frame_per_stage(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(du, "korean_sleeping_door_visual_marker", Mock(return_value=True))
    auto.screenshot = Image.new("RGB", (1024, 768))
    obj.current_stage = "2/13|第一位面|事件"
    obj.find_korean_viewport_element = Mock(return_value=None)
    obj.korean_navigation_diagnostic = Mock()

    assert obj.detect_random_door() is None
    assert obj.detect_random_door() is None

    calls = obj.korean_navigation_diagnostic.call_args_list
    assert [call.kwargs["save_image"] for call in calls] == [True, False]
    assert all(call.kwargs["sleeping_door_visual"] is True for call in calls)
    assert all(call.kwargs["candidate"] is None for call in calls)


def test_detect_random_door_rejects_center_lower_player_box(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(du, "korean_viewport", lambda _image: (0, 0.218, 1, 0.586))
    auto.screenshot = Image.new("RGB", (1024, 1311))
    auto.screenshot_pos = (0, 0, 1024, 1311)
    candidate = ((388, 752), (544, 980))
    obj.find_korean_viewport_element = Mock(return_value=candidate)

    assert obj.detect_random_door(threshold=0.01) is None


def test_detect_random_door_rejects_lower_left_counter_hud(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(du, "korean_viewport", lambda _image: (0, 0.218, 1, 0.586))
    auto.screenshot = Image.new("RGB", (1024, 1311))
    auto.screenshot_pos = (0, 0, 1024, 1311)
    # Captured reward-room false positives sit just outside the old 24% edge.
    candidate = ((170, 838), (249, 897))
    obj.find_korean_viewport_element = Mock(return_value=candidate)

    assert obj.detect_random_door(threshold=0.30) is None


@pytest.mark.parametrize("station", ["reward", "shop"])
def test_exit_skips_center_lower_player_box_without_a_red_boundary(task, monkeypatch, station):
    obj, _, _ = task
    services = inspect.unwrap(obj.process_random_door).__globals__
    monkeypatch.setattr(services["du"], "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(services["du"], "korean_boundary_ahead", Mock(return_value=False))
    monkeypatch.setattr(services["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    frame = Mock(stage=Mock(return_value=du.Stage(8, 13, 2, station)))
    frame.world_event_progress.return_value = (3, 3)
    obj.korean_frame = Mock(return_value=frame)
    obj.korean_player_model_false_door = Mock(return_value=True)
    obj.route_around_korean_boundary = Mock()
    candidate = ((398, 815), (548, 1034))

    assert not obj.process_random_door(initial_result=candidate)
    obj.korean_player_model_false_door.assert_called_once_with(candidate)
    obj.route_around_korean_boundary.assert_not_called()


def test_post_battle_exit_returns_false_when_door_approach_does_not_complete(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "battle")
    obj._korean_post_battle_progress = stage.progress
    obj.detect_korean_world_enemy = Mock(return_value=None)
    candidate = ((500, 800), (650, 1030))
    obj.detect_random_door = Mock(return_value=candidate)
    obj.process_random_door = Mock(return_value=False)

    assert not obj.follow_korean_post_battle_exit(stage)
    obj.process_random_door.assert_called_once_with(initial_result=candidate)
    assert obj._korean_post_battle_door_rejected_progress == stage.progress


def test_post_battle_rejected_door_yields_to_battle_search(task):
    obj, auto, _ = task
    stage = du.Stage(3, 13, 1, "battle")
    obj._korean_post_battle_progress = stage.progress
    obj._korean_post_battle_door_rejected_progress = stage.progress
    obj.detect_korean_world_enemy = Mock(return_value=None)
    obj.process_battle_stage = Mock()

    assert obj.follow_korean_post_battle_exit(stage)
    obj.process_battle_stage.assert_called_once_with(
        station_override="battle", expected_station="battle", expected_progress=stage.progress,
    )
    frame = Mock()
    frame.find.return_value = None
    assert not obj.open_korean_door(frame, stage)
    assert obj._korean_post_battle_door_rejected_progress is None
    auto.press_key.assert_not_called()


def test_visual_f_prompt_without_stage_transition_is_not_reported_as_door_entry(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    candidate = ((450, 800), (580, 1030))
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    calls = []

    def reject_visual_exit(_frame, current_stage, *, door_candidate=None):
        calls.append(door_candidate)
        if len(calls) == 2:
            obj._korean_visual_exit_rejected = current_stage.progress
        return False

    obj.open_korean_door = Mock(side_effect=reject_visual_exit)
    obj.interact_prompt = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda *_args, **_kwargs: False)
    inspect.unwrap(obj.process_random_door).__globals__["cfg"].game_language = "ko_KR"
    inspect.unwrap(obj.process_random_door).__globals__["cfg"].get_game_hotkey = lambda _name, default: default
    inspect.unwrap(obj.process_random_door).__globals__["cfg"].game_title_name = "test window"
    inspect.unwrap(obj.process_random_door).__globals__["cfg"].weekly_divergent_stable_mode = False
    inspect.unwrap(obj.process_random_door).__globals__["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)

    assert not obj.process_random_door(initial_result=candidate)
    assert calls == [candidate, candidate]
    assert not obj.stage_finish


def test_korean_battle_exit_prompt_remains_retryable_when_transition_is_delayed(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1311))
    auto.screenshot_pos = (0, 0, 1024, 1311)
    services = obj.open_korean_door.__func__.__globals__
    monkeypatch.setattr(services["du"], "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(services["time"], "sleep", lambda _seconds: None)
    services["cfg"].get_game_hotkey = lambda _name, default: default
    stage = du.Stage(5, 13, 2, "battle")
    candidate = ((430, 420), (590, 680))
    frame = Mock()
    frame.find.return_value = None
    frame.is_route_selection.return_value = False
    frame.world_event_progress.return_value = None
    frame.stage.return_value = stage
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(return_value=False)
    auto.press_key.return_value = True

    assert not obj.open_korean_door(frame, stage, door_candidate=candidate)
    assert not getattr(obj, "_korean_door_locked", False)
    assert getattr(obj, "_korean_visual_exit_rejected", None) != stage.progress
    assert obj.interact_prompt.call_args_list == [
        call("f", compact=True, threshold=0.75),
        call("f", compact=True, threshold=0.75),
        call("f", compact=True, threshold=0.75),
    ]
    assert auto.press_key.call_args_list == [
        call("f"), call("w", 1.5), call("f"), call("w", 1.5), call("f"),
    ]


def test_korean_battle_ocr_door_prompt_verifies_and_follows_through_when_delayed(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1311))
    auto.screenshot_pos = (0, 0, 1024, 1311)
    services = obj.open_korean_door.__func__.__globals__
    monkeypatch.setattr(services["du"], "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(services["time"], "sleep", lambda _seconds: None)
    services["cfg"].get_game_hotkey = lambda _name, default: default
    stage = du.Stage(7, 13, 2, "battle")
    frame = Mock()
    frame.find.side_effect = lambda group, *_args: (
        ("open", (1, 1)) if group == "world_door" else None
    )
    frame.has_sleeping_door.return_value = False
    frame.is_route_selection.return_value = False
    frame.stage.return_value = stage
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(return_value=False)
    auto.press_key.return_value = True

    assert not obj.open_korean_door(frame, stage)

    assert auto.press_key.call_args_list == [
        call("f"), call("w", 1.5), call("f"), call("w", 1.5), call("f"),
    ]
    assert obj.korean_frame.call_count >= 6
    assert not getattr(obj, "_korean_door_locked", False)


@pytest.mark.parametrize("station", ["battle", "elite", "boss"])
def test_weak_battle_door_prompt_does_not_use_an_interaction_attempt(task, station):
    from PIL import Image

    obj, auto, _ = task
    stage = du.Stage(4, 13, 1, station)
    frame = Mock()
    frame.find.return_value = None
    auto.screenshot = Image.new("RGB", (1024, 768))
    obj.korean_player_model_false_door = Mock(return_value=False)
    obj.interact_prompt = Mock(side_effect=lambda *_args, threshold, **_kwargs: 0.60 >= threshold)

    assert not obj.open_korean_door(frame, stage, door_candidate=((450, 360), (560, 620)))
    assert obj._korean_door_attempts == (None, 0)
    assert not getattr(obj, "_korean_door_locked", False)
    auto.press_key.assert_not_called()


@pytest.mark.parametrize("station", ["battle", "boss"])
def test_korean_battle_exit_uses_a_bounded_forward_step_toward_centered_door(task, monkeypatch, station):
    obj, auto, _ = task
    stage = du.Stage(4, 13, 1, station)
    door = ((462, 320), (562, 470))
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=door)
    obj.korean_player_model_false_door = Mock(return_value=False)
    auto.press_key.return_value = False
    services = inspect.unwrap(obj.process_random_door).__globals__
    monkeypatch.setattr(services["cfg"], "game_title_name", "test", raising=False)
    monkeypatch.setattr(services["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)

    assert not obj.process_random_door(initial_result=door)
    auto.press_key.assert_called_once_with("w", 0.8)
    obj.interact_prompt.assert_any_call("f", compact=True, threshold=0.75)


@pytest.mark.parametrize("visual_prompt", [False, True])
def test_korean_battle_exit_keeps_verified_stage_when_close_up_hud_is_unreadable(
        task, monkeypatch, visual_prompt):
    obj, auto, _ = task
    stage = du.Stage(5, 13, 2, "battle")
    door = ((407, 135), (617, 620))
    first_frame = Mock()
    first_frame.stage.return_value = stage
    first_frame.find.return_value = None
    close_frame = Mock()
    close_frame.stage.return_value = None
    close_frame.find.side_effect = lambda group, only: (
        ("open", None) if (group, only) == ("world_door", "open") else None
    )
    transitioned_frame = Mock()
    transitioned_frame.is_route_selection.return_value = True
    obj.korean_frame = Mock(side_effect=[first_frame, close_frame, transitioned_frame])
    obj.interact_prompt = Mock(side_effect=[False, visual_prompt])
    obj.detect_random_door = Mock(return_value=door)
    obj.korean_player_model_false_door = Mock(return_value=False)
    services = inspect.unwrap(obj.process_random_door).__globals__
    monkeypatch.setattr(services["cfg"], "game_title_name", "test", raising=False)
    monkeypatch.setattr(services["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)

    assert obj.process_random_door(initial_result=door)
    auto.press_key.assert_called_once_with("f")
    assert obj._korean_door_attempts == ((5, 13), 1)



def test_event_door_probe_does_not_press_f_without_a_live_prompt(task, monkeypatch):
    obj, auto, _ = task
    stage = du.Stage(2, 13, 1, "event")
    candidate = ((300, 300), (700, 600))
    frame = Mock()
    frame.stage.return_value = stage
    frame.has_sleeping_door.return_value = False
    frame.find.return_value = None
    obj.current_stage = "2/13|第一位面|event"
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=candidate)
    obj.interact_prompt = Mock(return_value=False)
    obj._korean_door_locked = True

    services = inspect.unwrap(obj.process_random_door).__globals__
    monkeypatch.setattr(services["du"], "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setattr(services["cfg"], "get_game_hotkey", lambda _name, default: default)
    monkeypatch.setattr(services["cfg"], "game_title_name", "test window", raising=False)
    monkeypatch.setattr(services["Screenshot"], "get_window_region", lambda _window: (0, 0, 1024, 768))
    monkeypatch.setattr(services["du"], "korean_boundary_ahead", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(services["time"], "sleep", lambda _seconds: None)

    assert not obj.process_random_door(initial_result=candidate)
    assert call("f") not in auto.press_key.call_args_list
    obj.interact_prompt.assert_called_with("f", compact=True, threshold=0.55)

def test_korean_stage_transition_recovers_distorted_7_of_13_header(task):
    obj, auto, _ = task
    obj.current_stage = "6/13|2|event"
    set_ocr(auto, row("7113제2차원--", x=22, y=17))
    header = du.KoreanFrame(auto, capture=False)
    assert header.stage_header_shows_progress((7, 13))
    assert not header.stage_header_shows_progress((8, 13))
    rows = [(None, ("2713제2차원-전투", 0.99))]
    assert du.korean_stage(rows, {})[0] == "missing"
    stage = du.korean_stage(rows, {}, expected_progress=(7, 13))[1][0][2]
    assert stage == du.Stage(7, 13, 2, "battle")
    transition = Mock()
    transition.stage.side_effect = [None, stage]
    transition.stage_header_shows_progress.side_effect = header.stage_header_shows_progress

    assert obj.read_korean_stage(transition) == stage
    transition.stage.assert_called_with(expected_progress=(7, 13))


def test_route_recovers_single_boss_card_with_a_small_label(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    heading = row("다음 행선지 선택", x=54, y=52, width=145)
    instruction = row("스테이션 카드 1장을 선택하세요", x=375, y=189, width=274)
    boss = row("보스", x=542, y=490, width=30, confidence=0.68)
    set_ocr(auto, heading, boss)
    assert du.KoreanFrame(auto, capture=False).route_choices() == []
    set_ocr(auto, heading, instruction, boss)
    assert [station for station, _ in du.KoreanFrame(auto, capture=False).route_choices()] == ["boss"]


def test_battle_door_probe_yields_when_a_live_enemy_is_visible(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "5/13|第二位面|battle"
    frame = Mock()
    frame.has_sleeping_door.return_value = False
    frame.stage.return_value = du.Stage(5, 13, 2, "battle")
    frame.world_enemy.return_value = ("Lv79명부무관", 0.50)
    obj.korean_frame = Mock(return_value=frame)
    obj.close_korean_workbench_panel = Mock(return_value=False)
    obj.close_korean_character_reset_panel = Mock(return_value=False)
    services = inspect.unwrap(obj.process_random_door).__globals__
    monkeypatch.setattr(services["cfg"], "game_language", lambda _cfg: "ko_KR", raising=False)
    monkeypatch.setattr(services["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)

    assert not obj.process_random_door(initial_result=((700, 500), (900, 900)))
    assert obj._korean_enemy_seen_during_door_approach
    auto.press_key.assert_not_called()


def test_event_navigation_follows_a_door_candidate_even_with_a_red_boundary(task, monkeypatch):
    obj, auto, _ = task
    door = ((500, 900), (700, 1200))
    obj._korean_last_door_candidate = door
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    obj.route_around_korean_boundary = Mock(return_value=True)
    obj.process_random_door = Mock(return_value=False)

    assert obj.follow_korean_door_candidate() == (True, False)
    obj.route_around_korean_boundary.assert_not_called()
    obj.process_random_door.assert_called_once_with(initial_result=door)


def test_random_door_without_a_candidate_routes_around_red_boundary(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(11, 13, 3, "forge")
    frame.world_event_prompt.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.route_around_korean_boundary = Mock(return_value=True)
    obj.detect_random_door = Mock()
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert not obj.process_random_door()
    obj.route_around_korean_boundary.assert_called_once_with()
    obj.detect_random_door.assert_not_called()
    auto.press_key.assert_not_called()


def test_boss_door_search_does_not_detour_around_persistent_red_scene_line(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080), "black")
    obj.current_stage = "4/13|첫 번째 차원|보스"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    frame.find.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.route_around_korean_boundary = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert not obj.process_random_door()
    obj.route_around_korean_boundary.assert_not_called()
    obj.detect_random_door.assert_called_once()


def test_shop_door_search_does_not_detour_around_persistent_red_scene_line(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "10/13|第三位面|商店"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(10, 13, 3, "shop")
    frame.find.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.route_around_korean_boundary = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert not obj.process_random_door()

    obj.route_around_korean_boundary.assert_not_called()
    obj.detect_random_door.assert_called_once()
    auto.press_key.assert_not_called()


def test_forge_exit_ignores_event_prompt_and_still_uses_the_door_candidate(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    frame = Mock()
    frame.stage.return_value = du.Stage(11, 13, 3, "forge")
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.nearby_korean_event = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)

    assert not obj.process_random_door(initial_result=((500, 900), (700, 1200)))
    obj.nearby_korean_event.assert_not_called()
    obj.open_korean_door.assert_called_once_with(
        frame, du.Stage(11, 13, 3, "forge"), door_candidate=((500, 900), (700, 1200)),
    )


def test_forge_event_interaction_prompt_is_rejected_as_a_door(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(11, 13, 3, "forge")
    frame.world_event_prompt.return_value = "key"
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock()

    assert not obj.process_random_door(initial_result=((500, 900), (700, 1200)))
    obj.open_korean_door.assert_not_called()
    auto.press_key.assert_not_called()


def test_forge_exit_candidate_routes_around_visible_red_boundary(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(11, 13, 3, "forge")
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=False)
    obj.route_around_korean_boundary = Mock(return_value=True)
    obj.detect_random_door = Mock()
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert not obj.process_random_door(initial_result=((600, 750), (900, 1300)))
    obj.route_around_korean_boundary.assert_called_once_with()
    obj.detect_random_door.assert_not_called()
    auto.press_key.assert_not_called()


@pytest.mark.parametrize("interact_icon", [False, True])
def test_boss_exit_candidate_stays_on_route_with_red_boundary(task, monkeypatch, interact_icon):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 1312))
    obj._korean_boundary_preferred_side = "d"
    obj._korean_boundary_detours = 1
    obj.current_stage = "13/13|第三位面|首领"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(13, 13, 3, "boss")
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=interact_icon)
    obj.route_around_korean_boundary = Mock(return_value=True)
    obj.open_korean_door = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    if interact_icon:
        assert obj.process_random_door(initial_result=((200, 750), (300, 1300)))
        assert obj._korean_boundary_preferred_side == "a"
        assert obj._korean_boundary_detours == 0
        obj.route_around_korean_boundary.assert_not_called()
        obj.open_korean_door.assert_called_once()
        auto.press_key.assert_not_called()
    else:
        assert not obj.process_random_door(initial_result=((200, 750), (300, 1300)))
        obj.route_around_korean_boundary.assert_called_once()
        obj.open_korean_door.assert_not_called()
        auto.press_key.assert_not_called()
    obj.interact_prompt.assert_called_once()


def test_boss_exit_prompt_sends_interact_and_forward_without_large_door_box(task, monkeypatch):
    import tasks.weekly.divergent_universe as task_module

    obj, auto, _ = task
    obj.current_stage = "13/13|第三位面|首领"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.stage.return_value = stage
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.find.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)
    monkeypatch.setattr(task_module.time, "sleep", lambda *_: None)

    assert not obj.process_random_door(initial_result=((440, 1080), (513, 1183)))
    assert auto.press_key.call_args_list == [call("f")] + [call("w", 1.5), call("f")] * 4


def test_boss_exit_prompt_walks_through_when_boundary_effect_remains(task, monkeypatch):
    import tasks.weekly.divergent_universe as task_module

    obj, auto, _ = task
    obj.current_stage = "13/13|第三位面|首领"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(13, 13, 3, "boss")
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.find.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.interact_prompt = Mock(return_value=True)
    obj.route_around_korean_boundary = Mock()
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(False, True)))
    monkeypatch.setattr(task_module.time, "sleep", lambda *_: None)

    assert not obj.process_random_door(initial_result=((440, 1080), (513, 1183)))
    obj.route_around_korean_boundary.assert_not_called()
    assert auto.press_key.call_args_list == [call("f")] + [call("w", 1.5), call("f")] * 4


def test_boss_exit_alignment_keeps_tracking_when_door_box_disappears(task, monkeypatch):
    import tasks.weekly.divergent_universe as task_module

    obj, auto, _ = task
    obj.current_stage = "13/13|第三位面|首领"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(13, 13, 3, "boss")
    frame.is_report.return_value = False
    frame.is_route_selection.return_value = False
    frame.find.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.detect_random_door = Mock(side_effect=(
        ((560, 900), (680, 1200)),
        ((450, 900), (550, 1200)),
        None,
        ((575, 850), (645, 1170)),
        None,
        None,
    ))
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(return_value=False)
    auto.input_handler.turn_camera = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)
    monkeypatch.setattr(task_module.time, "sleep", lambda *_: None)

    assert not obj.process_random_door(initial_result=((390, 900), (510, 1200)))
    assert auto.input_handler.turn_camera.call_count == 3
    obj.interact_prompt.assert_any_call("f", compact=True, threshold=0.45)
    assert auto.press_key.call_args_list == [
        call("f"), call("w", 1.5), call("f"),
        *([call("w", 1.5), call("f")] * 3),
    ]


def test_saved_final_boss_stage_recovers_from_truncated_korean_header(task):
    obj, _, _ = task
    frame = Mock()
    frame.truncated_boss_progress.return_value = (13, 13)

    assert obj.restore_saved_final_boss_stage(frame) == du.Stage(13, 13, 3, "boss")
    frame.truncated_boss_progress.assert_called_once_with()

    frame.truncated_boss_progress.return_value = None
    frame.rows = [(((20, 10), (180, 32)), ("1313제3차원보스", 0.20))]
    assert obj.restore_saved_final_boss_stage(frame) == du.Stage(13, 13, 3, "boss")


def test_saved_boss_stage_recovers_from_partial_progress_and_plane_header(task, tmp_path, monkeypatch):
    obj, _, _ = task
    globals_ = obj.load_korean_stage_timer.__globals__
    timer_file = tmp_path / "stage.json"
    timer_file.write_text(json.dumps({"stage": "4/13|1|boss", "started_at": 1234.5}), encoding="utf-8")
    monkeypatch.setitem(globals_, "KOREAN_STAGE_TIMER_FILE", timer_file)
    frame = Mock()
    frame.truncated_boss_progress.return_value = None
    for header in ("[4/13제1차", "[413제1차", "[4[13제1차", "[4413제1차", "[4/13제", "[14/13제1차원-보스"):
        frame.rows = [(((20, 10), (180, 32)), (header, 0.45))]
        assert obj.restore_saved_boss_stage(frame) == du.Stage(4, 13, 1, "boss")

    frame.rows = [(((20, 10), (180, 32)), ("[5/13제1차", 0.45))]
    assert obj.restore_saved_boss_stage(frame) is None


def test_final_boss_hud_without_enemy_marker_is_not_treated_as_combat(task):
    obj, _, _ = task
    frame = Mock()
    frame.stage.return_value = du.Stage(13, 13, 3, "boss")
    frame.world_enemy.return_value = None
    frame.rows = []

    assert obj.is_cleared_final_boss_screen(frame)

    frame.world_enemy.return_value = ("enemy", 0.55)
    assert not obj.is_cleared_final_boss_screen(frame)

    frame.world_enemy.return_value = ("roster", 0.18)
    assert obj.is_cleared_final_boss_screen(frame)


def test_truncated_final_boss_progress_overrides_misread_stage(task):
    obj, _, _ = task
    frame = Mock()
    frame.truncated_boss_progress.return_value = (13, 13)
    frame.stage.return_value = du.Stage(12, 13, 3, "battle")
    frame.world_enemy.return_value = None
    frame.rows = []

    assert obj.is_cleared_final_boss_screen(frame)


def test_forge_door_prompt_takes_priority_over_red_boundary(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.stage.return_value = stage
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.nearby_korean_event = Mock()
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(side_effect=(False, True))
    obj.route_around_korean_boundary = Mock()
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert obj.process_random_door(initial_result=((400, 750), (650, 1300)))
    assert auto.press_key.call_args_list == [call("f"), call("w", 3.0)]
    obj.route_around_korean_boundary.assert_not_called()


def test_forge_door_uses_tighter_centering_tolerance(task, monkeypatch):
    from types import SimpleNamespace

    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=77)
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.stage.return_value = stage
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.nearby_korean_event = Mock(return_value=None)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    door = ((420, 400), (536, 700))  # Center 478, 34 px left of screen center.
    obj.detect_random_door = Mock(side_effect=[door, None, None])

    assert not obj.process_random_door(initial_result=door)
    auto.press_key.assert_called_once_with("a", wait_time=0.15)


def test_nearby_forge_exit_tries_forward_passage_and_checks_stage(task):
    from types import SimpleNamespace

    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=77)
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.stage.return_value = None
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.nearby_korean_event = Mock(return_value=None)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=((450, 200), (600, 440)))
    obj.has_stage_changed = Mock(side_effect=(False, True))

    assert obj.process_random_door(initial_result=((450, 200), (600, 440)))
    auto.press_key.assert_any_call("w", 0.75)
    keys = [call.args for call in auto.press_key.call_args_list]
    assert keys.index(("f",)) < keys.index(("w", 0.75))


def test_forge_exit_uses_lower_confidence_interaction_prompt_and_confirms_progress(task):
    from types import SimpleNamespace

    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=77)
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.stage.return_value = stage
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.nearby_korean_event = Mock(return_value=None)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=True)
    obj.has_stage_changed = Mock(side_effect=(False, True))

    assert obj.process_random_door(initial_result=((360, 785), (518, 1277)))
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    assert auto.press_key.call_args_list == [call("f"), call("w", 3.0)]
    assert obj.has_stage_changed.call_count == 2


def test_nearby_boss_exit_moves_forward_after_interact(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "13/13|第三位面|首领"
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].game_language = "ko_KR"
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["cfg"].weekly_divergent_stable_mode = False
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(13, 13, 3, "boss")
    frame.is_report.return_value = True
    frame.find.return_value = None
    frame.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=((390, 400), (634, 990)))
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))

    assert obj.process_random_door(initial_result=((390, 400), (634, 990)))
    assert auto.press_key.call_args_list == [call("f"), call("w", 2.0)]


def test_event_boundary_detour_moves_sideways_until_clear_then_advances(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(True, True, False, False, False, False)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary()
    assert auto.press_key.call_args_list == [
        call("s", 0.65), call("a", 0.45), call("a", 0.45), call("w", 2.5),
    ]
    assert obj._korean_boundary_detours == 0
    assert obj._korean_boundary_preferred_side == "a"


def test_boundary_detour_does_not_count_backing_away_as_crossing(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(True, False, False, False, False, False)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary(preferred_side="a")
    assert auto.press_key.call_args_list == [
        call("s", 0.65), call("a", 0.45), call("a", 0.45), call("w", 2.5),
    ]


def test_event_boundary_detour_keeps_searching_past_initial_sweep(task, monkeypatch):
    obj, auto, _ = task
    boundary = Mock(side_effect=[True, *([True] * 11), False, False, False, False])
    monkeypatch.setattr(du, "korean_boundary_ahead", boundary)
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary()
    side_steps = [entry for entry in auto.press_key.call_args_list if entry.args[0] == "a"]
    assert len(side_steps) == 12
    assert auto.press_key.call_args_list[-1] == call("w", 2.5)


def test_boundary_detour_abandons_side_blocked_by_wall(task, monkeypatch):
    import numpy as np

    obj, auto, _ = task
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=np.zeros((4, 4), dtype=np.int16)))
    auto.press_key.return_value = True

    assert not obj.route_around_korean_boundary(preferred_side="a")
    assert [entry.args[0] for entry in auto.press_key.call_args_list] == ["s", "a", "a"]


def test_boundary_detour_does_not_treat_hidden_laser_as_forward_progress(task, monkeypatch):
    import numpy as np

    obj, auto, _ = task
    monkeypatch.setattr(
        du, "korean_boundary_ahead",
        Mock(side_effect=[True, True, *([False] * 6)]),
    )
    view_values = [0, 10, 10, 20, 20, 20, 20, 30, 30, 40, 40, 50]
    views = iter(np.full((4, 4), value, dtype=np.int16) for value in view_values)
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(side_effect=lambda _image: next(views)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary(preferred_side="a")
    assert [entry.args[0] for entry in auto.press_key.call_args_list].count("w") == 2


def test_final_boss_boundary_detour_uses_exit_side_and_is_bounded(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "13/13|第三位面|首领"
    obj._korean_boundary_preferred_side = "d"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    auto.press_key.return_value = True

    assert not obj.route_around_korean_boundary()
    assert [entry.args[0] for entry in auto.press_key.call_args_list] == ["s", *(["d"] * 16)]


def test_event_boundary_detour_uses_the_side_of_the_visible_arrow(task, monkeypatch):
    obj, auto, _ = task
    obj._korean_boundary_preferred_side = "a"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(True, True, False, False, False, False)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary()
    assert auto.press_key.call_args_list == [
        call("s", 0.65), call("a", 0.45), call("a", 0.45), call("w", 2.5),
    ]


def test_resurrection_target_selects_its_side_of_laser_boundary(task, monkeypatch):
    obj, auto, _ = task
    obj._korean_boundary_preferred_side = "d"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(True, True, False, False, False, False)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary(preferred_side="a")
    assert auto.press_key.call_args_list == [
        call("s", 0.65), call("a", 0.45), call("a", 0.45), call("w", 2.5),
    ]
    assert obj._korean_boundary_preferred_side == "a"


def test_boundary_route_can_switch_sides_when_first_side_is_blocked(task, monkeypatch):
    obj, auto, _ = task
    boundary = Mock(side_effect=[*([True] * 18), True, True, False, False, False, False])
    monkeypatch.setattr(du, "korean_boundary_ahead", boundary)
    auto.press_key.return_value = True

    assert not obj.route_around_korean_boundary(preferred_side="a")
    assert obj.route_around_korean_boundary(preferred_side="d")
    assert [entry.args[0] for entry in auto.press_key.call_args_list] == [
        "s", *(["a"] * 16), "s", "d", "d", "w",
    ]
    assert obj._korean_boundary_preferred_side == "d"


def test_boundary_retry_does_not_invert_recovery_selected_side(task, monkeypatch):
    obj, auto, _ = task
    obj._korean_boundary_detours = 1
    obj._korean_boundary_preferred_side = "a"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    auto.press_key.return_value = True

    assert not obj.route_around_korean_boundary()
    assert [entry.args[0] for entry in auto.press_key.call_args_list] == ["s", *(["a"] * 16)]


def test_boss_boundary_navigation_checks_both_sides_before_forward_probe(task):
    obj, _, _ = task
    obj._korean_boundary_preferred_side = "a"
    obj.route_around_korean_boundary = Mock(side_effect=(False, True))

    assert obj.route_around_korean_boundary_both_sides()
    assert obj.route_around_korean_boundary.call_args_list == [
        call(preferred_side="a"), call(preferred_side="d"),
    ]


def test_event_boundary_detour_ignores_a_one_frame_clear_gap(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(side_effect=(True, True, False, True, False, False, False, False)))
    auto.press_key.return_value = True

    assert obj.route_around_korean_boundary()
    assert auto.press_key.call_args_list == [
        call("s", 0.65), call("a", 0.45), call("a", 0.45), call("a", 0.45), call("a", 0.45), call("w", 2.5),
    ]


def test_korean_event_camera_alignment_uses_wide_bounded_steps(task):
    obj, _, _ = task

    assert obj.korean_camera_alignment_delta(-400) == -100
    assert obj.korean_camera_alignment_delta(-40) == -16
    assert obj.korean_camera_alignment_delta(40) == 16
    assert obj.korean_camera_alignment_delta(400) == 100


def test_red_laser_warning_arrow_is_not_an_event_target(task, monkeypatch):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1024, 768), (12, 18, 28))
    draw = ImageDraw.Draw(screenshot)
    draw.polygon(((438, 224), (468, 224), (453, 195)), fill=(245, 20, 18))
    draw.line((400, 286, 650, 286), fill=(245, 20, 18), width=8)
    auto.screenshot = screenshot
    auto.screenshot_pos = (0, 0, 1024, 768)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "5/13|第二位面|事件"
    obj.detect_events.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.unknown_event_boxes.return_value = []
    obj.korean_frame = Mock(return_value=frame)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    assert obj.detect_events() == []
    assert not obj._korean_question_marker_navigation
    auto.press_key.assert_not_called()


def test_marker_approach_detours_before_forward_when_laser_is_ahead(task, monkeypatch):
    obj, auto, _ = task
    obj.route_around_korean_boundary = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))

    obj.approach_korean_event_target(visual_marker=True)

    obj.route_around_korean_boundary.assert_called_once_with()
    auto.press_key.assert_not_called()


def test_missing_event_progress_ocr_does_not_assume_door_is_locked(task):
    obj, _, _ = task
    obj.current_stage = "10/13|제3차원|사건"
    frame = Mock()
    frame.world_event_progress.side_effect = [None, (5, 5)]
    frame.find.return_value = None
    stage = du.Stage(10, 13, 3, "event")
    obj._korean_door_locked = False

    assert not obj.open_korean_door(frame, stage)
    assert not getattr(obj, "_korean_door_locked", False)

    assert not obj.open_korean_door(frame, stage)
    assert not obj._korean_door_locked


def test_korean_mask_level_popup_supports_the_higher_close_label(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    close = row("빈곳을클릭해닫기", x=438, y=561, width=106)
    level = row("가면레벨업완료", x=692, y=443, width=91)

    set_ocr(auto, close)
    assert not obj.check_click_close()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, level, close)
    assert obj.check_click_close()
    auto.click_element_with_pos.assert_called_once_with((close["box"][0], close["box"][2]))


def test_korean_beacon_intro_close_label_matches_observed_ocr(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    close = row("빈곳올클릭해닫기", x=438, y=650, width=106)
    set_ocr(auto, close)

    assert obj.check_click_close()
    auto.click_element_with_pos.assert_called_once_with((close["box"][0], close["box"][2]))


def test_korean_shop_upgrade_confirms_the_selected_shop_card(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (968, 731))
    title = row("스테이션카드선택", x=18, y=63, width=107)
    shop = row("상점", x=721, y=133, width=31)
    confirm = row("확인", x=821, y=674, width=30)
    upgrade = row("상점구역1개를지정해레벨+2", x=31, y=106, width=169)

    set_ocr(auto, title, shop, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, title, shop, confirm, upgrade)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_korean_route_uses_recognized_positions_with_the_title_cropped_upward(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (988, 729))
    title = row("다음행선지선택", x=46, y=17, width=96)
    directions = row("현재경로보기", x=784, y=10, width=74)
    help_text = row("구역설명", x=690, y=9, width=54)
    battle = row("전투", x=401, y=464, width=38)
    shop = row("상점", x=549, y=453, width=35)
    forge = row("주조", x=688, y=453, width=35)
    reroll = row("다시뽑기2", x=357, y=644, width=70)
    confirm = row("확인", x=590, y=648, width=25)

    set_ocr(auto, battle, shop, forge, confirm)
    assert not obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    for header in ((title,), (directions, help_text, reroll)):
        obj._korean_route_pending = None
        set_ocr(auto, *header, battle, shop, forge, confirm)
        frame = du.KoreanFrame(auto)
        assert [name for name, _ in frame.route_choices()] == ["battle", "shop", "forge"]
        assert obj.check_title(frame)
        assert [call.args[0] for call in auto.click_element_with_pos.call_args_list] == [
            (battle["box"][0], battle["box"][2]), (confirm["box"][0], confirm["box"][2]),
        ]
        assert auto.click_element_with_pos.call_args_list[0].kwargs == {"offset": (-46, -87)}
        auto.click_element_with_pos.reset_mock()


def test_korean_route_waits_for_enabled_button_without_selecting_again(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    image = Image.new("RGB", (988, 729))
    auto.screenshot = image
    title = row("다음행선지선택", x=46, y=17, width=96)
    battle = row("전투", x=401, y=464, width=38)
    set_ocr(auto, title, battle)

    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with(
        (battle["box"][0], battle["box"][2]), offset=(-46, -87))
    auto.click_element_with_pos.reset_mock()

    ImageDraw.Draw(image).rounded_rectangle((498, 640, 713, 671), radius=15, fill=(219, 236, 92))
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with(((498, 640), (714, 672)))


def test_korean_route_retries_confirmation_after_slow_ocr(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (988, 729))
    obj._korean_selection = "next_station", time.monotonic() - 46
    obj._korean_route_pending = "battle", 1
    title = row("다음행선지선택", x=46, y=17, width=96)
    directions = row("현재경로보기", x=784, y=10, width=74)
    help_text = row("구역설명", x=690, y=9, width=54)
    battle = row("전투", x=401, y=464, width=38)
    reroll = row("다시뽑기2", x=357, y=644, width=70)
    confirm = row("확인", x=590, y=648, width=25)
    set_ocr(auto, title, directions, help_text, battle, reroll, confirm)

    assert obj.check_title()
    auto.press_key.assert_called_once_with("enter")
    auto.click_element_with_pos.assert_not_called()


def test_korean_route_uses_keyboard_confirm_after_mouse_retry(task, monkeypatch):
    obj, auto, _ = task
    obj._korean_route_pending = "battle", 1
    frame = Mock()
    frame.route_confirmation.return_value = ("문구", ((600, 645), (625, 660)))
    auto.press_key.return_value = True

    obj.confirm_korean_route(frame)

    auto.press_key.assert_called_once_with("enter")
    auto.click_element_with_pos.assert_not_called()
    assert obj._korean_route_pending == ("battle", 2)


def test_korean_route_confirmation_saves_before_and_after_frames(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    before = Image.new("RGB", (988, 729), "black")
    after = Image.new("RGB", (988, 729), "white")
    auto.screenshot = before
    auto.take_screenshot.side_effect = lambda: setattr(auto, "screenshot", after)
    obj._korean_route_pending = "boss", 0
    frame = Mock(image=before)
    frame.route_confirmation.return_value = ("문구", ((600, 645), (625, 660)))
    events = []
    obj.korean_navigation_diagnostic = Mock(
        side_effect=lambda event, **details: events.append((event, details)) or "route-input-frame",
    )
    monkeypatch.setattr(obj.confirm_korean_route.__globals__["time"], "sleep", lambda _seconds: None)

    obj.confirm_korean_route(frame)

    assert [event for event, _ in events] == [
        "route_confirmation_input", "route_confirmation_result", "route_confirmation_observation",
    ]
    assert events[0][1]["image"] is before
    assert events[0][1]["save_image"] is True
    assert events[1][1]["frame_id"] == "route-input-frame"
    assert events[1][1]["dispatched"] is True
    assert events[2][1]["image"] is after
    assert events[2][1]["input_frame_id"] == "route-input-frame"
    assert events[2][1]["save_image"] is True


def test_korean_route_reselects_card_after_rejected_confirmation(task):
    obj, auto, _ = task
    obj._korean_route_pending = "battle", 2
    frame = Mock()
    frame.route_confirmation.return_value = ("문구", ((600, 645), (625, 660)))

    obj.confirm_korean_route(frame)

    assert obj._korean_route_pending is None
    auto.press_key.assert_not_called()
    auto.click_element_with_pos.assert_not_called()


def test_korean_forge_approach_skips_events_and_tracks_the_door(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    obj.detect_events = Mock(return_value=[])
    obj.nearby_korean_event = Mock(return_value=None)
    door = ((480, 900), (640, 1200))
    obj.detect_random_door = Mock(side_effect=[None, door])
    obj.process_random_door = Mock(return_value=False)

    assert obj.approach_korean_forge("f") == ([], None)
    obj.process_random_door.assert_called_once_with(initial_result=door)
    obj.detect_events.assert_not_called()
    obj.nearby_korean_event.assert_not_called()
    assert auto.press_key.call_args_list == [call("w", 0.35)]


def test_forge_fallback_checks_the_opposite_view_for_the_question_marker(task):
    from types import SimpleNamespace

    obj, auto, _ = task
    obj.approach_korean_forge.__func__.__globals__["cfg"].game_title_name = "test"
    Screenshot = obj.scan_korean_forge_target_side.__func__.__globals__["Screenshot"]
    Screenshot.get_window.return_value = SimpleNamespace(_hWnd=77)
    auto.input_handler.turn_camera.return_value = True
    frame = Mock()
    frame.unknown_forge_marker.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    nearby = Mock()
    obj.nearby_korean_event = Mock(return_value=nearby)

    assert obj.scan_korean_forge_target_side("f") == ([], nearby)
    auto.input_handler.turn_camera.assert_called_once_with(77, 640)
    auto.press_key.assert_not_called()

def test_korean_forge_approach_ignores_event_prompts_and_never_presses_f(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    obj.approach_korean_forge.__func__.__globals__["cfg"].game_title_name = "test"
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    obj.detect_events = Mock(return_value=[])
    obj.nearby_korean_event = Mock(return_value=None)
    obj.process_random_door = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.interact_prompt = Mock(return_value=True)
    frame = Mock()
    frame.find.return_value = None
    frame.is_event.return_value = False
    frame.world_event_prompt.return_value = None
    frame.in_area.return_value = [(None, ("조사", 0.99))]
    frame.rows = []
    obj.korean_frame = Mock(return_value=frame)
    obj.has_stage_changed = Mock(return_value=False)

    assert obj.approach_korean_forge("f") == ([], None)
    assert auto.press_key.call_args_list == [call("w", 0.35)] * 3
    obj.detect_events.assert_not_called()
    obj.nearby_korean_event.assert_not_called()
    obj.interact_prompt.assert_not_called()


def test_equation_activation_progress_reads_equation_counts():
    frame = du.KoreanFrame.__new__(du.KoreanFrame)
    frame.in_area = Mock(return_value=[(((100, 250), (125, 265)), ("4/5", 0.8))])

    assert frame.equation_activation_progress() == (4, 5)
    assert frame.world_event_progress() == (4, 5)
    frame.in_area.return_value = [(((100, 250), (125, 265)), ("0/3", 0.8))]
    assert frame.equation_activation_progress() == (0, 3)
    frame.in_area.return_value = [(((100, 250), (125, 265)), ("5/5", 0.8))]
    assert frame.equation_activation_progress() == (5, 5)
    frame.in_area.return_value = []
    assert frame.equation_activation_progress() is None


def test_world_event_progress_crop_contains_visible_hud_counter():
    left, top, width, height = du.KOREAN_WORLD_EVENT_PROGRESS
    hud_y = 267 / 768
    assert left <= 75 / 1024 <= left + width
    assert top <= hud_y <= top + height
    assert not top <= 177 / 768 <= top + height


def test_reward_room_progress_ignores_sidebar_page_counter_only_in_reward_rooms():
    frame = du.KoreanFrame.__new__(du.KoreanFrame)
    frame.viewport = (0, 0, 1, 1)
    frame.resolution = (1024, 768)
    page_counter = (((72, 262), (90, 262), (90, 275), (72, 275)), ("1/3", 0.9))
    objective_counter = (((112, 262), (130, 262), (130, 275), (112, 275)), ("1/3", 0.9))
    frame.in_area = Mock(return_value=[page_counter])

    assert frame.world_event_progress() == (1, 3)
    assert frame.world_event_progress(reward_room=True) is None

    frame.in_area.return_value = [page_counter, objective_counter]
    assert frame.world_event_progress(reward_room=True) == (1, 3)


def test_unknown_event_marker_is_shared_by_event_and_forge_stages():
    frame = du.KoreanFrame.__new__(du.KoreanFrame)
    box = ((480, 40), (510, 55))
    frame.rows = [(box, ("???", 0.62))]

    assert frame.unknown_event_marker()
    assert frame.unknown_forge_marker()
    assert frame.unknown_event_boxes() == [box]


def test_korean_event_detection_uses_ocr_question_label_as_target(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680), "black")
    auto.screenshot_pos = (0, 0, 1050, 1680)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "10/13|第三位面|事件"
    box = ((515, 570), (550, 570), (550, 590), (515, 590))
    frame = Mock()
    frame.unknown_event_boxes.return_value = [box]
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_events() == [(box[0], box[2])]
    auto.calculate_text_position.assert_called_once_with(box, relative=False)
    obj.korean_frame.assert_called_once_with(
        capture=False,
        areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL,
               du.KOREAN_UNKNOWN_EVENT_MARKER),
    )


def test_korean_event_detection_skips_ignored_ocr_question_marker(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    auto.screenshot = Image.new("RGB", (1050, 788), "black")
    auto.screenshot_pos = (0, 0, 1050, 788)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "10/13|第三位面|事件"
    obj._korean_ignored_question_marker_stage = obj.current_stage
    obj.find_korean_viewport_element = Mock(return_value=[])
    frame = Mock()
    frame.unknown_event_boxes.return_value = [((480, 40), (510, 40), (510, 55), (480, 55))]
    frame.has_sleeping_door.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    monkeypatch.setattr(du, "korean_question_marker", Mock(return_value=None))

    assert obj.detect_events() == []
    assert any(call.args[0].get("target_class") == "event"
               for call in obj.find_korean_viewport_element.call_args_list)
    assert not obj._korean_question_marker_navigation


def test_nearby_event_accepts_f_prompt_with_ocr_question_label(task):
    obj, auto, _ = task
    obj.current_stage = "10/13|第三位面|事件"
    inspect.unwrap(obj.nearby_korean_event).__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.unknown_event_marker.return_value = True
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f") is frame
    assert obj._korean_question_marker_active
    obj.korean_frame.assert_called_once_with(areas=(
        du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL,
        du.KOREAN_UNKNOWN_EVENT_MARKER,
    ))


def test_saved_513_exit_requires_a_visible_candidate_and_not_sleeping_marker(task):
    obj, _, _ = task
    stage = du.Stage(5, 13, 2, "event")
    frame = Mock()
    frame.has_sleeping_door.return_value = True
    assert not obj.should_prioritize_saved_513_exit(stage, frame, ((10, 10), (20, 20)))
    frame.has_sleeping_door.return_value = False
    assert not obj.should_prioritize_saved_513_exit(stage, frame, None)
    assert obj.should_prioritize_saved_513_exit(stage, frame, ((10, 10), (20, 20)))
    # Unknown OCR must not be treated as an open exit; the caller otherwise
    # skips the event search after the fresh door check detects a sleeping door.
    frame.has_sleeping_door.return_value = None
    assert not obj.should_prioritize_saved_513_exit(stage, frame, ((10, 10), (20, 20)))

def test_nearby_event_accepts_dim_f_prompt_only_for_a_close_known_question_marker(task, monkeypatch):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1920, 1080))
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_question_marker_navigation = True
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    monkeypatch.setattr(du, "korean_question_marker", lambda *_: ((500, 250), (900, 650)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    assert obj._korean_weak_target_prompt


def test_nearby_event_keeps_high_threshold_for_a_distant_question_marker(task, monkeypatch):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1920, 1080))
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_question_marker_navigation = True
    obj.interact_prompt = Mock(return_value=None)
    monkeypatch.setattr(du, "korean_question_marker", lambda *_: ((500, 250), (560, 330)))

    assert obj.nearby_korean_event("f", known_event_target=True) is None
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.75)


def test_forge_unknown_event_crop_contains_the_top_center_question_marker():
    left, top, width, height = du.KOREAN_UNKNOWN_EVENT_MARKER
    assert left <= 482 / 1024 <= left + width
    assert top <= 45 / 768 <= top + height


def test_forge_question_marker_without_interaction_prompt_does_not_press_f(task):
    obj, auto, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    obj.interact_prompt = Mock(return_value=None)

    assert obj.nearby_korean_event("f") is None
    auto.press_key.assert_not_called()


def test_forge_question_marker_and_low_score_f_prompt_are_confirmed_together(task):
    obj, auto, _ = task
    obj.open_korean_world_event.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.current_stage = "11/13|第三位面|铸造"
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.unknown_forge_marker.return_value = True
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f") is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    obj.korean_frame.assert_called_once_with(areas=(
        du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL, du.KOREAN_UNKNOWN_EVENT_MARKER,
    ))

    obj._korean_world_event = (0, 0.0)
    assert obj.open_korean_world_event(frame, du.Stage(11, 13, 3, "forge"))
    auto.press_key.assert_called_once_with("f")

def test_korean_event_detection_recovers_a_side_on_card_beside_the_door(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    auto.screenshot_scale_factor = 1
    oversized = ((80, 40), (920, 640))
    wrong_place = ((180, 236), (247, 380))
    card = ((565, 236), (632, 380))
    door = ((802, 251), (889, 378))
    auto.find_element.side_effect = [[oversized], door, [wrong_place, card]]

    assert obj.detect_events() == [card]
    assert obj._korean_last_door_candidate is None
    assert obj._korean_event_card_area_ratio > 0
    auto.take_screenshot.assert_called_once()
    assert [call.args[2] for call in auto.find_element.call_args_list] == [0.2, 0.30, 0.12]


def test_korean_event_detection_rejects_a_card_sliver_clipped_at_viewport_edge(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1054, 1680), "black")
    auto.screenshot_pos = (0, 0, 1054, 1680)
    auto.screenshot_scale_factor = 1
    obj.current_stage = "4/13|제1차원|보스"
    edge_sliver = ((1042, 839), (1054, 926))
    obj.find_korean_viewport_element = Mock(side_effect=[
        [edge_sliver], None, [edge_sliver],
    ])

    assert obj.detect_events() == []


def test_nearby_event_accepts_dim_f_prompt_for_a_close_detected_event_card(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_event_card_area_ratio = 0.10
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    assert obj._korean_weak_target_prompt


def test_nearby_event_rejects_dim_f_match_at_the_6_of_13_card_approach_distance(task):
    obj, _, _ = task
    obj.current_stage = "6/13|第二位面|事件"
    obj._korean_event_card_area_ratio = 0.048
    obj.interact_prompt = Mock(side_effect=lambda *_args, threshold, **_kwargs: threshold <= 0.58)

    assert obj.nearby_korean_event("f", known_event_target=True) is None
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.75)


def test_nearby_event_accepts_close_card_f_prompt_in_boss_objective_room(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    obj.current_stage = "4/13|第二位面|보스"
    obj._korean_event_card_area_ratio = 0.04
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.stage.return_value = du.Stage(4, 13, 2, "boss")
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    assert obj._korean_weak_target_prompt


def test_nearby_event_accepts_f_for_a_close_marker_in_pending_boss_objective(task, monkeypatch):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    obj.current_stage = "4/13|제1차원|보스"
    obj._korean_boss_objective_incomplete = True
    obj._korean_question_marker_navigation = True
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    monkeypatch.setattr(du, "korean_question_marker", lambda *_: ((400, 200), (800, 600)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    frame.unknown_event_marker.return_value = True
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.55)
    assert obj._korean_weak_target_prompt


def test_korean_event_detection_preserves_door_candidate_without_a_card(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680), "black")
    auto.screenshot_pos = (0, 0, 1050, 1680)
    auto.screenshot_scale_factor = 1
    obj.current_stage = "10/13|第三位面|事件"
    door = ((760, 500), (900, 820))
    obj.find_korean_viewport_element = Mock(side_effect=[[], door, []])
    frame = Mock()
    frame.unknown_event_boxes.return_value = []
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_events() == []
    assert obj._korean_last_door_candidate == door


def test_korean_event_detection_accepts_a_card_near_the_bottom_of_the_view(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080), "black")
    auto.screenshot_pos = (0, 150, 1920, 1080)
    auto.screenshot_scale_factor = 1
    low_card = ((684, 849), (781, 1006))
    obj.find_korean_viewport_element = Mock(return_value=[low_card])

    assert obj.detect_events() == [low_card]
    obj.find_korean_viewport_element.assert_called_once()


def test_korean_event_approach_sidestep_when_the_target_stops_growing(task):
    obj, auto, _ = task
    auto.press_key.return_value = True
    obj._korean_event_low_prompt_steps = 2
    obj._korean_event_approach_area = 1000
    obj._korean_event_approach_stalls = 1
    obj.find_korean_viewport_element = Mock(return_value=[((10, 10), (40, 40))])

    obj.approach_korean_event_target()

    assert [call.args for call in auto.press_key.call_args_list] == [
        ("w", 0.65), ("a", 0.55), ("w", 0.75),
    ]
    assert obj._korean_event_approach_detours == 1
    obj.find_korean_viewport_element.assert_called_once_with(
        {"model_path": "./assets/model/divergent.onnx", "names": ["door", "event"],
         "target_class": "event"},
        "yolo", 0.12, capture=True,
    )


def test_korean_event_approach_accepts_single_target_yolo_box(task):
    obj, auto, _ = task
    auto.press_key.return_value = True
    obj._korean_event_low_prompt_steps = 0
    obj.find_korean_viewport_element = Mock(return_value=((10, 10), (40, 40)))

    obj.approach_korean_event_target()

    assert obj._korean_event_approach_area == 900
    assert auto.press_key.call_args_list[0].args == ("w", 0.65)


def test_event_approach_trace_links_input_and_fresh_frame_without_extra_ocr(task):
    from PIL import Image

    obj, auto, _ = task
    obj.current_stage = "10/13|第三位面|事件"
    obj._korean_event_trace_target = {"frame_id": "du-00001-1", "stage": obj.current_stage}
    before = Image.new("RGB", (1050, 788), "black")
    after = Image.new("RGB", (1050, 788), "white")
    auto.screenshot = before
    auto.press_key.return_value = True
    auto.take_screenshot.side_effect = lambda: setattr(auto, "screenshot", after)
    obj.korean_navigation_diagnostic = Mock(return_value="du-00002-2")

    assert obj.korean_event_move("w", 0.65, purpose="approach") is True
    calls = obj.korean_navigation_diagnostic.call_args_list
    assert [c.args[0] for c in calls] == [
        "event_approach_input", "event_approach_input_result", "event_approach_observation",
    ]
    assert calls[0].kwargs["image"] is before
    assert calls[0].kwargs["target"]["frame_id"] == "du-00001-1"
    assert calls[1].kwargs["dispatched"] is True
    assert calls[2].kwargs["image"] is after
    assert calls[2].kwargs["input_frame_id"] == "du-00002-2"
    auto.perform_ocr.assert_not_called()


def test_event_approach_rejected_input_does_not_capture_or_claim_movement(task):
    obj, auto, _ = task
    obj.current_stage = "10/13|第三位面|事件"
    auto.press_key.return_value = False
    obj.korean_navigation_diagnostic = Mock(return_value="du-00002-2")

    assert obj.korean_event_move("w", 0.65, purpose="approach") is False
    assert obj.korean_navigation_diagnostic.call_args.kwargs["dispatched"] is False
    auto.take_screenshot.assert_not_called()


def test_korean_event_approach_uses_question_marker_when_yolo_misses_it(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    auto.press_key.return_value = True
    obj._korean_event_low_prompt_steps = 0
    auto.screenshot = Image.new("RGB", (1050, 788), "black")
    ImageDraw.Draw(auto.screenshot).ellipse((760, 251, 820, 329), fill=(255, 220, 100))
    obj.find_korean_viewport_element = Mock(return_value=[])

    obj.approach_korean_event_target()

    assert obj._korean_event_approach_area > 0


def test_korean_event_approach_tracks_yellow_question_marker_without_yolo(task, monkeypatch):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1024, 768), (12, 18, 28))
    ImageDraw.Draw(screenshot).ellipse((760, 251, 820, 329), fill=(255, 220, 100))
    auto.screenshot = screenshot
    auto.press_key.return_value = True
    obj._korean_event_low_prompt_steps = 0
    obj.find_korean_viewport_element = Mock(return_value=[])
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))

    obj.approach_korean_event_target(visual_marker=True)

    assert obj._korean_event_approach_area > 0
    assert auto.press_key.call_args.args == ("w", 0.65)


def test_korean_event_approach_uses_cached_marker_size_to_sidestep_when_occluded(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768), (12, 18, 28))
    auto.press_key.return_value = True
    obj._korean_event_low_prompt_steps = 3
    obj._korean_question_marker_area_ratio = 0.20
    obj._korean_event_approach_area = 0.20 * 1024 * 768
    obj._korean_event_approach_stalls = 1
    obj._korean_event_approach_detours = 0
    obj._korean_question_marker_navigation = True
    obj.find_korean_viewport_element = Mock(return_value=[])
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))

    obj.approach_korean_event_target()

    assert auto.press_key.call_args_list[-2:] == [call("a", 0.55), call("w", 0.75)]


def test_korean_event_detection_uses_large_question_marker_in_event_room(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 1680), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.ellipse((609, 577, 1050, 989), fill=(255, 220, 100))
    auto.screenshot = screenshot
    auto.screenshot_pos = (0, 0, 1050, 1680)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "10/13|第三位面|事件"
    obj.detect_events.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.korean_navigation_diagnostic = Mock(return_value="du-test")

    frame = Mock()
    frame.world_event_prompt.return_value = "F"
    frame.unknown_event_boxes.return_value = []
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_events() == [((609, 577), (1050, 990))]
    assert obj._korean_question_marker_navigation
    assert obj._korean_question_marker_area_ratio > 0
    assert obj.korean_navigation_diagnostic.call_args_list[0].args == ("event_scan_ocr",)
    assert obj.korean_navigation_diagnostic.call_args_list[0].kwargs["marker_count"] == 0
    obj.korean_navigation_diagnostic.assert_called_with(
        "event_marker_detected", image=screenshot, save_image=True,
        marker_source="color_question_marker", candidate=((609, 577), (1050, 990)),
        candidate_image=((609, 577), (1050, 990)),
        candidate_screen=((609, 577), (1050, 990)),
        coordinate_space="candidate=screen; candidate_image=screenshot_pixels",
        screenshot_pos=(0, 0, 1050, 1680), screenshot_scale_factor=1,
        screenshot_size=(1050, 1680), interaction_prompt="F",
    )
    obj.korean_frame.assert_called_once_with(
        capture=False, areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL,
                              du.KOREAN_UNKNOWN_EVENT_MARKER),
    )
    auto.take_screenshot.assert_called_once()


def test_korean_question_marker_without_prompt_is_navigation_only_and_uses_screen_coordinates(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 1680), "black")
    ImageDraw.Draw(screenshot).ellipse((609, 577, 1050, 989), fill=(255, 220, 100))
    auto.screenshot = screenshot
    auto.screenshot_pos = (100, 200, 1050, 1680)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "10/13|第三位面|事件"
    obj.detect_events.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.korean_navigation_diagnostic = Mock(return_value="du-test")
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.unknown_event_boxes.return_value = []
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_events() == [((709, 777), (1150, 1190))]
    assert not obj._korean_question_marker_active
    assert obj._korean_question_marker_navigation
    assert obj.korean_navigation_diagnostic.call_args_list[0].args == ("event_scan_ocr",)
    obj.korean_navigation_diagnostic.assert_called_with(
        "event_marker_detected", image=screenshot, save_image=True,
        marker_source="color_question_marker", candidate=((709, 777), (1150, 1190)),
        candidate_image=((609, 577), (1050, 990)),
        candidate_screen=((709, 777), (1150, 1190)),
        coordinate_space="candidate=screen; candidate_image=screenshot_pixels",
        screenshot_pos=(100, 200, 1050, 1680), screenshot_scale_factor=1,
        screenshot_size=(1050, 1680), interaction_prompt=None,
    )
    auto.press_key.assert_not_called()


def test_korean_event_detection_skips_color_marker_when_sleeping_door_is_visible(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    auto.screenshot = Image.new("RGB", (1050, 788), "black")
    auto.screenshot_pos = (0, 0, 1050, 788)
    auto.screenshot_scale_factor = 1
    obj.current_stage = "5/13|第二位面|事件"
    obj.find_korean_viewport_element = Mock(return_value=[])
    frame = Mock()
    frame.unknown_event_boxes.return_value = []
    frame.has_sleeping_door.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    question_marker = Mock(return_value=((300, 100), (750, 480)))
    monkeypatch.setattr(du, "korean_question_marker", question_marker)

    assert obj.detect_events() == []
    question_marker.assert_not_called()
    assert any(call.args[0].get("target_class") == "event"
               for call in obj.find_korean_viewport_element.call_args_list)
    assert not obj._korean_question_marker_navigation


def test_korean_event_detection_skips_question_marker_after_failed_interaction(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 1680), "black")
    ImageDraw.Draw(screenshot).ellipse((609, 577, 1050, 989), fill=(255, 220, 100))
    auto.screenshot = screenshot
    auto.screenshot_pos = (0, 0, 1050, 1680)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "10/13|第三位面|事件"
    # A failed color-only marker stays ignored when the saved stage is
    # re-entered and event detection starts a fresh search loop.
    obj._korean_ignored_question_marker_stage = obj.current_stage
    set_ocr(auto)

    assert obj.detect_events() == []
    assert obj._korean_ignored_question_marker


def test_korean_question_marker_rejects_small_yellow_decoration():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1050, 1680), "black")
    ImageDraw.Draw(screenshot).ellipse((100, 600, 150, 650), fill=(255, 220, 100))

    assert du.korean_question_marker(screenshot) is None

    # A gold-framed wall poster is a false positive even though its bounding box
    # is large enough to pass the older size-only filter.
    poster = Image.new("RGB", (1024, 768), (20, 24, 32))
    draw = ImageDraw.Draw(poster)
    draw.rectangle((828, 54, 964, 268), outline=(255, 220, 100), width=5)
    draw.rectangle((838, 64, 954, 258), fill=(210, 90, 70))
    assert du.korean_question_marker(poster) is None


    # The live HUD's top-right yellow icons form an orb-sized component too.
    hud = Image.new("RGB", (1024, 768), (20, 24, 32))
    ImageDraw.Draw(hud).ellipse((832, 32, 920, 116), fill=(255, 220, 100))
    assert du.korean_question_marker(hud) is None


def test_korean_question_marker_rejects_wall_poster_from_8_13_blocked_replay():
    from PIL import Image

    fixture_path = Path(__file__).parent / "fixtures" / "du_8_13_wall_poster_crop.png"
    poster = Image.open(fixture_path).convert("RGB")
    screenshot = Image.new("RGB", (1024, 768), (12, 18, 28))
    screenshot.paste(poster, (329, 97))

    assert du.korean_question_marker(screenshot) is None


def test_korean_event_card_precedes_color_marker_on_8_13_mural_replay(task):
    from PIL import Image

    obj, auto, _ = task
    mural = Image.open(
        Path(__file__).parent / "fixtures" / "du_8_13_smiley_mural_crop.png",
    ).convert("RGB")
    screenshot = Image.new("RGB", (1024, 768), (24, 32, 40))
    screenshot.paste(mural, (300, 150))
    auto.screenshot = screenshot
    auto.screenshot_pos = (0, 0, 1024, 768)
    auto.screenshot_scale_factor = 1
    obj.current_stage = "8/13|第二位面|事件"
    obj.detect_events.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.unknown_event_boxes.return_value = []
    frame.has_sleeping_door.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.korean_navigation_diagnostic = Mock(return_value="du-mural-replay")
    card = ((400, 260), (450, 360))
    obj.find_korean_viewport_element = Mock(return_value=[card])

    assert du.korean_question_marker(screenshot) is not None
    assert obj.detect_events() == [card]
    assert not obj._korean_question_marker_navigation
    assert obj.find_korean_viewport_element.call_args.args[0]["target_class"] == "event"


def test_korean_question_marker_accepts_large_partially_occluded_orb():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1050, 788), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.ellipse((279, 191, 550, 448), fill=(255, 220, 100))
    # Dark mascot/foreground occludes the center, leaving only 2.8% bright area.
    draw.ellipse((310, 220, 520, 420), fill=(32, 32, 40))

    assert du.korean_question_marker(screenshot) == ((279, 191), (551, 449))


def test_korean_question_marker_rejects_avatar_color_mass_clipped_at_bottom():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), (32, 32, 40))
    # The 68th-run screenshot has the player's gold outfit filling this
    # center-bottom region; its yellow component touches the frame boundary.
    ImageDraw.Draw(screenshot).ellipse((524, 551, 648, 790), fill=(255, 220, 100))

    assert du.korean_question_marker(screenshot) is None


def test_korean_question_marker_accepts_large_orb_clipped_by_left_screen_edge():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1050, 788), "black")
    ImageDraw.Draw(screenshot).ellipse((-340, 40, 300, 760), fill=(255, 220, 100))

    assert du.korean_question_marker(screenshot) is not None


def test_korean_question_marker_detects_distant_small_orb():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1050, 788), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.ellipse((760, 251, 820, 329), fill=(255, 220, 100))
    draw.ellipse((770, 269, 786, 285), fill=(32, 32, 40))
    draw.ellipse((797, 269, 813, 285), fill=(32, 32, 40))

    assert du.korean_question_marker(screenshot) == ((760, 251), (821, 330))


def test_korean_boss_target_marker_finds_red_skull_at_screen_edge():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(screenshot)
    # The live game shows a hollow, mid-height edge marker beside the character.
    draw.ellipse((978, 392, 1023, 474), outline=(230, 20, 25), width=7)
    draw.polygon(((994, 421), (1011, 404), (1021, 429), (1011, 449), (994, 444)),
                 fill=(230, 20, 25))

    marker = du.korean_boss_target_marker(screenshot)

    assert marker is not None
    assert marker > 0.95


def test_korean_boss_target_marker_remains_trackable_near_screen_center():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.ellipse((488, 392, 533, 474), outline=(230, 20, 25), width=7)
    draw.polygon(((504, 421), (521, 404), (531, 429), (521, 449), (504, 444)),
                 fill=(230, 20, 25))

    marker = du.korean_boss_target_marker(screenshot)

    assert marker is not None
    assert 0.45 <= marker <= 0.55


def test_korean_wall_escape_diagnostics_save_linked_input_and_observation_frames(
        task, tmp_path, monkeypatch):
    from PIL import Image
    from types import SimpleNamespace
    from utils import paths

    obj, auto, _ = task
    diagnostic_logger = sys.modules["module.logger"].log
    monkeypatch.setattr(paths, "logs_dir", lambda: str(tmp_path))
    obj.current_stage = "2/13|1|event"
    auto.input_handler = SimpleNamespace(is_background=True)
    auto.screenshot = Image.new("RGB", (32, 24), "navy")

    input_frame_id = obj.korean_wall_escape_input_diagnostic(
        "d", 0.45, 1234, 1234, save_image=True,
    )
    obj.korean_wall_escape_result_diagnostic(
        input_frame_id, foreground_after=1234, dispatched=True,
    )
    auto.screenshot = Image.new("RGB", (32, 24), "teal")
    observation_frame_id = obj.korean_wall_escape_observation_diagnostic(
        input_frame_id, "d", 1234, door_candidate=None, save_image=True,
    )

    assert input_frame_id != observation_frame_id
    assert (tmp_path / "screenshots" / f"{input_frame_id}.png").is_file()
    assert (tmp_path / "screenshots" / f"{observation_frame_id}.png").is_file()
    records = [
        json.loads(call.args[0].removeprefix("DU_NAV_DIAG "))
        for call in diagnostic_logger.info.call_args_list
        if call.args and call.args[0].startswith("DU_NAV_DIAG ")
    ]
    assert records[0]["background_input"] is True
    assert records[0]["target_hwnd"] == 1234
    assert records[1]["frame_id"] == input_frame_id
    assert records[2]["input_frame_id"] == input_frame_id
    assert records[2]["screenshot"].endswith(f"{observation_frame_id}.png")


def test_korean_navigation_diagnostic_correlates_events_and_saves_relevant_frame(task, tmp_path, monkeypatch):
    from PIL import Image
    from utils import paths

    obj, _, _ = task
    diagnostic_logger = sys.modules["module.logger"].log
    image = Image.new("RGB", (32, 24), "navy")
    monkeypatch.setattr(paths, "logs_dir", lambda: str(tmp_path))
    obj.current_stage = "4/13|1|boss"

    frame_id = obj.korean_navigation_diagnostic(
        "battle_perception", image=image, objective=(0, 3), red_marker_x=0.749,
    )
    action_frame_id = obj.korean_navigation_diagnostic(
        "camera_input_start", image=image, frame_id=frame_id, delta=47,
    )
    obj.korean_navigation_diagnostic(
        "door_candidate", image=image, candidate=((28, 722), (39, 808)), save_image=True,
    )
    next_frame_id = obj.korean_navigation_diagnostic(
        "battle_perception", image=Image.new("RGB", (32, 24), "black"), objective=(0, 3),
    )

    assert frame_id == action_frame_id
    assert frame_id != next_frame_id
    assert (tmp_path / "screenshots" / f"{frame_id}.png").is_file()
    assert all(
        len(call.args) == 1 and call.args[0].startswith("DU_NAV_DIAG ")
        for call in diagnostic_logger.info.call_args_list
    )


@pytest.mark.parametrize(
    ("prompt_position", "expected_visible"),
    [((1100, 750), True), ((1023, 1003), False)],
    ids=["inside-interaction-area", "outside-interaction-area"],
)
def test_korean_f_prompt_matches_only_inside_requested_crop(task, prompt_position, expected_visible):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    original = Image.new("RGB", (1920, 1080), "black")
    x, y = prompt_position
    ImageDraw.Draw(original).rectangle((x, y, x + 19, y + 20), fill="white")
    auto.screenshot = original
    obj.current_stage = "4/13|1|battle"

    def find_prompt(*_args, **kwargs):
        current = auto.screenshot
        assert kwargs["take_screenshot"] is False
        assert kwargs["relative"] is True
        assert kwargs["crop"] == (0, 0, 1, 1)
        # The cached image presented to the matcher must already be the
        # interaction-area crop, not the full screen.
        assert current.size == (159, 141)
        return [((0, 0), (20, 21))] if current.getbbox() else None

    auto.find_element.side_effect = find_prompt

    result = obj.interact_prompt("f")

    assert bool(result) is expected_visible
    assert auto.screenshot is original
    auto.find_element.assert_called_once()


def test_korean_boss_target_marker_ignores_large_red_laser():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    ImageDraw.Draw(screenshot).rectangle((0, 287, 900, 297), fill=(255, 0, 0))

    assert du.korean_boss_target_marker(screenshot) is None


def test_korean_boss_target_marker_ignores_segmented_horizontal_laser():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(screenshot)
    for left in range(0, 1024, 42):
        draw.rectangle((left, 380, left + 28, 410), fill=(255, 0, 0))

    assert du.korean_boss_target_marker(screenshot) is None


def test_korean_boss_target_marker_keeps_arrow_attached_to_horizontal_laser():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.rectangle((0, 380, 1023, 410), fill=(255, 0, 0))
    draw.polygon(((490, 320), (512, 290), (534, 320), (534, 378), (490, 378)),
                 fill=(230, 20, 25))

    marker = du.korean_boss_target_marker(screenshot)

    assert marker is not None
    assert 0.45 <= marker <= 0.55


def test_korean_boss_target_marker_ignores_red_wall_mural_flecks():
    from PIL import Image, ImageDraw

    screenshot = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(screenshot)
    draw.rectangle((0, 180, 255, 720), fill=(220, 15, 20))
    draw.rectangle((45, 280, 205, 590), fill="black")
    # Isolated decorative chips within the large mural resemble connected
    # components of the real direction marker, but sit in dense red scenery.
    draw.rectangle((12, 390, 38, 421), fill=(230, 20, 25))
    draw.rectangle((218, 500, 244, 531), fill=(230, 20, 25))

    assert du.korean_boss_target_marker(screenshot) is None


def test_korean_boss_marker_turn_uses_measured_half_scale(task):
    obj, _, _ = task

    assert obj.korean_boss_marker_turn(0.25) == 48
    assert obj.korean_boss_marker_turn(-0.25) == -48


def test_korean_boss_marker_stagnation_rejects_nonconverging_background(task):
    obj, _, _ = task

    first = obj.korean_boss_marker_stagnation(None, -0.25, 0)
    second = obj.korean_boss_marker_stagnation(0.25, -0.24, first)
    third = obj.korean_boss_marker_stagnation(0.24, -0.235, second)
    converged = obj.korean_boss_marker_stagnation(0.24, -0.18, 1)

    assert (first, second, third) == (0, 1, 2)
    assert converged == 0


def test_korean_boss_marker_stagnation_keeps_small_converging_turns(task):
    obj, _, _ = task

    stagnant = 0
    offsets = (0.399, 0.314, 0.255, 0.210, 0.179, 0.144)
    for previous, current in zip(offsets, offsets[1:]):
        stagnant = obj.korean_boss_marker_stagnation(previous, current, stagnant)

    assert stagnant == 0


@pytest.mark.parametrize(
    ("marker", "boundary", "expected"),
    [(0.65, True, False), (0.65, False, True), (None, False, False)],
)
def test_korean_boss_target_marker_is_ignored_while_laser_boundary_is_visible(
        task, marker, boundary, expected):
    obj, _, _ = task

    assert obj.korean_boss_marker_is_actionable(marker, boundary) is expected


def test_pending_boss_objective_skips_generic_question_marker_search(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 788), "black")
    ImageDraw.Draw(screenshot).ellipse((500, 300, 780, 580), fill=(255, 220, 100))
    auto.screenshot = screenshot
    auto.screenshot_pos = (0, 0, 1050, 788)
    auto.screenshot_scale_factor = 1
    auto.find_element.return_value = []
    obj.current_stage = "4/13|제1차원|보스"
    obj._korean_boss_objective_incomplete = True
    obj.detect_events.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.unknown_event_boxes.return_value = []
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_events() == []
    assert not obj._korean_question_marker_navigation
    auto.press_key.assert_not_called()


def test_korean_event_card_fallback_does_not_require_a_door_detection(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    auto.screenshot_scale_factor = 1
    oversized = ((80, 40), (920, 640))
    card = ((420, 236), (610, 480))
    auto.find_element.side_effect = [[oversized], [], [card]]

    assert obj.detect_events() == [card]
    assert [call.args[2] for call in auto.find_element.call_args_list] == [0.2, 0.30, 0.12]


def test_korean_event_card_filter_rejects_the_square_player_body_false_positive(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    auto.screenshot_scale_factor = 1
    square_body = ((446, 650), (595, 767))
    actual_card = ((465, 480), (580, 620))
    auto.find_element.side_effect = [[square_body], [], [square_body, actual_card]]

    assert obj.detect_events() == [actual_card]


def test_korean_event_card_filter_rejects_a_tall_player_body_touching_viewport_bottom(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680), "black")
    auto.screenshot_pos = (0, 0, 1050, 1680)
    auto.screenshot_scale_factor = 1
    tall_body = ((696, 696), (901, 1147))
    auto.find_element.side_effect = [[tall_body], [], [tall_body]]
    obj._korean_ignored_question_marker = True

    assert obj.detect_events() == []


def test_korean_yolo_uses_the_centered_portrait_game_viewport_and_restores_coordinates(task):
    from PIL import Image

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 1680), "black")
    screenshot.paste("white", (0, 446, 1050, 1234))
    auto.screenshot = screenshot
    auto.screenshot_pos = (100, 200, 1050, 1680)
    auto.screenshot_scale_factor = 1

    def detect(*args, **kwargs):
        assert auto.screenshot.size == (1050, 788)
        assert auto.screenshot_pos == (100, 646, 1050, 788)
        assert kwargs["take_screenshot"] is False
        return ((200, 746), (400, 946))

    auto.find_element.side_effect = detect
    result = obj.find_korean_viewport_element({"target_class": "door"}, "yolo", 0.3, capture=True)

    assert result == ((200, 746), (400, 946))
    assert auto.screenshot is screenshot
    assert auto.screenshot_pos == (100, 200, 1050, 1680)


def test_korean_interact_prompt_crop_tracks_the_portrait_game_viewport(task):
    from PIL import Image

    obj, auto, _ = task
    screenshot = Image.new("RGB", (1050, 1680), "black")
    screenshot.paste("white", (0, 446, 1050, 1234))
    auto.screenshot = screenshot
    matched_image_sizes = []
    auto.find_element.side_effect = lambda *_args, **_kwargs: matched_image_sizes.append(auto.screenshot.size)

    obj.interact_prompt("f")

    kwargs = auto.find_element.call_args.kwargs
    assert kwargs["take_screenshot"] is False
    assert kwargs["crop"] == (0, 0, 1, 1)
    expected_crop = du.area_in_viewport(
        du.n150_area(550, 470, 85, 100), du.korean_viewport(screenshot),
    )
    assert matched_image_sizes == [(
        int((expected_crop[0] + expected_crop[2]) * screenshot.width)
        - int(expected_crop[0] * screenshot.width),
        int((expected_crop[1] + expected_crop[3]) * screenshot.height)
        - int(expected_crop[1] * screenshot.height),
    )]
    assert auto.screenshot is screenshot


@pytest.mark.parametrize("portrait", [False, True])
def test_event_prompt_matches_above_combat_crop_without_changing_battle(task, portrait):
    import cv2
    import numpy as np
    from PIL import Image
    from utils.image_utils import ImageUtils

    obj, auto, _ = task
    root = Path(__file__).resolve().parents[2]
    template_path = root / "assets/images/screen/divergent_universe/ko_interact_f.png"
    template = Image.open(template_path).convert("RGB")
    game = Image.new("RGB", (1050, 788), "black")
    game.paste(template, (595, 425))
    if portrait:
        screenshot = Image.new("RGB", (1050, 1680), "black")
        screenshot.paste(game, (0, 446))
    else:
        screenshot = game
    auto.screenshot = screenshot
    template_cv = ImageUtils.read_image(template_path)

    def match(_path, _kind, threshold, **_kwargs):
        crop = cv2.cvtColor(np.array(auto.screenshot), cv2.COLOR_BGR2RGB)
        score, _ = ImageUtils.scale_and_match_template(crop, template_cv, threshold, (0.8, 1.45))
        return bool(score >= threshold)

    auto.find_element.side_effect = match
    obj.current_stage = "10/13|第三位面|事件"
    assert obj.interact_prompt("f", threshold=0.55)
    assert auto.screenshot is screenshot
    obj.current_stage = "10/13|第三位面|战斗"
    assert not obj.interact_prompt("f", threshold=0.55)
    assert auto.screenshot is screenshot


def test_korean_door_detection_uses_original_threshold(task, monkeypatch):
    obj, auto, _ = task
    for language in ("ko_KR", "zh_CN"):
        monkeypatch.setenv("M7A_GAME_LANGUAGE", language)
        obj.detect_random_door()
        assert auto.find_element.call_args.args[2] == 0.01


def test_korean_final_boss_exit_detection_rejects_low_confidence_clutter(task):
    obj, _, _ = task
    obj.detect_random_door = Mock(return_value=None)

    assert obj.detect_korean_final_boss_exit() is None
    obj.detect_random_door.assert_called_once_with(threshold=0.30)


def test_korean_original_door_walk_still_uses_localized_interaction(task):
    obj, auto, _ = task
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].weekly_divergent_stable_mode = False
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(7, 13, 2, "shop")
    far, near = Mock(), Mock()
    far.stage.return_value = near.stage.return_value = stage
    far.find.return_value = None
    near.find.return_value = ("open", None)
    obj.korean_frame = Mock(side_effect=[far, near])
    obj.detect_random_door = Mock(return_value=((470, 160), (554, 330)))
    obj.interact_prompt = Mock(return_value=True)

    assert obj.process_random_door()
    obj.detect_random_door.assert_called_once_with(threshold=0.30)
    auto.press_key_down.assert_not_called()
    auto.press_key.assert_called_once_with("f")


def test_korean_door_stops_when_close_without_progress_or_prompt(task):
    obj, auto, _ = task
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(8, 13, 2, "event")
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    frame.world_event_prompt.return_value = None
    frame.world_event_progress.return_value = (5, 5)
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=((240, 150), (780, 690)))
    obj.interact_prompt = Mock(return_value=False)

    assert not obj.process_random_door()
    keys = [call.args[0] for call in auto.press_key.call_args_list]
    assert keys[:3] == ["w", "w", "w"]
    assert "f" in keys  # A close, stalled door gets bounded direct interaction retries.
    auto.press_key_down.assert_not_called()


def test_reward_exit_candidate_uses_prompt_and_boundary_while_progress_is_incomplete(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(3, 13, 1, "reward")
    frame.find.return_value = None
    frame.world_event_progress.return_value = (3, 4)
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.route_around_korean_boundary = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: True)

    assert not obj.process_random_door(initial_result=((470, 160), (554, 330)))

    obj.route_around_korean_boundary.assert_called_once_with()
    obj.detect_random_door.assert_not_called()
    auto.press_key.assert_not_called()


def test_battle_exit_candidate_without_prompt_still_routes_around_laser(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(1, 13, 1, "battle")
    frame.find.return_value = None
    frame.has_sleeping_door.return_value = False
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=False)
    obj.route_around_korean_boundary = Mock(return_value=True)
    candidate = ((470, 160), (554, 330))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: True)

    assert not obj.process_random_door(initial_result=candidate)

    obj.route_around_korean_boundary.assert_called_once_with()
    obj.interact_prompt.assert_called_once()
    auto.press_key.assert_not_called()


def test_korean_door_retries_interact_when_close_without_prompt(task):
    obj, auto, _ = task
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(8, 13, 2, "battle")
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=((240, 150), (780, 690)))
    obj.interact_prompt = Mock(return_value=False)
    obj.has_stage_changed = Mock(return_value=True)

    assert obj.process_random_door()
    auto.press_key.assert_any_call("f")
    obj.has_stage_changed.assert_called_once_with()

def test_korean_door_keeps_tracking_when_an_event_prompt_is_visible(task):
    obj, auto, _ = task
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(8, 13, 2, "event")
    frame.find.return_value = None
    frame.world_event_prompt.return_value = "event prompt"
    frame.world_event_progress.return_value = (5, 5)
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    door = ((110, 160), (250, 330))
    obj.detect_random_door = Mock(side_effect=[door, None, None])

    assert not obj.process_random_door()
    auto.press_key.assert_not_called()
    assert obj.detect_random_door.call_args_list == [call(threshold=0.01), call(), call()]


def test_saved_5_of_13_exit_turns_toward_door_and_advances(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(5, 13, 2, "event")
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    frame.world_event_progress.return_value = (2, 3)
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(side_effect=[None, None])
    obj.interact_prompt = Mock(return_value=False)
    auto.input_handler.turn_camera.return_value = True

    assert not obj.process_random_door(initial_result=((900, 600), (1024, 1150)))
    auto.input_handler.turn_camera.assert_called_once()
    auto.press_key.assert_called_once_with("w", 0.45)


@pytest.mark.parametrize("text", ["*[9/13제2차원-보스", "+[9/13제2차원보스"])
def test_focused_stage_ocr_accepts_punctuation_from_hud_marker(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(9, 13, 2, "boss")


def test_korean_stage_recovers_a_leading_hud_glyph_from_the_stage_header(task):
    _, auto, _ = task
    set_ocr(auto, row("1[110/13제3차원전투", x=72, y=19, width=170))
    assert du.KoreanFrame(auto).stage() == du.Stage(10, 13, 3, "battle")


def test_korean_stage_recovers_compact_forge_header_without_expected_zone(task):
    _, auto, registry = task
    approve(registry, "stage", "plane_3", "제3차원")
    approve(registry, "stage", "forge", "주조")
    set_ocr(auto, row("[11113제3차원-주조", x=72, y=19, width=170))
    frame = du.KoreanFrame(auto)
    assert frame.stage() == du.Stage(11, 13, 3, "forge")

def test_korean_boss_hud_corrects_impossible_progress_only_when_it_matches_the_known_zone(task):
    _, auto, _ = task
    set_ocr(auto, row("19/13제2차원-보스", x=72, y=19, width=160))
    frame = du.KoreanFrame(auto)
    assert not frame.stage()
    assert not frame.stage(expected_progress=(8, 13))
    assert frame.stage(expected_progress=(9, 13)) == du.Stage(9, 13, 2, "boss")


def test_korean_battle_hud_corrects_a_misread_separator_only_for_the_known_zone(task):
    _, auto, _ = task
    set_ocr(auto, row("17113제2차원전투", x=72, y=19, width=160))
    frame = du.KoreanFrame(auto)
    assert not frame.stage()
    assert not frame.stage(expected_progress=(6, 13))
    assert frame.stage(expected_progress=(7, 13)) == du.Stage(7, 13, 2, "battle")


@pytest.mark.parametrize("text", ["7113제2차원-전투", "[7113제2차원-전투", "(7113)제2차원-전투"])
def test_korean_battle_hud_reads_single_digit_progress_without_a_slash(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(7, 13, 2, "battle")


def test_korean_stage_reads_two_digit_progress_without_a_slash(task):
    _, auto, _ = task
    set_ocr(auto, row("1113제3차원주조", x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(11, 13, 3, "forge")


def test_korean_forge_stage_recovers_slash_misread_as_seven(task):
    _, auto, _ = task
    set_ocr(auto, row("[11713제3차원주조", x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(11, 13, 3, "forge")


@pytest.mark.parametrize("text", ["[11413제3차원주조", "[101113제3차원주조", "[101713제3차원주조", "[011113제3차원주조", "[11113제3차원주조", "[01113제3차원주조"])
def test_korean_forge_stage_recovers_common_initial_header_noise(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=170))
    assert du.KoreanFrame(auto).stage() == du.Stage(11, 13, 3, "forge")


@pytest.mark.parametrize("text", ["[11413제3차원주조", "[101713제3차원주조", "[101113제3차원주조", "[011113제3차원주조", "[11113제3차원주조", "[01113제3차원주조"])
def test_korean_forge_stage_recovers_known_11_of_13_ocr_noise(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=170))
    assert du.KoreanFrame(auto).stage(expected_progress=(11, 13)) == du.Stage(11, 13, 3, "forge")


@pytest.mark.parametrize("text", ["[11/13제3차원-점며", "[11/13제3차원-점어", "111/13제3차원점에"])
def test_korean_elite_hud_reads_observed_station_variants(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage(expected_progress=(11, 13)) == du.Stage(11, 13, 3, "elite")


def test_korean_hud_accepts_a_slash_misread_as_the_closing_delimiter(task):
    _, auto, _ = task
    set_ocr(auto, row("`[11/13/제3차원점에", x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(11, 13, 3, "elite")


def test_korean_hud_uses_known_progress_to_disambiguate_missing_separator(task):
    _, auto, _ = task
    set_ocr(auto, row("[1113제3차원-정예", x=72, y=19, width=160))
    frame = du.KoreanFrame(auto)
    assert not frame.stage()
    assert frame.stage(expected_progress=(11, 13)) == du.Stage(11, 13, 3, "elite")


@pytest.mark.parametrize("text", ["전투구역1개물지정해레벨+2", "정예구역1개를지정해레벨+1"])
def test_korean_station_card_reads_upgrade_from_real_ocr_variants(task, text):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row(text, x=52, y=88, width=220))
    assert du.KoreanFrame(auto).find("card_upgrade", "upgrade")


def test_korean_title_dispatch_recognizes_discard_curio(task):
    obj, auto, _ = task
    obj.process_korean_title = Mock()
    set_ocr(auto, row("기물버리기", x=40, y=63, width=110))

    assert obj.check_title()
    assert obj.process_korean_title.call_args.args[0] == "discard_curio"


def test_korean_discard_button_is_verified_only_on_discard_screen(task):
    _, auto, _ = task
    title = row("기물버리기", x=40, y=63, width=110)
    confirm = row("버리기", x=1680, y=948, width=48)
    set_ocr(auto, title, confirm)

    assert du.KoreanFrame(auto).find("discard_confirm", "discard")
    set_ocr(auto, confirm)
    assert not du.KoreanFrame(auto).find("discard_confirm", "discard")


def test_korean_station_card_confirms_preselected_default_card(task):
    obj, auto, _ = task
    frame = Mock()
    frame.station_card_replacement_kind = None
    frame.find.side_effect = lambda group, *args: (
        ("confirm", (1, 2)) if group == "card_confirm" else
        ("upgrade", (3, 4)) if group == "card_upgrade" else None
    )
    frame.selected_shop_card.return_value = False
    frame.has_selected_station_card.return_value = True
    auto.click_element_with_pos.return_value = True

    obj.process_korean_title("station_card", frame)

    auto.click_element_with_pos.assert_called_once_with((1, 2))


def test_korean_forge_station_card_confirms_selected_card_from_saved_screen_ocr(task):
    from PIL import Image

    obj, auto, registry = task
    auto.screenshot = Image.new("RGB", (1050, 788), "#333333")
    auto.screenshot_scale_factor = 1
    auto.screenshot_pos = (0, 0)
    approve(registry, "title", "station_card", "스테이션 카드 선택")
    approve(registry, "card_confirm", "confirm", "확인")
    approve(registry, "stage", "forge", "주조")
    set_ocr(
        auto,
        row("스테이션 카드 선택", x=25, y=43, width=120),
        row("주조 구역 1개를 지정해 레벨+2", x=32, y=92, width=280),
        row("주조", x=780, y=132, width=36),
        row("확인", x=875, y=680, width=36),
    )
    frame = du.KoreanFrame(auto)
    assert not frame.find("card_upgrade")
    assert frame.has_selected_station_card()
    assert frame.find("card_confirm", "confirm")
    auto.click_element_with_pos.return_value = True

    obj.process_korean_title("station_card", frame)

    auto.click_element_with_pos.assert_called_once_with(([875, 680], [911, 695]))


def test_korean_station_card_uses_selected_outline_when_detail_name_ocr_is_missing(task):
    from PIL import Image, ImageDraw

    obj, auto, registry = task
    image = Image.new("RGB", (1050, 788), "#333333")
    draw = ImageDraw.Draw(image)
    draw.rectangle((26, 156, 153, 262), outline="#4cffb9", width=4)
    draw.rectangle((156, 160, 267, 258), outline="#d3d3d3", width=3)
    auto.screenshot = image
    auto.screenshot_scale_factor = 1
    auto.screenshot_pos = (0, 0)
    approve(registry, "title", "station_card", "스테이션 카드 선택")
    approve(registry, "card_confirm", "confirm", "확인")
    set_ocr(
        auto,
        row("스테이션 카드 선택", x=25, y=43, width=120),
        row("[주조] 구역 1개를 지정해 레벨+2", x=32, y=92, width=280),
        row("주조", x=111, y=242, width=27),
        row("주조", x=230, y=240, width=26),
        row("확인", x=875, y=680, width=36),
    )
    frame = du.KoreanFrame(auto)
    assert not frame.find("card_upgrade")
    assert frame.has_selected_station_card()
    assert frame.find("card_confirm", "confirm")
    auto.click_element_with_pos.return_value = True

    obj.process_korean_title("station_card", frame)

    auto.click_element_with_pos.assert_called_once_with(([875, 680], [911, 695]))


def test_korean_station_card_click_accounts_for_letterboxed_viewport(task):
    from PIL import Image, ImageDraw

    obj, auto, registry = task
    image = Image.new("RGB", (1050, 1778), "black")
    ImageDraw.Draw(image).rectangle((0, 445, 1049, 1233), fill="#333333")
    auto.screenshot = image
    auto.screenshot_scale_factor = 1
    auto.screenshot_pos = (0, 0)
    approve(registry, "title", "station_card", "스테이션 카드 선택")
    approve(registry, "card_upgrade", "upgrade", "주조 구역 1개를 지정해 레벨+2")
    approve(registry, "card_confirm", "confirm", "확인")
    set_ocr(
        auto,
        row("스테이션 카드 선택", x=105, y=515, width=110),
        row("주조 구역 1개를 지정해 레벨+2", x=45, y=535, width=220),
        row("확인", x=875, y=1130, width=30),
    )

    obj.process_korean_title("station_card", du.KoreanFrame(auto))

    auto.click_element.assert_not_called()
    card_click = auto.click_element_with_pos.call_args_list[0].args[0]
    assert 60 <= card_click[0][0] < 170
    assert 600 <= card_click[0][1] < 720


def test_korean_station_card_recognizes_selected_abnormal_card_by_full_name(task):
    _, auto, _ = task
    set_ocr(auto, row("이상 현상", x=1460, y=55, width=110))

    assert du.KoreanFrame(auto).has_selected_station_card()


def test_korean_truncated_boss_hud_requires_an_exact_door_prompt_to_press_f(task):
    obj, auto, _ = task
    cfg = obj.open_korean_door.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    hud = row("[9/13제2차원-보:", x=60, y=18, width=180)
    set_ocr(auto, hud)
    frame = du.KoreanFrame(auto)
    obj.interact_prompt = Mock(side_effect=[False, True])
    assert frame.stage() is None
    assert frame.truncated_boss_progress() == (9, 13)
    assert not obj.open_korean_door(frame, None)
    set_ocr(auto, hud, row("어디로나 문", x=1200, y=575, width=130))
    assert obj.open_korean_door(du.KoreanFrame(auto), None)
    auto.press_key.assert_called_once_with("f")


def test_sleeping_korean_exit_records_only_stage_and_actual_sleep_state(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    frame = Mock()
    frame.has_sleeping_door.return_value = True

    assert not obj.open_korean_door(frame, du.Stage(5, 13, 2, "event"))
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)
    assert obj._korean_door_locked


def test_sleeping_checkpoint_does_not_suppress_walk_room_exit_search(task):
    obj, _, _ = task
    obj.current_stage = "10/13|第三位面|商店"
    obj._korean_sleeping_door_checkpoint = (((10, 13), 3, "shop"), None)
    obj._korean_sleeping_door_missing_frames = 2
    obj._korean_door_locked = True
    obj._korean_sleeping_door_suppressed = True
    frame = Mock()
    frame.stage.return_value = du.Stage(10, 13, 3, "shop")

    assert not obj.korean_sleeping_door_checkpoint_unchanged(frame)

    assert getattr(obj, "_korean_sleeping_door_checkpoint", None) is None
    assert obj._korean_sleeping_door_missing_frames == 0
    assert not obj._korean_door_locked
    assert not obj._korean_sleeping_door_suppressed


def test_sleeping_door_in_walk_room_still_requires_an_interaction_prompt(task):
    obj, auto, _ = task
    frame = Mock()
    frame.has_sleeping_door.return_value = True
    frame.find.return_value = None

    assert not obj.open_korean_door(frame, du.Stage(10, 13, 3, "shop"))

    assert getattr(obj, "_korean_sleeping_door_checkpoint", None) is None
    auto.press_key.assert_not_called()


def test_process_random_door_records_sleeping_exit_checkpoint(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.current_stage = "2/13|第一位面|event"
    frame = Mock()
    frame.stage.return_value = du.Stage(2, 13, 1, "event")
    frame.has_sleeping_door.return_value = True
    obj.korean_frame = Mock(return_value=frame)

    assert not obj.process_random_door(initial_result=((300, 300), (700, 900)))
    assert obj._korean_sleeping_door_checkpoint == (((2, 13), 1, "event"), None)
    assert obj._korean_door_locked
    auto.press_key.assert_not_called()


def test_process_random_door_keeps_skipping_checkpointed_sleeping_exit_after_marker_is_lost(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.current_stage = "3/13|1|battle"
    obj._korean_sleeping_door_checkpoint = (((3, 13), 1, "battle"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(3, 13, 1, "battle")
    frame.has_sleeping_door.return_value = False
    frame.find.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=((500, 450), (700, 700)))

    assert not obj.process_random_door(initial_result=((500, 450), (700, 700)))

    obj.detect_random_door.assert_not_called()
    auto.press_key.assert_not_called()
    auto.press_mouse.assert_not_called()
    assert obj._korean_sleeping_door_checkpoint == (((3, 13), 1, "battle"), None)


def test_sleeping_korean_exit_stays_skipped_until_door_unlocks_or_stage_changes(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.has_sleeping_door.return_value = True

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)

    frame.has_sleeping_door.return_value = False
    frame.find.return_value = False
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)

    frame.find.return_value = ("open", ((600, 400), (700, 440)))
    assert not obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint is None
    frame.find.assert_called_with("world_door", "open")


def test_sleeping_korean_exit_stays_suppressed_when_equation_counter_is_unreadable(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    checkpoint = (((5, 13), 2, "event"), None)
    obj._korean_sleeping_door_checkpoint = checkpoint
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.has_sleeping_door.return_value = True

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == checkpoint

    frame.has_sleeping_door.return_value = False
    frame.find.return_value = False
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)


@pytest.mark.parametrize("observed", [None, du.Stage(5, 13, 2, "event")])
def test_sleeping_checkpoint_reuses_same_frame_stage(task, observed):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.has_sleeping_door.return_value = True

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame, observed_stage=observed)
    frame.stage.assert_not_called()


def test_sleeping_checkpoint_still_reads_stage_when_not_supplied(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.has_sleeping_door.return_value = True

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    frame.stage.assert_called_once_with()


@pytest.mark.parametrize("observed", [None, du.Stage(5, 13, 2, "event")])
def test_random_door_reads_stage_once_before_sleeping_checkpoint(task, monkeypatch, observed):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = observed
    frame.has_sleeping_door.return_value = True
    obj.korean_frame = Mock(return_value=frame)

    assert not obj.process_random_door(initial_result=((0, 0), (1, 1)))
    frame.stage.assert_called_once_with()


def test_sleeping_korean_exit_does_not_use_equation_count_as_a_baseline(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.has_sleeping_door.return_value = True

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)

    frame.has_sleeping_door.return_value = False
    frame.find.return_value = False
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)

    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)



def test_sleeping_korean_exit_stays_suppressed_when_camera_loses_sight(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.find.return_value = False

    frame.has_sleeping_door.return_value = False
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    frame.has_sleeping_door.return_value = None
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    frame.has_sleeping_door.return_value = False
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint == (((5, 13), 2, "event"), None)
    assert obj._korean_sleeping_door_missing_frames == 2

def test_sleeping_korean_exit_is_rechecked_after_stage_change(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_sleeping_door_checkpoint = (((5, 13), 2, "event"), None)
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.has_sleeping_door.return_value = True
    assert obj.korean_sleeping_door_checkpoint_unchanged(frame)

    frame.stage.return_value = du.Stage(6, 13, 2, "battle")
    obj.current_stage = "6/13|第二位面|전투"
    assert not obj.korean_sleeping_door_checkpoint_unchanged(frame)
    assert obj._korean_sleeping_door_checkpoint is None


def test_korean_reward_door_is_interacted_with_before_pending_objectives(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(8, 13, 2, "reward")
    frame.world_event_progress.return_value = (1, 3)
    frame.find.return_value = ("open", (1, 1))
    obj.korean_frame = Mock(return_value=frame)

    assert obj.process_random_door(initial_result=((450, 300), (700, 900)))
    auto.press_key.assert_called_once_with("f")
    assert not obj._korean_door_locked
    assert obj._korean_door_attempts == ((8, 13), 1)


def test_reward_door_candidate_is_approached_before_missing_prompt_means_locked(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    obj.interact_prompt = Mock(return_value=False)
    stage = du.Stage(8, 13, 2, "reward")
    obj.current_stage = "8/13|2|reward"
    frame = Mock()
    frame.stage.return_value = stage
    frame.world_event_progress.return_value = (2, 4)
    frame.find.return_value = None
    frame.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=None)

    assert not obj.process_random_door(initial_result=((450, 300), (700, 900)))
    assert 1 <= obj.detect_random_door.call_count <= 3
    keys = [call.args[0] for call in auto.press_key.call_args_list]
    assert keys.count("w") <= 3
    assert "f" not in keys
    assert not getattr(obj, "_korean_door_locked", False)


def test_korean_reward_door_retries_only_bounded_real_prompt_attempts(task, monkeypatch):
    obj, auto, _ = task
    services = obj.open_korean_door.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(8, 13, 2, "reward")
    frame = Mock()
    frame.find.return_value = ("open", (1, 1))
    frame.has_sleeping_door.return_value = False
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, stage)
    assert obj.open_korean_door(frame, stage)
    assert not obj.open_korean_door(frame, stage)
    auto.press_key.assert_has_calls([call("f"), call("f")])
    assert obj._korean_door_locked


def test_korean_boss_exit_is_followed_while_world_counter_is_incomplete(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(9, 13, 2, "boss")
    frame.world_event_progress.return_value = (1, 3)
    frame.find.return_value = None
    frame.is_route_selection.return_value = True
    obj.detect_korean_world_enemy = Mock(return_value=None)
    obj.korean_frame = Mock(return_value=frame)
    obj._korean_post_battle_progress = (9, 13)
    obj.detect_random_door = Mock(return_value=((450, 300), (700, 900)))
    obj.process_random_door = Mock(return_value=True)

    assert obj.follow_korean_post_battle_exit(du.Stage(9, 13, 2, "boss"))
    obj.detect_random_door.assert_called_once_with(threshold=0.30)
    obj.process_random_door.assert_called_once_with(initial_result=((450, 300), (700, 900)))


@pytest.mark.parametrize("saved_stage", ["9/13|第三位面|首领", "9/13|3|boss"])
def test_korean_boss_door_handles_missing_stage_ocr_on_retry(task, saved_stage):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.current_stage = saved_stage
    frame = Mock()
    frame.find.side_effect = lambda group, *args: ("open", (1, 2)) if group == "world_door" else None
    frame.world_event_progress.return_value = (1, 3)
    frame.truncated_boss_progress.return_value = (9, 13)
    auto.press_key.return_value = True

    assert obj.open_korean_door(frame, None)
    assert not obj.open_korean_door(frame, None)
    auto.press_key.assert_called_once_with("f")
    assert obj._korean_door_locked


def test_korean_boss_exit_prompt_is_tried_before_incomplete_objectives(task):
    obj, auto, _ = task
    services = obj.open_korean_door.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.find.side_effect = lambda group, *args: (
        ("open", (1, 2)) if group == "world_door" else None
    )
    after = Mock()
    after.is_route_selection.return_value = True
    obj.korean_frame = Mock(return_value=after)

    assert obj.open_korean_door(frame, stage)
    assert not obj.open_korean_door(frame, stage)
    auto.press_key.assert_called_once_with("f")
    assert obj._korean_door_locked


def test_korean_final_boss_exit_dispatch_does_not_claim_success_without_transition(task, monkeypatch):
    import tasks.weekly.divergent_universe as task_module

    obj, auto, _ = task
    services = obj.open_korean_door.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.find.side_effect = lambda group, *args: (
        ("open", (1, 2)) if group == "world_door" else None
    )
    after = Mock()
    after.is_route_selection.return_value = False
    after.find.return_value = None
    after.stage.return_value = stage
    obj.korean_frame = Mock(return_value=after)
    obj.interact_prompt = Mock(return_value=False)
    monkeypatch.setattr(task_module.time, "sleep", lambda *_: None)

    assert not obj.open_korean_door(frame, stage)
    assert auto.press_key.call_args_list == [call("f"), call("w", 1.5), call("w", 1.5)]
    assert not obj._korean_door_locked


def test_korean_boss_exit_candidate_accepts_weak_detection_then_verifies_prompt(task, monkeypatch):
    obj, _, _ = task
    candidate = ((430, 500), (590, 850))
    calls = []
    obj.detect_random_door = lambda *, threshold: calls.append(threshold) or candidate
    obj.process_random_door = Mock(return_value=False)

    assert not obj.check_korean_boss_exit_candidate()
    assert calls == [0.01]
    obj.process_random_door.assert_called_once_with(initial_result=candidate)


def test_incomplete_boss_objective_checks_visible_exit_before_objective_search(task):
    obj, _, _ = task
    candidate = ((710, 120), (985, 520))
    obj.current_stage = "4/13|第三位面|首领"
    frame = Mock()
    frame.world_event_progress.return_value = (0, 3)
    obj.korean_frame = Mock(return_value=frame)
    obj._korean_last_door_candidate = candidate
    obj.process_random_door = Mock(return_value=False)

    found, completed = obj.follow_korean_door_candidate()

    assert (found, completed) == (True, False)
    obj.process_random_door.assert_called_once_with(initial_result=candidate)


def test_incomplete_boss_counter_does_not_mark_open_door_locked_without_prompt(task):
    obj, _, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    obj.current_stage = "4/13|第三位面|首领"
    frame = Mock()
    frame.find.return_value = None
    frame.world_event_progress.return_value = (0, 3)

    assert not obj.open_korean_door(frame, du.Stage(4, 13, 1, "boss"))
    assert not getattr(obj, "_korean_door_locked", False)


def test_korean_character_reset_panel_is_closed_before_door_search(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.check_click_close = Mock(return_value=True)
    frame = Mock(rows=[(((800, 340), (930, 365)), ("캐릭터 초기화", 0.92))])

    assert obj.close_korean_character_reset_panel(frame)
    obj.check_click_close.assert_called_once_with(frame)


def test_korean_workbench_panel_does_not_activate_exploration_exit(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    frame = Mock(rows=[
        (((20, 30), (140, 50)), ("차분화 우주 창조물 작업대", 0.96)),
        (((590, 500), (740, 530)), ("방정식 덮어쓰기", 0.91)),
    ])
    assert not obj.close_korean_workbench_panel(frame)
    auto.click_element.assert_not_called()
    auto.press_key.assert_not_called()


def test_accidental_korean_leave_prompt_is_cancelled(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    frame = Mock()
    frame.leave_confirmation_buttons.return_value = {"cancel": ((100, 200), (200, 240))}

    assert obj.cancel_korean_leave_confirmation(frame)
    auto.click_element_with_pos.assert_called_once_with(((100, 200), (200, 240)))


@pytest.mark.parametrize("interactable", ["창조물작업대", "부활장치"])
def test_boss_door_candidate_over_world_interactable_is_ignored(task, monkeypatch, interactable):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    services = inspect.unwrap(obj.process_random_door).__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    frame = Mock(rows=[])
    frame.resolution = (1024, 768)
    frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    frame.world_interactable_target_position.return_value = (interactable, 512)
    obj.korean_frame = Mock(return_value=frame)
    obj.open_korean_door = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)

    assert not obj.process_random_door(initial_result=((470, 150), (550, 330)))
    obj.open_korean_door.assert_not_called()
    auto.press_key.assert_not_called()


def test_incomplete_boss_ignores_exit_only_after_confirmed_locked_prompt(task):
    obj, _, _ = task
    candidate = ((710, 120), (985, 520))
    obj.current_stage = "4/13|第三位面|首领"
    frame = Mock()
    frame.world_event_progress.return_value = (0, 3)
    obj.korean_frame = Mock(return_value=frame)
    obj._korean_last_door_candidate = candidate
    obj._korean_door_locked = True
    obj._korean_boss_exit_objective_progress = (0, 3)
    obj.process_random_door = Mock(return_value=False)

    found, completed = obj.follow_korean_door_candidate()

    assert (found, completed) == (False, False)
    obj.process_random_door.assert_not_called()


def test_locked_boss_exit_is_not_rechecked_when_equation_count_changes(task):
    obj, _, _ = task
    candidate = ((710, 120), (985, 520))
    obj.current_stage = "4/13|第三位面|首领"
    frame = Mock()
    frame.has_sleeping_door.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    obj._korean_last_door_candidate = candidate
    obj._korean_door_locked = True
    obj._korean_boss_exit_objective_progress = (0, 3)
    obj.process_random_door = Mock(return_value=False)

    found, completed = obj.follow_korean_door_candidate()

    assert (found, completed) == (False, False)
    obj.process_random_door.assert_not_called()


def test_boss_resurrection_retry_state_is_scoped_to_room_not_equation_count(task):
    obj, _, _ = task
    stage_key = ((13, 13), "boss")
    attempts = obj.korean_resurrection_attempt_state((0, 3), stage_key=stage_key)
    attempts["interactions"] = 1
    assert obj.korean_resurrection_attempt_state((1, 3), stage_key=stage_key) == attempts


@pytest.mark.parametrize(("text", "expected"), [
    ("913제2차원보스", (9, 13)),
    ("1013제2차원보스", (10, 13)),
])
def test_korean_boss_hud_restores_progress_when_ocr_drops_the_slash(task, text, expected):
    _, auto, _ = task
    set_ocr(auto, row(text, x=60, y=18, width=180))

    assert du.KoreanFrame(auto).stage() is None
    assert du.KoreanFrame(auto).truncated_boss_progress() == expected


def test_korean_compact_boss_progress_accepts_low_confidence_hud_text(task):
    _, auto, _ = task
    set_ocr(auto, row("913제2차원보스", x=60, y=18, width=180, confidence=0.20))

    assert du.KoreanFrame(auto).truncated_boss_progress() == (9, 13)


def test_korean_compact_boss_progress_falls_back_outside_stage_crop(task):
    _, auto, _ = task
    set_ocr(auto, row("913제2차원보스", x=500, y=300, width=180, confidence=0.40))

    assert du.KoreanFrame(auto).truncated_boss_progress() == (9, 13)


def test_korean_boss_boundary_detector_uses_world_view():
    from PIL import Image

    image = Image.new("RGB", (1024, 768))
    image.paste((255, 35, 25), (310, 324, 670, 330))
    assert du.korean_boundary_ahead(image)

    shop_edge = Image.new("RGB", (1024, 768))
    shop_edge.paste((255, 145, 25), (310, 324, 670, 330))
    assert not du.korean_boundary_ahead(shop_edge)

    wall = Image.new("RGB", (1024, 768))
    wall.paste((255, 35, 25), (220, 290, 840, 410))
    assert not du.korean_boundary_ahead(wall)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (0, 48, 200, 105))
    assert not du.korean_boundary_ahead(image)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (0, 324, 280, 330))
    assert not du.korean_boundary_ahead(image)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (0, 324, 25, 330))
    image.paste((255, 35, 25), (560, 324, 840, 330))
    assert not du.korean_boundary_ahead(image)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (420, 324, 610, 330))
    assert du.korean_boundary_ahead(image)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (580, 324, 900, 330))
    assert not du.korean_boundary_ahead(image, target_x=560)
    assert du.korean_boundary_ahead(image, target_x=760)


def test_korean_boss_nameplate_ignores_player_level_and_hud(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("Lv7/20", x=210, y=125), row("LV52문지지금조각상", x=462, y=92),
            row("Lv52문지기금조각상", x=465, y=620))

    name, x = du.KoreanFrame(auto).world_enemy()

    assert name == "LV52문지지금조각상"
    assert x == 0.5


def test_korean_enemy_nameplate_survives_missing_level_prefix(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("유적마법사", x=465, y=92))

    assert du.KoreanFrame(auto).world_enemy()[0] == "유적마법사"


def test_korean_enemy_nameplate_ignores_shop_objective_hud_label(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("유적마법사", x=80, y=130))

    assert du.KoreanFrame(auto).world_enemy() is None

    # The persistent divergent-universe objective panel extends below the
    # shop HUD; its labels still must not count as overhead nameplates.
    set_ocr(auto, row("유적마법사", x=80, y=250))
    assert du.KoreanFrame(auto).world_enemy() is None


def test_korean_enemy_nameplate_detects_left_edge_target_after_detour(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("Lv92검은물결투사", x=48, y=350, width=140))

    assert du.KoreanFrame(auto).world_enemy()[0] == "Lv92검은물결투사"


def test_korean_enemy_nameplate_detects_predatory_god_successor_boss(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("Lv78포식의신의후예", x=438, y=32, width=158))

    assert du.KoreanFrame(auto).world_enemy()[0] == "Lv78포식의신의후예"


def test_korean_battle_uses_world_enemy_ocr_instead_of_english_template(task):
    obj, _, _ = task
    frame = Mock()
    frame.world_enemy.return_value = ("유적마법사", 0.54)
    obj.korean_frame = Mock(return_value=frame)

    assert obj.detect_korean_world_enemy() == ("유적마법사", 0.54)
    obj.korean_frame.assert_called_once_with(areas=(du.KOREAN_WORLD_ENEMY_AREA,))


def test_regular_battle_ocr_skips_unused_interactable_panel(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.stage.return_value = du.Stage(7, 13, 2, "battle")
    frame.world_enemy.return_value = ("Lv90티탄권속", 0.50)
    obj.korean_frame = Mock(return_value=frame)
    monkeypatch.setattr(du, "korean_battle_controls", Mock(side_effect=[(False, False), (True, True)]))
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=42), Mock(return_value=True), station="battle",
        expected_station="battle", expected_progress=(7, 13),
    )

    areas = obj.korean_frame.call_args.kwargs["areas"]
    assert du.KOREAN_WORLD_ENEMY_AREA in areas
    assert du.KOREAN_WORLD_INTERACTABLE_AREA not in areas
    assert du.KOREAN_WORLD_EVENT_PROGRESS not in areas
    assert obj.process_stage


def test_korean_enemy_nameplate_below_standard_hud_crop_is_detected(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("유적마법사", x=465, y=350))

    assert du.KoreanFrame(auto).world_enemy()[0] == "유적마법사"


def test_korean_enemy_nameplate_ignores_an_ocr_trailing_quote(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("L93혹한의부랑자'", x=462, y=92))
    assert du.KoreanFrame(auto).world_enemy()[0] == "L93혹한의부랑자"


@pytest.mark.parametrize("text", ["「등대」", "T등대]", "1듬대]"])
def test_korean_enemy_reads_short_lighthouse_name_next_to_the_level(task, text):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("Lv93", x=465, y=27, width=34), row(text, x=509, y=30, width=43))
    assert du.KoreanFrame(auto).world_enemy()[0] == "Lv93등대"


def test_korean_final_boss_nameplate_accepts_ocr_punctuation_between_syllables(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("[13/13제3차원-보시", x=40, y=8, width=123),
            row("Lv95", x=465, y=27, width=34), row("뒤틀린극락:악", x=512, y=29, width=86))
    frame = du.KoreanFrame(auto)
    assert frame.stage() == du.Stage(13, 13, 3, "boss")
    assert frame.world_enemy()[0] == "Lv95뒤틀린극락악"


def test_korean_boss_joins_level_and_name_only_when_they_share_a_nameplate(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("Lv52", x=437, y=88, width=34),
            row("문지기금조각상", x=476, y=90, width=106),
            row("창조물작업대", x=480, y=160, width=100))
    name, position = du.KoreanFrame(auto).world_enemy()
    assert name == "Lv52문지기금조각상"
    assert position == pytest.approx((437 + 582) / 2048)
    set_ocr(auto, row("Lv52", x=437, y=88, width=34), row("문지기금조각상", x=476, y=130))
    assert du.KoreanFrame(auto).world_enemy() is None


def test_korean_boss_ignores_creation_bench_as_enemy_nameplate(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("창조물작업대", x=480, y=160, width=100))

    assert du.KoreanFrame(auto).world_enemy() is None


def test_korean_boss_ignores_resurrection_device_as_enemy_nameplate(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("부활장치", x=480, y=160, width=80))

    assert du.KoreanFrame(auto).world_enemy() is None


@pytest.mark.parametrize("text", ["당신의 기적을 선택하세요", "경이로운 기적을 선택하세요"])
def test_korean_boss_ignores_wish_selection_title_as_enemy_nameplate(task, text):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row(text, x=390, y=240, width=245))

    assert du.KoreanFrame(auto).world_enemy() is None

    # A selection title must not hide a real nameplate in the same OCR pass.
    set_ocr(auto, row(text, x=390, y=240, width=245),
            row("Lv79명부무관", x=462, y=92, width=126))
    assert du.KoreanFrame(auto).world_enemy()[0] == "Lv79명부무관"


def test_boss_resurrection_attempt_limits_persist_until_stage_changes(task):
    obj, _, _ = task
    obj.current_stage = "4/13|第1位面|boss"
    attempts = obj.korean_resurrection_attempt_state((0, 3))
    attempts["interactions"] = 2
    attempts["approaches"] = 8

    assert obj.korean_resurrection_attempt_state((0, 3)) is attempts
    assert obj.korean_resurrection_attempt_state((1, 3)) is attempts
    obj.current_stage = "5/13|第1位面|boss"
    assert obj.korean_resurrection_attempt_state((1, 3)) == {"interactions": 0, "approaches": 0}


def test_boss_saved_search_alternates_first_detour_for_same_room(task):
    obj, _, _ = task

    assert obj.next_korean_boss_detour_side((9, 13)) == "d"
    assert obj.next_korean_boss_detour_side((9, 13)) == "a"
    assert obj.next_korean_boss_detour_side((9, 13)) == "d"
    assert obj.next_korean_boss_detour_side((10, 13)) == "d"


def test_boss_resurrection_attempt_limits_use_stable_stage_key_across_search_passes(task):
    obj, _, _ = task
    obj.current_stage = ""
    key = ((4, 13), "boss")
    attempts = obj.korean_resurrection_attempt_state((0, 3), stage_key=key)
    attempts["approaches"] = 8

    assert obj.korean_resurrection_attempt_state((0, 3), stage_key=key) is attempts
    assert obj.korean_resurrection_attempt_state((0, 3), stage_key=((5, 13), "boss")) == {
        "interactions": 0, "approaches": 0,
    }


@pytest.mark.parametrize(("attempts", "allowed"), [
    ({"interactions": 0, "approaches": 0}, True),
    ({"interactions": 0, "approaches": 7}, True),
    ({"interactions": 0, "approaches": 8}, False),
    ({"interactions": 2, "approaches": 8}, False),
])
def test_blocked_resurrection_device_search_exhausts_by_approach_count(task, attempts, allowed):
    obj, _, _ = task

    assert obj.korean_resurrection_device_search_allowed(attempts) is allowed


def test_korean_world_interactable_target_reads_resurrection_device_prompt(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("부활 장치", x=640, y=410, width=90))

    assert du.KoreanFrame(auto).world_interactable_target() == "부활장치"


def test_korean_world_interactable_target_ignores_upper_hud_objective_text(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("부활 장치", x=35, y=250, width=100))

    frame = du.KoreanFrame(auto)
    assert frame.world_interactable_target() is None
    assert frame.world_interactable_target_position() is None


def test_korean_world_interactable_target_detects_device_in_letterboxed_viewport(task):
    from PIL import Image, ImageDraw

    _, auto, _ = task
    screenshot = Image.new("RGB", (1024, 1280), "black")
    ImageDraw.Draw(screenshot).rectangle((0, 286, 1023, 1054), fill=(30, 30, 30))
    auto.screenshot = screenshot
    set_ocr(auto, row("부활 장치", x=420, y=520, width=90))

    frame = du.KoreanFrame(auto)
    assert frame.world_interactable_target() == "부활장치"
    assert frame.world_interactable_target_position() == ("부활장치", 465)


def test_korean_world_interactable_target_keeps_left_clipped_device_near_hud(task):
    from PIL import Image, ImageDraw

    _, auto, _ = task
    screenshot = Image.new("RGB", (1024, 1280), "black")
    ImageDraw.Draw(screenshot).rectangle((0, 286, 1023, 1054), fill=(30, 30, 30))
    auto.screenshot = screenshot
    set_ocr(auto, row("활 장...", x=0, y=520, width=60))

    frame = du.KoreanFrame(auto)
    assert frame.world_interactable_target() == "부활장치"
    assert frame.world_interactable_target_position() == ("부활장치", 30)


def test_korean_world_interactable_target_recovers_left_clipped_label(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("활 장...", x=20, y=410, width=60))

    frame = du.KoreanFrame(auto)
    assert frame.world_interactable_target() == "부활장치"
    assert frame.world_interactable_target_position() == ("부활장치", 50)


def test_korean_world_interactable_target_prioritizes_objective_when_workbench_also_visible(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(
        auto,
        row("부활 장치", x=640, y=410, width=90),
        row("창조물 작업대", x=720, y=430, width=110),
    )

    assert du.KoreanFrame(auto).world_interactable_target() == "부활장치"
    assert du.KoreanFrame(auto).world_interactable_target_position() == ("부활장치", 685)


def test_korean_world_door_probe_covers_centered_exit_in_letterboxed_viewport():
    x, y, width, height = du.PROBES["world_door"].area
    label_x, label_y, label_width, label_height = du.KOREAN_WORLD_DOOR_LABEL

    # The door label and its interaction prompt span the centered door down to
    # the lower F prompt in the letterboxed viewport.
    assert x <= 0.50 <= x + width
    assert y <= 0.29 <= y + height
    assert y <= 0.67 <= y + height
    assert label_x <= 0.50 <= label_x + label_width
    assert label_y <= 0.29 <= label_y + label_height
    assert label_y <= 0.67 <= label_y + label_height


def test_korean_world_door_ocr_detects_centered_label(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1280), "black")
    # A 4:3 game viewport starts at row 256; put the label over the centered door.
    set_ocr(auto, row("어디로나 문", x=472, y=470, width=80))

    assert du.KoreanFrame(auto).find("world_door", "open")


def test_korean_boss_reacquires_before_approaching_and_confirms_combat(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )
    obj.detect_random_door = Mock(return_value=None)
    frame = Mock()
    frame.stage.return_value = du.Stage(9, 13, 2, "boss")
    frame.world_enemy.side_effect = [
        None, ("Lv52문지기금조각상", 0.75), ("Lv52문지기금조각상", 0.53), ("Lv52문지기금조각상", 0.51),
    ]
    obj.korean_frame = Mock(return_value=frame)
    battle = Mock(side_effect=[(False, None)] * 4 + [(True, True)])
    monkeypatch.setattr(du, "korean_battle_controls", battle)
    inputs = Mock()
    inputs.attach_mock(auto.press_mouse, "press_mouse")
    inputs.attach_mock(auto.press_key, "press_key")
    obj.process_korean_battle_approach(SimpleNamespace(_hWnd=42), inputs.turn_camera)

    assert inputs.mock_calls == [
        call.turn_camera(42, 640), call.turn_camera(42, 95), call.turn_camera(42, 0),
        call.press_key("w", 0.85), call.press_mouse(),
        call.turn_camera(42, 320), call.press_key("w", 0.48),
    ]
    assert obj.process_stage


def test_korean_boss_direction_marker_overrides_centered_enemy_nameplate(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )
    frame = Mock()
    frame.image = Image.new("RGB", (1024, 768))
    frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_enemy.return_value = ("Lv88나쁜꿈극단의오", 0.5)
    frame.world_event_progress.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    marker = Mock(side_effect=[0.20, None])
    monkeypatch.setattr(du, "korean_boss_target_marker", marker)
    boundary = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", boundary)
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=None))
    monkeypatch.setattr(du, "korean_battle_controls",
                        Mock(side_effect=[(False, None), (False, None), (True, True)]))
    movement = Mock()
    movement.attach_mock(Mock(return_value=True), "turn_camera")
    movement.attach_mock(auto.press_key, "move")
    movement.attach_mock(auto.press_mouse, "attack")

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=1), movement.turn_camera, station="boss",
        expected_progress=(4, 13),
    )

    assert movement.mock_calls == [
        call.turn_camera(1, -57), call.turn_camera(1, 0),
        call.move("w", 0.85), call.attack(),
    ]
    assert boundary.call_args_list[0].kwargs == {"target_x": 0.20 * frame.image.width}
    assert obj.process_stage


def test_korean_boss_keeps_scanning_when_saved_hud_is_missing_for_a_frame(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )
    obj.current_stage = "4/13|第1位面|boss"
    obj.restore_saved_boss_stage = Mock(return_value=None)
    obj.check_korean_boss_exit_candidate = Mock(return_value=False)
    frame = Mock()
    frame.truncated_boss_progress.return_value = None
    frame.stage.return_value = None
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = None
    frame.world_enemy.return_value = None
    frame.resolution = (1024, 768)
    frame.image = SimpleNamespace()
    obj.korean_frame = Mock(return_value=frame)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    monkeypatch.setattr(du, "korean_battle_controls", Mock(side_effect=[(False, None), (True, True)]))
    turn_camera = Mock(return_value=True)

    obj.process_korean_battle_approach(SimpleNamespace(_hWnd=42), turn_camera)

    turn_camera.assert_called_once_with(42, 640)
    assert du.KOREAN_WORLD_INTERACTABLE_AREA in obj.korean_frame.call_args.kwargs["areas"]


def test_korean_boss_interacts_with_resurrection_device_before_attack(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = "부활장치"
    frame.world_interactable_target_position.return_value = ("부활장치", 512)
    frame.resolution = (1024, 768)
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    auto.press_key.return_value = True
    monkeypatch.setattr(
        du, "korean_battle_controls",
        Mock(side_effect=[(False, False), (False, False), (True, True)]),
    )
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=42), Mock(return_value=True),
        station="boss", expected_station="boss", expected_progress=(4, 13),
    )

    auto.press_key.assert_called_once_with("f")
    auto.press_mouse.assert_not_called()
    assert obj.process_stage


def test_korean_boss_centers_resurrection_device_before_using_f_prompt(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = "부활장치"
    frame.world_interactable_target_position.side_effect = [
        ("부활장치", 302), ("부활장치", 512),
    ]
    frame.resolution = (1024, 768)
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    auto.press_key.return_value = True
    monkeypatch.setattr(
        du, "korean_battle_controls",
        lambda _image: (bool(auto.press_key.call_count), True),
    )
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )
    turn_camera = Mock(return_value=True)

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=42), turn_camera,
        station="boss", expected_station="boss", expected_progress=(4, 13),
    )

    turn_camera.assert_called_once_with(42, -78)
    auto.press_key.assert_called_once_with("f")


def test_korean_boss_approaches_visible_resurrection_device_when_not_in_interact_range(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = "부활장치"
    frame.world_interactable_target_position.return_value = ("부활장치", 600)
    frame.resolution = (1024, 768)
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=False)
    obj.process_event_stage = Mock()
    auto.press_key.return_value = False
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, False)))
    boundary_ahead = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", boundary_ahead)
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )

    error = obj.process_korean_battle_approach.__func__.__globals__["KoreanNavigationStalled"]
    with pytest.raises(error):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=42), Mock(return_value=True),
            station="boss", expected_station="boss", expected_progress=(4, 13),
        )

    auto.press_key.assert_any_call("w", 0.45)
    obj.process_event_stage.assert_not_called()
    auto.press_mouse.assert_not_called()
    approach_frame_call = next(
        call for call in obj.korean_frame.call_args_list if "areas" in call.kwargs
    )
    assert du.KOREAN_WORLD_INTERACTABLE_AREA in approach_frame_call.kwargs["areas"]
    boundary_ahead.assert_any_call(frame.image, target_x=600)


def test_korean_boss_search_does_not_treat_equation_count_as_an_objective(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = None
    frame.world_enemy.return_value = None
    frame.image = auto.screenshot
    frame.resolution = (1024, 768)
    obj.korean_frame = Mock(return_value=frame)
    obj.scan_korean_battle_exit = Mock(return_value=False)
    obj.detect_random_door = Mock(return_value=None)
    obj.check_korean_boss_exit_candidate = Mock(return_value=False)
    obj.process_event_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["time"],
        "sleep", lambda _duration: None,
    )
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )

    turn_camera = Mock(return_value=True)
    error = obj.process_korean_battle_approach.__func__.__globals__["KoreanSearchExhausted"]
    with pytest.raises(error):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=42), turn_camera, station="boss",
            expected_station="boss", expected_progress=(4, 13),
        )

    obj.process_event_stage.assert_not_called()
    assert turn_camera.call_count <= 9
    assert auto.press_mouse.call_count == 2
    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)


def test_korean_battle_search_side_steps_after_full_scan_and_forward_probes(task, monkeypatch):
    obj, auto, _ = task
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(3, 13, 1, "shop")
    frame.world_enemy.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)
    turn_camera = Mock(return_value=True)

    with pytest.raises(Exception, match="이름표 또는 전투 진입"):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=42), turn_camera,
            station="battle", expected_station="shop",
        )

    moves = auto.press_key.call_args_list
    assert moves[:6] == [
        call("d", 1.1), call("s", 1.8), call("w", 2.0),
        call("a", 1.1), call("s", 1.8), call("w", 2.0),
    ]
    assert turn_camera.call_count >= 8


def test_boss_navigation_uses_known_progress_when_hud_station_suffix_is_truncated(
        task, tmp_path, monkeypatch):
    obj, auto, _ = task
    globals_ = obj.load_korean_stage_timer.__globals__
    timer_file = tmp_path / "stage.json"
    timer_file.write_text(json.dumps({"stage": "4/13|1|boss", "started_at": 1234.5}), encoding="utf-8")
    monkeypatch.setitem(globals_, "KOREAN_STAGE_TIMER_FILE", timer_file)
    frame = Mock()
    frame.stage.return_value = None
    frame.truncated_boss_progress.return_value = None
    frame.rows = [(((20, 10), (180, 32)), ("[4[13제1차", 0.45))]
    frame.world_enemy.return_value = None
    frame.image = auto.screenshot
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=None)
    obj.check_korean_boss_exit_candidate = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: None)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["time"],
        "sleep", lambda _duration: None,
    )
    turn_camera = Mock(return_value=True)

    with pytest.raises(Exception, match="적과 통과 가능한 출구를 모두 찾지 못했습니다"):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=42), turn_camera, station="boss",
            expected_station="boss", expected_progress=(4, 13),
        )

    frame.stage.assert_not_called()
    frame.truncated_boss_progress.assert_not_called()
    turn_camera.assert_called()
    auto.press_key.assert_any_call("w", 0.65)


def test_korean_battle_search_advances_and_attacks_after_clearing_laser(task, monkeypatch):
    obj, auto, _ = task
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(3, 13, 1, "shop")
    frame.world_enemy.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.route_around_korean_boundary = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_battle_controls",
                        lambda _image: (bool(auto.press_mouse.call_count), True))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: True)
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["time"],
        "sleep", lambda _duration: None,
    )

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=42), Mock(return_value=True),
        station="battle", expected_station="shop",
    )

    obj.route_around_korean_boundary.assert_called()
    auto.press_key.assert_any_call("w", 1.25)
    auto.press_mouse.assert_called_once()
    assert obj.process_stage


def test_korean_battle_search_tries_w_after_both_laser_sides_fail(task, monkeypatch):
    obj, auto, _ = task
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    frame = Mock()
    frame.stage.return_value = du.Stage(3, 13, 1, "shop")
    frame.world_enemy.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.route_around_korean_boundary = Mock(return_value=False)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: True)
    monkeypatch.setattr(
        obj.process_korean_battle_approach.__func__.__globals__["time"],
        "sleep", lambda _duration: None,
    )

    with pytest.raises(Exception, match="이름표 또는 전투 진입"):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=42), Mock(return_value=True),
            station="battle", expected_station="shop",
        )

    # A pair of failed probes must be followed by backing out and
    # reorienting before another probe. The bounded scan makes four passes.
    assert auto.press_key.call_args_list == [
        call("w", 1.25), call("w", 1.25), call("s", 1.8), call("w", 2.0),
    ] * 4
    assert auto.press_mouse.call_count == 4
    assert not obj.process_stage
    assert obj.route_around_korean_boundary.call_count == 16


def test_korean_battle_uses_original_approach_and_releases_movement(task):
    obj, auto, _ = task
    cfg = obj.process_battle_stage.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    cfg.weekly_divergent_stable_mode = False
    obj.interact_prompt = Mock(return_value=False)
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.stage_visible = Mock(return_value=False)
    auto.find_element.return_value = ((360, 40), (370, 56))

    obj.check_stage(du.Stage(3, 13, 1, "battle"))

    assert [call.args for call in auto.press_key_down.call_args_list] == [("w",), ("shift",)]
    assert [call.args for call in auto.press_key_up.call_args_list] == [("w",), ("shift",)]
    auto.press_mouse.assert_called_once()
    assert obj.process_stage


def test_resumed_korean_battle_records_progress_for_followup_exit_tracking(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.current_stage = ""
    obj.process_stage = True
    obj.process_battle_stage_finish = Mock()

    obj.check_stage(du.Stage(5, 13, 2, "battle"))

    assert obj._korean_post_battle_progress == (5, 13)
    obj.process_battle_stage_finish.assert_called_once()


def test_korean_battle_exit_scans_before_approaching_a_detected_door(task, monkeypatch):
    obj, auto, _ = task
    globals_ = obj.scan_korean_battle_exit.__func__.__globals__
    window = SimpleNamespace(_hWnd=42)
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(get_window=lambda _: window))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    auto.input_handler = SimpleNamespace(turn_camera=Mock(return_value=True))
    obj.detect_random_door = Mock(side_effect=[None, ((350, 100), (650, 700))])
    obj.process_random_door = Mock(return_value=True)

    assert obj.scan_korean_battle_exit()
    assert auto.input_handler.turn_camera.call_args_list == [call(42, 1280), call(42, 1280)]
    assert auto.take_screenshot.call_count == 2
    assert obj.detect_random_door.call_args_list == [call(threshold=0.01), call(threshold=0.01)]
    obj.process_random_door.assert_called_once_with(initial_result=((350, 100), (650, 700)))


def test_korean_exit_scan_preserves_position_after_clearing_a_red_boundary(task, monkeypatch):
    obj, auto, _ = task
    globals_ = obj.scan_korean_battle_exit.__func__.__globals__
    window = SimpleNamespace(_hWnd=42)
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(get_window=lambda _: window))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    auto.input_handler = SimpleNamespace(turn_camera=Mock(return_value=True))
    door = ((350, 100), (650, 700))
    obj.detect_random_door = Mock(return_value=door)

    def clear_route(**_kwargs):
        obj._korean_boundary_route_cleared_at = 10.0
        return False

    obj.process_random_door = Mock(side_effect=clear_route)

    assert not obj.scan_korean_battle_exit()
    auto.input_handler.turn_camera.assert_called_once_with(42, 1280)
    auto.press_key.assert_not_called()
    obj.process_random_door.assert_called_once_with(initial_result=door)


def test_korean_battle_exit_rescans_from_new_positions_when_walls_block_sight(task, monkeypatch):
    obj, auto, _ = task
    globals_ = obj.scan_korean_battle_exit.__func__.__globals__
    window = SimpleNamespace(_hWnd=42)
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(get_window=lambda _: window))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    auto.input_handler = SimpleNamespace(turn_camera=Mock(return_value=True))
    obj.detect_random_door = Mock(return_value=None)
    obj.process_random_door = Mock()

    assert not obj.scan_korean_battle_exit()
    assert auto.input_handler.turn_camera.call_count == 12
    assert auto.press_key.call_args_list == [call("s", 0.55), call("d", 0.55)]
    assert auto.take_screenshot.call_count == 12
    obj.process_random_door.assert_not_called()


def test_korean_battle_finish_scans_all_camera_directions_first(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "4/13|第一位面|首领"
    cfg = obj.process_battle_stage_finish.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    obj.scan_korean_battle_exit = Mock(return_value=True)
    obj.interact_prompt = Mock(return_value=False)

    obj.process_battle_stage_finish()

    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.01)
    obj.interact_prompt.assert_not_called()


def test_korean_post_battle_tracks_visible_door_while_room_counter_is_unchanged(task):
    obj, _, _ = task
    obj._korean_post_battle_progress = (9, 13)
    obj.detect_korean_world_enemy = Mock(return_value=None)
    progress_frame = Mock()
    progress_frame.world_event_progress.return_value = (3, 3)
    obj.korean_frame = Mock(return_value=progress_frame)
    door = ((300, 700), (520, 1040))
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=False)

    assert not obj.follow_korean_post_battle_exit(du.Stage(9, 13, 2, "boss"))
    obj.process_random_door.assert_called_once_with(initial_result=door)


def test_korean_post_battle_handles_remaining_world_enemy_before_exit(task):
    obj, _, _ = task
    stage = du.Stage(5, 13, 2, "battle")
    obj._korean_post_battle_progress = stage.progress
    obj.detect_korean_world_enemy = Mock(return_value=("Lv79반물질군단", 0.68))
    obj.process_battle_stage = Mock()
    obj.detect_random_door = Mock()

    assert obj.follow_korean_post_battle_exit(stage)

    obj.process_battle_stage.assert_called_once_with(
        station_override="battle", expected_station="battle", expected_progress=(5, 13),
    )
    obj.detect_random_door.assert_not_called()


def test_korean_walk_room_retries_exit_and_throttles_scans(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    door = ((420, 160), (560, 340))
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=False)
    obj.pass_korean_walk_exit = Mock(return_value=False)
    obj.scan_korean_battle_exit = Mock(return_value=False)

    assert not obj.retry_korean_walk_exit(stage)
    assert not obj.retry_korean_walk_exit(stage)

    obj.detect_random_door.assert_called_once_with(threshold=0.30)
    obj.process_random_door.assert_called_once_with(initial_result=door)
    obj.pass_korean_walk_exit.assert_called_once_with(stage)
    obj.scan_korean_battle_exit.assert_not_called()


def test_korean_walk_room_scans_when_no_door_candidate(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    obj.detect_random_door = Mock(return_value=None)
    obj.scan_korean_battle_exit = Mock(return_value=True)
    obj.process_random_door = Mock()
    after = Mock()
    after.is_route_selection.return_value = False
    after.find.return_value = None
    after.stage.return_value = stage
    obj.korean_frame = Mock(return_value=after)
    obj.has_stage_changed = Mock(return_value=False)

    assert not obj.retry_korean_walk_exit(stage)
    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    obj.detect_random_door.assert_called_once_with(threshold=0.30)
    obj.process_random_door.assert_not_called()


def test_korean_walk_scan_requires_visible_transition(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    obj.detect_random_door = Mock(return_value=None)
    obj.scan_korean_battle_exit = Mock(return_value=True)
    after = Mock()
    after.is_route_selection.return_value = True
    obj.korean_frame = Mock(return_value=after)

    assert obj.retry_korean_walk_exit(stage)


def test_korean_walk_door_return_value_requires_visible_stage_change(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    door = ((420, 160), (560, 340))
    after = Mock()
    after.is_route_selection.return_value = False
    after.find.return_value = None
    after.stage.return_value = stage
    obj.detect_random_door = Mock(return_value=door)
    obj.process_random_door = Mock(return_value=True)
    obj.pass_korean_walk_exit = Mock(return_value=False)
    obj.korean_frame = Mock(return_value=after)
    obj.has_stage_changed = Mock(return_value=False)

    assert not obj.retry_korean_walk_exit(stage)
    obj.process_random_door.assert_called_once_with(initial_result=door)
    obj.pass_korean_walk_exit.assert_called_once_with(stage)
    obj.korean_frame.assert_called_once_with()


def test_korean_walk_exit_tries_forward_and_interact_after_fails(task):
    obj, auto, _ = task
    services = obj.pass_korean_walk_exit.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    obj.has_stage_changed = Mock(side_effect=[False, True])

    assert obj.pass_korean_walk_exit(du.Stage(3, 13, 1, "shop"))
    assert [call.args for call in auto.press_key.call_args_list] == [("w", 0.85), ("f",)]


@pytest.mark.parametrize(("enemy", "progress", "handler"), [
    (('유적 마법사', 0.5), (0, 3), "battle"),
    (('유적 마법사', 0.5), None, "battle"),
    (None, (0, 3), "none"),
])
def test_korean_walk_room_uses_visible_enemy_not_equation_count(task, enemy, progress, handler):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    frame = Mock()
    frame.world_enemy.return_value = enemy
    obj.process_battle_stage = Mock()
    obj.process_event_stage = Mock()

    result = obj.process_korean_walk_objective(stage, frame, 123.0)
    if handler == "battle":
        obj.process_battle_stage.assert_called_once_with(
            station_override="battle", expected_station=stage.station,
            expected_progress=stage.progress,
        )
        obj.process_event_stage.assert_not_called()
    else:
        assert not result
        obj.process_battle_stage.assert_not_called()
        obj.process_event_stage.assert_not_called()


def test_korean_walk_room_hud_counter_and_name_do_not_start_event_or_combat(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    frame = Mock()
    frame.world_event_progress.return_value = (3, 4)
    frame.world_enemy.return_value = None
    frame.resolution = (1024, 768)
    frame.rows = [
        (((80, 130), (180, 130), (180, 145), (80, 145)), ("유적 마법사", 0.99)),
    ]
    obj.process_battle_stage = Mock()
    obj.process_event_stage = Mock()

    assert not obj.process_korean_walk_objective(stage, frame, 123.0)
    obj.process_event_stage.assert_not_called()
    obj.process_battle_stage.assert_not_called()


def test_final_boss_uses_visible_world_nameplate_before_exit_search(task):
    obj, _, _ = task
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.world_enemy.return_value = ("황금 피기 기억 정령", 0.52)
    obj.process_battle_stage = Mock()

    assert obj.process_korean_final_boss_enemy(stage, frame)

    obj.process_battle_stage.assert_called_once_with(
        station_override="boss", expected_station="boss", expected_progress=(13, 13),
    )


def test_final_boss_without_visible_nameplate_keeps_searching_exit(task):
    obj, _, _ = task
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.world_enemy.return_value = None
    obj.process_battle_stage = Mock()

    assert not obj.process_korean_final_boss_enemy(stage, frame)
    obj.process_battle_stage.assert_not_called()


def test_resumed_final_boss_attempts_one_search_even_without_nameplate(task):
    obj, _, _ = task
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.world_enemy.return_value = None
    obj._korean_saved_boss_restored = True
    obj.process_battle_stage = Mock()

    assert obj.process_korean_final_boss_enemy(stage, frame)
    assert obj._korean_final_boss_approach_attempted
    obj.process_battle_stage.assert_called_once_with(
        station_override="boss", expected_station="boss", expected_progress=(13, 13),
    )


def test_final_boss_target_marker_retries_combat_search_after_initial_approach(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(13, 13, 3, "boss")
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.image.size = (1024, 768)
    obj._korean_final_boss_approach_attempted = True
    obj.process_battle_stage = Mock()
    monkeypatch.setattr(du, "korean_boss_target_marker", Mock(return_value=0.82))

    assert obj.process_korean_final_boss_enemy(stage, frame)

    du.korean_boss_target_marker.assert_called_once_with(frame.image)
    obj.process_battle_stage.assert_called_once_with(
        station_override="boss", expected_station="boss", expected_progress=(13, 13),
    )


def test_korean_walk_room_checks_battle_after_two_rejected_exit_attempts(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    frame = Mock()
    frame.world_event_progress.return_value = None
    frame.world_enemy.return_value = None
    obj._korean_door_attempts = (stage.progress, 2)
    obj.process_battle_stage = Mock()

    obj.process_event_stage = Mock()
    assert obj.process_korean_walk_objective(stage, frame, 123.0)
    obj.process_battle_stage.assert_not_called()
    obj.process_event_stage.assert_called_once_with(
        last_progress=123.0, station_override=stage.station,
        skip_exit_candidates=False,
    )


def test_korean_walk_room_ignores_equation_counter_and_unverified_hud_name(task):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    frame = Mock()
    frame.world_event_progress.return_value = None
    frame.world_enemy.return_value = None
    frame.resolution = (1920, 1080)
    frame.rows = [
        (((310, 360), (470, 360), (470, 390), (310, 390)), ("유적마법사", 0.96)),
        (((35, 250), (70, 250), (70, 270), (35, 270)), ("0/1", 0.93)),
    ]
    obj.process_battle_stage = Mock()
    obj.process_event_stage = Mock()

    assert not obj.process_korean_walk_objective(stage, frame, 123.0)
    obj.process_event_stage.assert_not_called()
    obj.process_battle_stage.assert_not_called()


def test_korean_reward_room_engages_a_visible_enemy_independent_of_equations(task):
    obj, _, _ = task
    stage = du.Stage(8, 13, 2, "reward")
    frame = Mock()
    frame.world_event_progress.return_value = (1, 3)
    frame.world_enemy.return_value = ("Lv95적", 0.5)
    obj.process_battle_stage = Mock()

    assert obj.process_korean_reward_enemy(stage, frame)

    obj.process_battle_stage.assert_called_once_with(
        station_override="battle", expected_station="reward",
        expected_progress=stage.progress,
    )


@pytest.mark.parametrize(("progress", "enemy", "engage"), [
    ((3, 3), ("Lv95적", 0.5), True),
    ((1, 3), None, False),
    ((0, 3), ("Lv95적", 0.5), True),
])
def test_korean_reward_combat_uses_visible_enemy_not_equation_count(task, progress, enemy, engage):
    obj, _, _ = task
    frame = Mock()
    frame.world_event_progress.return_value = progress
    frame.world_enemy.return_value = enemy
    obj.process_battle_stage = Mock()

    assert obj.process_korean_reward_enemy(du.Stage(8, 13, 2, "reward"), frame) is engage
    if engage:
        obj.process_battle_stage.assert_called_once()
    else:
        obj.process_battle_stage.assert_not_called()


def test_korean_post_battle_door_tracking_requires_matching_battle_progress(task):
    obj, _, _ = task
    obj._korean_post_battle_progress = (8, 13)
    obj.detect_random_door = Mock()

    assert not obj.follow_korean_post_battle_exit(du.Stage(9, 13, 2, "boss"))
    obj.detect_random_door.assert_not_called()


@pytest.mark.parametrize(("legacy_station", "station"), [
    ("事件", "event"), ("战斗", "battle"), ("精英", "elite"), ("休整", "rest"),
])
def test_korean_navigation_reenters_same_saved_stage_once(task, legacy_station, station, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = f"10/13|第三位面|{legacy_station}"
    obj.process_stage = True
    obj.stage_finish = True
    auto.press_key.return_value = True
    auto.click_element_with_pos.return_value = True
    menu = Mock()
    menu.find.return_value = None
    menu.leave_confirmation_buttons.return_value = None
    one_attempt = [
        [(None, ("차분화 우주 일반 연산", 0.99))],
        [(None, ("종료 및 결산", 0.99))],
        [(((10, 10), (20, 10), (20, 20), (10, 20)), ("나가기", 0.99))],
    ]
    menu.in_area.side_effect = one_attempt * 11
    lobby = Mock()
    lobby.find.side_effect = lambda group, *_args: ("mode_page", (1, 1)) if group == "mode_page" else None
    lobby.leave_confirmation_buttons.return_value = None
    obj.korean_frame = Mock(side_effect=lambda **kw: menu if kw.get("areas") else lobby)
    obj.continue_korean_saved_run = Mock(return_value=du.Stage(10, 13, 3, station))
    controller = SimpleNamespace(switch_to_game=Mock(return_value=True))
    monkeypatch.setitem(sys.modules, "module.game", SimpleNamespace(
        get_game_controller=lambda: controller,
    ))
    recovered = set()

    for attempt in range(4):
        obj.current_stage = f"10/13|第三位面|{legacy_station}"
        obj._korean_navigation_stage_started_at = (
            obj.recover_korean_navigation.__func__.__globals__["time"].monotonic()
            - obj.recover_korean_navigation.__func__.__globals__["KOREAN_NAVIGATION_TIMEOUT"] - 1
        )
        obj.recover_korean_navigation(recovered, f"탐색 정체 {attempt + 1}")
        assert not obj.current_stage
        assert not obj.process_stage and not obj.stage_finish

    with pytest.raises(RuntimeError, match="탐사 진도를 보존"):
        obj.current_stage = f"10/13|第三位面|{legacy_station}"
        obj._korean_navigation_stage_started_at = (
            obj.recover_korean_navigation.__func__.__globals__["time"].monotonic()
            - obj.recover_korean_navigation.__func__.__globals__["KOREAN_NAVIGATION_TIMEOUT"] - 1
        )
        obj.recover_korean_navigation(recovered, "같은 구역 정체")
    assert auto.press_key.call_count == 4
    assert auto.press_key.call_args_list == [call("esc", wait_time=0.55)] * 4
    assert controller.switch_to_game.call_args_list == [call(force=True)] * 4
    assert auto.click_element_with_pos.call_count == 4
    assert obj.continue_korean_saved_run.call_count == 4
    assert obj._korean_boundary_detours == 0


def test_korean_navigation_accepts_native_station_id_after_saved_resume(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "8/13|2|reward"
    auto.press_key.return_value = True
    auto.click_element_with_pos.return_value = True
    menu = Mock()
    menu.in_area.side_effect = [
        [(None, ("차분화 우주 일반 연산", 0.99))],
        [(None, ("종료 및 결산", 0.99))],
        [(((10, 10), (20, 10), (20, 20), (10, 20)), ("나가기", 0.99))],
    ]
    menu.leave_confirmation_buttons.return_value = None
    lobby = Mock()
    lobby.leave_confirmation_buttons.return_value = None
    lobby.find.side_effect = lambda group, *_: ("mode_page", (1, 1)) if group == "mode_page" else None
    obj.korean_frame = Mock(side_effect=lambda **kw: menu if kw.get("areas") else lobby)
    obj.continue_korean_saved_run = Mock(return_value=du.Stage(8, 13, 2, "reward"))
    controller = SimpleNamespace(switch_to_game=Mock(return_value=True))
    monkeypatch.setitem(sys.modules, "module.game", SimpleNamespace(
        get_game_controller=lambda: controller,
    ))

    assert obj.reload_korean_stage()


def test_reload_korean_stage_uses_only_the_deferred_purchase_event_choice(task, monkeypatch):
    obj, auto, _ = task
    auto.press_key.return_value = True
    auto.click_element_with_pos.return_value = True
    deferred_position = ((700, 250), (920, 275))
    before = Mock()
    before.deferred_purchase_event_choice.return_value = deferred_position
    before.leave_confirmation_buttons.return_value = {}
    after_choice = Mock()
    after_choice.deferred_purchase_event_choice.return_value = None
    after_choice.leave_confirmation_buttons.return_value = {}
    menu = Mock()
    menu.deferred_purchase_event_choice.return_value = None
    menu.leave_confirmation_buttons.return_value = {}
    menu.in_area.side_effect = [
        [(None, ("차분화 우주 일반 연산", 0.99))],
        [(None, ("종료 및 결산", 0.99))],
        [(((700, 651), (800, 651), (800, 680), (700, 680)), ("나가기", 0.99))],
    ]
    lobby = Mock()
    lobby.leave_confirmation_buttons.return_value = {}
    lobby.find.side_effect = lambda group, *_args: ("mode_page", (1, 1)) if group == "mode_page" else None
    obj.korean_frame = Mock(side_effect=[before, after_choice, menu, lobby])
    obj.current_stage = "11/13|3|event"
    obj.continue_korean_saved_run = Mock(return_value=du.Stage(11, 13, 3, "event"))
    controller = SimpleNamespace(switch_to_game=Mock(return_value=True))
    monkeypatch.setitem(sys.modules, "module.game", SimpleNamespace(
        get_game_controller=lambda: controller,
    ))
    monkeypatch.setattr(obj.reload_korean_stage.__globals__["time"], "sleep", lambda _seconds: None)

    assert obj.reload_korean_stage()
    assert auto.click_element_with_pos.call_args_list == [
        call(deferred_position), call(((700, 651), (800, 680))),
    ]
    obj.continue_korean_saved_run.assert_called_once()


def test_korean_navigation_recovery_defers_while_battle_is_active(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "8/13|第二位面|精英"
    obj.reload_korean_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (True, True))

    obj.recover_korean_navigation(set(), "정체 확인")

    obj.reload_korean_stage.assert_not_called()
    assert obj.current_stage == "8/13|第二位面|精英"


def test_korean_navigation_recovery_finishes_pending_wish_before_reentering(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "5/13|2|battle"
    obj._korean_navigation_stage_started_at = 1
    first, after = Mock(), Mock()
    first.find.side_effect = lambda area, label=None: ("wish", (1, 1)) if (area, label) == ("title", "wish") else None
    after.find.return_value = None
    obj.korean_frame = Mock(side_effect=[first, after])
    obj.process_wish = Mock()
    obj.save_korean_stage_timer = Mock()
    obj.reload_korean_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(obj.recover_korean_navigation.__func__.__globals__["time"], "monotonic", lambda: 1000)

    obj.recover_korean_navigation(set(), "12분 동안 같은 구역 정체")

    obj.process_wish.assert_called_once_with()
    obj.save_korean_stage_timer.assert_called_once_with("5/13|2|battle")
    obj.reload_korean_stage.assert_not_called()
    assert obj._korean_navigation_stage_started_at == 1000


def test_korean_navigation_recovery_finishes_pending_station_card_before_reentering(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "5/13|2|battle"
    obj._korean_navigation_stage_started_at = 1
    pending, after = Mock(), Mock()
    pending.find.side_effect = lambda area, label=None: (
        ("station_card", (1, 1)) if (area, label) == ("title", "station_card") else None
    )
    after.find.return_value = None
    obj.korean_frame = Mock(side_effect=[pending, after])
    obj.check_title = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.reload_korean_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"], "monotonic", lambda: 1000,
    )

    obj.recover_korean_navigation(set(), "12분 동안 같은 구역 정체")

    obj.check_title.assert_called_once_with(pending)
    obj.reload_korean_stage.assert_not_called()
    obj.save_korean_stage_timer.assert_called_once_with("5/13|2|battle")
    assert obj._korean_navigation_stage_started_at == 1000


def test_korean_navigation_recovery_advances_open_event_before_reentering(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "6/13|2|reward"
    obj._korean_navigation_stage_started_at = 1
    event, still_event = Mock(), Mock()
    event.is_event.return_value = True
    still_event.is_event.return_value = True
    obj.korean_frame = Mock(side_effect=[event, still_event])
    obj.check_title = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.reload_korean_stage = Mock()
    recovery_globals = obj.recover_korean_navigation.__func__.__globals__
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(recovery_globals["du_observer"], "verify_room_once", lambda: False)
    monkeypatch.setattr(recovery_globals["time"], "monotonic", lambda: 1000)

    obj.recover_korean_navigation(set(), "12분 동안 같은 구역 정체")

    obj.check_title.assert_called_once_with(event)
    obj.reload_korean_stage.assert_not_called()
    obj.save_korean_stage_timer.assert_called_once_with("6/13|2|reward")
    auto.press_key.assert_not_called()
    assert obj._korean_navigation_stage_started_at == 1000


def test_korean_navigation_recovery_waits_for_fifteen_minutes_outside_combat(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "3/13|第一位面|商店"
    obj._korean_navigation_stage_started_at = 100
    obj._korean_boundary_detours = 4
    obj._korean_boundary_preferred_side = "d"
    obj.reload_korean_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"],
        "monotonic", lambda: 500,
    )

    obj.recover_korean_navigation(set(), "레이저 우회 실패")

    obj.reload_korean_stage.assert_not_called()
    assert obj._korean_boundary_detours == 0
    assert obj._korean_boundary_preferred_side == "a"


def test_korean_navigation_recovery_uses_observed_stage_when_current_stage_is_empty(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(3, 13, 1, "shop")
    obj.current_stage = ""
    obj._korean_navigation_stage_started_at = 1
    obj.korean_frame = Mock(return_value=Mock())
    obj.reload_korean_stage = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"],
        "monotonic", lambda: obj._korean_navigation_stage_started_at + 901,
    )

    obj.recover_korean_navigation(set(), "사건 목표 정체", stage=stage)

    obj.reload_korean_stage.assert_called_once_with()
    obj.save_korean_stage_timer.assert_called_once_with("3/13|第1位面|商店")
    obj.save_korean_retry_attempt.assert_called_once_with("3/13|第1位面|商店", 1)
    assert not obj.current_stage


@pytest.mark.parametrize("reload_result", [True, False, "battle_resumed"])
def test_sleeping_door_checkpoint_is_rechecked_only_after_verified_reload(task, monkeypatch, reload_result):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_navigation_stage_started_at = 1
    checkpoint = (((5, 13), 2, "event"), None)
    obj._korean_sleeping_door_checkpoint = checkpoint
    obj._korean_sleeping_door_suppressed = True
    obj._korean_event_door_retry_at = 999
    frame = Mock()
    frame.is_event.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.reload_korean_stage = Mock(return_value=reload_result)
    obj.load_korean_retry_attempt = Mock(return_value=2)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(obj.recover_korean_navigation.__func__.__globals__["time"],
                        "monotonic", lambda: 1000)

    if reload_result is False:
        with pytest.raises(RuntimeError):
            obj.recover_korean_navigation(set(), "사건 목표 정체")
    else:
        obj.recover_korean_navigation(set(), "사건 목표 정체")

    if reload_result is True:
        assert obj._korean_sleeping_door_checkpoint is None
        assert not obj._korean_sleeping_door_suppressed
        assert obj._korean_event_door_retry_at == 0
        obj.save_korean_retry_attempt.assert_called_once_with("5/13|第二位面|事件", 3)
    else:
        assert obj._korean_sleeping_door_checkpoint == checkpoint
        assert obj._korean_sleeping_door_suppressed
        obj.save_korean_retry_attempt.assert_not_called()


def test_korean_navigation_recovery_stops_after_persisted_retry_limit(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "6/13|2|shop"
    obj._korean_navigation_stage_started_at = 1
    obj.korean_frame = Mock(return_value=Mock())
    obj.load_korean_retry_attempt = Mock(return_value=4)
    obj.reload_korean_stage = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"],
        "monotonic", lambda: 1000,
    )

    with pytest.raises(RuntimeError, match="현재 탐사 진도를 보존하고 중지합니다"):
        obj.recover_korean_navigation(set(), "반복 구역 정체")

    obj.reload_korean_stage.assert_not_called()
    obj.load_korean_retry_attempt.assert_called_once_with((6, 13), "shop")


@pytest.mark.parametrize("objective", [None, (0, 3)])
@pytest.mark.parametrize("previous_attempts", [4, 31])
def test_korean_battle_stall_stops_at_persisted_limit(task, monkeypatch, objective, previous_attempts):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|战斗"
    obj._korean_navigation_stage_started_at = 1
    frame = Mock()
    frame.world_event_progress.return_value = objective
    obj.korean_frame = Mock(return_value=frame)
    obj.load_korean_retry_attempt = Mock(return_value=previous_attempts)
    obj.reload_korean_stage = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"],
        "monotonic", lambda: 1000,
    )

    with pytest.raises(RuntimeError, match=f"5/13 구역에서 저장 재진입을 {previous_attempts}회"):
        obj.recover_korean_navigation(set(), "전투를 제외하고 같은 구역에 12분 머물러 저장 지점에서 재시도합니다.")

    obj.reload_korean_stage.assert_not_called()
    obj.save_korean_retry_attempt.assert_not_called()
    assert obj.current_stage == "5/13|第二位面|战斗"


@pytest.mark.parametrize(("previous_attempts", "blocked"), [(0, False), (4, True)])
def test_confirmed_boundary_blockage_respects_cap_and_counts_only_verified_reload(
        task, monkeypatch, previous_attempts, blocked):
    obj, _, _ = task
    stage = "2/13|1|elite"
    obj.current_stage = stage
    obj._korean_navigation_stage_started_at = 900
    obj.korean_frame = Mock(return_value=Mock())
    obj.load_korean_retry_attempt = Mock(return_value=previous_attempts)
    obj.reload_korean_stage = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    recovery_globals = obj.recover_korean_navigation.__func__.__globals__
    error = recovery_globals["KoreanBoundaryBlocked"]("both sides blocked")
    monkeypatch.setattr(recovery_globals["time"], "monotonic", lambda: 1000)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))
    recovered_stages = set()

    if blocked:
        with pytest.raises(RuntimeError, match="2/13 구역에서 저장 재진입을 4회"):
            obj.recover_korean_navigation(recovered_stages, error)
        obj.reload_korean_stage.assert_not_called()
        assert stage not in recovered_stages
        assert not obj._korean_recovery_attempts
        obj.save_korean_retry_attempt.assert_not_called()
    else:
        obj.recover_korean_navigation(recovered_stages, error)
        assert stage in recovered_stages
        obj.reload_korean_stage.assert_called_once_with()
        obj.save_korean_retry_attempt.assert_called_once_with(stage, 1)
        assert obj._korean_recovery_attempts[stage] == 1


@pytest.mark.parametrize("reload_result", [False, "battle_resumed"])
def test_unconfirmed_reload_does_not_spend_saved_reentry_attempt(task, monkeypatch, reload_result):
    obj, _, _ = task
    stage = "2/13|1|event"
    obj.current_stage = stage
    obj._korean_navigation_stage_started_at = 1
    obj.korean_frame = Mock(return_value=Mock())
    obj.load_korean_retry_attempt = Mock(return_value=2)
    obj.reload_korean_stage = Mock(return_value=reload_result)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(obj.recover_korean_navigation.__func__.__globals__["time"], "monotonic", lambda: 1000)
    recovered = set()

    if reload_result is False:
        with pytest.raises(RuntimeError, match="저장 후 나가기"):
            obj.recover_korean_navigation(recovered, "정체")
    else:
        obj.recover_korean_navigation(recovered, "정체")

    assert not recovered
    assert not getattr(obj, "_korean_recovery_attempts", {})
    obj.save_korean_retry_attempt.assert_not_called()


@pytest.mark.parametrize("previous_attempts", [0, 4])
def test_exhausted_elite_search_reenters_immediately_within_limit(task, monkeypatch, previous_attempts):
    obj, _, _ = task
    obj.current_stage = "2/13|1|elite"
    obj._korean_door_locked = True
    obj._korean_door_probed_stage = ((2, 13), 0)
    obj._korean_post_battle_door_rejected_progress = (2, 13)
    obj._korean_post_battle_objective_retry_at = 1005
    obj._korean_navigation_stage_started_at = 900
    obj.korean_frame = Mock(return_value=Mock())
    obj.load_korean_retry_attempt = Mock(return_value=previous_attempts)
    obj.reload_korean_stage = Mock(return_value=True)
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    recovery_globals = obj.recover_korean_navigation.__func__.__globals__
    error = recovery_globals["KoreanSearchExhausted"]("search exhausted")
    monkeypatch.setattr(recovery_globals["time"], "monotonic", lambda: 1000)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))

    if previous_attempts:
        with pytest.raises(RuntimeError, match="현재 탐사 진도를 보존하고 중지합니다"):
            obj.recover_korean_navigation(set(), error)
        obj.reload_korean_stage.assert_not_called()
    else:
        obj.recover_korean_navigation(set(), error)
        obj.reload_korean_stage.assert_called_once_with()
        obj.save_korean_retry_attempt.assert_called_once_with("2/13|1|elite", 1)
        assert not obj._korean_door_locked
        assert obj._korean_door_probed_stage is None
        assert obj._korean_post_battle_door_rejected_progress is None
        assert obj._korean_post_battle_objective_retry_at == 0.0


def test_korean_navigation_recovery_keeps_room_when_confirmation_only_closes_workbench(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "4/13|1|boss"
    obj._korean_navigation_stage_started_at = 1
    obj.korean_frame = Mock(return_value=Mock())
    obj.reload_korean_stage = Mock(return_value="workbench_closed")
    obj.save_korean_stage_timer = Mock()
    obj.save_korean_retry_attempt = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(
        obj.recover_korean_navigation.__func__.__globals__["time"],
        "monotonic", lambda: 1000,
    )

    obj.recover_korean_navigation(set(), "작업대 정체", resume_exit=True)

    obj.save_korean_stage_timer.assert_called_once_with("4/13|1|boss")
    obj.save_korean_retry_attempt.assert_not_called()
    assert not obj.current_stage
    assert obj.process_stage
    assert not obj.stage_finish


def test_korean_stage_timer_survives_process_restart(task, tmp_path, monkeypatch):
    obj, _, _ = task
    globals_ = obj.load_korean_stage_timer.__globals__
    monkeypatch.setitem(globals_, "KOREAN_STAGE_TIMER_FILE", tmp_path / "stage.json")
    obj.save_korean_stage_timer("3/13|1|shop", 1234.5)

    assert obj.load_korean_stage_timer("3/13|1|shop") == 1234.5
    assert obj.load_korean_stage_timer("4/13|1|shop") is None


def test_new_korean_selection_screen_counts_once_as_stage_progress(task):
    obj, _, _ = task
    selection = ("next_station", ("battle", "elite"))

    assert not obj.is_new_korean_selection_progress(
        "next_station", selection, selection, {"next_station"},
    )
    assert obj.is_new_korean_selection_progress(
        "station_card", selection, selection, {"next_station"},
    )
    assert obj.is_new_korean_selection_progress(
        "next_station", ("next_station", ("battle", "event")), selection,
        {"next_station"},
    )


def test_new_selection_refreshes_stall_timer_and_preserves_reentry_budget(
        task, tmp_path, monkeypatch):
    import json

    obj, _, _ = task
    timer_file = tmp_path / "stage.json"
    monkeypatch.setitem(
        obj.save_korean_stage_timer.__globals__, "KOREAN_STAGE_TIMER_FILE", timer_file,
    )
    timeout = obj.korean_stage_stall_due.__globals__["KOREAN_NAVIGATION_TIMEOUT"]
    obj.save_korean_stage_timer("2/13|1|elite", time.time() - timeout - 60)
    obj.save_korean_retry_attempt("2/13|1|elite", 4)

    refreshed = obj.refresh_korean_stage_timer_for_progress(
        du.Stage(2, 13, 1, "elite"), now=5000.0,
    )

    assert refreshed == 5000.0
    assert obj._korean_navigation_stage_started_at == 5000.0
    assert not obj.korean_stage_stall_due(refreshed, refreshed + timeout - 1, in_combat=False)
    assert obj.korean_stage_stall_due(refreshed, refreshed + timeout, in_combat=False)
    assert obj.load_korean_retry_attempt((2, 13), "elite") == 4
    assert json.loads(timer_file.read_text(encoding="utf-8"))["retry_attempt"] == 4

def test_korean_retry_attempt_survives_process_restart_and_matches_saved_stage(task, tmp_path, monkeypatch):
    obj, _, _ = task
    globals_ = obj.load_korean_retry_attempt.__globals__
    timer_file = tmp_path / "stage.json"
    monkeypatch.setitem(globals_, "KOREAN_STAGE_TIMER_FILE", timer_file)
    obj.save_korean_stage_timer("4/13|1|boss", 1234.5)
    obj.save_korean_retry_attempt("4/13|第1位面|首领", 2)
    obj.save_korean_stage_timer("4/13|1|boss", 2345.6)

    assert obj.load_korean_retry_attempt((4, 13), "boss") == 2
    assert obj.load_korean_retry_attempt((5, 13), "boss") == 0
    assert obj.load_korean_stage_timer("4/13|1|boss") == 2345.6


def test_fourth_saved_reentry_remains_four_after_same_stage_restart(task, tmp_path, monkeypatch):
    obj, _, _ = task
    timer_file = tmp_path / "stage.json"
    monkeypatch.setitem(obj.save_korean_stage_timer.__globals__, "KOREAN_STAGE_TIMER_FILE", timer_file)
    obj.save_korean_stage_timer("2/13|1|event", 1234.5)
    obj.save_korean_retry_attempt("2/13|1|event", 4)

    obj.save_korean_stage_timer("2/13|第一位面|事件", 2345.6)

    assert obj.load_korean_retry_attempt((2, 13), "event") == 4
    assert obj.load_korean_retry_attempt((3, 13), "event") == 0
    assert json.loads(timer_file.read_text(encoding="utf-8"))["retry_attempt"] == 4


def test_korean_boss_event_retry_uses_room_progress_not_objective_progress(task, tmp_path, monkeypatch):
    obj, _, _ = task
    obj.current_stage = "4/13|1|boss"
    timer_file = tmp_path / "stage.json"
    timer_file.write_text(json.dumps({
        "stage": "4/13|1|boss", "started_at": 1234.5, "retry_attempt": 4,
    }), encoding="utf-8")
    monkeypatch.setitem(obj.load_korean_retry_attempt.__globals__, "KOREAN_STAGE_TIMER_FILE", timer_file)

    # The objective may be 0/3 while the retry belongs to room 4/13.
    retry = obj.load_korean_event_retry_attempt("boss")
    assert retry == 4
    assert obj.korean_event_escape_routes(defer_forward=True, retry=retry)[0] == (
        ("s", 2.0), ("a", 2.0), ("w", 1.6),
    )


def test_korean_saved_stage_timer_identifies_resume_from_du_lobby(task, tmp_path, monkeypatch):
    obj, _, _ = task
    globals_ = obj.load_korean_stage_timer.__globals__
    timer_file = tmp_path / "stage.json"
    monkeypatch.setitem(globals_, "KOREAN_STAGE_TIMER_FILE", timer_file)
    timer_file.write_text(json.dumps({"stage": "4/13|1|boss", "started_at": 1234.5}), encoding="utf-8")

    assert obj.has_korean_saved_stage_timer()

    timer_file.write_text(json.dumps({"stage": "invalid", "started_at": 1234.5}), encoding="utf-8")
    assert not obj.has_korean_saved_stage_timer()


def test_reload_korean_stage_resumes_combat_pause_instead_of_leaving(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    frame.in_area.return_value = []
    obj.korean_frame = Mock(return_value=frame)
    auto.press_key.return_value = True
    auto.find_element.return_value = True
    auto.click_element.return_value = True
    controller = SimpleNamespace(switch_to_game=Mock(return_value=True))
    monkeypatch.setitem(sys.modules, "module.game", SimpleNamespace(
        get_game_controller=lambda: controller,
    ))

    assert obj.reload_korean_stage() == "battle_resumed"
    auto.click_element.assert_called_once_with(
        "전투계속하기", "text", max_retries=2, include=True,
    )


def test_continue_saved_run_allows_slow_transition_from_world_entry(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setattr(
        obj.continue_korean_saved_run.__func__.__globals__["cfg"],
        "get_game_hotkey", lambda _name, default: default, raising=False,
    )
    entry = Mock()
    entry.find.side_effect = lambda group, *_: ("entry", (10, 10)) if group == "world_entry" else None
    lobby = Mock()
    lobby.find.side_effect = lambda group, *_: ("start", (20, 20)) if group == "lobby_start" else None
    mode = Mock()
    mode.find.side_effect = lambda group, *_: {
        "mode_page": ("open", (30, 30)), "continue_run": ("continue", (40, 40)),
    }.get(group)
    restored = Mock()
    restored.stage.return_value = du.Stage(4, 13, 1, "boss")
    obj.wait_korean = Mock(side_effect=[lobby, mode])
    obj.korean_frame = Mock(return_value=restored)
    auto.press_key.return_value = True
    auto.click_element_with_pos.return_value = True

    assert obj.continue_korean_saved_run(entry) == du.Stage(4, 13, 1, "boss")
    assert obj.wait_korean.call_args_list == [
        call("lobby_start", timeout=60), call("mode_page", timeout=90),
    ]
    auto.press_key.assert_called_once_with("f")
    assert auto.click_element_with_pos.call_count == 2


def test_korean_resume_frame_diagnostic_records_screen_ocr_and_visual_change(task):
    from PIL import Image

    obj, _, _ = task
    frame = Mock()
    frame.rows = [
        ([(10, 20), (30, 20), (30, 40), (10, 40)], ("계속하기", 0.97)),
        ([(40, 50), (70, 50), (70, 70), (40, 70)], ("UID:808908054", 0.99)),
    ]
    frame.image = Image.new("RGB", (24, 24), "black")
    frame.find.side_effect = lambda name, *_: (name, (1, 2)) if name == "mode_page" else None
    frame.is_route_selection.return_value = False
    frame.is_report.return_value = False

    diagnostic = json.loads(obj.korean_resume_frame_diagnostic(frame, None, 42.5))

    assert diagnostic["elapsed_seconds"] == 42.5
    assert diagnostic["stage"] is None
    assert diagnostic["screen"]["mode_page"] is True
    assert diagnostic["screen"]["route_selection"] is False
    assert [row["text"] for row in diagnostic["ocr_rows"]] == ["계속하기", "UID:[숫자]"]
    assert diagnostic["visual_signature"]


def test_continue_saved_run_restores_boss_stage_when_full_hud_ocr_is_partial(task):
    obj, auto, _ = task
    mode = Mock()
    mode.find.side_effect = lambda group, *_: {
        "mode_page": ("open", (30, 30)), "continue_run": ("continue", (40, 40)),
    }.get(group)
    restored = Mock()
    restored.stage.return_value = None
    restored.truncated_boss_progress.return_value = None
    restored.rows = []
    obj.korean_frame = Mock(return_value=restored)
    obj.restore_saved_boss_stage = Mock(return_value=du.Stage(4, 13, 1, "boss"))
    auto.click_element_with_pos.return_value = True

    assert obj.continue_korean_saved_run(mode) == du.Stage(4, 13, 1, "boss")
    obj.restore_saved_boss_stage.assert_called_once_with(restored, log_recovery=False)


def test_korean_loop_recovers_stalled_post_battle_navigation(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(2, 13, 1, "elite")
    frame = Mock(rows=[])
    frame.mask_confirmation.return_value = False
    frame.find.return_value = None
    frame.world_event_progress.return_value = None
    frame.world_enemy.return_value = None
    frame.is_route_selection.return_value = False
    frame.has_sleeping_door.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.close_korean_workbench_panel = Mock(return_value=False)
    obj.close_korean_character_reset_panel = Mock(return_value=False)
    obj.resume_korean_battle_pause = Mock(return_value=False)
    obj.check_korean_settlement = Mock(side_effect=[False, True])
    def set_post_battle_room(_stage_key):
        obj._korean_post_battle_progress = stage.progress
    obj.finish_korean_run = Mock(return_value=True)
    obj.read_korean_stage = Mock(return_value=stage)
    obj.restore_saved_final_boss_stage = Mock(return_value=None)
    obj.load_korean_stage_timer = Mock(return_value=None)
    obj.save_korean_stage_timer = Mock(side_effect=set_post_battle_room)
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.open_korean_door = Mock(return_value=False)
    stalled = obj.loop.__func__.__globals__["KoreanNavigationStalled"]
    error = stalled("blocked", resume_exit=True)
    obj.follow_korean_post_battle_exit = Mock(side_effect=error)
    obj.recover_korean_navigation = Mock()
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))

    assert obj.loop()
    obj.recover_korean_navigation.assert_called_once_with(
        set(), error, resume_exit=True, stage=stage,
    )


def test_korean_loop_retries_elite_search_while_stage_remains_unchanged(task, monkeypatch):
    obj, _, _ = task
    stage = du.Stage(2, 13, 1, "elite")
    frame = Mock(rows=[])
    frame.mask_confirmation.return_value = False
    frame.find.return_value = None
    frame.world_event_progress.return_value = (1, 2)
    frame.is_route_selection.return_value = False
    frame.has_sleeping_door.return_value = False
    frame.world_enemy.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.close_korean_workbench_panel = Mock(return_value=False)
    obj.close_korean_character_reset_panel = Mock(return_value=False)
    obj.resume_korean_battle_pause = Mock(return_value=False)
    obj.check_korean_settlement = Mock(side_effect=lambda _frame: clock > 91)
    obj.finish_korean_run = Mock(return_value=True)
    obj.read_korean_stage = Mock(return_value=stage)
    obj.restore_saved_final_boss_stage = Mock(return_value=None)
    obj.load_korean_stage_timer = Mock(return_value=None)
    obj.save_korean_stage_timer = Mock()
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.open_korean_door = Mock(return_value=False)
    obj.follow_korean_post_battle_exit = Mock(return_value=False)
    obj.open_korean_world_event = Mock(return_value=False)
    attempts_at = []
    obj.process_battle_stage = Mock(side_effect=lambda **_: attempts_at.append(clock))

    clock = 0

    def advance(seconds):
        nonlocal clock
        clock += seconds

    def observe_stage(_stage, *, last_progress):
        obj.current_stage = "2/13|第一位面|精英"

    obj.check_stage = Mock(side_effect=observe_stage)
    clock_module = obj.loop.__func__.__globals__["time"]
    monkeypatch.setattr(clock_module, "monotonic", lambda: clock)
    monkeypatch.setattr(clock_module, "sleep", advance)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))

    assert obj.loop()
    assert obj.process_battle_stage.call_args_list == [
        call(station_override="elite", expected_station="elite", expected_progress=(2, 13)),
    ] * 4
    assert attempts_at == [0, 30, 60, 90]


@pytest.mark.parametrize("aged, enemy", [(True, ("Lv78데이브레이크스", 0.5)), (False, None)])
def test_pending_boss_encounter_runs_before_exit_or_reentry(task, monkeypatch, aged, enemy):
    obj, _, _ = task
    stage = du.Stage(4, 13, 1, "boss")
    frame = Mock(rows=[])
    frame.find.return_value = None
    frame.mask_confirmation.return_value = False
    frame.world_enemy.return_value = enemy
    frame.has_sleeping_door.return_value = not enemy
    obj.korean_frame = Mock(return_value=frame)
    obj.close_korean_workbench_panel = Mock(return_value=False)
    obj.close_korean_character_reset_panel = Mock(return_value=False)
    obj.resume_korean_battle_pause = Mock(return_value=False)
    obj.check_korean_settlement = Mock(side_effect=[False, True])
    obj.finish_korean_run = Mock(return_value=True)
    obj.read_korean_stage = Mock(return_value=stage)
    obj.restore_saved_final_boss_stage = Mock(return_value=None)
    obj.load_korean_stage_timer = Mock(return_value=10.0 if aged else None)
    obj.save_korean_stage_timer = Mock()
    obj.recover_korean_navigation = Mock()
    obj.open_korean_door = Mock()
    obj.process_battle_stage = Mock()
    clock = obj.loop.__func__.__globals__["time"]
    monkeypatch.setattr(clock, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(clock, "time", lambda: 1000.0, raising=False)
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))

    assert obj.loop(resume=True)
    obj.process_battle_stage.assert_called_once_with(
        station_override="boss", expected_station="boss", expected_progress=(4, 13),
    )
    obj.recover_korean_navigation.assert_not_called()
    obj.open_korean_door.assert_not_called()
    assert obj._korean_post_battle_progress is None


def test_sleeping_door_marker_ignores_single_z_and_hud_text(task):
    _, auto, _ = task
    set_ocr(auto, row("Z", x=400, y=265), row("Zzz", x=40, y=32))
    assert not du.KoreanFrame(auto, capture=False).has_sleeping_door()

    set_ocr(auto, row("Zzz", x=400, y=265))
    assert du.KoreanFrame(auto, capture=False).has_sleeping_door()


def test_door_prompt_is_not_an_enemy_nameplate(task):
    _, auto, _ = task
    set_ocr(auto, row("어디로나 문", x=960, y=450))
    frame = du.KoreanFrame(auto, capture=False)

    assert frame.find("world_door", "open")
    assert frame.world_enemy() is None


def test_sleeping_door_visual_marker_detects_paired_z_but_not_single_key():
    import cv2
    import numpy as np
    from PIL import Image

    paired = np.zeros((768, 1024, 3), dtype=np.uint8)
    cv2.putText(paired, "Z", (240, 145), cv2.FONT_HERSHEY_COMPLEX,
                3, (25, 210, 255), 8, cv2.LINE_AA)
    cv2.putText(paired, "z", (390, 245), cv2.FONT_HERSHEY_COMPLEX,
                1.7, (25, 210, 255), 6, cv2.LINE_AA)
    assert du.korean_sleeping_door_visual_marker(
        Image.fromarray(cv2.cvtColor(paired, cv2.COLOR_BGR2RGB))
    )

    single = np.zeros((768, 1024, 3), dtype=np.uint8)
    cv2.putText(single, "Z", (390, 200), cv2.FONT_HERSHEY_COMPLEX,
                1.7, (25, 210, 255), 6, cv2.LINE_AA)
    assert not du.korean_sleeping_door_visual_marker(
        Image.fromarray(cv2.cvtColor(single, cv2.COLOR_BGR2RGB))
    )


def test_sleeping_door_visual_marker_detects_upper_z_clipped_by_viewport():
    import cv2
    import numpy as np
    from PIL import Image

    clipped = np.zeros((768, 1024, 3), dtype=np.uint8)
    cv2.putText(clipped, "Z", (275, 95), cv2.FONT_HERSHEY_COMPLEX,
                7, (25, 210, 255), 8, cv2.LINE_AA)
    cv2.putText(clipped, "z", (440, 255), cv2.FONT_HERSHEY_COMPLEX,
                1.7, (25, 210, 255), 6, cv2.LINE_AA)
    image = Image.fromarray(cv2.cvtColor(clipped, cv2.COLOR_BGR2RGB))
    assert du.korean_sleeping_door_visual_marker(image)

    # Close-range replay: the upper mark is clipped and both strokes are much
    # smaller and farther left than in the normal view, as in the saved 5/13 frame.
    from PIL import ImageDraw
    close_up = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(close_up)
    gold = (255, 205, 20)
    draw.polygon(((190, -3), (233, -3), (212, 8), (230, 16), (224, 27),
                  (205, 16), (190, 27), (184, 18), (203, 8)), fill=gold)
    draw.polygon(((247, 104), (292, 104), (269, 124), (289, 135), (282, 151),
                  (262, 139), (247, 151), (241, 137), (261, 124)), fill=gold)
    assert du.korean_sleeping_door_visual_marker(close_up)


def test_sleeping_door_visual_marker_rejects_top_clipped_storefront_awning():
    import cv2
    import numpy as np
    from PIL import Image

    image = np.zeros((768, 1024, 3), dtype=np.uint8)
    # The storefront awning in the saved 9/13 boss frame forms a wide gold
    # component against the top edge; lower gold sign details complete the
    # false pair unless clipped upper marks retain a compact Z shape.
    image[0:34, 232:406] = (25, 210, 255)
    for left, top, right, bottom in ((390, 213, 435, 243), (318, 220, 379, 265)):
        cv2.line(image, (left, top), (right, top), (25, 210, 255), 5)
        cv2.line(image, (right, top), (left, bottom), (25, 210, 255), 5)
        cv2.line(image, (left, bottom), (right, bottom), (25, 210, 255), 5)

    assert not du.korean_sleeping_door_visual_marker(
        Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    )


def sleeping_marker_fixture(name):
    from PIL import Image

    positions = {
        "post_turn": (320, 0),
        "second_angle": (370, 100),
        "right_edge": (930, 45),
    }
    path = Path(__file__).with_name("fixtures") / f"du_sleeping_door_{name}_marker.png"
    canvas = Image.new("RGB", (1024, 768), (32, 32, 32))
    with Image.open(path) as crop:
        canvas.paste(crop, positions[name])
    return canvas


@pytest.mark.parametrize("fixture_name", ["post_turn", "second_angle"])
def test_sleeping_door_visual_marker_survives_saved_run_camera_turn(fixture_name):
    assert du.korean_sleeping_door_visual_marker(sleeping_marker_fixture(fixture_name))


def test_sleeping_door_visual_marker_uses_aligned_z_when_door_is_clipped_at_screen_edge():
    image = sleeping_marker_fixture("right_edge")
    candidate = ((931, 331), (1053, 903))
    assert not du.korean_sleeping_door_visual_marker(image)
    assert du.korean_sleeping_door_visual_marker(image, candidate)
    assert not du.korean_sleeping_door_visual_marker(image, ((100, 331), (220, 903)))


def test_sleeping_door_visual_marker_rejects_yellow_building_and_awning():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1024, 768))
    draw = ImageDraw.Draw(image)
    draw.rectangle((409, 0, 429, 84), fill="#eaaa31")
    draw.polygon(((320, 111), (371, 112), (382, 172), (321, 168)), fill="#eaaa31")
    draw.polygon(((390, 121), (398, 124), (414, 181), (405, 180)), fill="#eaaa31")

    assert not du.korean_sleeping_door_visual_marker(image)


def test_sleeping_door_visual_marker_rejects_round_sign_above_narrow_gold_sign():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1024, 768))
    draw = ImageDraw.Draw(image)
    gold = "#eaaa31"
    draw.ellipse((186, 69, 274, 153), outline=gold, width=9)
    draw.rectangle((292, 173, 325, 225), outline=gold, width=7)

    assert not du.korean_sleeping_door_visual_marker(image)


def test_sleeping_door_visual_marker_rejects_left_offset_gold_sign_pair():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1024, 768))
    draw = ImageDraw.Draw(image)
    gold = "#eaaa31"
    draw.ellipse((234, 83, 316, 138), outline=gold, width=8)
    draw.rectangle((219, 140, 260, 166), outline=gold, width=6)

    assert not du.korean_sleeping_door_visual_marker(image)


@pytest.mark.parametrize("boundary, duration", [(False, 0.85), (True, 0.55)])
def test_korean_boss_approaches_visible_enemy_before_attacking(task, monkeypatch, boundary, duration):
    obj, auto, _ = task
    frame = Mock()
    frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    frame.truncated_boss_progress.return_value = (4, 13)
    frame.world_enemy.return_value = ("Lv78데이브레이크스", 0.5)
    frame.world_event_progress.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=boundary))
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=None))
    monkeypatch.setattr(du, "korean_battle_controls",
                        Mock(side_effect=[(False, None), (False, None), (True, True)]))
    movement = Mock()
    movement.attach_mock(auto.press_key, "move")
    movement.attach_mock(auto.press_mouse, "attack")

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=1), Mock(return_value=True), station="boss", expected_progress=(4, 13),
    )

    assert movement.mock_calls == [call.move("w", duration), call.attack()]
    assert obj.process_stage


def test_korean_boss_stops_after_bounded_detours_when_marker_remains_beyond_laser(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    frame = Mock()
    frame.image = Image.new("RGB", (1024, 768))
    frame.stage.return_value = du.Stage(9, 13, 2, "boss")
    frame.truncated_boss_progress.return_value = (9, 13)
    frame.world_enemy.return_value = ("Lv92검은물결투사", 0.5)
    frame.world_event_progress.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    monkeypatch.setattr(du, "korean_boss_target_marker", Mock(return_value=0.88))
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=None))
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))
    turn_camera = Mock(return_value=True)

    blocked = obj.process_korean_battle_approach.__func__.__globals__["KoreanBoundaryBlocked"]
    with pytest.raises(blocked):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=1), turn_camera, station="boss", expected_progress=(9, 13),
        )

    assert auto.press_key.call_args_list == [
        call("s", 0.75), call("d", 1.15),
        call("s", 0.75), call("a", 1.65),
    ]
    auto.press_mouse.assert_not_called()


def test_korean_boss_detours_toward_left_marker_before_opposite_side(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    frame = Mock()
    frame.image = Image.new("RGB", (1024, 768))
    frame.stage.return_value = du.Stage(9, 13, 2, "boss")
    frame.truncated_boss_progress.return_value = (9, 13)
    frame.world_enemy.return_value = ("Lv92검은물결투사", 0.5)
    frame.world_event_progress.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=True))
    monkeypatch.setattr(du, "korean_boss_target_marker", Mock(side_effect=(0.25, 0.88, 0.88)))
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=None))
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))
    turn_camera = Mock(return_value=True)

    blocked = obj.process_korean_battle_approach.__func__.__globals__["KoreanBoundaryBlocked"]
    with pytest.raises(blocked):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=1), turn_camera, station="boss", expected_progress=(9, 13),
        )

    assert auto.press_key.call_args_list == [
        call("s", 0.75), call("a", 1.15),
        call("s", 0.75), call("d", 1.65),
    ]
    assert du.korean_boss_target_marker.call_count == 3
    auto.press_mouse.assert_not_called()


def test_korean_loop_resumes_an_already_open_combat_pause(task, monkeypatch):
    obj, auto, _ = task
    auto.find_element.return_value = True
    auto.click_element.return_value = True

    assert obj.resume_korean_battle_pause() is True
    auto.find_element.assert_called_once_with(
        "전투계속하기", "text", max_retries=1, include=True,
    )
    auto.click_element.assert_called_once_with(
        "전투계속하기", "text", max_retries=2, include=True,
    )


def test_korean_pause_without_resume_button_does_not_click(task):
    obj, auto, _ = task
    auto.find_element.return_value = False

    assert obj.resume_korean_battle_pause() is False
    auto.click_element.assert_not_called()


def test_korean_loop_handles_resume_starting_directly_in_combat(task, monkeypatch):
    obj, _, _ = task
    frame = Mock(rows=[])
    frame.mask_confirmation.return_value = False
    frame.find.return_value = None
    frame.stage.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.close_korean_workbench_panel = Mock(return_value=False)
    obj.close_korean_character_reset_panel = Mock(return_value=False)
    obj.resume_korean_battle_pause = Mock(return_value=False)
    obj.is_cleared_final_boss_screen = Mock(return_value=False)

    class StopAfterCombatObservation(BaseException):
        pass

    obj.observe_korean_combat = Mock(side_effect=StopAfterCombatObservation)
    module_globals = obj.loop.__func__.__globals__
    monkeypatch.setitem(module_globals, "du_observer", SimpleNamespace(
        enabled=lambda: False,
        verify_saved=lambda: False,
        verify_room_once=lambda: False,
    ))
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (True, None))

    with pytest.raises(StopAfterCombatObservation):
        obj.loop(resume=True)

    obj.observe_korean_combat.assert_called_once_with(None)


def test_korean_navigation_stall_deadline_is_twelve_minutes(task):
    obj, _, _ = task
    clock = obj.check_korean_stage_deadline.__globals__["time"]
    clock.monotonic = lambda: 719
    assert obj.check_korean_stage_deadline(0) is None

    clock.monotonic = lambda: 720
    with pytest.raises(RuntimeError, match="12분 동안 구역 진행"):
        obj.check_korean_stage_deadline(0)


def test_fresh_korean_run_probes_exit_when_saved_stage_header_is_truncated(task):
    obj, _, _ = task

    assert obj.should_probe_truncated_boss_exit(None, False, "")
    assert obj.should_probe_truncated_boss_exit(None, True, "9/13|boss")
    assert not obj.should_probe_truncated_boss_exit(du.Stage(9, 13, 2, "boss"), False, "")
    assert not obj.should_probe_truncated_boss_exit(None, False, "9/13|boss")


def test_korean_startup_detects_an_existing_saved_run(task):
    obj, _, _ = task
    full_stage = SimpleNamespace(stage=Mock(return_value=du.Stage(9, 13, 2, "boss")),
                                 truncated_boss_progress=Mock())
    truncated_stage = SimpleNamespace(stage=Mock(return_value=None),
                                      truncated_boss_progress=Mock(return_value=(9, 13)))
    lobby = SimpleNamespace(stage=Mock(return_value=None), truncated_boss_progress=Mock(return_value=None))

    assert obj.has_korean_saved_run_progress(full_stage)
    assert obj.has_korean_saved_run_progress(truncated_stage)
    assert not obj.has_korean_saved_run_progress(lobby)


def test_korean_event_loop_hands_fifteen_minute_stall_to_navigation_recovery(task, monkeypatch):
    obj, _, _ = task
    globals_ = obj.process_event_stage.__func__.__globals__
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(
        get_window=lambda _: object(), get_window_region=lambda _: (0, 0, 1024, 768),
    ))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    monkeypatch.setattr(globals_["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(globals_["time"], "monotonic", lambda: 900)
    current = Mock()
    current.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=current)

    with pytest.raises(RuntimeError, match="12분 동안 같은 사건 구역"):
        obj.process_event_stage(last_progress=0)


def test_korean_event_loop_returns_when_next_station_selection_opens(task, monkeypatch):
    obj, _, _ = task
    globals_ = obj.process_event_stage.__func__.__globals__
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(
        get_window=lambda _: object(), get_window_region=lambda _: (0, 0, 1024, 768),
    ))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    monkeypatch.setattr(globals_["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(globals_["time"], "sleep", lambda _: None)
    selection = Mock()
    selection.is_route_selection.return_value = True
    obj.korean_frame = Mock(return_value=selection)
    obj.check_korean_navigation_watchdog = Mock()
    obj.nearby_korean_event = Mock()

    obj.process_event_stage(last_progress=1)

    obj.korean_frame.assert_called_once_with()
    obj.nearby_korean_event.assert_not_called()


def test_korean_door_follow_through_only_steps_towards_a_nearby_door(task, monkeypatch):
    obj, auto, _ = task
    globals_ = obj.step_through_nearby_korean_door.__func__.__globals__
    monkeypatch.setitem(globals_, "Screenshot", SimpleNamespace(
        get_window=lambda _: object(), get_window_region=lambda _: (50, 30, 1000, 700),
    ))
    monkeypatch.setattr(globals_["cfg"], "game_title_name", "test window", raising=False)
    obj.detect_random_door = Mock(side_effect=[((350, 100), (550, 350)), ((570, 60), (900, 680))])

    assert not obj.step_through_nearby_korean_door()
    auto.press_key.assert_not_called()
    assert obj.step_through_nearby_korean_door()
    assert auto.press_key.call_args_list == [call("d", 0.20), call("w", 0.60)]


@pytest.mark.parametrize("auto_state", [None, False])
def test_korean_enemy_approach_hands_off_as_soon_as_combat_is_visible(task, monkeypatch, auto_state):
    obj, auto, _ = task
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    obj.current_stage = "1/13|1|battle"
    obj.korean_frame = Mock(side_effect=AssertionError("World OCR should not run while combat is visible"))
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(True, auto_state)))
    obj.process_korean_battle_approach(SimpleNamespace(_hWnd=42), Mock(), station="battle")
    assert obj.process_stage
    obj.korean_frame.assert_not_called()
    if auto_state is False:
        auto.press_key.assert_called_once_with("v")
    else:
        auto.press_key.assert_not_called()


def test_korean_auto_battle_only_toggles_once_for_confirmed_off_state(task):
    obj, auto, _ = task
    cfg = obj.check_korean_auto_battle.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default

    for state in (None, True, False, False, True, None, False):
        obj.check_korean_auto_battle(state)

    auto.press_key.assert_called_once_with("v")


def test_korean_auto_battle_rechecks_toggle_and_stops_after_on_confirmation(task):
    obj, auto, _ = task
    cfg = obj.check_korean_auto_battle.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default

    assert obj.check_korean_auto_battle(None) is False
    assert obj.check_korean_auto_battle(True) is False
    auto.press_key.assert_not_called()

    assert obj.check_korean_auto_battle(False) is True
    assert obj._korean_auto_request == "pending"
    assert obj.check_korean_auto_battle(True) is False
    assert obj._korean_auto_request == "confirmed"
    assert obj.check_korean_auto_battle(False) is False
    auto.press_key.assert_called_once_with("v")


def test_korean_auto_button_classifies_blue_patterned_disabled_icon():
    import numpy as np

    colors = np.full((14, 23, 3), (22, 33, 62), dtype=np.uint8)
    # Low-saturation blue-gray strokes match the Korean battle HUD, whose
    # auto-off glyph was previously returned as unknown by the real detector.
    colors.reshape(-1, 3)[:66] = (130, 151, 169)
    assert du._classify_korean_auto_button(colors, 0.688) is False
    assert du._classify_korean_auto_button(colors, 0.67) is None

    colors[:, :4] = (230, 190, 60)  # Gold indicates auto is enabled.
    assert du._classify_korean_auto_button(colors, 0.688) is True

    colors[:, :4] = (180, 90, 90)  # Insufficient evidence remains unknown.
    assert du._classify_korean_auto_button(colors, 0.69) is None


def test_korean_auto_battle_retries_off_state_with_a_bounded_backoff(task, monkeypatch):
    obj, auto, _ = task
    cfg = obj.check_korean_auto_battle.__func__.__globals__["cfg"]
    globals_ = obj.check_korean_auto_battle.__func__.__globals__
    cfg.get_game_hotkey = lambda name, default: default
    now = [100.0]
    monkeypatch.setattr(globals_["time"], "monotonic", lambda: now[0])

    assert obj.check_korean_auto_battle(False)
    assert not obj.check_korean_auto_battle(False)
    now[0] += globals_["KOREAN_AUTO_BATTLE_RETRY_INTERVAL"]
    assert obj.check_korean_auto_battle(False)
    now[0] += globals_["KOREAN_AUTO_BATTLE_RETRY_INTERVAL"]
    assert obj.check_korean_auto_battle(False)
    now[0] += globals_["KOREAN_AUTO_BATTLE_RETRY_INTERVAL"]
    assert not obj.check_korean_auto_battle(False)
    assert not obj.check_korean_auto_battle(False)

    assert auto.press_key.call_args_list == [call("v"), call("v"), call("v")]
    assert obj._korean_auto_request == "exhausted"


def test_korean_auto_battle_rechecks_off_state_after_stage_change(task):
    obj, auto, _ = task
    obj.current_stage = "8/13|第二位面|战斗"
    obj._korean_auto_request_stage = "7/13|第二位面|战斗"
    obj._korean_auto_request = "confirmed"
    cfg = obj.check_korean_auto_battle.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default

    obj.check_korean_auto_battle(False)
    obj.check_korean_auto_battle(False)
    assert obj._korean_auto_request == "pending"
    auto.press_key.assert_called_once_with("v")

    obj.check_korean_auto_battle(True)
    obj.check_korean_auto_battle(False)
    assert obj._korean_auto_request == "confirmed"
    auto.press_key.assert_called_once_with("v")


def test_clipped_korean_event_chooses_bottom_button_from_transcript(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (769, 430))
    first = row("시물레이션우주", x=502, y=58, width=86)
    second = row("시물레이션우주", x=502, y=121, width=86)
    select = {"text": "선택", "confidence": 0.99,
              "box": [[539, 370], [568, 370], [568, 389], [539, 389]]}

    set_ocr(auto, first, select)
    assert not obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, first, second, select)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((select["box"][0], select["box"][2]))
    auto.click_element.assert_not_called()


def test_korean_event_confirms_next_frame_without_reselecting(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (769, 430))
    transcript = (row("시뮬레이션 우주", x=502, y=58, width=86),
                  row("시뮬레이션 우주", x=503, y=121, width=86))
    select = row("선택", x=539, y=374, width=29)
    confirm = row("확인", x=644, y=397, width=33)

    set_ocr(auto, *transcript, select, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))
    auto.click_element_with_pos.reset_mock()

    set_ocr(auto, row("(5/13) 제2차원-사건", x=35, y=11, width=142))
    assert not obj.check_title()
    auto.click_element_with_pos.assert_not_called()


def test_korean_event_heading_with_combined_du_title_is_recognized(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(
        auto,
        row("차분화 우주 사건", x=35, y=43, width=160),
    )

    assert du.KoreanFrame(auto).is_event()


def test_korean_artwork_event_heading_split_across_ocr_rows_is_recognized(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(
        auto,
        row("차분화 우주", x=35, y=43, width=85),
        row("사건", x=35, y=61, width=34),
    )

    assert du.KoreanFrame(auto).is_event()


def test_korean_event_uses_rescaled_control_with_imperfect_heading(task):
    import cv2
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (820, 615))
    template = cv2.imread("assets/images/screen/divergent_universe/event_next.png")
    button = cv2.resize(template, None, fx=0.475, fy=0.475, interpolation=cv2.INTER_AREA)
    auto.screenshot.paste(Image.fromarray(cv2.cvtColor(button, cv2.COLOR_BGR2RGB)), (669, 402))

    set_ocr(auto, row("선택", x=690, y=403, width=28))
    assert not obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, row("16사건:", x=25, y=42, width=43, confidence=0.83))
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with(((672, 405), (676, 409)))


def test_korean_event_choice_control_takes_priority_over_dialogue_chevron(task, monkeypatch):
    from PIL import Image
    from utils.image_utils import ImageUtils

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    requested = []

    def match(_pixels, template, *_args):
        icon = int(template[0, 0, 0])
        requested.append(icon)
        return (0.99, (40, 50)) if icon == 2 else (0.50, (10, 20))

    monkeypatch.setattr(ImageUtils, "read_image", lambda path: __import__("numpy").full(
        (2, 2, 3), {"event_choose.png": 1, "event_leave.png": 2, "event_next.png": 3}[Path(path).name],
        dtype="uint8",
    ))
    monkeypatch.setattr(ImageUtils, "scale_and_match_template", match)
    monkeypatch.setattr(auto, "calculate_text_position", lambda box, relative: box)

    control = du.KoreanFrame(auto).event_control

    assert requested == [1, 2]
    assert control == ((663, 111), (667, 111), (667, 115), (663, 115))


def test_event_station_options_follow_the_same_dialogue_transition(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (826, 711))
    header = row("축복 및 방정식 보기", x=579, y=39, width=105)
    battle = row("+가장 험난한 곳으로 향한다", x=522, y=201, width=183)
    battle_reward = row("[전튀]구역을획득할수있다", x=519, y=223, width=171)
    forge = row("+장비를 업그레이드할 수 있는 곳으로 향한다", x=523, y=394, width=249)
    forge_reward = row("[주죄구역을획득할수있다", x=520, y=414, width=169)
    shop = row("+더러운 돈을 펑펑 쓸 수 있는 곳으로 향한다", x=523, y=488, width=244)
    shop_reward = row("[상점]구역을획득할수있다", x=520, y=510, width=169)
    confirm = row("확인", x=640, y=630, width=30)

    set_ocr(auto, header, confirm)
    assert not obj.check_title()
    set_ocr(auto, battle, battle_reward, forge, forge_reward, shop, shop_reward)
    assert not obj.check_title()
    set_ocr(auto, header, battle, battle_reward, forge, forge_reward, shop, shop_reward)
    assert obj.check_title()
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((shop["box"][0], shop["box"][2]))
    set_ocr(auto, header, confirm)
    assert obj.check_title()
    assert auto.click_element_with_pos.call_args.args == ((confirm["box"][0], confirm["box"][2]),)
    set_ocr(auto, header, confirm)
    assert not obj.check_title()


def test_event_uses_separate_rows_when_both_options_award_shop(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (736, 615))
    header = row("축복및방정식보기", x=506, y=17, width=105)
    first = row("+최고의선택으로향한다", x=451, y=268, width=160)
    second = row("+운명의종착지로향한다", x=450, y=363, width=161)
    set_ocr(auto, header, first, row("레벨이Lv3인[상점]구역을1개획득한다", x=447, y=289, width=248),
            second, row("'먹킷리스트'비콘이있는Lv1[상점]구역", x=446, y=383, width=246),
            row("을1개획득한다", x=447, y=401, width=98))
    frame = du.KoreanFrame(auto)

    assert [station for station, _, _ in frame.event_choices] == ["shop", "shop"]
    assert obj.check_title(frame)
    auto.click_element_with_pos.assert_called_once_with((second["box"][0], second["box"][2]))


def test_event_options_allow_rewards_without_station_names(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (736, 615))
    header = row("축복및방정식보기", x=506, y=17, width=105)
    first = row("+첫번째이야기를고른다", x=451, y=268, width=160)
    second = row("+두번째이야기를고른다", x=450, y=363, width=161)
    set_ocr(auto, header, first, row("우주 조각을 획득한다", x=447, y=289, width=200),
            second, row("축복을 획득한다", x=446, y=383, width=180))

    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((second["box"][0], second["box"][2]))


def test_event_options_pair_unmarked_deep_data_choices(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680), "black")
    ImageDraw.Draw(auto.screenshot).rectangle((0, 447, 1049, 1202), fill="#333333")
    header = row("축복 및 방정식 보기", x=785, y=495, width=140)
    first = row("더 많은 심층 데이터를 건진다", x=732, y=735, width=220)
    first_effect = row("90% 확률로 보상이 2배가 되고 10% 확률로 보상이 초기화된다",
                       x=732, y=764, width=270)
    second = row("데이터 표층 방향으로 떠오른다", x=732, y=846, width=220)
    second_effect = row("모든 보상을 수령하고 떠난다 현재 보상 우주 조각 100개",
                        x=732, y=875, width=270)
    set_ocr(auto, header, first, first_effect, second, second_effect)

    frame = du.KoreanFrame(auto)
    assert [choice[1].split("|")[0] for choice in frame.event_choices] == [
        "더많은심층데이터를건진다", "데이터표층방향으로떠오른다",
    ]
    obj.process_korean_event(frame)
    auto.click_element_with_pos.assert_called_once_with((second["box"][0], second["box"][2]))


def test_korean_event_selects_unmarked_weapon_action_from_ocr(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    header = row("축복 및 방정식 보기", x=765, y=48, width=140)
    first = row("무기를 재주조한다", x=714, y=250, width=180)
    second = row("무기를 단련한다", x=714, y=360, width=180)
    third = row("무기를 정밀 단조한다", x=714, y=470, width=190)
    set_ocr(auto, header, first, row("기물 1개를 버리고 다시 획득한다", x=714, y=275, width=230),
            second, row("랜덤 기물 1개를 잃고 방정식 1개를 획득한다", x=714, y=385, width=270),
            third, row("기물 1개를 버리고 성급이 같거나 더 높은 랜덤 기물 1개를 획득한다",
                       x=714, y=495, width=280))
    frame = du.KoreanFrame(auto)

    assert [choice[1].split("|")[0] for choice in frame.event_choices] == [
        "무기를재주조한다", "무기를단련한다", "무기를정밀단조한다",
    ]
    obj.process_korean_event(frame)

    auto.click_element_with_pos.assert_called_once_with((third["box"][0], third["box"][2]))
    assert obj._korean_event_choice[0][-1] == frame.event_choices[-1][1]


def test_korean_event_keeps_short_marked_choice_title(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    header = row("축복 및 방정식 보기", x=765, y=48, width=140)
    short_marked = row("+팔아버리자", x=714, y=250, width=120)
    short_effect = row("*1~2 축복 3개를 획득한다", x=714, y=275, width=210)
    other = row("계획대로 발사한다", x=714, y=360, width=155)
    other_effect = row("우주 조각 100개를 소모하고 기물 2개를 획득한다", x=714, y=385, width=275)
    set_ocr(auto, header, short_marked, short_effect, other, other_effect)
    frame = du.KoreanFrame(auto)

    assert [choice[1].split("|")[0] for choice in frame.event_choices] == ["+팔아버리자"]
    obj.process_korean_event(frame)
    auto.click_element_with_pos.assert_called_once_with((short_marked["box"][0], short_marked["box"][2]))


def test_event_prompt_interacts_even_when_model_has_not_run(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    cfg = obj.open_korean_world_event.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    set_ocr(auto, row("(6/13) 제2차원-사건", x=30, y=10, width=170))
    assert not obj.open_korean_world_event(du.KoreanFrame(auto), None)
    auto.press_key.assert_not_called()

    set_ocr(auto, row("F → 사건", x=575, y=400, width=85))
    obj.korean_navigation_diagnostic = Mock(return_value="du-event-input")
    assert obj.open_korean_world_event(du.KoreanFrame(auto), None)
    assert obj.open_korean_world_event(du.KoreanFrame(auto), None)
    auto.press_key.assert_called_once_with("f")
    assert [call.args[0] for call in obj.korean_navigation_diagnostic.call_args_list] == [
        "event_interaction_input", "event_interaction_input_result",
    ]
    assert obj.korean_navigation_diagnostic.call_args_list[0].kwargs["key"] == "f"
    assert obj.korean_navigation_diagnostic.call_args_list[1].kwargs["dispatched"] is True


def test_separate_event_label_needs_verified_world_context(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    cfg = obj.open_korean_world_event.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    set_ocr(auto, row("사건", x=622, y=406, width=34))
    frame = du.KoreanFrame(auto)
    auto.find_element.return_value = None

    assert not obj.open_korean_world_event(frame, None)
    assert obj.open_korean_world_event(frame, du.Stage(6, 13, 2, "event"))
    auto.press_key.assert_called_once_with("f")


def test_world_event_prompt_strips_ocr_vertical_bar_prefix(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("|사건", x=647, y=406, width=40))

    assert du.KoreanFrame(auto).world_event_prompt("f") == "label"


def test_world_investigation_prompt_recognizes_korean_action_label(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("조사", x=644, y=414, width=33))

    assert du.KoreanFrame(auto).world_investigation_prompt()


def test_main_loop_opens_reward_objective_from_investigation_prompt(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    obj.open_korean_world_event.__func__.__globals__["cfg"].get_game_hotkey = (
        lambda name, default: default
    )
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    set_ocr(auto, row("조사", x=644, y=414, width=33))

    assert obj.open_korean_world_event(
        du.KoreanFrame(auto), du.Stage(8, 13, 2, "reward"),
    )
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.65)
    auto.press_key.assert_called_once_with("f")


def test_nearby_event_accepts_verified_investigation_prompt_without_detector_target(task):
    obj, auto, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    obj._korean_world_event = (0, 0)
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.world_interactable_rows.return_value = []
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.world_investigation_prompt.return_value = True
    frame.unknown_event_marker.return_value = False
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f") is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.65)
    assert obj._korean_verified_event_prompt > 0
    assert obj.open_korean_world_event(frame, du.Stage(5, 13, 2, "event"))
    auto.press_key.assert_called_once_with("f")


def test_nearby_event_skips_investigation_prompt_after_no_event_transition(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj._korean_ignored_investigation_prompt = True
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.world_interactable_rows.return_value = []
    frame.stage.return_value = du.Stage(5, 13, 2, "event")
    frame.world_investigation_prompt.return_value = True
    frame.unknown_event_marker.return_value = False
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f") is None
    assert not hasattr(obj, "_korean_verified_event_prompt")


def test_new_event_search_retries_investigation_prompt_after_saved_reentry(task, monkeypatch):
    obj, _, _ = task
    stage_key = "8/13|第二位面|奖励"
    obj.current_stage = stage_key
    obj._korean_ignored_investigation_stages = {stage_key}
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    frame.is_route_selection.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    services = obj.process_event_stage.__func__.__globals__
    services["Screenshot"].get_window.return_value = Mock()
    services["Screenshot"].get_window_region.return_value = (0, 0, 1920, 1080)
    monkeypatch.setattr(services["du"], "game_language", lambda _cfg: "ko_KR")

    obj.process_event_stage()

    assert stage_key not in obj._korean_ignored_investigation_stages
    assert not obj._korean_ignored_investigation_prompt


def test_nearby_korean_event_uses_event_prompt_threshold(task):
    obj, _, _ = task
    obj.current_stage = "5/13|第二位面|事件"
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = "label"
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f") is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.65)


def test_nearby_korean_event_rejects_workbench_prompt(task):
    obj, _, _ = task
    obj.current_stage = "4/13|第一位面|首领"
    obj._korean_boss_objective_incomplete = True
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.world_interactable_rows.return_value = [
        (None, ("창조물 작업대", 0.99)),
    ]
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is None


def test_leave_confirmation_cancels_unexpected_exit(task):
    obj, auto, _ = task
    set_ocr(
        auto,
        row("아직 사용하지 않은 열량이 있습니다. 정말 나가시겠습니까?", x=600, y=650),
        row("취소", x=700, y=742, width=60),
        row("확인", x=1150, y=742, width=60),
    )
    frame = du.KoreanFrame(auto, capture=False)

    assert obj.check_title(frame)

    auto.click_element_with_pos.assert_called_once_with(([700, 742], [760, 757]))


def test_leave_confirmation_confirms_only_for_scheduled_retry(task):
    obj, auto, _ = task
    obj._korean_navigation_leave_pending = True
    set_ocr(
        auto,
        row("아직 사용하지 않은 열량이 있습니다. 정말 나가시겠습니까?", x=600, y=650),
        row("취소", x=700, y=742, width=60),
        row("확인", x=1150, y=742, width=60),
    )
    frame = du.KoreanFrame(auto, capture=False)

    assert obj.check_title(frame)

    auto.click_element_with_pos.assert_called_once_with(([1150, 742], [1210, 757]))


def test_leave_confirmation_rechecks_dialog_after_rejected_click(task):
    obj, auto, _ = task
    obj._korean_navigation_leave_pending = True
    initial = Mock()
    initial.is_equation_archive.return_value = False
    initial.leave_confirmation_buttons.return_value = {
        "confirm": ((1100, 740), (1200, 760)),
    }
    refreshed = Mock()
    refreshed.leave_confirmation_buttons.return_value = {
        "confirm": ((1110, 741), (1210, 761)),
    }
    obj.korean_frame = Mock(return_value=refreshed)
    auto.click_element_with_pos.side_effect = [False, True]

    assert obj.check_title(initial)

    assert [call.args[0] for call in auto.click_element_with_pos.call_args_list] == [
        ((1100, 740), (1200, 760)),
        ((1110, 741), (1210, 761)),
    ]
    obj.korean_frame.assert_called_once_with()


def test_korean_workbench_does_not_trigger_escape_or_random_click(task):
    obj, auto, _ = task

    obj.process_korean_title("workbench", Mock())

    auto.press_key.assert_not_called()
    auto.click_element.assert_not_called()


def test_korean_workbench_close_miss_does_not_send_esc(task):
    obj, auto, _ = task
    auto.click_element.return_value = False

    obj.process_korean_title("workbench", Mock())

    auto.press_key.assert_not_called()


def test_korean_saved_stage_timer_restores_overdue_room(task, tmp_path, monkeypatch):
    import json

    obj, _, _ = task
    timer_file = tmp_path / "korean_stage_timer.json"
    timer_file.write_text(json.dumps({
        "stage": "4/13|1|boss", "started_at": 1234.5, "retry_attempt": 0,
    }), encoding="utf-8")
    monkeypatch.setitem(
        obj.load_korean_saved_stage.__globals__, "KOREAN_STAGE_TIMER_FILE", timer_file,
    )

    stage, started_at = obj.load_korean_saved_stage()

    assert (stage.current, stage.total, stage.plane, stage.station) == (4, 13, 1, "boss")
    assert started_at == 1234.5


def test_known_event_card_accepts_a_low_confidence_unlabeled_interaction_prompt(task):
    obj, auto, _ = task
    obj.current_stage = "10/13|第三位面|事件"
    obj.open_korean_world_event.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(10, 13, 3, "event")
    obj.interact_prompt = Mock(return_value=("f prompt", (1, 1)))
    frame = Mock()
    frame.world_event_prompt.return_value = None
    frame.stage.return_value = stage
    obj.korean_frame = Mock(return_value=frame)

    assert obj.nearby_korean_event("f", known_event_target=True) is frame
    obj.interact_prompt.assert_called_once_with("f", compact=True, threshold=0.75)
    obj._korean_world_event = (0, 0.0)
    assert obj.open_korean_world_event(frame, stage)
    auto.press_key.assert_called_once_with("f")


def test_forge_event_prompt_recovers_stage_when_stage_ocr_is_missing(task):
    obj, auto, _ = task
    cfg = obj.open_korean_world_event.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    obj.current_stage = "11/13|第三位面|铸造"
    stage = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.world_event_prompt.return_value = "label"
    frame.stage.side_effect = lambda expected_progress=None: (
        stage if expected_progress == (11, 13) else None
    )
    auto.find_element.return_value = None

    assert obj.open_korean_world_event(frame, None)
    auto.press_key.assert_called_once_with("f")
    auto.find_element.assert_not_called()


def test_main_loop_stage_read_retries_using_the_known_saved_progress(task):
    obj, _, _ = task
    obj.current_stage = "11/13|第三位面|铸造"
    expected = du.Stage(11, 13, 3, "forge")
    frame = Mock()
    frame.stage.side_effect = lambda expected_progress=None: (
        expected if expected_progress == (11, 13) else None
    )

    assert obj.read_korean_stage(frame) == expected
    assert frame.stage.call_args_list == [call(), call(expected_progress=(11, 13))]


def test_investigation_prompt_remains_retryable_until_two_interactions(task):
    obj, _, _ = task

    assert not obj.korean_investigation_prompt_exhausted(0)
    assert not obj.korean_investigation_prompt_exhausted(1)
    assert obj.korean_investigation_prompt_exhausted(2)


@pytest.mark.parametrize("equations", [None, (0, 3), (1, 3), (3, 3)])
def test_reward_exit_decision_uses_real_prompt_not_equation_count(task, equations):
    obj, auto, _ = task
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    auto.press_key.return_value = True
    frame = Mock()
    frame.has_sleeping_door.return_value = False
    frame.find.return_value = ("open", ((640, 400), (720, 440)))
    frame.world_event_progress.return_value = equations

    assert obj.open_korean_door(frame, du.Stage(8, 13, 2, "reward"))
    auto.press_key.assert_called_once_with("f")
    frame.world_event_progress.assert_not_called()


def test_blessing_reward_marks_only_battle_room_as_post_battle(task):
    obj, _, _ = task
    elite = du.Stage(8, 13, 2, "elite")
    event = du.Stage(5, 13, 2, "event")
    boss = du.Stage(13, 13, 3, "boss")

    assert obj.record_korean_post_battle_reward("blessing", elite)
    assert obj._korean_post_battle_progress == (8, 13)
    assert not obj.record_korean_post_battle_reward("blessing", event)
    assert not obj.record_korean_post_battle_reward("blessing", boss)
    assert obj._korean_post_battle_progress == (8, 13)
    assert not obj.record_korean_post_battle_reward("curio", elite)


def test_verified_elite_reward_allows_sleeping_exit_scan_without_unprompted_f_input(task, monkeypatch):
    obj, auto, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    stage = du.Stage(8, 13, 2, "elite")
    obj._korean_post_battle_progress = stage.progress
    frame = Mock()
    frame.world_enemy.return_value = None
    frame.has_sleeping_door.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_korean_world_enemy = Mock(return_value=None)
    obj.detect_random_door = Mock(return_value=((400, 300), (700, 900)))
    obj.process_random_door = Mock(return_value=False)

    assert not obj.follow_korean_post_battle_exit(stage)

    obj.detect_random_door.assert_called_once_with(threshold=0.01)
    obj.process_random_door.assert_called_once()
    auto.press_key.assert_not_called()


def test_confirmed_sleeping_reward_exit_stays_blocked_without_f_input(task):
    obj, auto, _ = task
    frame = Mock()
    frame.has_sleeping_door.return_value = True

    assert not obj.open_korean_door(frame, du.Stage(8, 13, 2, "reward"))
    assert obj._korean_door_locked
    auto.press_key.assert_not_called()


def test_candidate_confirmed_sleeping_door_stays_blocked_without_f_input(task):
    obj, auto, _ = task
    frame = Mock()
    frame.has_sleeping_door.return_value = False

    assert not obj.open_korean_door(
        frame, du.Stage(2, 13, 1, "event"), sleeping_marker_override=True,
    )
    assert obj._korean_door_locked
    auto.press_key.assert_not_called()


def test_korean_wall_escape_requires_the_game_window_to_own_foreground_input(task):
    obj, _, _ = task
    controller = Mock()
    controller.get_window_handle.return_value = 42
    foreground = Mock(side_effect=[7, 42])
    controller.switch_to_game.return_value = True

    assert type(obj).ensure_korean_input_window(controller, foreground)
    controller.switch_to_game.assert_called_once_with(force=True)


@pytest.mark.parametrize(("hwnd", "switch_result", "foreground_values", "background", "ready"), [
    (None, True, [None], False, False),
    (42, False, [7], False, False),
    (42, True, [7, 7], False, False),
    (42, False, [7], True, True),
])
def test_korean_wall_escape_does_not_dispatch_to_the_wrong_window(
        task, hwnd, switch_result, foreground_values, background, ready):
    obj, _, _ = task
    controller = Mock()
    controller.get_window_handle.return_value = hwnd
    controller.switch_to_game.return_value = switch_result
    foreground = Mock(side_effect=foreground_values)

    assert type(obj).ensure_korean_input_window(
        controller, foreground, background=background,
    ) is ready


def test_incomplete_boss_event_search_uses_bounded_forward_route_after_side_search(task):
    obj, _, _ = task

    routes = obj.korean_event_escape_routes(defer_forward=True)

    assert all(key != "w" for route in routes[:2] for key, _ in route)
    assert routes[2][-1] == ("w", 1.4)


def test_incomplete_boss_event_search_changes_routes_after_saved_retry(task):
    obj, _, _ = task

    first_retry = obj.korean_event_escape_routes(defer_forward=True, retry=1)
    second_retry = obj.korean_event_escape_routes(defer_forward=True, retry=2)

    assert first_retry[0][0][0] == "a"
    assert first_retry[2][0] == ("d", 2.2)
    assert second_retry[0][0] == ("d", 2.2)
    assert second_retry[1][0] == ("a", 2.2)
    assert all(any(key == "w" for key, _ in route) for route in second_retry)


def test_incomplete_boss_event_search_uses_distinct_routes_for_all_saved_retries(task):
    obj, _, _ = task

    retries = [obj.korean_event_escape_routes(defer_forward=True, retry=retry)
               for retry in range(5)]

    assert len({tuple(tuple(tuple(step) for step in route) for route in retry)
                for retry in retries}) == 5
    assert retries[3][0] == (("s", 1.8), ("a", 2.2))
    assert retries[4][0] == (("s", 2.0), ("a", 2.0), ("w", 1.6))


def test_reward_objective_search_changes_escape_route_after_saved_retry(task):
    obj, _, _ = task

    first_attempt = obj.korean_event_escape_routes_for_stage(
        "reward", incomplete_reward_objective=True, retry=0,
    )
    saved_retry = obj.korean_event_escape_routes_for_stage(
        "reward", incomplete_reward_objective=True, retry=1,
    )
    no_objective = obj.korean_event_escape_routes_for_stage("reward", retry=1)

    assert first_attempt == obj.korean_event_escape_routes(defer_forward=False)
    assert saved_retry == obj.korean_event_escape_routes(defer_forward=True, retry=1)
    assert no_objective == first_attempt


def test_check_stage_enters_reward_event_search_without_equation_objective(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    obj.process_event_stage = Mock()

    obj.check_stage(du.Stage(8, 13, 2, "reward"))

    obj.process_event_stage.assert_called_once_with(
        last_progress=None,
    )


def test_incomplete_final_boss_objective_uses_combat_target_search(task, monkeypatch):
    obj, _, _ = task
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    obj.current_stage = "13/13|第三位面|首领"
    obj.process_stage = True
    frame = Mock()
    frame.world_event_progress.return_value = (2, 4)
    frame.world_enemy.return_value = ("Lv95보스", 0.5)
    obj.process_battle_stage = Mock()
    obj.process_battle_stage_finish = Mock()

    assert obj.process_korean_final_boss_enemy(du.Stage(13, 13, 3, "boss"), frame)

    obj.process_battle_stage.assert_called_once_with(
        station_override="boss", expected_station="boss", expected_progress=(13, 13),
    )
    obj.process_battle_stage_finish.assert_not_called()


def test_main_loop_stage_read_ignores_out_of_range_ocr_before_retrying_saved_progress(task):
    obj, _, _ = task
    obj.current_stage = "8/13|第二位面|奖励"
    expected = du.Stage(8, 13, 2, "reward")
    frame = Mock()
    frame.stage.side_effect = [du.Stage(18, 13, 2, "reward"), expected]

    assert obj.read_korean_stage(frame) == expected
    assert frame.stage.call_args_list == [call(), call(expected_progress=(8, 13))]


def test_main_loop_stage_read_rejects_nonsequential_ocr_progress(task):
    obj, _, _ = task
    obj._korean_validated_progress = (8, 13)
    expected = du.Stage(8, 13, 2, "reward")
    frame = Mock()
    frame.stage.side_effect = [du.Stage(11, 13, 2, "reward"), expected]

    assert obj.read_korean_stage(frame) == expected
    assert frame.stage.call_args_list == [call(), call(expected_progress=(8, 13))]


def test_korean_stage_stall_watchdog_excludes_combat(task):
    obj, _, _ = task
    timeout = obj.korean_stage_stall_due.__globals__["KOREAN_NAVIGATION_TIMEOUT"]

    assert not obj.korean_stage_stall_due(10.0, 10.0 + timeout, in_combat=True)
    assert obj.korean_stage_stall_due(10.0, 10.0 + timeout, in_combat=False)


def test_stopped_stage_timer_grants_a_fresh_search_window(task):
    obj, _, _ = task
    timeout = obj.resolve_korean_stage_timer.__globals__["KOREAN_NAVIGATION_TIMEOUT"]

    start, elapsed, expired = obj.resolve_korean_stage_timer(
        started_at=100.0, monotonic_now=500.0, wall_now=100.0 + timeout + 900,
    )

    assert start == 500.0
    assert elapsed == timeout + 900
    assert expired

    start, elapsed, expired = obj.resolve_korean_stage_timer(
        started_at=100.0, monotonic_now=500.0, wall_now=100.0 + 90,
    )
    assert start == 410.0
    assert elapsed == 90
    assert not expired


def test_navigation_scan_watchdog_interrupts_stale_out_of_combat_stage(task, monkeypatch):
    obj, auto, _ = task
    timeout = obj.korean_stage_stall_due.__globals__["KOREAN_NAVIGATION_TIMEOUT"]
    stalled = obj.check_korean_navigation_watchdog.__func__.__globals__["KoreanNavigationStalled"]
    obj._korean_navigation_stage_started_at = time.monotonic() - timeout - 1
    monkeypatch.setattr(du, "korean_battle_controls", lambda image: (False, None))

    with pytest.raises(stalled, match="12분"):
        obj.check_korean_navigation_watchdog()


def test_navigation_scan_watchdog_keeps_live_combat_exempt(task, monkeypatch):
    obj, _, _ = task
    timeout = obj.korean_stage_stall_due.__globals__["KOREAN_NAVIGATION_TIMEOUT"]
    obj._korean_navigation_stage_started_at = time.monotonic() - timeout - 1
    monkeypatch.setattr(du, "korean_battle_controls", lambda image: (True, True))

    assert obj.check_korean_navigation_watchdog() is None


def test_boss_navigation_backs_out_and_retries_w_when_screen_stays_static(task, monkeypatch):
    import numpy as np
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080))
    auto.press_key.return_value = True
    auto.press_mouse.return_value = True
    obj.current_stage = "4/13|第一位面|boss"
    obj.check_korean_navigation_watchdog = Mock()
    obj.check_korean_boss_exit_candidate = Mock(return_value=False)
    stage_frame = Mock()
    stage_frame.stage.return_value = du.Stage(4, 13, 1, "boss")
    stage_frame.world_enemy.return_value = None
    stage_frame.image = auto.screenshot
    obj.korean_frame = Mock(return_value=stage_frame)
    obj.process_korean_battle_approach.__func__.__globals__["cfg"].game_title_name = "test"
    obj.process_korean_battle_approach.__func__.__globals__["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=1)
    monkeypatch.setattr(du, "korean_battle_controls", Mock(side_effect=[(False, None)] * 11 + [(True, True)]))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda image: np.array([1, 1, 1]))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=1), Mock(return_value=True), station="boss",
    )

    pressed = [call.args[0] for call in auto.press_key.call_args_list]
    assert pressed[:5] == ["w", "w", "s", "d", "w"]
    assert auto.press_mouse.call_count == 2


def test_elite_approaches_visible_enemy_before_detouring_for_laser(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "2/13|1|elite"
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    frame.stage.return_value = du.Stage(2, 13, 1, "elite")
    frame.world_enemy.return_value = ("Lv77포효의영구", 0.5)
    frame.world_event_progress.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    module_globals = obj.process_korean_battle_approach.__func__.__globals__
    monkeypatch.setattr(module_globals["cfg"], "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_battle_controls",
                        lambda _image: (True, True) if auto.press_key.called else (False, None))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: None)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: True)

    obj.process_korean_battle_approach(SimpleNamespace(_hWnd=1), Mock(return_value=True), station="elite")

    auto.press_key.assert_called_once_with("w", 0.85)
    assert obj.process_stage


@pytest.mark.parametrize("exit_found", [True, False])
def test_verified_elite_room_scans_for_exit_after_enemy_sweep(task, monkeypatch, exit_found):
    obj, auto, _ = task
    obj.current_stage = "2/13|1|elite"
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    frame.stage.return_value = du.Stage(2, 13, 1, "elite")
    frame.world_enemy.return_value = None
    frame.world_event_progress.return_value = None
    frame.in_area.return_value = []
    frame.image = auto.screenshot
    obj.korean_frame = Mock(return_value=frame)
    obj.scan_korean_battle_exit = Mock(return_value=exit_found)
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))
    monkeypatch.setattr(du, "korean_boss_view_sample", Mock(return_value=None))
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))

    window = SimpleNamespace(_hWnd=1)
    turn_camera = Mock(return_value=True)
    if exit_found:
        obj.process_korean_battle_approach(window, turn_camera, station="elite")
    else:
        error = obj.process_korean_battle_approach.__func__.__globals__["KoreanSearchExhausted"]
        with pytest.raises(error):
            obj.process_korean_battle_approach(window, turn_camera, station="elite")

    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    auto.press_mouse.assert_not_called()


def test_battle_room_scans_for_exit_after_full_enemy_nameplate_sweep(task, monkeypatch):
    import numpy as np
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080))
    obj.current_stage = "7/13|2|battle"
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    frame.stage.return_value = du.Stage(7, 13, 2, "battle")
    frame.world_enemy.return_value = None
    frame.world_event_progress.return_value = (2, 3)
    frame.image = auto.screenshot
    frame.resolution = auto.screenshot.size
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=None)
    obj.scan_korean_battle_exit = Mock(return_value=True)
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_battle_controls", Mock(return_value=(False, None)))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: np.array([1, 1, 1]))
    monkeypatch.setattr(du, "korean_boundary_ahead", Mock(return_value=False))
    turn_camera = Mock(return_value=True)

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=1), turn_camera, station="battle",
        expected_station="battle", expected_progress=(7, 13),
    )

    assert turn_camera.call_count == 8
    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    auto.press_mouse.assert_not_called()


def test_korean_battle_navigation_keeps_scanning_after_verified_hud_dropout(task, monkeypatch):
    import numpy as np
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080))
    obj.current_stage = "6/13|2|battle"
    obj.check_korean_navigation_watchdog = Mock()
    obj.detect_random_door = Mock(return_value=None)
    first_frame = Mock()
    first_frame.stage.return_value = du.Stage(6, 13, 2, "battle")
    first_frame.world_enemy.return_value = None
    first_frame.image = auto.screenshot
    missing_hud_frame = Mock()
    missing_hud_frame.stage.return_value = None
    missing_hud_frame.world_enemy.return_value = None
    missing_hud_frame.image = auto.screenshot
    obj.korean_frame = Mock(side_effect=[first_frame] + [missing_hud_frame] * 80)
    obj.scan_korean_battle_exit = Mock(return_value=False)
    module_globals = obj.process_korean_battle_approach.__func__.__globals__
    module_globals["cfg"].game_title_name = "test"
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    obj.process_korean_battle_approach.__func__.__globals__["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=1)
    turn_camera = Mock(return_value=True)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: np.array([1, 1, 1]))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)

    stalled = obj.process_korean_battle_approach.__func__.__globals__["KoreanNavigationStalled"]
    with pytest.raises(stalled):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=1), turn_camera, station="battle",
            expected_station="battle", expected_progress=(6, 13),
        )

    assert turn_camera.call_count >= 2
    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    obj.detect_random_door.assert_called_once_with(threshold=0.30)


def test_korean_battle_approaches_visible_enemy_after_attack_with_partial_room_header(task, monkeypatch):
    obj, auto, _ = task
    obj.current_stage = "7/13|2|battle"
    before = Mock()
    before.stage.return_value = du.Stage(7, 13, 2, "battle")
    before.world_enemy.return_value = ("Ly80심연의세이렌", 0.5)
    partial = Mock()
    partial.stage.return_value = None
    partial.stage_header_shows_progress.return_value = True
    partial.world_enemy.return_value = before.world_enemy.return_value
    partial.find.return_value = None
    obj.korean_frame = Mock(side_effect=[before, partial, partial])
    cfg = obj.process_korean_battle_approach.__func__.__globals__["cfg"]
    monkeypatch.setattr(cfg, "get_game_hotkey", lambda _name, default: default, raising=False)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (bool(auto.press_key.call_count), True))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: None)
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, **_kwargs: False)

    obj.process_korean_battle_approach(
        SimpleNamespace(_hWnd=1), Mock(return_value=True), station="battle",
        expected_station="battle", expected_progress=(7, 13),
    )

    auto.press_mouse.assert_called_once()
    auto.press_key.assert_called_once_with("w", 0.35)
    partial.stage_header_shows_progress.assert_called_once_with((7, 13))
    assert obj.process_stage


def test_battle_with_incomplete_room_counter_keeps_searching_enemies(task, monkeypatch):
    import numpy as np
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080))
    obj.current_stage = "10/13|第三位面|battle"
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    # The outer resume loop has confirmed this saved stage, but the smaller
    # per-frame OCR crop can miss it while the camera is obstructed.
    frame.stage.return_value = None
    # With no live world nameplate, the pending room objective can be searched.
    frame.world_enemy.return_value = None
    frame.world_event_progress.return_value = (3, 4)
    frame.world_interactable_target.return_value = None
    frame.image = auto.screenshot
    frame.resolution = (1920, 1080)
    obj.korean_frame = Mock(return_value=frame)
    obj.process_event_stage = Mock()
    obj.detect_random_door = Mock(return_value=None)
    obj.scan_korean_battle_exit = Mock(return_value=False)
    module_globals = obj.process_korean_battle_approach.__func__.__globals__
    module_globals["cfg"].game_title_name = "test"
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    module_globals["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=1)
    monkeypatch.setattr(module_globals["time"], "sleep", lambda _seconds: None)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, None))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: np.array([1, 2]))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)

    with pytest.raises(Exception, match="이름표 또는 전투 진입"):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=1), Mock(return_value=True), station="battle",
            expected_station="battle", expected_progress=(10, 13),
        )

    obj.process_event_stage.assert_not_called()
    obj.scan_korean_battle_exit.assert_called_once_with(door_threshold=0.30)
    auto.press_key.assert_called()
    assert any(call.args and call.args[0] in {"a", "d"} for call in auto.press_key.call_args_list)


def test_battle_with_visible_enemy_does_not_switch_to_event_search(task, monkeypatch):
    import numpy as np
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1920, 1080))
    obj.current_stage = "5/13|第二位面|battle"
    obj.check_korean_navigation_watchdog = Mock()
    frame = Mock()
    frame.stage.return_value = du.Stage(5, 13, 2, "battle")
    frame.world_enemy.return_value = ("Lv79명부무관", 0.50)
    frame.world_event_progress.return_value = (0, 3)
    frame.world_interactable_target.return_value = None
    frame.image = auto.screenshot
    frame.resolution = (1920, 1080)
    obj.korean_frame = Mock(return_value=frame)
    obj.process_event_stage = Mock()
    module_globals = obj.process_korean_battle_approach.__func__.__globals__
    module_globals["cfg"].game_title_name = "test"
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    monkeypatch.setattr(module_globals["time"], "sleep", lambda _seconds: None)
    monkeypatch.setattr(du, "korean_battle_controls", lambda _image: (False, False))
    monkeypatch.setattr(du, "korean_boss_view_sample", lambda _image: np.array([1, 2]))
    monkeypatch.setattr(du, "korean_boundary_ahead", lambda _image, *, target_x=None: False)

    with pytest.raises(Exception, match="이름표 또는 전투 진입"):
        obj.process_korean_battle_approach(
            SimpleNamespace(_hWnd=1), Mock(return_value=True), station="battle",
            expected_station="battle", expected_progress=(5, 13),
        )

    obj.process_event_stage.assert_not_called()
    auto.press_mouse.assert_called()
    frame.stage.assert_called_with(expected_progress=(5, 13), retry_enlarged=False)

def test_boss_stage_override_selects_korean_navigation_even_without_current_stage(task, monkeypatch):
    obj, _, _ = task
    obj.current_stage = ""
    obj.process_korean_battle_approach = Mock(return_value="approached")
    module_globals = obj.process_battle_stage.__func__.__globals__
    module_globals["cfg"].get_game_hotkey = lambda name, default: default
    module_globals["cfg"].game_title_name = "test"
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    monkeypatch.setattr(module_globals["du"], "game_language", lambda cfg: "ko_KR")
    monkeypatch.setitem(module_globals, "get_control_backend", lambda cfg: "local")
    window = SimpleNamespace(_hWnd=1)
    module_globals["Screenshot"].get_window.return_value = window
    obj.process_battle_stage.__func__.__globals__["auto"].input_handler.turn_camera = Mock()

    result = obj.process_battle_stage(
        station_override="boss", expected_station="boss", expected_progress=(4, 13),
    )

    assert result == "approached"
    obj.process_korean_battle_approach.assert_called_once_with(
        window, obj.process_battle_stage.__func__.__globals__["auto"].input_handler.turn_camera,
        station="boss", expected_station="boss", expected_progress=(4, 13),
    )


@pytest.mark.parametrize("missing", ["window", "camera"])
def test_korean_local_battle_never_falls_through_to_legacy_attack_loop(task, monkeypatch, missing):
    obj, auto, _ = task
    module_globals = obj.process_battle_stage.__func__.__globals__
    module_globals["cfg"].get_game_hotkey = lambda _name, default: default
    monkeypatch.setattr(module_globals["du"], "game_language", lambda _cfg: "ko_KR")
    monkeypatch.setitem(module_globals, "get_control_backend", lambda _cfg: "local")
    obj.process_korean_battle_approach = Mock(return_value="approached")
    if missing == "window":
        module_globals["Screenshot"].get_window.return_value = False
    else:
        module_globals["Screenshot"].get_window.return_value = SimpleNamespace(_hWnd=1)
        auto.input_handler = SimpleNamespace()

    with pytest.raises(RuntimeError, match="한국어 전투 탐색을 시작할 수 없습니다"):
        obj.process_battle_stage(
            station_override="boss", expected_station="boss", expected_progress=(4, 13),
        )

    obj.process_korean_battle_approach.assert_not_called()
    auto.press_key.assert_not_called()
    auto.press_mouse.assert_not_called()


@pytest.mark.parametrize("initial_miss, off_center", [(False, False), (True, False), (False, True)])
def test_korean_event_stage_walks_and_opens_korean_prompt(task, initial_miss, off_center):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].weekly_divergent_stable_mode = False
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(6, 13, 2, "event")
    near = Mock()
    near.stage.return_value = stage
    near.world_event_prompt.return_value = "label"
    near.is_event.return_value = False
    near.is_event.side_effect = [True] + [False] * 20
    near.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=near)
    obj.interact_prompt = Mock(return_value=True)
    auto.input_handler.turn_camera.return_value = True
    obj.nearby_korean_event = Mock(side_effect=[None, near])
    detected = [((470, 160), (554, 330))]
    detections = [[], detected] if initial_miss else [detected]
    if off_center:
        detections.insert(0, [((720, 160), (804, 330))])
    obj.detect_events = Mock(side_effect=detections)
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.check_auto_battle = Mock(return_value=False)
    obj.stage_visible = Mock(return_value=True)
    obj.process_random_door = Mock(return_value=True)

    obj.check_stage(stage)

    auto.press_key_down.assert_not_called()
    inputs = [call.args for call in auto.press_key.call_args_list]
    if initial_miss:
        assert inputs == [("f",)]
        assert auto.input_handler.turn_camera.call_args_list[0].args[1] == 1280
    elif off_center:
        assert inputs == [("f",)]
        assert auto.input_handler.turn_camera.call_args_list[0].args[1] == 62
    else:
        assert inputs == [("f",)]
    obj.process_random_door.assert_called_once()


@pytest.mark.parametrize("exit_found", [False, True])
def test_korean_event_detection_miss_does_not_complete_stage(task, exit_found):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].weekly_divergent_stable_mode = False
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    obj.detect_events = Mock(return_value=[])
    obj.detect_random_door = Mock(return_value=None)
    obj.nearby_korean_event = Mock(return_value=None)
    obj.process_random_door = Mock(return_value=exit_found)

    if exit_found:
        obj.process_event_stage()
    else:
        with pytest.raises(RuntimeError, match="사건 카드와 통과할 수 있는 어디로나 문"):
            obj.process_event_stage()

    assert not obj.process_stage
    expected_escape_inputs = [
        ("d", 2.0), ("w", 1.4),
        ("s", 1.8), ("a", 2.2), ("w", 1.4),
        ("s", 2.0), ("d", 2.6), ("w", 1.8),
    ]
    def pulses(duration):
        result = []
        remaining = duration
        while remaining > 0:
            pulse = min(0.45, remaining)
            result.append(pulse)
            remaining = max(0, remaining - pulse)
        return result

    expected_pulsed_inputs = [
        (key, pulse)
        for key, duration in expected_escape_inputs
        for pulse in pulses(duration)
    ]
    assert [call.args for call in auto.press_key.call_args_list] == (
        [] if exit_found else expected_pulsed_inputs
    )
    turns = [call.args[1] for call in auto.input_handler.turn_camera.call_args_list]
    assert turns == [1280] * (4 if exit_found else 16)
    assert not obj.process_stage
    auto.move_mouse.assert_not_called()
    expected_door_checks = 1 if exit_found else 4
    assert obj.process_random_door.call_count == expected_door_checks


def test_korean_event_escape_stops_when_door_appears_mid_route(task):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].weekly_divergent_stable_mode = False
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    obj.detect_events = Mock(return_value=[])
    obj.nearby_korean_event = Mock(return_value=None)
    door = ((470, 160), (554, 330))
    obj.detect_random_door = Mock(side_effect=[None, door])
    obj.process_random_door = Mock(side_effect=[False, True])

    obj.process_event_stage()

    assert [call.args for call in auto.press_key.call_args_list] == [("d", 0.45), ("d", 0.45)]
    assert obj.process_random_door.call_args_list == [call(), call(initial_result=door)]


def test_korean_event_search_follows_detected_door_before_turning_camera(task):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].weekly_divergent_stable_mode = False
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window.return_value = Mock(_hWnd=42)
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    door = ((760, 160), (890, 360))

    def detect_door():
        obj._korean_last_door_candidate = door
        return []

    obj.detect_events = Mock(side_effect=detect_door)
    obj.nearby_korean_event = Mock(return_value=None)

    def open_unlocked_door(**kwargs):
        obj._korean_door_locked = False
        return True

    obj.process_random_door = Mock(side_effect=open_unlocked_door)

    obj.process_event_stage()

    obj.process_random_door.assert_called_once_with(initial_result=door)
    auto.input_handler.turn_camera.assert_not_called()


def test_korean_event_can_open_second_nearby_card_when_door_search_fails(task):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(8, 13, 2, "event")
    frame = Mock()
    frame.stage.return_value = stage
    frame.world_event_prompt.return_value = "label"
    frame.is_event.return_value = False
    frame.is_event.side_effect = [True, False, False, False, False, False,
                                  True, False, False, False, False, False]
    frame.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_events = Mock(return_value=[((460, 160), (555, 330))])
    obj.nearby_korean_event = Mock(side_effect=[None, frame, frame, frame])
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.check_auto_battle = Mock(return_value=False)
    obj.process_re_enter = Mock(return_value=False)
    obj.process_random_door = Mock(side_effect=[False, True])

    obj.process_event_stage()

    obj.detect_events.assert_called_once()
    assert [call.args for call in auto.press_key.call_args_list] == [("f",), ("f",)]
    assert obj.process_random_door.call_count == 2
    auto.input_handler.turn_camera.assert_not_called()


def test_korean_event_checks_f_again_before_backing_away_from_lost_box(task):
    obj, auto, _ = task
    services = obj.process_event_stage.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(8, 13, 2, "event")
    frame.world_event_prompt.return_value = "label"
    frame.is_event.return_value = False
    frame.is_event.side_effect = [True] + [False] * 20
    frame.is_route_selection.return_value = False
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(side_effect=[False, False, True])
    obj.detect_events = Mock(side_effect=[[((460, 160), (555, 330))], []])
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.check_auto_battle = Mock(return_value=False)
    obj.process_random_door = Mock(return_value=True)

    obj.process_event_stage()

    obj.korean_frame.assert_any_call(areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL))
    obj.interact_prompt.assert_called_with("f", compact=True, threshold=0.75)
    auto.press_key.assert_called_once_with("f")
    auto.press_mouse.assert_not_called()


def test_korean_event_timeout_tracks_progress_across_multiple_pages(task):
    obj, _, _ = task
    frame = Mock()
    frame.event_progress_text.side_effect = [
        ((), "시뮬레이션우주당신은개척을시작했다"),
        ((), "시뮬레이션우주당신은새로운선택을한다"),
        ((), "구역선택상점을획득한다확인"),
        ((), "구역선택상점을획득한다확인"),
    ]
    obj.check_korean_event_progress(frame, 0)
    obj.check_korean_event_progress(frame, 30)
    obj.check_korean_event_progress(frame, 49)
    with pytest.raises(RuntimeError, match="45초"):
        obj.check_korean_event_progress(frame, 95)


def test_korean_event_timeout_caps_total_dialogue_time(task):
    obj, _, _ = task
    frame = Mock()
    frame.event_progress_text.side_effect = [((), letter * 25) for letter in "가나다라마바사아"]
    for now in (0, 40, 80, 120, 160, 200):
        obj.check_korean_event_progress(frame, now)

    obj.check_korean_event_progress(frame, 1199)
    with pytest.raises(RuntimeError, match="20분"):
        obj.check_korean_event_progress(frame, 1201)


def test_korean_blank_card_recognizes_discard_heading_below_three_rows(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto, row("구역1개를지정해공백구역으로변경한다이후우주조각150개를획득한다", x=65, y=96, width=395),
            row("카드더미", x=40, y=128, width=57),
            row("버린카드더미", x=40, y=476, width=84))
    assert du.KoreanFrame(auto).station_card_replacement_kind == "공백"


def test_korean_blank_card_recognizes_275_fragment_station_card(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto,
            row("구역1개를지정해공백구역으로변경한다이후우주조각275개를획득한다", x=31, y=97, width=435),
            row("카드더미", x=31, y=127, width=57),
            row("버린카드더미", x=31, y=476, width=84))
    assert du.KoreanFrame(auto).station_card_replacement_kind == "공백"


def test_selected_station_card_outline_is_found_in_letterboxed_screenshot(task):
    from PIL import Image, ImageDraw

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1050, 1680), "black")
    viewport = du.korean_viewport(auto.screenshot)
    x, y, width, height = du.area_in_viewport(du.n150_area(28, 212, 124, 104), viewport)
    bounds = (round(x * 1050), round(y * 1680), round((x + width) * 1050),
              round((y + height) * 1680))
    ImageDraw.Draw(auto.screenshot).rectangle(bounds, outline=(32, 245, 238), width=4)

    assert du.KoreanFrame(auto).has_selected_station_card()


def test_korean_blank_card_recognizes_observed_ocr_spacing_and_digit_errors(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto,
            row("구역1깨를지정해[공백구역으로변경한다이후우주조각150개를획득한다", x=24, y=48, width=401),
            row("카드더미", x=31, y=127, width=57),
            row("버린카드더미", x=31, y=476, width=84))
    assert du.KoreanFrame(auto).station_card_replacement_kind == "공백"


def test_korean_station_card_recognizes_beacon_assignment_with_ocr_errors(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    set_ocr(auto,
            row("전퇴구역을1개지정해기물저금동비곤을부여한다", x=24, y=48, width=401),
            row("카드더미", x=31, y=127, width=57),
            row("버린카드더미", x=31, y=476, width=84))
    assert du.KoreanFrame(auto).station_card_replacement_kind == "비콘 배정"


def test_cropped_blank_card_confirms_the_preselected_station(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (939, 611))
    operation = row("구역1개를지정해공백구역으로변경한다이후우주조각150개를획득한다", x=24, y=1, width=401)
    deck = row("카드더미", x=0, y=33, width=51)
    discarded = row("버린카드더미", x=1, y=174, width=74)
    selected = row("사건", x=713, y=29, width=30)
    confirm = row("확인", x=812, y=569, width=29)

    set_ocr(auto, operation, deck, selected, confirm)
    assert not obj.check_title()
    set_ocr(auto, operation, deck, discarded, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, operation, deck, discarded, selected, confirm)
    assert obj.check_title()
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_cropped_blank_card_accepts_ocr_variant_for_selected_elite(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (939, 611))
    operation = row("구역1개를지정해공백구역으로변경한다이후우주조각150개를획득한다", x=24, y=1, width=401)
    deck = row("카드더미", x=0, y=33, width=51)
    discarded = row("버린카드더미", x=1, y=174, width=74)
    selected = row("정에", x=730, y=31, width=30)
    confirm = row("확인", x=812, y=569, width=29)

    set_ocr(auto, operation, deck, discarded, selected, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_korean_loop_replays_wish_blank_card_and_route_across_stage_deadline(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.find_element.return_value = False
    clock = SimpleNamespace(
        now=0, monotonic=lambda: clock.now, time=lambda: clock.now,
        time_ns=lambda: int(clock.now * 1_000_000_000), sleep=lambda _: None,
    )
    monkeypatch.setitem(obj.loop.__func__.__globals__, "time", clock)
    wish_title = row("당신의기적을선택하세요", x=95, y=67, width=170)
    wish_card = row("기적 카드", x=190, y=380, width=95)
    wish_confirm = row("확인", x=500, y=674, width=31)
    blank_operation = row("구역1개를지정해공백구역으로변경한다이후우주조각150개를획득한다", x=24, y=1, width=401)
    blank_confirm = row("확인", x=812, y=569, width=29)
    route_title = row("다음행선지선택", x=50, y=50, width=94)
    route_card = row("전투", x=401, y=465, width=38)
    route_confirm = row("확인", x=610, y=680, width=29)
    capture = iter([
        (355, (1024, 768), (wish_title, wish_card, wish_confirm)),
        (356, (1024, 768), (wish_title, wish_card, wish_confirm)),
        (366, (939, 611), (blank_operation, row("카드더미", x=0, y=33, width=51),
                           row("버린카드더미", x=1, y=174, width=74),
                           row("사건", x=713, y=29, width=30), blank_confirm)),
        (400, (1024, 768), (route_title, route_card, route_confirm)),
        (401, (1024, 768), (route_title, route_card, route_confirm)),
        (402, (1024, 768), ()),
        (402, (1024, 768), ()),
    ])

    def take_screenshot(*args, **kwargs):
        clock.now, size, rows = next(capture)
        auto.screenshot = Image.new("RGB", size)
        set_ocr(auto, *rows)

    auto.take_screenshot.side_effect = take_screenshot
    obj.check_korean_settlement = Mock(side_effect=lambda frame: clock.now == 402)
    obj.finish_korean_run = Mock(return_value=True)

    assert obj.loop()
    assert [click.args[0] for click in auto.click_element_with_pos.call_args_list] == [
        (button["box"][0], button["box"][2]) for button in (wish_card, wish_confirm, blank_confirm, route_card, route_confirm)
    ]


def test_same_level_card_reroll_accepts_noisy_description_and_verified_button(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    image = Image.new("RGB", (726, 510))
    auto.screenshot = image
    heading = row("스테이션카드선택", x=1, y=0, width=88)
    operation = row("역음개지정하고갈은레별의변구역으로민경한다", x=22, y=32, width=223, confidence=0.92)
    deck = row("카드더미", x=0, y=57, width=39)
    discarded = row("버린카드더미", x=0, y=166, width=59)
    selected = row("사건", x=551, y=54, width=24)
    confirm = row("확인", x=628, y=473, width=23, confidence=0.79)
    set_ocr(auto, heading, operation, deck, discarded, selected, confirm)

    assert obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    ImageDraw.Draw(image).rounded_rectangle((560, 470, 719, 490), radius=10, fill="white")
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_full_n150_card_view_recognizes_selection_in_right_details_panel(task):
    from PIL import Image, ImageDraw

    obj, auto, _ = task
    image = Image.new("RGB", (1024, 1280))
    ImageDraw.Draw(image).rectangle((0, 256, 1023, 1023), fill="#333333")
    auto.screenshot = image

    def viewport_row(text, x, y, width):
        return row(text, x=x, y=y + 256, width=width)

    common = (
        viewport_row("스테이션카드선택", 52, 53, 105),
        viewport_row("구역을1개지정하고같은레벨의랜덤구역으로변경한다", 64, 96, 296),
        viewport_row("카드더미", 38, 128, 55),
        viewport_row("버린카드더미", 38, 267, 81),
        viewport_row("전투", 107, 233, 28),
    )
    confirm = viewport_row("확인", 852, 665, 30)

    set_ocr(auto, *common, confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_not_called()

    set_ocr(auto, *common, viewport_row("전투", 755, 124, 28), confirm)
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with((confirm["box"][0], confirm["box"][2]))


def test_korean_continue_from_entrance_uses_saved_progress_only(task):
    obj, auto, _ = task
    cfg = obj.continue_korean_saved_run.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    world, lobby, mode, restored = Mock(), Mock(), Mock(), Mock()
    world.find.side_effect = lambda name, *_: name == "world_entry"
    lobby.find.side_effect = lambda name, *_: ("start", "start-at") if name == "lobby_start" else None
    stage = du.Stage(9, 13, 2, "boss")
    restored.stage.return_value = stage
    mode.find.side_effect = lambda name, *_: {
        "lobby_start": None, "mode_page": ("open", None), "continue_run": ("continue", "continue-at"),
    }[name]
    obj.wait_korean = Mock(side_effect=[lobby, mode])
    obj.korean_frame = Mock(return_value=restored)
    assert obj.continue_korean_saved_run(world) == stage
    assert obj.wait_korean.call_args_list == [
        call("lobby_start", timeout=60), call("mode_page", timeout=90),
    ]
    auto.press_key.assert_called_once_with("f")
    assert auto.click_element_with_pos.call_args_list == [call("start-at"), call("continue-at")]


def test_korean_continue_stops_if_no_saved_progress_button(task):
    obj, auto, _ = task
    mode = Mock()
    mode.find.side_effect = lambda name, *_: name == "mode_page"
    with pytest.raises(RuntimeError, match="이어갈 탐사 진도가"):
        obj.continue_korean_saved_run(mode)
    auto.click_element_with_pos.assert_not_called()


def test_korean_continue_hud_timeout_only_clicks_saved_progress(task, monkeypatch):
    obj, auto, _ = task
    mode = Mock()
    mode.find.side_effect = lambda name, *_: {
        "mode_page": ("open", None), "continue_run": ("continue", "continue-at"),
        "end_previous": ("end", "end-at"),
    }.get(name)
    clock = Mock()
    clock.monotonic.side_effect = [0, 181]
    monkeypatch.setitem(obj.continue_korean_saved_run.__func__.__globals__, "time", clock)
    with pytest.raises(RuntimeError, match="저장된 구역"):
        obj.continue_korean_saved_run(mode)
    auto.click_element_with_pos.assert_called_once_with("continue-at")


def test_korean_continue_claims_express_supply_before_waiting_for_saved_stage(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 1280))
    mode = Mock()
    mode.find.side_effect = lambda name, *_: {
        "mode_page": ("open", None), "continue_run": ("continue", "continue-at"),
    }.get(name)
    claim = row("클릭하여 오늘의 보급품 수령하기", x=423, y=846, width=176)
    set_ocr(auto, claim)
    supply = du.KoreanFrame(auto)
    supply.stage = Mock(return_value=None)
    assert supply.find("train_supply", "claim")
    stage_frame = Mock()
    stage_frame.stage.return_value = du.Stage(5, 13, 2, "battle")
    obj.korean_frame = Mock(side_effect=[supply, stage_frame])

    assert obj.continue_korean_saved_run(mode) == du.Stage(5, 13, 2, "battle")
    assert auto.click_element_with_pos.call_args_list == [call("continue-at"), call(([423, 846], [599, 861]))]


def test_korean_title_handler_claims_express_supply_during_active_run(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    monkeypatch.setattr(du, "game_language", lambda _cfg: "ko_KR")
    auto.screenshot = Image.new("RGB", (1024, 1280))
    claim = row("클릭하여 오늘의 보급품 수령하기", x=423, y=846, width=176)
    set_ocr(auto, claim)
    frame = du.KoreanFrame(auto)
    frame.stage = Mock(return_value=du.Stage(4, 13, 2, "battle"))

    assert obj.check_title(frame)
    auto.click_element_with_pos.assert_called_once_with(([423, 846], [599, 861]))


def test_korean_next_station_reads_single_maintenance_card(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("다음 행선지 선택", x=56, y=62), row("정비", x=540, y=496, width=27))
    assert [name for name, _ in du.KoreanFrame(auto).route_choices()] == ["rest"]
    set_ocr(auto, row("[12/13제3차원-정비", x=38, y=9, width=130))
    assert du.KoreanFrame(auto).stage() == du.Stage(12, 13, 3, "rest")


def test_korean_mirror_event_can_claim_the_only_verified_reward(task):
    _, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    header = row("축복 및 방정식 보기", x=765, y=48, width=110)
    option = row("+옆에있는거울을줍는다", x=724, y=353, width=150)
    effect = row("기물획득계시의석경", x=722, y=375, width=140)
    set_ocr(auto, header, option, effect)
    frame = du.KoreanFrame(auto)
    assert len(frame.event_choices) == 1


def test_korean_discard_curio_uses_low_confidence_title_and_verified_button(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    title = row("기물 버리기", x=30, y=48, confidence=0.60)
    discard = row("0버리기", x=890, y=680, width=65)
    set_ocr(auto, title, discard)
    frame = du.KoreanFrame(auto)
    obj._korean_discard_selected = True

    assert obj.check_title(frame)
    auto.click_element_with_pos.assert_called_once_with((discard["box"][0], discard["box"][2]))


def test_korean_discard_curio_selects_card_before_pressing_discard(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("기물 버리기", x=30, y=48), row("버리기", x=890, y=680, width=55))
    frame = du.KoreanFrame(auto)

    assert obj.check_title(frame)
    auto.click_element.assert_called_once_with(du.n150_area(405, 225, 215, 330), "crop")
    assert obj._korean_discard_selected


def test_korean_event_leave_option_needs_the_event_options_header(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    leave = row("#떠난다", x=739, y=450, width=49)
    description = row("떠난다", x=719, y=476, width=45)
    set_ocr(auto, leave, description)
    assert du.KoreanFrame(auto).event_leave_choice is None
    set_ocr(auto, row("축복 및 방정식 보기", x=765, y=48, width=110), leave, description)
    frame = du.KoreanFrame(auto)
    assert frame.is_event()
    obj.process_korean_event(frame)
    auto.click_element_with_pos.assert_called_once()
    assert obj._korean_event_choice[0] == ("떠난다",)


def test_deferred_purchase_event_choice_requires_header_and_exact_free_option(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    deferred = row("* 늦게 구매하여 할인 혜택을 누린다", x=714, y=250, width=210)
    set_ocr(auto, deferred)
    assert du.KoreanFrame(auto).deferred_purchase_event_choice() is None

    header = row("축복 및 방정식 보기", x=765, y=48, width=140)
    priced = row("* 녹슨 아스트롤라베를 고른다", x=714, y=360, width=220)
    set_ocr(auto, header, priced,
            row("우주 조각 150개를 소모하고 기물 2개를 구매한다", x=714, y=385, width=240),
            deferred,
            row("모든 상품에 할인이 적용되지만 가장 비싼 상품은 다른 사람이 사 갈 수 있다",
                x=714, y=275, width=250))
    frame = du.KoreanFrame(auto)

    assert frame.deferred_purchase_event_choice() == (deferred["box"][0], deferred["box"][2])


def test_korean_event_confirmation_waits_through_slow_cpu_ocr(task, monkeypatch):
    obj, auto, _ = task
    frame = Mock()
    confirmation = ((400, 500), (450, 520))
    frame.event_choice_confirmation.return_value = confirmation
    obj._korean_event_choice = (("choice",), time.monotonic())
    clock = obj.pending_korean_event_confirmation.__func__.__globals__["time"]
    monkeypatch.setattr(clock, "monotonic", lambda: time.monotonic() + 60)

    obj.process_korean_event(frame)

    auto.click_element_with_pos.assert_called_once_with(confirmation)
    assert obj._korean_event_choice is None


def test_korean_blessing_deadline_renews_when_the_cards_change_after_confirm(task):
    from PIL import Image

    obj, _, _ = task
    obj._korean_selection = "blessing", time.monotonic() - 60
    obj._n150_last_confirm = "blessing", time.monotonic() - 5
    original = Image.new("RGB", (1024, 768))
    obj._korean_reward_before_confirm = du.korean_reward_card_sample(original)
    frame = Mock(image=Image.new("RGB", (1024, 768), "white"))
    frame.find.return_value = None
    frame.in_area.return_value = []

    obj.process_korean_title("blessing", frame)

    assert time.monotonic() - obj._korean_selection[1] < 1
    assert obj._n150_last_confirm is None
    assert obj._n150_card_selected_title is None


def test_korean_bonus_blessing_reselects_after_card_row_temporarily_disappears(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    obj._korean_selection = "blessing", time.monotonic()
    obj._n150_card_selected_title = "blessing"
    obj._n150_last_confirm = "blessing", time.monotonic() - 2
    frame = Mock(image=Image.new("RGB", (1024, 768)))
    frame.in_area.return_value = []

    obj.process_korean_title("blessing", frame)

    assert obj._n150_card_selected_title is None
    auto.click_element_with_pos.assert_not_called()


@pytest.mark.parametrize("previously_selected", [False, True])
def test_korean_blessing_selects_leftmost_visible_card_after_slow_ocr(task, monkeypatch, previously_selected):
    from PIL import Image

    obj, auto, _ = task
    obj._korean_selection = "blessing", time.monotonic() - 50
    obj._n150_last_confirm = "blessing", time.monotonic() - 20
    if previously_selected:
        obj._n150_card_selected_title = "blessing"
    frame = Mock(image=Image.new("RGB", (1024, 768), "white"))
    frame.find.side_effect = lambda group, *_args: ("confirm", (700, 700)) if group == "blessing_confirm" else None
    frame.in_area.return_value = [
        (((490, 650), (530, 650), (530, 672), (490, 672)), ("식쌍성", 0.95)),
        (((760, 650), (820, 650), (820, 672), (760, 672)), ("신성폭발", 0.95)),
    ]
    frame.resolution = (1024, 1345)
    refreshed = Mock()
    refreshed.find.return_value = ("confirm", (700, 700))
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=refreshed))
    auto.calculate_text_position.return_value = (490, 650), (530, 672)
    auto.click_element_with_pos.return_value = True

    obj.process_korean_title("blessing", frame)

    frame.in_area.assert_called_once_with(du.n150_area(100, 320, 840, 160))
    auto.calculate_text_position.assert_called_once_with(
        ((490, 650), (530, 650), (530, 672), (490, 672)), relative=False,
    )
    assert auto.click_element_with_pos.call_args_list == [
        call(((490, 650), (530, 672))), call((700, 700)),
    ]
    assert obj._n150_last_confirm[0] == "blessing"
    assert obj._n150_confirm_retries["blessing"] == 0


def test_korean_blessing_uses_left_card_position_when_ocr_misses_all_titles(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    obj._korean_selection = "blessing", time.monotonic()
    frame = Mock(image=Image.new("RGB", (1024, 768), "black"))
    frame.find.return_value = None
    frame.in_area.return_value = []
    frame.resolution = (1024, 768)
    frame.viewport = (0, 0, 1, 1)
    refreshed = Mock()
    refreshed.find.return_value = ("confirm", (700, 700))
    monkeypatch.setattr(du, "KoreanFrame", Mock(return_value=refreshed))
    monkeypatch.setattr(du, "korean_reward_cards_visible", lambda _image: True)
    auto.click_element_with_pos.return_value = True

    obj.process_korean_title("blessing", frame)

    assert auto.click_element_with_pos.call_args_list == [call((255, 367.5)), call((700, 700))]
    assert obj._n150_card_selected_title == "blessing"
    assert obj._n150_last_confirm[0] == "blessing"


def test_korean_reward_card_visibility_requires_multiple_visible_panels():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (1024, 768), "black")
    draw = ImageDraw.Draw(image)
    draw.rectangle((404, 245, 620, 355), fill="#365a9a")
    assert not du.korean_reward_cards_visible(image)
    draw.rectangle((659, 245, 874, 355), fill="#365a9a")
    assert du.korean_reward_cards_visible(image)
