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
        frame("wrong-area.png", row("방정식을 선택하세요", x=60, y=22)),
        frame("short.png", row("사건")),
        frame("ambiguous.png", row("방정식을선택하세요"), row("일반 적 처치! 축복 1회 선택 가능")),
        frame("low.png", row("방정식을선택하세요", confidence=0.79)),
        frame("longer.png", row("방정식을선택하세요방법")),
        frame("progress.png", row("• （ 5 / 13 ）제 2 차원 — 전투", x=72, y=19, width=160)),
        frame("both-modes.png", row("일반연산", x=470, y=325), row("주기연산", x=470, y=420)),
    ]
    write_jsonl(tmp_path / "ocr.jsonl", ocr)
    write_jsonl(tmp_path / "events.jsonl", [*ocr, frame("no-ocr.png")])

    report = replay(tmp_path, data=tmp_path)
    assert report["missing_ocr"] == ["no-ocr.png"]
    decisions = {item["image"]: item["decisions"] for item in report["frames"]}
    for image in ("spacing.png", "joined.png"):
        assert decisions[image]["title"]["hits"] == [{"id": "equation", "row": 0, "status": "matched"}]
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


@pytest.fixture
def task(monkeypatch):
    auto = Mock()
    auto.screenshot = SimpleNamespace(size=(1920, 1080))
    auto.calculate_text_position.side_effect = lambda box, relative: (box[0], box[2])
    for name, exports in {
        "module.automation": {"auto": auto},
        "module.automation.automation": {"screenshot_retry_timeout": lambda _: nullcontext()},
        "utils.screenshot_util": {"save_error_screenshot": Mock()},
        "module.config": {"cfg": SimpleNamespace(divergent_station_priority_enable=False)},
        "module.config.platform": {"get_control_backend": lambda cfg: "native"},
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

    path = Path(__file__).resolve().parents[2] / "tasks/weekly/divergent_universe.py"
    spec = importlib.util.spec_from_file_location("_test_du_replay_task", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=Mock(), monotonic=time.monotonic))
    registry = {}
    monkeypatch.setattr(du, "strings", lambda: registry)
    monkeypatch.setenv("M7A_GAME_LANGUAGE", "ko_KR")
    return module.DivergentUniverse(), auto, registry


def set_ocr(auto, *rows):
    auto.ocr_result = [(r["box"], (r["text"], r["confidence"])) for r in rows]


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
    confirm = row("구역선택확정", x=850, y=964)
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
    assert [call.args[0][0] for call in auto.click_element_with_pos.call_args_list] == [
        [810, 677], [269, 367], [842, 681],
    ]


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


def test_korean_reconnect_rejects_different_stage(task):
    from PIL import Image

    obj, auto, _ = task
    obj.current_stage = "8/13|第二位面|事件"
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("(3/13) 제1차원-사건", x=30, y=10, width=170))

    with pytest.raises(RuntimeError, match="다른 탐사 구역"):
        obj.reconnect_korean_stage()

    auto.click_element_with_pos.assert_not_called()


def test_new_korean_run_resumes_instead_of_starting_again(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    obj.current_stage = "8/13|第二位面|事件"
    services = obj.run_korean.__func__.__globals__
    monkeypatch.setitem(services, "get_control_backend", lambda cfg: "local")
    monkeypatch.setattr(sys.modules["module.automation.automation"], "capture_viewport", lambda _: nullcontext(), raising=False)
    obj.run = Mock(side_effect=services["KoreanDisconnect"]("disconnect"))
    obj.reconnect_korean_stage = Mock()
    obj.loop = Mock(return_value=True)

    assert obj.run_korean("normal")
    obj.run.assert_called_once_with("normal")
    obj.reconnect_korean_stage.assert_called_once_with()
    obj.loop.assert_called_once_with(resume=True)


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


def test_korean_door_accepts_the_nearby_prompt_and_limits_retries(task):
    from PIL import Image

    obj, auto, _ = task
    auto.screenshot = Image.new("RGB", (797, 688))
    auto.press_key.return_value = True
    obj.open_korean_door.__func__.__globals__["cfg"].get_game_hotkey = lambda name, default: default
    stage = du.Stage(1, 13, 1, "battle")
    set_ocr(auto, row("어디로나문", x=511, y=394, width=74))

    frame = du.KoreanFrame(auto)
    assert not obj.open_korean_door(frame, None)
    assert obj.open_korean_door(frame, stage)
    assert obj.open_korean_door(frame, stage)
    with pytest.raises(RuntimeError, match="두 번"):
        obj.open_korean_door(frame, stage)
    assert auto.press_key.call_count == 2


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
    confirm = row("확인", x=600, y=645, width=25)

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
    auto.click_element_with_pos.assert_called_once_with((battle["box"][0], battle["box"][2]))
    auto.click_element_with_pos.reset_mock()

    ImageDraw.Draw(image).rounded_rectangle((506, 635, 719, 666), radius=15, fill=(219, 236, 92))
    assert obj.check_title()
    auto.click_element_with_pos.assert_called_once_with(((506, 635), (720, 667)))


def test_korean_event_detection_recovers_a_side_on_card_beside_the_door(task):
    obj, auto, _ = task
    auto.screenshot = SimpleNamespace(size=(1024, 768))
    auto.screenshot_scale_factor = 1
    oversized = ((80, 40), (920, 640))
    wrong_place = ((180, 236), (247, 380))
    card = ((757, 236), (824, 380))
    door = ((802, 251), (889, 378))
    auto.find_element.side_effect = [[oversized], door, [wrong_place, card]]

    assert obj.detect_events() == [card]
    assert [call.args[2] for call in auto.find_element.call_args_list] == [0.2, 0.75, 0.01]


def test_korean_door_detection_uses_original_threshold(task, monkeypatch):
    obj, auto, _ = task
    for language in ("ko_KR", "zh_CN"):
        monkeypatch.setenv("M7A_GAME_LANGUAGE", language)
        obj.detect_random_door()
        assert auto.find_element.call_args.kwargs["threshold"] == 0.01


def test_korean_original_door_walk_still_uses_localized_interaction(task):
    obj, auto, _ = task
    services = obj.process_random_door.__func__.__globals__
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
    auto.press_key_down.assert_not_called()
    auto.press_key.assert_called_once_with("f")


def test_korean_door_stops_when_close_without_progress_or_prompt(task):
    obj, auto, _ = task
    services = obj.process_random_door.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    stage = du.Stage(8, 13, 2, "event")
    frame = Mock()
    frame.stage.return_value = stage
    frame.find.return_value = None
    frame.world_event_prompt.return_value = None
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_random_door = Mock(return_value=((240, 150), (780, 690)))
    obj.interact_prompt = Mock(return_value=False)

    assert not obj.process_random_door()
    assert [call.args[0] for call in auto.press_key.call_args_list] == ["w", "w", "w"]


def test_korean_door_stops_aligning_when_another_event_prompt_appears(task):
    obj, auto, _ = task
    services = obj.process_random_door.__func__.__globals__
    services["cfg"].get_game_hotkey = lambda name, default: default
    services["cfg"].game_title_name = "test"
    services["Screenshot"].get_window_region.return_value = (0, 0, 1024, 768)
    frame = Mock()
    frame.stage.return_value = du.Stage(8, 13, 2, "event")
    frame.find.return_value = None
    frame.world_event_prompt.side_effect = [None, "label"]
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(return_value=True)
    obj.detect_random_door = Mock(return_value=((110, 160), (250, 330)))

    assert not obj.process_random_door()
    auto.press_key.assert_not_called()


@pytest.mark.parametrize("text", ["*[9/13제2차원-보스", "+[9/13제2차원보스"])
def test_focused_stage_ocr_accepts_punctuation_from_hud_marker(task, text):
    _, auto, _ = task
    set_ocr(auto, row(text, x=72, y=19, width=160))
    assert du.KoreanFrame(auto).stage() == du.Stage(9, 13, 2, "boss")


def test_korean_boss_hud_corrects_impossible_progress_only_when_it_matches_the_known_zone(task):
    _, auto, _ = task
    set_ocr(auto, row("19/13제2차원-보스", x=72, y=19, width=160))
    frame = du.KoreanFrame(auto)
    assert not frame.stage()
    assert not frame.stage(expected_progress=(8, 13))
    assert frame.stage(expected_progress=(9, 13)) == du.Stage(9, 13, 2, "boss")


def test_korean_truncated_boss_hud_requires_an_exact_door_prompt_to_press_f(task):
    obj, auto, _ = task
    cfg = obj.open_korean_door.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default
    hud = row("[9/13제2차원-보:", x=60, y=18, width=180)
    set_ocr(auto, hud)
    frame = du.KoreanFrame(auto)
    assert frame.stage() is None
    assert frame.truncated_boss_progress() == (9, 13)
    assert not obj.open_korean_door(frame, None)
    set_ocr(auto, hud, row("어디로나 문", x=1200, y=575, width=130))
    assert obj.open_korean_door(du.KoreanFrame(auto), None)
    auto.press_key.assert_called_once_with("f")


def test_korean_boss_boundary_detector_uses_world_view():
    from PIL import Image

    image = Image.new("RGB", (1024, 768))
    image.paste((255, 35, 25), (310, 324, 670, 330))
    assert du.korean_boundary_ahead(image)
    image.paste("black", (0, 0, 1024, 768))
    image.paste((255, 35, 25), (0, 48, 200, 105))
    assert not du.korean_boundary_ahead(image)


def test_korean_boss_nameplate_ignores_player_level_and_hud(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("Lv7/20", x=210, y=125), row("LV52문지지금조각상", x=462, y=92),
            row("Lv52문지기금조각상", x=465, y=620))

    name, x = du.KoreanFrame(auto).world_enemy()

    assert name == "LV52문지지금조각상"
    assert x == 0.5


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


def test_korean_boss_reacquires_before_approaching_and_confirms_combat(task, monkeypatch):
    obj, auto, _ = task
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
        call.turn_camera(42, 160), call.turn_camera(42, 95), call.turn_camera(42, 0), call.press_mouse(),
        call.turn_camera(42, 0), call.press_key("w", 0.35),
    ]
    assert obj.process_stage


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


def test_korean_auto_battle_only_toggles_once_for_confirmed_off_state(task):
    obj, auto, _ = task
    cfg = obj.check_korean_auto_battle.__func__.__globals__["cfg"]
    cfg.get_game_hotkey = lambda name, default: default

    for state in (None, True, False, False, True, None, False):
        obj.check_korean_auto_battle(state)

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
    assert obj.open_korean_world_event(du.KoreanFrame(auto), None)
    assert obj.open_korean_world_event(du.KoreanFrame(auto), None)
    auto.press_key.assert_called_once_with("f")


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
    near.is_event.return_value = True
    obj.korean_frame = Mock(return_value=near)
    obj.interact_prompt = Mock(return_value=True)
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
        assert inputs == [("s", 0.45), ("f",)]
    elif off_center:
        assert inputs == [("d",), ("f",)]
        assert auto.press_key.call_args_list[0].kwargs == {"wait_time": 0.15}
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
    obj.nearby_korean_event = Mock(return_value=None)
    obj.process_random_door = Mock(return_value=exit_found)

    if exit_found:
        obj.process_event_stage()
    else:
        with pytest.raises(RuntimeError, match="사건 카드와 통과할 수 있는 어디로나 문"):
            obj.process_event_stage()

    assert not obj.process_stage
    assert [call.args[0] for call in auto.press_key.call_args_list] == ["s", "a", "d"]
    assert [call.args[1] for call in auto.input_handler.turn_camera.call_args_list] == [
        160, 160, -160, -160, -160, -160, 160, 160,
    ]
    auto.move_mouse.assert_not_called()
    obj.process_random_door.assert_called_once()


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
    frame.is_event.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    obj.detect_events = Mock(return_value=[((460, 160), (555, 330))])
    obj.nearby_korean_event = Mock(side_effect=[None, frame, frame])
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
    frame.is_event.return_value = True
    obj.korean_frame = Mock(return_value=frame)
    obj.interact_prompt = Mock(side_effect=[False, False, True])
    obj.detect_events = Mock(side_effect=[[((460, 160), (555, 330))], []])
    obj.check_click_close = Mock(return_value=False)
    obj.check_title = Mock(return_value=False)
    obj.check_auto_battle = Mock(return_value=False)
    obj.process_random_door = Mock(return_value=True)

    obj.process_event_stage()

    obj.korean_frame.assert_any_call(areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL))
    obj.interact_prompt.assert_called_with("f", compact=True, threshold=0.86)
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
    frame.event_progress_text.side_effect = [((), letter * 25) for letter in "가나다라마바"]
    for now in (0, 40, 80, 120, 160):
        obj.check_korean_event_progress(frame, now)

    with pytest.raises(RuntimeError, match="3분"):
        obj.check_korean_event_progress(frame, 181)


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


def test_korean_loop_replays_wish_blank_card_and_route_across_stage_deadline(task, monkeypatch):
    from PIL import Image

    obj, auto, _ = task
    clock = SimpleNamespace(now=0, monotonic=lambda: clock.now, sleep=lambda _: None)
    monkeypatch.setitem(obj.loop.__func__.__globals__, "time", clock)
    wish_title = row("당신의기적을선택하세요", x=95, y=67, width=170)
    wish_confirm = row("확인", x=500, y=674, width=31)
    blank_operation = row("구역1개를지정해공백구역으로변경한다이후우주조각150개를획득한다", x=24, y=1, width=401)
    blank_confirm = row("확인", x=812, y=569, width=29)
    route_title = row("다음행선지선택", x=50, y=50, width=94)
    route_card = row("전투", x=401, y=465, width=38)
    route_confirm = row("확인", x=601, y=681, width=29)
    capture = iter([
        (355, (1024, 768), (wish_title, wish_confirm)),
        (356, (1024, 768), (wish_title, wish_confirm)),
        (366, (939, 611), (blank_operation, row("카드더미", x=0, y=33, width=51),
                           row("버린카드더미", x=1, y=174, width=74),
                           row("사건", x=713, y=29, width=30), blank_confirm)),
        (400, (1024, 768), (route_title, route_card, route_confirm)),
        (401, (1024, 768), (route_title, route_card, route_confirm)),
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
        (button["box"][0], button["box"][2]) for button in (wish_confirm, blank_confirm, route_card, route_confirm)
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
    auto.press_key.assert_called_once_with("f")
    assert auto.click_element_with_pos.call_args_list == [call("start-at"), call("continue-at")]


def test_korean_continue_stops_if_no_saved_progress_button(task):
    obj, auto, _ = task
    mode = Mock()
    mode.find.side_effect = lambda name, *_: name == "mode_page"
    with pytest.raises(RuntimeError, match="이어갈 탐사 진도가"):
        obj.continue_korean_saved_run(mode)
    auto.click_element_with_pos.assert_not_called()


def test_korean_next_station_reads_single_maintenance_card(task):
    from PIL import Image

    _, auto, _ = task
    auto.screenshot = Image.new("RGB", (1024, 768))
    set_ocr(auto, row("다음 행선지 선택", x=56, y=62), row("정비", x=540, y=496, width=27))
    assert [name for name, _ in du.KoreanFrame(auto).route_choices()] == ["rest"]
    set_ocr(auto, row("[12/13제3차원-정비", x=38, y=9, width=130))
    assert du.KoreanFrame(auto).stage() == du.Stage(12, 13, 3, "rest")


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


def test_korean_blessing_deadline_renews_when_the_cards_change_after_confirm(task):
    from PIL import Image

    obj, _, _ = task
    obj._korean_selection = "blessing", time.monotonic() - 60
    obj._n150_last_confirm = "blessing", time.monotonic() - 5
    original = Image.new("RGB", (1024, 768))
    obj._korean_reward_before_confirm = du.korean_reward_card_sample(original)
    frame = Mock(image=Image.new("RGB", (1024, 768), "white"))
    frame.find.return_value = None

    obj.process_korean_title("blessing", frame)

    assert time.monotonic() - obj._korean_selection[1] < 1
    assert obj._n150_last_confirm is None
