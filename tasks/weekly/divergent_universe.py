from utils import paths
from utils.game_options import game_option_enabled
from utils.pause import pause_ctl
from module.screen import screen
from module.automation import auto
from module.diagnostics import latency
from module.config import cfg
from module.config.platform import get_control_backend
from module.logger import log
from module.automation.screenshot import Screenshot
from module.notification.notification import NotificationLevel
from tasks.base.base import Base
from tasks.base.task_steps import optional_reward
from utils.date import Date
from module.overview import plan
from utils.game_key_templates import find_interact_prompt, find_key_prompt
from difflib import SequenceMatcher
from typing import Literal, Tuple, Optional
import numpy as np
import time
import os
import re
import json
import hashlib
from pathlib import Path
from tasks.power.power import Power
from tasks.weekly.weekly_reward import claim_weekly_reward
from tools.localization import du_recognition as du
from tools.test_harness import du_observer


class KoreanDisconnect(RuntimeError):
    pass


class KoreanNavigationStalled(RuntimeError):
    def __init__(self, message, *, resume_exit=False):
        super().__init__(message)
        self.resume_exit = resume_exit


class KoreanBoundaryBlocked(KoreanNavigationStalled):
    pass


class KoreanSearchExhausted(KoreanNavigationStalled):
    pass


KOREAN_NAVIGATION_TIMEOUT = 12 * 60
KOREAN_STAGE_MAX_RECOVERIES = 4
KOREAN_SELECTION_TIMEOUT = 3 * 60
KOREAN_MAX_CONSECUTIVE_DEFEATS = 3
KOREAN_BOSS_MARKER_MAX_TURNS = 16
KOREAN_BATTLE_DOOR_PROMPT_THRESHOLD = 0.75
KOREAN_BATTLE_EXIT_RETRY_DELAY = 180.0
KOREAN_AUTO_BATTLE_RETRY_INTERVAL = 8.0
KOREAN_AUTO_BATTLE_MAX_ATTEMPTS = 3
_UNREAD_STAGE = object()
KOREAN_STAGE_TIMER_FILE = Path(paths.logs_dir()) / "korean_stage_timer.json"
KOREAN_ROUTE_LOADING_OCR_AREAS = (
    du.n150_area(0, 0, 1024, 140),       # stage/header and route controls
    du.n150_area(130, 330, 770, 240),    # station cards and route instruction
    du.n150_area(300, 600, 420, 150),    # reroll and confirmation controls
    du.n150_area(310, 343, 404, 82),     # server disconnect dialog
)


class DivergentUniverse:
    def __init__(self):
        self.screenshot = None  # 任务截图
        self.result: Optional[bool] = None  # 对局结果
        self.current_stage: str = ""  # 当前关卡阶段
        self.process_stage: bool = False  # 是否正在处理关卡中
        self.end_loop: bool = False  # 是否结束主循环
        self._save_attempted: bool = False  # 本轮是否尝试过存档
        self.stage_finish: bool = False  # 是否完成当前阶段
        self.unsupported_area: bool = False  # 是否遇到暂不支持区域
        self._korean_selection = None
        self._korean_reward_before_confirm = None
        self._korean_route_pending = None
        self._korean_door_attempts = (None, 0)
        self._korean_post_battle_door_rejected_progress = None
        self._korean_battle_exit_rejected_progress = None
        self._korean_post_battle_objective_retry_at = 0.0
        self._korean_auto_request = None
        self._korean_auto_request_stage = ""
        self._korean_event_choice = None
        self._korean_discard_selected = False
        self._korean_world_event = (0, 0.0)
        self._korean_event_progress = None
        self._korean_unknown_stage_door_attempts = 0
        self._korean_card_replacement_confirm = None
        self._korean_navigation_leave_pending = False
        self._korean_settlement_returned = False

    @staticmethod
    def load_korean_stage_timer(stage_key):
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            started_at = (data.get("started_at")
                          if DivergentUniverse.same_korean_stage_key(data.get("stage"), stage_key)
                          else None)
            return float(started_at) if started_at is not None else None
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    def resolve_korean_stage_timer(started_at, monotonic_now, wall_now):
        """Resume a recent stage timer, but grant a fresh search after a stopped run."""
        if started_at is None:
            return monotonic_now, 0.0, False
        elapsed = max(0.0, wall_now - started_at)
        if elapsed >= KOREAN_NAVIGATION_TIMEOUT:
            return monotonic_now, elapsed, True
        return monotonic_now - elapsed, elapsed, False

    @staticmethod
    def korean_saved_battle_resume_action(stage, visible_enemy, sleeping_door, open_door):
        """Choose an exit only when the room shows an active door prompt."""
        if not stage or du.stage_route(stage.station) != "battle":
            return None
        if visible_enemy or sleeping_door or not open_door:
            return "combat"
        return "exit"

    @staticmethod
    def korean_route_loading_ocr_areas(route_pending, confirmed_at, now):
        """Limit OCR to route and safety controls while a confirmed route loads."""
        if route_pending and route_pending[1] and now - confirmed_at < 45:
            return KOREAN_ROUTE_LOADING_OCR_AREAS
        return ()

    @staticmethod
    def load_korean_saved_stage():
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            match = re.fullmatch(r"(\d+)/(13|17|20)\|([123])\|([^|]+)", data.get("stage", ""))
            started_at = float(data.get("started_at"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None, None
        if not match or started_at <= 0:
            return None, None
        current, total, plane = map(int, match.groups()[:3])
        station_text = match.group(4)
        station = station_text if station_text in du.STATION_BY_ID else du.legacy_station_id(station_text)
        if station not in du.STATION_BY_ID or not 1 <= current <= total:
            return None, None
        return du.Stage(current, total, plane, station), started_at

    @staticmethod
    def korean_station_key(station):
        return du.legacy_station_id(station) or (
            station if station in du.STATION_BY_ID else station
        )

    @staticmethod
    def same_korean_stage_key(first, second):
        try:
            first_progress, _first_plane, first_station = first.split("|", 2)
            second_progress, _second_plane, second_station = second.split("|", 2)
            return (first_progress == second_progress
                    and DivergentUniverse.korean_station_key(first_station)
                    == DivergentUniverse.korean_station_key(second_station))
        except (AttributeError, ValueError):
            return False

    @staticmethod
    def save_korean_stage_timer(stage_key, started_at=None):
        try:
            KOREAN_STAGE_TIMER_FILE.parent.mkdir(parents=True, exist_ok=True)
            retry_attempt = 0
            try:
                previous = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
                if DivergentUniverse.same_korean_stage_key(previous.get("stage"), stage_key):
                    retry_attempt = max(0, int(previous.get("retry_attempt", 0)))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass
            KOREAN_STAGE_TIMER_FILE.write_text(json.dumps({
                "stage": stage_key,
                "started_at": getattr(time, "time", time.monotonic)() if started_at is None else started_at,
                "retry_attempt": retry_attempt,
            }), encoding="utf-8")
        except OSError as error:
            log.warning(f"구역 체류 타이머를 저장하지 못했습니다: {error}")

    @staticmethod
    def is_new_korean_selection_progress(
            title, selection, previous_selection, seen_titles):
        return title not in seen_titles or selection != previous_selection

    def refresh_korean_stage_timer_for_progress(self, stage, now=None):
        """Start a fresh bounded stall window after a newly observed selection screen."""
        if stage is None:
            return None
        now = time.monotonic() if now is None else now
        self._korean_navigation_stage_started_at = now
        stage_key = f"{stage.current}/{stage.total}|{stage.plane}|{stage.station}"
        self.save_korean_stage_timer(stage_key)
        return now

    @staticmethod
    def load_korean_retry_attempt(expected_progress, station):
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            progress, _plane, saved_station = data.get("stage", "").split("|", 2)
            if progress != f"{expected_progress[0]}/{expected_progress[1]}":
                return 0
            expected_station = DivergentUniverse.korean_station_key(station)
            if DivergentUniverse.korean_station_key(saved_station) != expected_station:
                return 0
            return max(0, int(data.get("retry_attempt", 0)))
        except (OSError, ValueError, TypeError, IndexError, json.JSONDecodeError):
            return 0

    def load_korean_event_retry_attempt(self, station):
        """Load the saved retry counter using room progress, not objective progress."""
        try:
            room_progress = tuple(map(int, self.current_stage.split("|", 1)[0].split("/", 1)))
        except (AttributeError, ValueError, TypeError):
            return 0
        return self.load_korean_retry_attempt(room_progress, station)

    @staticmethod
    def save_korean_retry_attempt(stage_key, retry_attempt):
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            if not DivergentUniverse.same_korean_stage_key(data.get("stage"), stage_key):
                return
            data["retry_attempt"] = max(0, int(retry_attempt))
            KOREAN_STAGE_TIMER_FILE.write_text(json.dumps(data), encoding="utf-8")
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
            log.warning(f"저장 지점 재시도 경로 번호를 저장하지 못했습니다: {error}")

    @staticmethod
    def _get_count_config(cycle: Literal["daily", "weekly"]):
        return plan.count_keys(cycle)

    @staticmethod
    def get_recorded_run_count(cycle: Literal["daily", "weekly"], sync: bool = True) -> int:
        count, needs_reset = plan.current_count(cfg, cycle)
        if sync and needs_reset:
            DivergentUniverse.reset_recorded_run_count(cycle)
        return count

    @staticmethod
    def reset_recorded_run_count(cycle: Optional[Literal["daily", "weekly"]] = None):
        cycles = (cycle,) if cycle else ("daily", "weekly")
        values = {}
        for current_cycle in cycles:
            count_key, timestamp_key = DivergentUniverse._get_count_config(current_cycle)
            values.update({count_key: 0, timestamp_key: 0})
        cfg.set_values(values)

    @staticmethod
    def record_completed_run() -> dict:
        now = time.time()
        counts = {}
        values = {}
        for cycle in ("daily", "weekly"):
            count_key, timestamp_key = DivergentUniverse._get_count_config(cycle)
            count = DivergentUniverse.get_recorded_run_count(cycle, sync=False) + 1
            values.update({count_key: count, timestamp_key: now})
            counts[cycle] = count
        cfg.set_values(values)
        return counts

    def start(self, universe_type: Optional[Literal["normal", "cycle"]] = None, *, resume: bool = False) -> bool:
        if du.game_language(cfg) == "ko_KR":
            return self.run_korean(universe_type, resume=resume)
        log.hr('接管差分宇宙' if resume else '准备差分宇宙', '0')
        # 中途接管只是不重新开局：打完和运行一次一样领奖、核对本周积分。
        success = self.loop() if resume else self.run(universe_type)
        if success:
            Base.send_notification_with_screenshot("差分宇宙已完成", NotificationLevel.ALL, self.screenshot)
            self.screenshot = None
        else:
            if self.unsupported_area:
                Base.send_notification_with_screenshot("差分宇宙未完成\n遇到暂不支持的区域", NotificationLevel.ERROR, self.screenshot)
            else:
                Base.send_notification_with_screenshot("差分宇宙未完成", NotificationLevel.ERROR, self.screenshot)
            self.screenshot = None
        has_reward = self.get_reward()
        if Date.is_next_mon_x_am(cfg.weekly_divergent_timestamp, cfg.refresh_hour):
            with optional_reward("差分宇宙周期积分检查"):
                self.check_divergent_universe_score()
        if has_reward and cfg.weekly_divergent_bonus_enable:
            with optional_reward("差分宇宙周期奖励饰品提取"):
                self.process_ornament()
        log.hr("完成", 2)
        return success

    def check_divergent_universe_score(self) -> bool:
        """
        检查差分宇宙积分，达到 18000 时记录时间戳
        """
        if du.game_language(cfg) == "ko_KR":
            frame = self.korean_frame()
            score = frame.score() if frame.find("lobby_start") else None
            if score:
                log.info(f"차분화 우주 주간 점수 {score['current']} / {score['limit']}")
                if score["state"] == "quota_reached":
                    cfg.save_timestamp("weekly_divergent_timestamp")
                    return True
            return False
        screen.change_to("divergent_main", max_recursion=1)

        # 4.2版本周期积分将合并。本期积分奖励已由邮件发放。
        if du.find_text(auto, cfg, "weekly_reward_mail"):
            log.info("检测到积分奖励已由邮件发放，跳过积分检查")
            cfg.save_timestamp("weekly_divergent_timestamp")
            return True

        score = auto.get_single_line_text(du.WEEKLY_SCORE_AREA)
        if not score:
            log.warning("未识别到差分宇宙积分")
            return False

        parsed = du.weekly_score(score)
        if parsed:
            current, max_score = parsed
            log.info(f"差分宇宙积分：{current} / {max_score}")
            if current == max_score:
                cfg.save_timestamp("weekly_divergent_timestamp")
                log.info(f"已达到最高积分 {max_score}，记录时间")
                return True
        else:
            log.warning(f"无法解析差分宇宙积分: {score}")
        return False

    def run(self, universe_type: Optional[Literal["normal", "cycle"]] = None) -> bool:
        if universe_type is None:
            universe_type = cfg.weekly_divergent_type
        if self.start_war(universe_type):
            return self.loop()
        return False

    @classmethod
    def repeat_korean(cls):
        completed = 0
        defeats = 0
        while True:
            pause_ctl.checkpoint()
            # Each exploration owns its own navigation and selection state.
            universe = cls()
            if universe.run_korean():
                completed += 1
                defeats = 0
                log.info(f"차분화 우주 반복 실행: 탐사 {completed}회 정산 완료")
                continue
            if not universe._korean_settlement_returned or universe.result is not False:
                log.error("정산 결과와 복귀 화면을 확인하지 못해 다음 탐사를 시작하지 않습니다.")
                return False
            defeats += 1
            if defeats >= KOREAN_MAX_CONSECUTIVE_DEFEATS:
                log.error(f"차분화 우주 탐사가 연속 {defeats}회 실패해 반복 실행을 종료합니다.")
                return False
            log.warning(f"탐사 실패 정산 및 복귀 확인 ({defeats}회 연속). 새 탐사를 시작합니다.")

    @staticmethod
    def should_prioritize_saved_513_exit(stage, frame, door_candidate):
        """Prioritize a 5/13 exit only when OCR confirms it is awake."""
        return (stage.progress == (5, 13) and door_candidate is not None
                and frame.has_sleeping_door() is False)
    def run_korean(self, universe_type=None, *, resume=False):
        from module.automation.automation import capture_viewport, screenshot_retry_timeout
        from utils.screenshot_util import save_error_screenshot

        if get_control_backend(cfg) != "local":
            log.error("한국어 차분화 우주 테스트는 Windows PC 게임 창에서 실행해 주세요.")
            return False

        try:
            with screenshot_retry_timeout(10):
                auto.take_screenshot()
                viewport = du.korean_viewport(auto.screenshot)
                with capture_viewport(viewport):
                    log.info("차분화 우주 원본 이동 경로 사용")
                    if du_observer.verify_room_once():
                        live_frame = self.korean_frame(capture=False)
                        du_observer.observe_verification_room(live_frame.stage(), auto.screenshot, initial=True)
                        return self.loop(resume=True)
                    if du_observer.enabled():
                        if du_observer.verify_saved():
                            resume = True
                        elif os.environ.get("M7A_N150_FRESH_ONCE") == "1":
                            startup_frame = self.korean_frame()
                            if (startup_frame.find("world_entry")
                                    and not startup_frame.find("lobby_start")
                                    and not startup_frame.find("mode_page")):
                                if auto.press_key(cfg.get_game_hotkey("hotkey_interact", "f")) is False:
                                    raise RuntimeError("차분화 우주 입구 상호작용을 보내지 못했습니다.")
                                startup_frame = self.wait_korean("lobby_start", timeout=60)
                                if startup_frame is None:
                                    raise RuntimeError("차분화 우주 로비를 확인하지 못했습니다.")
                            if (self.has_korean_saved_run_progress(startup_frame)
                                    or self.has_korean_saved_stage_timer()
                                    or not startup_frame.find("lobby_start")):
                                raise RuntimeError(
                                    "단독 검증은 저장된 탐사가 없는 차분화 우주 로비에서만 시작합니다. "
                                    "현재 화면과 저장을 그대로 보존했습니다."
                                )
                            return self.run("normal")
                        else:
                            self.prepare_korean_fresh_exploration()
                            return self.run("normal")
                    if not resume:
                        for attempt in range(3):
                            startup_frame = self.korean_frame(capture=attempt > 0)
                            if self.cancel_korean_leave_confirmation(startup_frame):
                                time.sleep(0.5)
                                startup_frame = self.korean_frame()
                            if (startup_frame.find("title", "workbench")
                                    and self.has_korean_saved_stage_timer()):
                                saved_stage, _started_at = self.load_korean_saved_stage()
                                resume = True
                                log.info(
                                    "창조물 작업대 화면과 저장된 탐사 진행을 확인해 "
                                    f"{saved_stage.current}/{saved_stage.total} 구역 복구로 이어갑니다."
                                    if saved_stage else
                                    "창조물 작업대 화면과 저장된 탐사 진행을 확인해 복구로 이어갑니다."
                                )
                                break
                            if self.close_korean_character_reset_panel(startup_frame):
                                time.sleep(0.5)
                                startup_frame = self.korean_frame()
                            if startup_frame.is_report() and self.check_korean_settlement(startup_frame):
                                log.info("시작 시 이미 표시된 차분화 우주 정산 화면을 처리합니다.")
                                return self.finish_korean_run()
                            if startup_frame.is_route_selection():
                                resume = True
                                log.info("저장된 행선지 카드 선택 화면을 확인해 입장 절차를 건너뛰고 이어갑니다.")
                                break
                            if self.has_korean_saved_run_progress(startup_frame):
                                resume = True
                                log.info(f"진행 중인 저장 탐사를 감지해 새 입장 절차를 건너뛰고 이어갑니다 ({attempt + 1}회 캡처).")
                                break
                            if (startup_frame.find("title", "wish")
                                    and self.has_korean_saved_stage_timer()):
                                resume = True
                                log.info("저장된 탐사 타이머와 기적 선택 화면을 확인해 선택을 처리하며 이어갑니다.")
                                break
                            has_resume_option = bool(
                                startup_frame.find("continue_run") or startup_frame.find("end_previous")
                            )
                            if ((startup_frame.find("lobby_start") or
                                 (startup_frame.find("mode_page") and has_resume_option))
                                    and self.has_korean_saved_stage_timer()):
                                resume = True
                                log.info("차분화 우주 로비와 유효한 구역 저장 타이머를 확인해 저장 탐사 이어하기로 시작합니다.")
                                break
                            if attempt < 2:
                                time.sleep(0.4)
                    if resume:
                        areas = tuple(du.PROBES[key].area for key in ("disconnect", "game_session", "game_start", "game_connect"))
                        frame = self.korean_frame(capture=False, areas=areas, allow_server_disconnect=True)
                        if frame.find("disconnect") or frame.find("game_start") or frame.find("game_connect"):
                            self.reconnect_korean_stage()
                    for reconnects in range(3):
                        try:
                            return self.loop(resume=True) if resume else self.run(universe_type)
                        except KoreanDisconnect:
                            if reconnects == 2 or (not resume and not self.current_stage):
                                raise
                            save_error_screenshot(log)
                            self.reconnect_korean_stage()
                            resume = True
        except RuntimeError as error:
            log.error(f"차분화 우주 중지. {error}")
            self.screenshot = auto.screenshot
            with screenshot_retry_timeout(0):
                save_error_screenshot(log)
            return False

    @staticmethod
    @latency.traced("decision_frame")
    def korean_frame(*, capture=True, areas=(), allow_server_disconnect=False):
        frame = du.KoreanFrame(auto, capture=capture, areas=areas)
        disconnect = frame.find("disconnect")
        if isinstance(disconnect, tuple) and disconnect[0] == "other_device":
            raise RuntimeError("다른 기기에서 로그인해 게임 연결이 끊겼습니다. 이 기기에서 다시 로그인한 뒤 저장된 탐사를 이어가세요.")
        if disconnect and not allow_server_disconnect:
            raise KoreanDisconnect("서버 연결이 끊겼습니다. 게임에 다시 로그인한 뒤 탐사를 이어가세요.")
        return frame

    def korean_navigation_diagnostic(self, event, image=None, *, frame_id=None, save_image=False, **details):
        """Log perception and input events against a stable screenshot frame ID."""
        if image is None:
            image = getattr(auto, "screenshot", None)
        if frame_id is None:
            now_ns = getattr(time, "time_ns", None)
            now_ns = now_ns() if now_ns else int(time.time() * 1_000_000_000)
            if image is not None and image is getattr(self, "_korean_diag_image", None):
                frame_id = self._korean_diag_frame_id
            else:
                sequence = getattr(self, "_korean_diag_sequence", 0) + 1
                self._korean_diag_sequence = sequence
                frame_id = f"du-{sequence:05d}-{now_ns}"
                self._korean_diag_frame_id = frame_id
                self._korean_diag_image = image
        screenshot_path = None
        screenshot_error = None
        if save_image and callable(getattr(image, "save", None)):
            try:
                directory = Path(paths.logs_dir()) / "screenshots"
                directory.mkdir(parents=True, exist_ok=True)
                screenshot_path = directory / f"{frame_id}.png"
                if not screenshot_path.exists():
                    image.save(screenshot_path)
            except OSError as error:
                screenshot_path = None
                screenshot_error = str(error)
        record = {
            "event": event,
            "frame_id": frame_id,
            "time_ns": int(time.time() * 1_000_000_000),
            "stage": self.current_stage,
            **details,
        }
        if screenshot_path:
            record["screenshot"] = str(screenshot_path)
        if screenshot_error:
            record["screenshot_error"] = screenshot_error
        log.info(f"DU_NAV_DIAG {json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)}")
        return frame_id

    def korean_wall_escape_input_diagnostic(
            self, key, duration, target_hwnd, foreground_before, *, save_image):
        return self.korean_navigation_diagnostic(
            "wall_escape_input", image=auto.screenshot, save_image=save_image,
            key=key, duration=round(duration, 2), target_hwnd=target_hwnd,
            foreground_before=foreground_before,
            background_input=bool(getattr(auto.input_handler, "is_background", False)),
        )

    def korean_door_input(self, key, stage, purpose, *press_args):
        """Record the exact pre-input frame and whether the door key was dispatched."""
        if du.game_language(cfg) != "ko_KR":
            return auto.press_key(key, *press_args)
        image = auto.screenshot
        input_frame_id = self.korean_navigation_diagnostic(
            "door_interaction_input", image=image, save_image=True,
            key=key, press_args=press_args, purpose=purpose,
            progress=stage.progress if stage else None,
        )
        self._korean_door_last_input_frame_id = input_frame_id
        dispatched = auto.press_key(key, *press_args)
        self.korean_navigation_diagnostic(
            "door_interaction_result", image=image, frame_id=input_frame_id,
            save_image=True, input_frame_id=input_frame_id,
            key=key, press_args=press_args, purpose=purpose, dispatched=dispatched,
        )
        return dispatched

    def korean_wall_escape_result_diagnostic(
            self, frame_id, *, foreground_after, dispatched):
        return self.korean_navigation_diagnostic(
            "wall_escape_input_result", frame_id=frame_id,
            foreground_after=foreground_after, dispatched=dispatched is not False,
        )

    def korean_wall_escape_observation_diagnostic(
            self, input_frame_id, key, target_hwnd, *, door_candidate, save_image):
        return self.korean_navigation_diagnostic(
            "wall_escape_observation", image=auto.screenshot, save_image=save_image,
            input_frame_id=input_frame_id, key=key, target_hwnd=target_hwnd,
            door_candidate=door_candidate,
            sleeping_door=du.korean_sleeping_door_visual_marker(auto.screenshot, door_candidate),
        )

    def reconnect_korean_stage(self):
        progress = self.current_stage.split("|", 1)[0]
        expected = tuple(map(int, progress.split("/"))) if progress else None
        log.info(f"{progress or '저장된'} 탐사 재접속을 시도합니다.")
        deadline = time.monotonic() + 90
        attempts = {"disconnect_confirm": 0, "game_start": 0, "game_connect": 0, "continue_run": 0}
        while time.monotonic() < deadline:
            frame = self.korean_frame(allow_server_disconnect=True)
            if frame.find("disconnect"):
                action = "disconnect_confirm"
            elif frame.find("game_session"):
                action = "game_start" if frame.find("game_start") else "game_connect"
            elif frame.find("mode_page"):
                action = "continue_run"
            else:
                action = None
                stage = frame.stage()
                if not stage and self.current_stage:
                    progress_text = self.current_stage.split("|", 1)[0]
                    try:
                        expected_progress = tuple(map(int, progress_text.split("/")))
                    except ValueError:
                        expected_progress = None
                    if expected_progress:
                        stage = frame.stage(expected_progress=expected_progress)
                if stage:
                    if expected and (stage.total != expected[1] or not expected[0] <= stage.current <= expected[0] + 1):
                        raise RuntimeError(f"재접속 후 다른 탐사 구역을 인식했습니다 ({stage.current}/{stage.total}).")
                    log.info(f"서버 재접속 확인. 탐사 {stage.current}/{stage.total} 재개")
                    return
                if frame.is_route_selection():
                    log.info("재접속된 저장 탐사에서 다음 행선지 선택 화면을 확인했습니다.")
                    return
                for name in ("game_start", "game_connect"):
                    probe = du.PROBES[name]
                    status, _ = du.korean_match(name, probe, frame.in_area(probe.area), frame.registry)
                    if status == "matched":
                        # Full-frame OCR can miss the small account-menu label.
                        frame = du.KoreanFrame(auto, capture=False, areas=(du.PROBES["game_session"].area, probe.area))
                        action = name if frame.find("game_session") else None
                        break
            if action and attempts[action] < 2:
                button = frame.find(action)
                if button:
                    if not auto.click_element_with_pos(button[1]):
                        raise RuntimeError(f"재접속 화면의 버튼을 누르지 못했습니다 ({action}).")
                    attempts[action] += 1
                    if action in ("game_start", "game_connect", "continue_run"):
                        deadline = max(deadline, time.monotonic() + 120)
                    log.info(f"재접속 화면 입력 {action} ({attempts[action]}/2)")
                    time.sleep(3)
                    continue
            time.sleep(1)
        raise RuntimeError("제한 시간 안에 탐사 재접속을 확인하지 못했습니다. 다시 로그인한 뒤 탐사를 이어가세요.")

    def wait_korean(self, group, action=None, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = self.korean_frame()
            if frame.find(group, action):
                return frame
            time.sleep(1)
        return None

    @staticmethod
    def handle_korean_train_supply(frame):
        if not (claim := frame.find("train_supply", "claim")):
            return False
        if not auto.click_element_with_pos(claim[1]):
            raise RuntimeError("탐사 재개 전 열차 보급품 수령 화면을 닫지 못했습니다.")
        log.info("탐사 재개를 막던 열차 보급품 수령 화면을 처리했습니다.")
        return True

    def click_korean_lobby_start(self, frame):
        """Retry a rejected lobby click only after confirming the screen again."""
        for attempt in range(3):
            lobby = frame.find("lobby_start")
            if not lobby:
                if frame.find("mode_page"):
                    return
                raise RuntimeError("차분화 우주 게임 시작 버튼을 찾지 못했습니다.")
            if auto.click_element_with_pos(lobby[1]):
                return
            if attempt < 2:
                time.sleep(0.75)
                frame = self.korean_frame()
                if frame.find("mode_page"):
                    return
        raise RuntimeError("차분화 우주 게임 시작 버튼을 클릭하지 못했습니다.")

    def continue_korean_saved_run(self, frame):
        if frame.find("world_entry") and not (frame.find("lobby_start") or frame.find("mode_page")):
            key = cfg.get_game_hotkey("hotkey_interact", "f")
            if auto.press_key(key) is False:
                raise RuntimeError("차분화 우주 입구의 상호작용 키를 보내지 못했습니다.")
            log.info("차분화 우주 입구에서 상호작용했습니다. 느린 화면 전환을 기다립니다.")
            frame = self.wait_korean("lobby_start", timeout=60)
            if not frame:
                frame = self.wait_korean("mode_page", timeout=60)
        if not frame:
            raise RuntimeError("저장된 탐사를 이어갈 차분화 우주 메인 화면을 찾지 못했습니다.")
        if lobby := frame.find("lobby_start"):
            self.click_korean_lobby_start(frame)
            frame = self.wait_korean("mode_page", timeout=90)
        if not frame or not frame.find("mode_page") or not (saved := frame.find("continue_run", "continue")):
            raise RuntimeError("모드 선택 화면에 이어갈 탐사 진도가 표시되지 않았습니다.")
        if not auto.click_element_with_pos(saved[1]):
            raise RuntimeError("진도 계속하기 버튼을 클릭하지 못했습니다.")
        log.info("저장된 차분화 우주 탐사에서 '진도 계속하기' 선택")
        started_at = time.monotonic()
        deadline = started_at + 180
        supply_claimed = False
        while time.monotonic() < deadline:
            restored = self.korean_frame()
            stage = self.read_korean_stage(restored)
            if not stage:
                stage = (self.restore_saved_final_boss_stage(restored)
                         or self.restore_saved_boss_stage(restored, log_recovery=False))
            elapsed = time.monotonic() - started_at
            log.info(
                "저장 탐사 계속 후 프레임 진단: "
                f"{self.korean_resume_frame_diagnostic(restored, stage, elapsed)}"
            )
            if stage:
                log.info(f"저장된 탐사 {stage.current}/{stage.total} 재개 확인")
                return stage
            if not supply_claimed and self.handle_korean_train_supply(restored):
                supply_claimed = True
            time.sleep(0.75)
        raise RuntimeError("진도 계속하기 후 저장된 구역을 확인하지 못했습니다.")

    @staticmethod
    def korean_resume_frame_diagnostic(frame, stage, elapsed):
        screen = {
            "mode_page": bool(frame.find("mode_page")),
            "lobby_start": bool(frame.find("lobby_start")),
            "world_entry": bool(frame.find("world_entry")),
            "route_selection": bool(frame.is_route_selection()),
            "settlement": bool(frame.is_report()),
        }
        rows = []
        source_rows = getattr(frame, "rows", ())
        if isinstance(source_rows, (list, tuple)):
            for box, (text, confidence) in source_rows[:30]:
                text = re.sub(r"\d{6,}", "[숫자]", str(text))
                center = [
                    round(sum(point[index] for point in box) / len(box), 1)
                    for index in (0, 1)
                ] if box else None
                rows.append({"text": text[:100], "confidence": round(float(confidence), 3), "center": center})
        image = getattr(frame, "image", None)
        image_size = getattr(image, "size", None)
        if image is not None and isinstance(image_size, tuple) and hasattr(image, "convert"):
            sample = image.convert("L").resize((24, 24)).tobytes()
            visual_signature = hashlib.sha256(sample).hexdigest()[:12] if isinstance(sample, bytes) else None
        else:
            visual_signature = None
        stage_data = None if stage is None else {
            "current": stage.current,
            "total": stage.total,
            "plane": stage.plane,
            "station": stage.station,
        }
        return json.dumps({
            "elapsed_seconds": round(elapsed, 1),
            "stage": stage_data,
            "screen": screen,
            "ocr_rows": rows,
            "visual_signature": visual_signature,
        }, ensure_ascii=False, separators=(",", ":"))

    def start_korean_war(self, mode):
        level = int(cfg.weekly_divergent_level)
        if mode == "cycle":
            level = min(level, 5)
        if mode not in {"normal", "cycle"} or not 1 <= level <= 5:
            raise RuntimeError("한국어 테스트는 일반·주기 연산의 난이도 I–V를 지원합니다.")

        frame = self.korean_frame()
        if frame.find("world_entry"):
            auto.press_key(cfg.get_game_hotkey("hotkey_interact", "f"))
            frame = self.wait_korean("lobby_start")
            if frame is None:
                raise RuntimeError("차분화 우주 입구에서 메인 화면이 열리지 않았습니다.")

        if frame.find("mission_page"):
            auto.press_key("esc")
            frame = self.wait_korean("lobby_start")
            if frame is None:
                raise RuntimeError("안정적 배열에서 차분화 우주 메인 화면으로 돌아오지 못했습니다.")

        if lobby := frame.find("lobby_start"):
            score = frame.score()
            if score:
                log.info(f"차분화 우주 주간 점수 {score['current']} / {score['limit']}")
            self.click_korean_lobby_start(frame)
            frame = self.wait_korean("mode_page")
        if frame is None:
            raise RuntimeError("모드 선택 화면이 열리지 않았습니다.")
        if frame.find("mode_page"):
            if frame.find("continue_run") or frame.find("end_previous"):
                raise RuntimeError("진행 중인 탐사가 있습니다. 게임에서 진도를 계속한 뒤 이어서 실행해 주세요.")
            if os.environ.get("M7A_N150_FRESH_ONCE") == "1":
                du_observer.emit("fresh_ready", image=auto.screenshot)
            option = frame.find("mode", mode)
            if not option or not auto.click_element_with_pos(option[1]):
                raise RuntimeError("설정한 연산 모드를 선택하지 못했습니다.")
            frame = self.wait_korean("launch")
        if frame is None:
            raise RuntimeError("연산 입장 화면을 확인하지 못했습니다.")
        if not frame.find("launch"):
            raise RuntimeError("현재 화면이 연산 입장 화면이 아니어서 난이도를 입력하지 않았습니다.")
        # The five difficulty buttons share the same vertical rail as the PC UI.
        if not auto.click_element(du.n150_area(51, 99 + (level - 1) * 58, 34, 32), "crop",
                                  take_screenshot=False):
            raise RuntimeError("연산 난이도를 선택하지 못했습니다.")

        time.sleep(1)
        frame = self.wait_korean("launch")
        if frame is None or not frame.difficulty(level):
            raise RuntimeError(f"선택한 난이도 {level}을 입장 화면에서 확인하지 못했습니다.")
        if not frame.find("party") or auto.find_element(
            "./assets/images/share/universe/empty_character_slot.png", "image_count", 0.8,
            crop=du.n150_area(581, 660, 213, 64), pixel_bgr=[233, 233, 233],
        ):
            raise RuntimeError("입장 화면에서 사용할 파티를 편성한 뒤 다시 실행해 주세요.")

        if not du.click_text(auto, cfg, "launch", "start", max_retries=3):
            raise RuntimeError("차분화 우주 가동 버튼을 클릭하지 못했습니다.")
        log.info(f"차분화 우주 탐사를 시작합니다. 난이도 {level}")
        du_observer.emit("launch", image=auto.screenshot, mode=mode, difficulty=level, module=__file__)
        return True

    def prepare_korean_fresh_exploration(self):
        """Settle an old exploration through the game's verified menus."""
        deadline = time.monotonic() + 90
        return_deadline = None
        unknown = 0
        while time.monotonic() < (deadline if return_deadline is None else return_deadline):
            frame = self.korean_frame()
            action = None
            returning_from_report = frame.is_report()
            if returning_from_report:
                action = frame.find("settlement_action", "return_main")
            elif frame.find("mode_page"):
                action = frame.find("end_previous", "end_run")
                if not action and not frame.find("continue_run"):
                    break
            elif frame.find("launch"):
                break
            elif frame.find("world_entry"):
                auto.press_key(cfg.get_game_hotkey("hotkey_interact", "f"))
            elif lobby := frame.find("lobby_start"):
                action = lobby
            else:
                action = frame.find("settlement_action", "confirm_settlement")
                action = action or frame.find("settlement_action", "abort_battle")
                rows = [(box, du.compact(text)) for box, (text, score) in frame.rows
                        if score >= du.MIN_CONFIDENCE]
                labels = {label for _, label in rows}
                if not action and {"나가기", "종료및결산"} <= labels:
                    matches = [box for box, label in rows if label == "종료및결산"]
                    if len(matches) != 1 or not auto.click_element_with_pos(
                            auto.calculate_text_position(matches[0], relative=False)):
                        raise RuntimeError("이전 탐사의 종료 및 결산을 클릭하지 못했습니다.")
                elif not action and self.korean_saved_settlement_confirmation(labels):
                    matches = [box for box, label in rows if label == "확인"]
                    if len(matches) != 1 or not auto.click_element_with_pos(
                            auto.calculate_text_position(matches[0], relative=False)):
                        raise RuntimeError("이전 탐사의 결산 확인을 클릭하지 못했습니다.")
                elif not action and (frame.stage() or frame.leave_confirmation_buttons()):
                    self.cancel_korean_leave_confirmation(frame)
                    auto.press_key("esc", wait_time=0.5)
                elif not action:
                    unknown += 1
                    if unknown >= 3:
                        du_observer.emit("startup_unknown", image=auto.screenshot)
                        raise RuntimeError("새 탐사 시작 전 화면을 식별하지 못했습니다.")
                    time.sleep(1)
                    continue
            unknown = 0
            if action:
                if not auto.click_element_with_pos(action[1]):
                    raise RuntimeError("이전 탐사를 정리하는 메뉴를 클릭하지 못했습니다.")
                if returning_from_report and return_deadline is None:
                    # Give the verified report return its own bounded wait.
                    # Further clicks cannot renew it.
                    return_deadline = max(deadline, time.monotonic() + 30)
            time.sleep(2)
        else:
            raise RuntimeError("이전 탐사의 정리를 제한 시간 내 확인하지 못했습니다.")
        KOREAN_STAGE_TIMER_FILE.unlink(missing_ok=True)
        du_observer.emit("fresh_ready", image=auto.screenshot)

    @staticmethod
    def korean_saved_settlement_confirmation(labels):
        """Require the saved-run warning as well as an explicit confirmation."""
        return "확인" in labels and any(
            "차분화우주" in text and "종료하면" in text
            and ("보상" in text or "보삼" in text) and ("진도" in text or "리셋" in text)
            for text in labels
        )

    def get_reward(self):
        log.info("开始领取奖励")
        claimed = False
        with optional_reward("差分宇宙周期奖励"):
            if not auto.click_element("./assets/images/share/base/RedExclamationMark.png", "image", 0.9, crop=(0 / 1920, 877.0 / 1080, 422.0 / 1920, 202.0 / 1080)):
                return False
            def notify(image):
                with optional_reward("差分宇宙周期奖励通知"):
                    Base.send_notification_with_screenshot(
                        cfg.notify_template['SimulatedUniverseRewardClaimed'], NotificationLevel.ALL, image)

            claimed = claim_weekly_reward(on_receipt=notify)
            if claimed:
                auto.press_key("esc")
        return claimed

    def process_ornament(self):
        Power.process_immersifier_only()

    def start_war(self, type: Literal["normal", "cycle"] = "normal") -> bool:
        if du.game_language(cfg) == "ko_KR":
            return self.start_korean_war(type)
        log.info("开始「差分宇宙」")
        screen.change_to("divergent_mode_select")

        if du.click_text(auto, cfg, "end_previous", "end_run"):
            log.warning("检测到未结算的对局，放弃并结算中")
            if auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9, max_retries=10):
                self.loop()

        if type == "normal":
            log.info("选择常规演算")
            screen.change_to("divergent_mode_select_normal")
        else:
            log.info("选择周期演算")
            screen.change_to("divergent_mode_select_cycle")

        if not self.choose_level(int(cfg.weekly_divergent_level), type):
            log.error("选择关卡失败，结束任务")
            return False

        self.choose_team()

        if type == "normal" and int(cfg.weekly_divergent_level) == 6:
            if not auto.click_element("./assets/images/screen/divergent_universe/astronomical.png", "image", 0.9, 10):
                log.error("未找到进入星阶模式按钮，结束任务")
                return False

        if not auto.click_element("./assets/images/screen/divergent_universe/start.png", "image", 0.9, 10):
            log.error("未找到开始对局按钮，结束任务")
            return False
        else:
            time.sleep(1)
            auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9, max_retries=4)

        log.info("开始对局")
        return True

    def choose_level(self, level: int, type: Literal["normal", "cycle"] = "normal") -> bool:
        """
        选择关卡难度
        """
        log.info("选择关卡")

        level_positions = [
            (94 / 1920, 145 / 1080, 67 / 1920, 68 / 1080),
            (93 / 1920, 253 / 1080, 68 / 1920, 68 / 1080),
            (92 / 1920, 362 / 1080, 68 / 1920, 67 / 1080),
            (94 / 1920, 469 / 1080, 67 / 1920, 67 / 1080),
            (93 / 1920, 580 / 1080, 68 / 1920, 64 / 1080),
            (93 / 1920, 689 / 1080, 68 / 1920, 64 / 1080)
        ]

        if type == "cycle" and level == 6:
            log.info("周期演算不开启阈值协议，难度 6 视为难度 5")
            level = 5

        if auto.click_element(level_positions[level - 1], 'crop'):
            log.info(f"已选择难度 {level} 的关卡")
            time.sleep(1)
            if type == "cycle":
                for _ in range(10):
                    if auto.find_element("阈值协议", "text", crop=(1616 / 1920, 822 / 1080, 92 / 1920, 32 / 1080)):
                        auto.click_element((1492 / 1920, 868 / 1080, 75 / 1920, 39 / 1080), "crop")
                        time.sleep(1)
                    else:
                        break
            return True
        return False

    def choose_team(self):
        team_slot_crop = (1098 / 1920, 922 / 1080, 375 / 1920, 96 / 1080)
        if auto.find_element("./assets/images/share/universe/empty_character_slot.png", "image_count", 0.8, crop=team_slot_crop, pixel_bgr=[233, 233, 233]) == 4:
            if auto.click_element("./assets/images/share/universe/empty_character_slot.png", "image", 0.8, crop=team_slot_crop, take_screenshot=False):
                time.sleep(2)
                if auto.click_element("预设编队", "text", max_retries=4, retry_delay=0.5, crop=(6 / 1920, 8 / 1080, 578 / 1920, 168 / 1080)):
                    click_x = auto.screenshot_pos[0] + 260 / auto.screenshot_scale_factor
                    click_y = auto.screenshot_pos[1] + 175 / auto.screenshot_scale_factor
                    time.sleep(1.0)
                    if auto.click_element_with_pos(((click_x, click_y), (click_x, click_y))):
                        time.sleep(1.0)
                        auto.press_key("esc")
            time.sleep(1.0)

    def loop(self, *, resume=False) -> bool:
        """
        差分宇宙任务主循环
        """
        self.screenshot = None  # 任务截图
        self.result = None  # 重置结果
        self.current_stage = ""  # 重置当前关卡阶段
        self.process_stage = False  # 重置关卡处理状态
        self.end_loop = False  # 重置结束循环标志
        self._save_attempted = False  # 每轮探索最多尝试一次存档
        self.stage_finish = False  # 重置阶段完成标志
        self.unsupported_area = False  # 重置暂不支持区域标志
        self._korean_ignored_question_marker_stage = None

        start_time = time.monotonic()
        # A middle-takeover run resumes an existing saved exploration and must
        # not abandon it at an arbitrary one-hour boundary. Other one-shot
        # runs retain the safety bound.
        timeout = None if resume else 60 * 60
        korean = du.game_language(cfg) == "ko_KR"
        verify_saved = du_observer.enabled() and du_observer.verify_saved()
        last_stage = ""
        last_stage_progress = None
        last_progress = start_time
        korean_stage_progress = None
        korean_stage_started_at = None
        korean_combat_started_at = None
        recovered_stages = set()
        expired_battle_exit_probes = set()
        initial_battle_exit_probes = set()
        expired_enemy_probes = set()
        seen_selection_titles = set()
        entry_confirmed = False
        checked_truncated_door = None
        next_truncated_boss_exit_scan = 0.0
        next_saved_event_exit_scan = 0.0
        next_walk_objective_check = 0.0
        next_korean_battle_approach_at = 0.0
        self._korean_event_door_retry_at = 0.0
        next_stage_header_probe = 0.0
        self._korean_door_attempts = (None, 0)
        self._korean_auto_request = None
        self._korean_auto_request_stage = ""
        self._korean_event_choice = None
        self._korean_world_event = (0, 0.0)
        self._korean_event_progress = None
        self._korean_unknown_stage_door_attempts = 0
        self._korean_card_replacement_confirm = None
        self._n150_last_confirm = None
        self._korean_post_battle_progress = None
        while True:
            if korean:
                if timeout is not None and time.monotonic() - start_time > timeout:
                    raise RuntimeError("탐사 실행 시간 60분을 초과했습니다.")
                if self.current_stage != last_stage:
                    last_stage = self.current_stage
                    seen_selection_titles.clear()
                route_loading = bool(self.korean_route_loading_ocr_areas(
                    self._korean_route_pending,
                    getattr(self, "_korean_route_confirmed_at", 0),
                    time.monotonic(),
                ))
                capture_started = time.monotonic()
                auto.take_screenshot()
                capture_finished = time.monotonic()
                frame = self.korean_frame(
                    capture=False,
                    areas=KOREAN_ROUTE_LOADING_OCR_AREAS if route_loading else (),
                )
                if du_observer.verify_room_once():
                    if du_observer.observe_verification_room(frame.stage(), auto.screenshot):
                        log.info("Checkpoint verification observed the room transition 2/13 -> 3/13.")
                        return False
                    if frame.is_report():
                        raise RuntimeError("Unexpected settlement during checkpoint verification.")
                if (self.close_korean_workbench_panel(frame)
                        or self.close_korean_character_reset_panel(frame)):
                    time.sleep(0.5)
                    continue
                if frame.mask_confirmation():
                    self.process_korean_title("mask", frame)
                    time.sleep(0.35)
                    continue
                close_popup = frame.find("close_popup", "close")
                if close_popup and auto.click_element_with_pos(close_popup[1]):
                    last_progress = time.monotonic()
                    time.sleep(0.35)
                    continue
                if (isinstance(frame.find("mask_level_close", "close"), tuple)
                        and self.check_click_close(frame)):
                    last_progress = time.monotonic()
                    time.sleep(0.35)
                    continue
                if korean and self.resume_korean_battle_pause():
                    self.process_stage = True
                    last_progress = time.monotonic()
                    time.sleep(0.6)
                    continue
                # A resumed run can start directly in turn-based combat,
                # before this loop has parsed a Divergent Universe stage.
                # Keep the unknown stage explicit until the world HUD returns.
                stage = None
                combat, auto_enabled = du.korean_battle_controls(auto.screenshot)
                if (combat and stage
                        and getattr(self, "_korean_battle_exit_rejected_progress", None) == stage.progress):
                    self._korean_battle_exit_rejected_progress = None
                    self._korean_battle_exit_rejected_until = 0.0
                if combat:
                    # A cleared 13/13 room can retain the battle HUD controls.
                    # Read the stage and enemy marker once before treating it
                    # as live combat, otherwise the exit-only recovery is never
                    # reached after a process restart.
                    if self.is_cleared_final_boss_screen(frame):
                        stage = self.read_korean_stage(frame) or self.restore_saved_final_boss_stage(frame)
                        self.current_stage = f"{stage.current}/{stage.total}|第三位面|首领"
                        combat = False
                        log.info("최종 보스 13/13 HUD는 남아 있지만 적 표식이 없어 전투 오인식을 풀고 출구 탐색을 재개합니다.")
                if combat:
                    # Combat time does not count toward a stalled-zone timeout.
                    self.observe_korean_combat(auto_enabled)
                    last_progress = time.monotonic()
                    self.process_stage = True
                    match = re.match(r"^(\d+)/(\d+)\|", self.current_stage)
                    if match:
                        self._korean_post_battle_progress = tuple(map(int, match.groups()))
                    time.sleep(0.6)
                    continue
                if not getattr(self, "_korean_boss_hud_logged", False):
                    header_rows = [text for _box, (text, confidence) in getattr(frame, "rows", ())
                                   if confidence >= 0.20]
                    log.info(f"재개 화면 OCR 진단: stage={frame.stage()}, "
                             f"truncated_boss={frame.truncated_boss_progress()}, rows={header_rows}")
                    self._korean_boss_hud_logged = True
                ocr_ms = (time.monotonic() - capture_finished) * 1000
                if not self.current_stage and not entry_confirmed:
                    confirmation = frame.find("entry_confirm", "confirm")
                    if confirmation:
                        if not auto.click_element_with_pos(confirmation[1]):
                            raise RuntimeError("입장 안내의 확인 버튼을 클릭하지 못했습니다.")
                        entry_confirmed = True
                        log.info("입장 안내 확인. 이 난이도에서는 주간 점수를 획득할 수 없습니다.")
                        time.sleep(1)
                        continue
                if self.check_korean_settlement(frame):
                    return self.finish_korean_run()
                if resume and not self.current_stage and (
                        frame.leave_confirmation_buttons() or frame.find("title", "workbench")):
                    saved_stage, saved_started_at = self.load_korean_saved_stage()
                    if (saved_stage and saved_started_at
                            and time.time() - saved_started_at >= KOREAN_NAVIGATION_TIMEOUT
                            and not combat):
                        self.current_stage = (
                            f"{saved_stage.current}/{saved_stage.total}|{saved_stage.plane}|{saved_stage.station}"
                        )
                        elapsed = time.time() - saved_started_at
                        self._korean_navigation_stage_started_at = time.monotonic() - elapsed
                        log.info(
                            f"저장된 {saved_stage.current}/{saved_stage.total} 구역이 비전투 상태로 "
                            f"{int(elapsed)}초 경과해 나가기 후 저장 진도로 재시도합니다."
                        )
                        self.recover_korean_navigation(
                            recovered_stages,
                            "저장된 구역에서 비전투 상태로 12분 이상 정체되었습니다.",
                            resume_exit=True, stage=saved_stage,
                        )
                        last_progress = time.monotonic()
                        continue
                if resume and not self.current_stage and (
                        frame.find("first_clear_reward") or frame.find("du_update_notice")
                        or (frame.find("score_reward_popup") and frame.find("score_reward_rules"))):
                    return self.finish_korean_run()

                stage = self.read_korean_stage(frame)
                if du_observer.enabled() and not verify_saved:
                    du_observer.observe(frame, stage, auto.screenshot)
                saved_final_boss = self.restore_saved_final_boss_stage(frame)
                if not stage and not saved_final_boss and resume and not self.current_stage:
                    stage = self.restore_saved_boss_stage(frame)
                if (not stage and not saved_final_boss
                        and time.monotonic() >= next_stage_header_probe):
                    next_stage_header_probe = time.monotonic() + 5
                    header_frame = self.korean_frame(capture=False, areas=(du.KOREAN_STAGE_AREA,))
                    saved_final_boss = self.restore_saved_final_boss_stage(header_frame)
                    saved_boss_stage = (
                        self.restore_saved_boss_stage(header_frame)
                        if resume and not self.current_stage else None
                    )
                    stage = saved_boss_stage or header_frame.stage() or stage
                if saved_final_boss:
                    stage = saved_final_boss
                    self.current_stage = "13/13|第三位面|首领"
                    if not getattr(self, "_korean_saved_boss_restored", False):
                        log.info("잘린 HUD에서 13/13 최종 보스 진행을 복원해 출구 전용 탐색을 시작합니다.")
                        self._korean_saved_boss_restored = True
                elif not stage and not self.current_stage:
                    stage = self.restore_saved_final_boss_stage(frame)
                    if stage:
                        self.current_stage = f"{stage.current}/{stage.total}|第三位面|首领"
                        log.info("OCR에서 저장된 13/13 보스 HUD를 복원해 출구 전용 탐색을 시작합니다.")
                if verify_saved:
                    du_observer.observe(frame, stage, auto.screenshot)
                if stage:
                    observed_progress = (stage.current, stage.total)
                    if observed_progress != last_stage_progress:
                        last_stage_progress = observed_progress
                        last_progress = time.monotonic()
                        next_korean_battle_approach_at = 0.0
                        self._korean_navigation_stage_started_at = last_progress
                        self._korean_event_door_retry_at = 0.0
                    if (korean_stage_progress is None
                            or (observed_progress[1] == korean_stage_progress[1]
                                and observed_progress[0] == korean_stage_progress[0] + 1)):
                        korean_stage_progress = observed_progress
                        stage_key = f"{stage.current}/{stage.total}|{stage.plane}|{stage.station}"
                        wall_started_at = self.load_korean_stage_timer(stage_key)
                        now = time.monotonic()
                        korean_stage_started_at, elapsed, timer_expired = self.resolve_korean_stage_timer(
                            wall_started_at, now, time.time(),
                        )
                        if wall_started_at is None or timer_expired:
                            self.save_korean_stage_timer(stage_key)
                            if timer_expired:
                                log.info(
                                    f"이전 실행의 {stage.current}/{stage.total} 탐색 시간이 12분을 넘어 "
                                    "저장 진도를 유지하고 새 탐색 시간으로 다시 시작합니다."
                                )
                        else:
                            log.info(
                                f"이전 실행의 {stage.current}/{stage.total} 구역 체류 "
                                f"{int(elapsed)}초를 이어받았습니다."
                            )
                        self._korean_navigation_stage_started_at = korean_stage_started_at
                        korean_combat_started_at = None
                    recovered_at = getattr(self, "_korean_navigation_recovered_at", None)
                    if recovered_at is not None:
                        korean_stage_started_at = recovered_at
                        self._korean_navigation_stage_started_at = recovered_at
                        stage_key = f"{stage.current}/{stage.total}|{stage.plane}|{stage.station}"
                        self.save_korean_stage_timer(stage_key)
                        korean_combat_started_at = None
                        self._korean_navigation_recovered_at = None
                battle_room = stage and du.stage_route(stage.station) == "battle"
                enemy = frame.world_enemy() if battle_room else None
                visible_enemy = enemy if isinstance(enemy, tuple) else None
                sleeping_door = stage and frame.has_sleeping_door() is True
                saved_battle_action = self.korean_saved_battle_resume_action(
                    stage, visible_enemy, sleeping_door,
                    stage and stage.station == "battle" and bool(frame.find("world_door", "open")),
                )
                if (stage and stage.station == "battle" and not visible_enemy and not sleeping_door
                        and saved_battle_action == "combat" and stage.progress not in initial_battle_exit_probes):
                    initial_battle_exit_probes.add(stage.progress)
                    if self.try_korean_battle_exit(frame, stage, timeout=25):
                        continue
                verified_post_battle = (
                    battle_room
                    and stage.progress == self._korean_post_battle_progress
                    and not visible_enemy
                )
                if battle_room and saved_battle_action == "combat" and not verified_post_battle:
                    now = time.monotonic()
                    stalled = self.korean_stage_stall_due(korean_stage_started_at, now, in_combat=False)
                    if now >= next_korean_battle_approach_at and (
                            not stalled or (visible_enemy and stage.progress not in expired_enemy_probes)):
                        next_korean_battle_approach_at = now + 30
                        if stalled:
                            expired_enemy_probes.add(stage.progress)
                            self._korean_navigation_stage_started_at = now
                        self.process_stage = False
                        self._korean_post_battle_progress = None
                        self._korean_post_battle_door_rejected_progress = None
                        self.current_stage = (
                            f"{stage.current}/{stage.total}|第{'一二三'[stage.plane - 1]}位面|"
                            f"{du.STATION_BY_ID[stage.station]}"
                        )
                        if visible_enemy:
                            log.info(f"적 이름표 {visible_enemy[0]} 확인. 출구 탐색과 저장 복구 전에 전투에 접근합니다.")
                        elif sleeping_door:
                            log.info("잠자는 문이 보여 출구 접근을 멈추고 적을 찾습니다.")
                        try:
                            self.process_battle_stage(
                                station_override=stage.station, expected_station=stage.station,
                                expected_progress=stage.progress,
                            )
                        except KoreanNavigationStalled as error:
                            self._korean_navigation_stage_started_at = korean_stage_started_at
                            self.recover_korean_navigation(recovered_stages, error, stage=stage)
                        else:
                            combat, _ = du.korean_battle_controls(auto.screenshot)
                            if combat:
                                korean_stage_started_at = last_progress = time.monotonic()
                                self._korean_navigation_stage_started_at = korean_stage_started_at
                                self.save_korean_stage_timer(self.current_stage)
                            else:
                                self._korean_navigation_stage_started_at = korean_stage_started_at
                        continue
                    if not stalled:
                        time.sleep(0.5)
                        continue
                if korean_stage_started_at is not None and not route_loading:
                    now = time.monotonic()
                    in_combat, _ = du.korean_battle_controls(frame.image)
                    if in_combat:
                        if korean_combat_started_at is None:
                            korean_combat_started_at = now
                    elif korean_combat_started_at is not None:
                        korean_stage_started_at += now - korean_combat_started_at
                        self._korean_navigation_stage_started_at = korean_stage_started_at
                        korean_combat_started_at = None
                    if (not in_combat and self.korean_stage_stall_due(
                            korean_stage_started_at, now, in_combat=False)):
                        if stage and stage.progress not in expired_battle_exit_probes:
                            expired_battle_exit_probes.add(stage.progress)
                            if self.try_korean_battle_exit(frame, stage):
                                korean_stage_started_at = last_progress = time.monotonic()
                                self._korean_navigation_stage_started_at = korean_stage_started_at
                                continue
                        if not self.current_stage and stage:
                            self.current_stage = (
                                f"{stage.current}/{stage.total}|{stage.plane}|{stage.station}"
                            )
                        self.recover_korean_navigation(
                            recovered_stages,
                            "전투를 제외하고 같은 구역에 12분 머물러 저장 지점에서 재시도합니다.",
                            resume_exit=bool(self.process_stage and not visible_enemy and not sleeping_door),
                        )
                        korean_stage_started_at = time.monotonic()
                        last_progress = korean_stage_started_at
                        continue
                if resume and not stage and not self.current_stage and self.handle_korean_train_supply(frame):
                    time.sleep(0.75)
                    continue
                if (resume and not self.current_stage
                        and saved_battle_action == "exit"):
                    # A failed run can be relaunched while the save is still inside a cleared battle room.
                    # With no combat UI or enemy label, search for the exit instead of re-entering combat.
                    self.process_stage = True
                    log.info("저장된 전투 구역에서 전투 UI와 적 이름표가 없어 출구 탐색부터 재개합니다.")
                if resume and not stage and not self.current_stage and (
                        frame.find("mode_page") or frame.find("lobby_start") or frame.find("world_entry")):
                    self.continue_korean_saved_run(frame)
                    continue
                if (self.current_stage and not route_loading
                        and time.monotonic() - last_progress >= KOREAN_NAVIGATION_TIMEOUT):
                    self.recover_korean_navigation(
                        recovered_stages, "12분 동안 같은 구역의 진도를 확인하지 못했습니다.",
                    )
                    last_progress = time.monotonic()
                    continue
                if self.check_click_close(frame):
                    if "close_popup" not in seen_selection_titles:
                        seen_selection_titles.add("close_popup")
                        last_progress = time.monotonic()
                    self.check_korean_stage_deadline(last_progress)
                    time.sleep(0.35)
                    continue
                if resume and not self.current_stage and frame.find("title", "blessing"):
                    saved_stage, _ = self.load_korean_saved_stage()
                    if saved_stage and du.stage_route(saved_stage.station) == "battle":
                        self.process_stage = True
                previous_confirm = self._n150_last_confirm
                previous_selection = self._korean_selection
                is_selection = self.check_title(frame)
                # Some handled overlays (for example, a stray leave dialog)
                # are not selection screens and therefore have no selection tuple.
                if is_selection and self._korean_selection is None:
                    if stage:
                        log.warning(
                            f"선택 화면 OCR 오인식이 {stage.current}/{stage.total} 구역 진행을 막아 "
                            "구역 탐색을 계속합니다."
                        )
                        is_selection = False
                    else:
                        self.check_korean_stage_deadline(last_progress)
                        time.sleep(0.35)
                        continue
                title = self._korean_selection[0] if is_selection else None
                if title in {"station_card", "next_station", "equation"}:
                    log.debug(f"N150 {title} 캡처={(capture_finished - capture_started) * 1000:.0f}ms OCR·판정={ocr_ms:.0f}ms")
                if previous_confirm and title != previous_confirm[0] and (is_selection or stage):
                    log.debug(f"N150 {previous_confirm[0]} 확인 클릭→새 화면 감지={(capture_finished - previous_confirm[1]) * 1000:.0f}ms")
                    if self._n150_last_confirm == previous_confirm:
                        self._n150_last_confirm = None
                if is_selection:
                    if self.record_korean_post_battle_reward(title, stage):
                        log.info(
                            f"{stage.current}/{stage.total} 전투 구역의 축복 보상 화면을 확인해 "
                            "전투 완료 상태를 저장하고 출구를 확인합니다."
                        )
                    if (title == "event" and stage and stage.station == "forge"):
                        self.recover_korean_navigation(
                            recovered_stages,
                            "주조 구역에서 출구 대신 사건 화면이 열려 저장 진행으로 재시도합니다.",
                            resume_exit=True,
                        )
                        last_progress = time.monotonic()
                        continue
                    if self.is_new_korean_selection_progress(
                            title, self._korean_selection, previous_selection, seen_selection_titles,
                    ):
                        seen_selection_titles.add(title)
                        last_progress = time.monotonic()
                        if stage and korean_stage_started_at is not None:
                            korean_stage_started_at = self.refresh_korean_stage_timer_for_progress(
                                stage, now=last_progress,
                            )
                            korean_combat_started_at = None
                            log.info(
                                f"새 {title} 선택 화면을 확인해 {stage.current}/{stage.total} "
                                "구역 정체 시계를 갱신했습니다."
                            )
                    self.check_korean_stage_deadline(last_progress)
                    time.sleep(0.35)
                    continue
                self.check_korean_stage_deadline(last_progress)
                if stage:
                    self._korean_card_replacement_confirm = None
                    self._korean_event_progress = None
                    self._korean_auto_request = None
                    self._korean_route_pending = None
                    stage_name = du.STATION_BY_ID[stage.station]
                    stage_key = f"{stage.current}/{stage.total}|第{'一二三'[stage.plane - 1]}位面|{stage_name}"
                try:
                    if self.open_korean_door(frame, stage):
                        time.sleep(2)
                        continue
                    if stage and self.follow_korean_post_battle_exit(stage):
                        time.sleep(0.5)
                        continue
                except KoreanNavigationStalled as error:
                    self.recover_korean_navigation(
                        recovered_stages, error, resume_exit=error.resume_exit, stage=stage,
                    )
                    last_progress = time.monotonic()
                    continue
                if stage and du.stage_route(stage.station) == "walk":
                    try:
                        if self.retry_korean_walk_exit(stage):
                            time.sleep(2)
                            continue
                    except KoreanNavigationStalled as error:
                        self.recover_korean_navigation(
                            recovered_stages, error, resume_exit=True,
                        )
                        last_progress = time.monotonic()
                        continue
                    if time.monotonic() >= next_walk_objective_check:
                        next_walk_objective_check = time.monotonic() + 20
                        try:
                            if self.process_korean_walk_objective(stage, frame, last_progress):
                                continue
                        except KoreanNavigationStalled as error:
                            self.recover_korean_navigation(
                                recovered_stages, error, stage=stage,
                            )
                            last_progress = time.monotonic()
                            continue
                if (stage and stage.station == "reward"
                        and time.monotonic() >= next_korean_battle_approach_at):
                    next_korean_battle_approach_at = time.monotonic() + 30
                    try:
                        if self.process_korean_reward_enemy(stage, frame):
                            continue
                    except KoreanNavigationStalled as error:
                        self.recover_korean_navigation(
                            recovered_stages, error, resume_exit=error.resume_exit,
                            stage=stage,
                        )
                        last_progress = time.monotonic()
                        continue
                if (stage and stage.progress == (13, 13)
                        and stage.station == "boss"):
                    # The room HUD counter can describe optional map/shop
                    # tasks; it cannot establish that the exit is locked.
                    if self.process_korean_final_boss_enemy(stage, frame):
                        time.sleep(0.5)
                        continue
                    if time.monotonic() >= next_truncated_boss_exit_scan:
                        next_truncated_boss_exit_scan = time.monotonic() + 20
                        door_candidate = self.detect_korean_final_boss_exit()
                        if door_candidate:
                            log.info("최종 보스 13/13: 사건 표식을 건너뛰고 출구 문 후보만 추적합니다.")
                            try:
                                self.process_random_door(initial_result=door_candidate)
                            except KoreanNavigationStalled as error:
                                self.recover_korean_navigation(
                                    recovered_stages, error, resume_exit=True,
                                )
                                last_progress = time.monotonic()
                                continue
                        else:
                            log.info("최종 보스 13/13: 사건 탐색 없이 전방위 출구 스캔을 진행합니다.")
                            try:
                                self.scan_korean_battle_exit(door_threshold=0.30)
                            except KoreanNavigationStalled as error:
                                self.recover_korean_navigation(
                                    recovered_stages, error, resume_exit=True,
                                )
                                last_progress = time.monotonic()
                                continue
                    time.sleep(0.5)
                    continue
                if stage and du.stage_route(stage.station) in ("event", "forge"):
                    # Inspect the actual door and event UI; equation counts
                    # do not indicate unfinished events or door state.
                    event_room = du.stage_route(stage.station) == "event"
                    saved_513_exit_unlocked = (
                        stage.progress == (5, 13) and frame.has_sleeping_door() is False
                    )
                    door_candidate = (
                        self.detect_random_door(threshold=0.01)
                        if event_room and (saved_513_exit_unlocked or (
                            stage.progress != (5, 13)
                            and time.monotonic() >= self._korean_event_door_retry_at
                        ))
                        else None
                    )
                    saved_513_exit_open = self.should_prioritize_saved_513_exit(
                        stage, frame, door_candidate,
                    )
                    if stage.progress == (5, 13) and not saved_513_exit_open:
                        if frame.has_sleeping_door() is True:
                            log.info("저장 5/13 구역의 출구가 잠든 상태라 사건/목표 탐색을 우선합니다.")
                        else:
                            log.info("저장 5/13 구역에서 열린 출구 후보를 확인하지 못해 목표 탐색으로 전환합니다.")
                    if door_candidate:
                        log.info("사건 구역에서 사건 탐색보다 출구 문 후보를 먼저 추적합니다.")
                        try:
                            door_completed = self.process_random_door(initial_result=door_candidate)
                        except KoreanNavigationStalled as error:
                            self.recover_korean_navigation(recovered_stages, error)
                            last_progress = time.monotonic()
                            continue
                        if door_completed:
                            time.sleep(2)
                            continue
                        if stage.progress == (5, 13) and saved_513_exit_open:
                            continue
                        self._korean_event_door_retry_at = time.monotonic() + 60
                        frame = self.korean_frame()
                    if (stage.progress == (5, 13) and saved_513_exit_unlocked
                            and not saved_513_exit_open
                            and time.monotonic() >= next_saved_event_exit_scan):
                        # A bounded view scan may find the exit, but a missing
                        # door candidate must fall through to event search.
                        next_saved_event_exit_scan = time.monotonic() + 20
                        log.info("저장 진행 5/13: 현재 문 후보가 없어 출구를 한 번 둘러본 뒤 목표를 탐색합니다.")
                        try:
                            if self.scan_korean_battle_exit():
                                time.sleep(2)
                                continue
                        except KoreanNavigationStalled as error:
                            self.recover_korean_navigation(recovered_stages, error)
                            last_progress = time.monotonic()
                            continue
                    if (event_room and stage.station == "reward"
                            and time.monotonic() >= next_saved_event_exit_scan):
                        next_saved_event_exit_scan = time.monotonic() + 20
                        log.info("보상 구역에서 방정식 수와 무관하게 출구 시야를 확인합니다.")
                        try:
                            if self.scan_korean_battle_exit():
                                time.sleep(2)
                                continue
                        except KoreanNavigationStalled as error:
                            self.recover_korean_navigation(recovered_stages, error, resume_exit=True)
                            last_progress = time.monotonic()
                    if saved_513_exit_open:
                        time.sleep(0.5)
                        continue
                try:
                    event_opened = (False if stage and du.stage_route(stage.station) == "forge"
                                    else self.open_korean_world_event(frame, stage))
                except KoreanNavigationStalled as error:
                    self.recover_korean_navigation(recovered_stages, error)
                    last_progress = time.monotonic()
                    continue
                if event_opened:
                    time.sleep(0.35)
                    continue
                if self.should_probe_truncated_boss_exit(stage, self.process_stage, self.current_stage):
                    progress = frame.truncated_boss_progress()
                    now = time.monotonic()
                    if (progress and (progress != checked_truncated_door
                                      or now >= next_truncated_boss_exit_scan)):
                        checked_truncated_door = progress
                        next_truncated_boss_exit_scan = now + 20
                        log.info(f"구역명이 잘렸지만 {progress[0]}/{progress[1]} 확인. 출구 탐색")
                        try:
                            door_found = self.scan_korean_battle_exit()
                        except KoreanNavigationStalled as error:
                            self.recover_korean_navigation(recovered_stages, error, resume_exit=self.process_stage)
                            last_progress = time.monotonic()
                            continue
                        if door_found:
                            continue
                if stage:
                    stage_name = du.STATION_BY_ID[stage.station]
                    stage_key = f"{stage.current}/{stage.total}|第{'一二三'[stage.plane - 1]}位面|{stage_name}"
                    if (stage.station in {"battle", "elite"}
                            and self.current_stage == stage_key
                            and time.monotonic() >= next_korean_battle_approach_at):
                        combat, _ = du.korean_battle_controls(frame.image)
                        if not combat and not frame.world_enemy():
                            next_korean_battle_approach_at = time.monotonic() + 90
                            log.info(
                                f"{stage.current}/{stage.total} 전투 구역에서 적/전투 UI가 보이지 않아 "
                                "90초 간격으로 적 탐색을 다시 시작합니다."
                            )
                            try:
                                self.process_battle_stage(
                                    station_override=stage.station, expected_station=stage.station,
                                    expected_progress=stage.progress,
                                )
                            except KoreanNavigationStalled as error:
                                self.recover_korean_navigation(
                                    recovered_stages, error, resume_exit=error.resume_exit,
                                    stage=stage,
                                )
                                last_progress = time.monotonic()
                            continue
                    entering_stage = self.current_stage != stage_key
                    try:
                        self.check_stage(
                            stage, last_progress=last_progress,
                        )
                    except KoreanNavigationStalled as error:
                        self.recover_korean_navigation(recovered_stages, error, resume_exit=error.resume_exit)
                        last_progress = time.monotonic()
                    if entering_stage and self.current_stage == stage_key and stage.station in {"battle", "elite"}:
                        next_korean_battle_approach_at = time.monotonic() + 90
                    time.sleep(1)
                    continue
                time.sleep(0.6)
                continue

            # 检查超时
            if time.monotonic() - start_time > timeout:
                log.error("差分宇宙主循环超时（120分钟），强制退出")
                return False

            if (
                self.check_stage()
                or self.check_title()
                or self.check_auto_battle()
                or self.check_click_close()
                or self.check_click_return()
            ):
                continue
            elif self.end_loop:
                end_time = time.monotonic()
                elapsed_time = end_time - start_time
                minutes = int(elapsed_time // 60)
                seconds = int(elapsed_time % 60)
                log.info(f"本次差分宇宙用时：{minutes} 分钟 {seconds} 秒")
                time.sleep(4)
                screen.wait_for_screen_change("divergent_main")
                log.info("已返回差分宇宙首页")
                result = self.result if self.result is not None else False
                if result:
                    counts = DivergentUniverse.record_completed_run()
                    log.info(f"已记录差分宇宙次数：今日 {counts['daily']} 次，本周 {counts['weekly']} 次")
                return result

            time.sleep(4)

    @staticmethod
    def check_korean_stage_deadline(last_progress):
        if time.monotonic() - last_progress >= KOREAN_NAVIGATION_TIMEOUT:
            raise RuntimeError("12분 동안 구역 진행을 확인하지 못했습니다. 현재 화면에서 탐사를 이어갈 수 있습니다.")

    @staticmethod
    def korean_stage_stall_due(stage_started_at, now, *, in_combat):
        return (stage_started_at is not None and not in_combat
                and now - stage_started_at >= KOREAN_NAVIGATION_TIMEOUT)

    def check_korean_navigation_watchdog(self):
        """Interrupt long synchronous navigation scans before the 15-minute limit."""
        du_observer.heartbeat()
        stage_started_at = getattr(self, "_korean_navigation_stage_started_at", None)
        if stage_started_at is None:
            return
        now = time.monotonic()
        combat, auto_state = du.korean_battle_controls(auto.screenshot)
        if combat:
            self.observe_korean_combat(auto_state)
        elapsed = now - stage_started_at
        log.debug(f"구역 watchdog: {elapsed:.0f}/{KOREAN_NAVIGATION_TIMEOUT}초, 전투={combat}")
        if self.korean_stage_stall_due(stage_started_at, now, in_combat=combat):
            raise KoreanNavigationStalled(
                "전투를 제외하고 같은 구역에 12분 머물러 저장 지점에서 재시도합니다.",
                resume_exit=True,
            )

    @staticmethod
    def has_korean_saved_run_progress(frame):
        return bool(frame.stage() or frame.truncated_boss_progress())

    @staticmethod
    def has_korean_saved_stage_timer():
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            stage = data.get("stage", "")
            started_at = float(data.get("started_at"))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False
        return bool(started_at > 0 and re.fullmatch(
            r"\d+/(?:13|17|20)\|[123]\|[a-z_\u4e00-\u9fff]+", stage,
        ))

    @latency.traced("decision_stage")
    def read_korean_stage(self, frame):
        known_progress = getattr(self, "_korean_validated_progress", None)

        def valid_progress(candidate):
            if candidate and not (1 <= candidate.current <= candidate.total):
                return False
            if candidate and known_progress:
                current, total = known_progress
                return (candidate.total == total
                        and candidate.current in (current, current + 1))
            return bool(candidate)

        stage = frame.stage()
        if stage and not valid_progress(stage):
            log.debug(
                f"구역 진행 OCR이 저장 진행과 맞지 않아 무시: {stage.current}/{stage.total}"
            )
            stage = None
        if stage:
            self._korean_validated_progress = stage.current, stage.total
            return stage
        expected_progress = known_progress
        if expected_progress is None and self.current_stage:
            try:
                expected_progress = tuple(map(int, self.current_stage.split("|", 1)[0].split("/")))
            except ValueError:
                return None
        if expected_progress is None:
            saved_stage, _ = self.load_korean_saved_stage()
            expected_progress = saved_stage.progress if saved_stage else None
        if expected_progress is None:
            return None
        current, total = expected_progress
        next_progress = (current + 1, total)
        if (current < total and frame.stage_header_shows_progress(next_progress) is True):
            expected_progress = next_progress
        stage = frame.stage(expected_progress=expected_progress)
        if stage and not valid_progress(stage):
            log.debug(
                f"저장 진행 기준 OCR도 진행 순서와 맞지 않아 무시: {stage.current}/{stage.total}"
            )
            return None
        if stage:
            self._korean_validated_progress = stage.current, stage.total
        return stage

    @staticmethod
    def restore_saved_final_boss_stage(frame):
        """Recover a resumed 13/13 boss when Korean OCR truncates its header."""
        if frame.truncated_boss_progress() == (13, 13):
            return du.Stage(13, 13, 3, "boss")
        for _box, (text, _confidence) in getattr(frame, "rows", ()):
            token = du.compact(text).lstrip("•·`:*+")
            if re.search(r"(?:13/13|1313).*보스", token):
                return du.Stage(13, 13, 3, "boss")
        return None

    @staticmethod
    def restore_saved_boss_stage(frame, *, log_recovery=True):
        """Recover a resumed boss stage from its persisted identity and partial HUD."""
        try:
            data = json.loads(KOREAN_STAGE_TIMER_FILE.read_text(encoding="utf-8"))
            match = re.fullmatch(r"(\d+)/(13|17|20)\|([123])\|boss", data.get("stage", ""))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None
        if not match:
            return None
        current, total, plane = map(int, match.groups())
        if not 1 <= current <= total:
            return None
        expected = current, total
        if frame.truncated_boss_progress() == expected:
            self_progress = expected
        else:
            self_progress = None
            progress_prefixes = (
                f"{current}/{total}", f"{current}{total}", f"{current}7{total}",
                f"{current}[{total}", f"{current}({total}",
                f"{current}{current}{total}" if current < 10 else "",
            )
            expected_plane_prefix = f"제{plane}차"
            try:
                rows = iter(getattr(frame, "rows", ()))
            except TypeError:
                rows = iter(())
            for _box, (text, confidence) in rows:
                if confidence < 0.20:
                    continue
                token = du.compact(text).lstrip("•·`:*+[(")
                if any(prefix and token.startswith(prefix + expected_plane_prefix)
                       for prefix in progress_prefixes):
                    self_progress = expected
                    break
                # A live 4/13 header is intermittently read as 14/13. Since
                # that counter is impossible for this run, trust the persisted
                # stage identity when the rest of the boss header agrees.
                impossible_counter_prefix = f"{current + 10}/{total}{expected_plane_prefix}"
                if (current < 10 and current + 10 > total
                        and token.startswith(impossible_counter_prefix)):
                    self_progress = expected
                    break
                # Live OCR often returns only ``4/13제`` and drops the plane
                # numeral and boss suffix. During a persisted boss run this
                # partial header still verifies the saved room; requiring the
                # complete plane text silently skipped movement and objective
                # handling in the approach loop.
                if any(prefix and token.startswith(prefix + "제")
                       for prefix in progress_prefixes):
                    self_progress = expected
                    break
        if self_progress != expected:
            return None
        stage = du.Stage(current, total, plane, "boss")
        if log_recovery:
            log.info(
                f"저장된 보스 구역 {current}/{total} 진행과 잘린 HUD를 대조해 구역 인식을 복구했습니다."
            )
        return stage

    def is_cleared_final_boss_screen(self, frame):
        stage = self.restore_saved_final_boss_stage(frame) or self.read_korean_stage(frame)
        enemy = frame.world_enemy() if stage and stage.station == "boss" else None
        if not getattr(self, "_korean_boss_hud_logged", False):
            header_rows = [text for _box, (text, confidence) in getattr(frame, "rows", ())
                           if confidence >= 0.35 and ("보스" in text or "13/13" in text or "1313" in text)]
            log.info(f"최종 보스 HUD 진단: stage={stage}, progress={frame.truncated_boss_progress()}, "
                     f"world_target={enemy}, header_ocr={header_rows}")
            self._korean_boss_hud_logged = True
        # The persistent boss roster is on the left side of this room and can
        # resemble an enemy nameplate. Live world nameplates are nearer the
        # center of the viewport; ignore a left-side roster hit.
        return bool(stage and stage.progress == (13, 13) and stage.station == "boss"
                    and (not enemy or enemy[1] < 0.45))

    @staticmethod
    def korean_investigation_prompt_exhausted(attempts):
        """Only suppress a non-transitioning investigation prompt after bounded retries."""
        return attempts >= 2

    @staticmethod
    def ensure_korean_input_window(controller, get_foreground, *, background=False):
        """Never send foreground keyboard input to the helper window by mistake."""
        if background:
            return True
        hwnd = controller.get_window_handle()
        if not hwnd:
            return False
        if get_foreground() != hwnd and not controller.switch_to_game(force=True):
            return False
        return get_foreground() == hwnd

    @staticmethod
    def korean_event_escape_routes(*, defer_forward, retry=0):
        if defer_forward:
            # Alternate the saved-room retry route. Re-entering a locked boss
            # plaza at the same spawn with the same D/S, A/S, A/W sequence can
            # otherwise repeat forever without sampling the opposite exit.
            route_sets = (
                ((("d", 2.0), ("s", 1.2)), (("a", 2.2), ("s", 1.5)), (("a", 2.2), ("w", 1.4))),
                ((("a", 2.2), ("s", 1.5)), (("d", 2.0), ("s", 1.2)), (("d", 2.2), ("w", 1.6))),
                ((("d", 2.2), ("w", 1.6)), (("a", 2.2), ("w", 1.6)), (("s", 1.8), ("w", 1.8))),
                ((("s", 1.8), ("a", 2.2)), (("s", 1.8), ("d", 2.2)), (("s", 1.8), ("w", 1.8))),
                ((("s", 2.0), ("a", 2.0), ("w", 1.6)),
                 (("s", 2.0), ("d", 2.0), ("w", 1.6)),
                 (("a", 2.0), ("s", 2.0), ("d", 2.0))),
            )
            return route_sets[retry % len(route_sets)]
        return (
            (("d", 2.0), ("w", 1.4)),
            (("s", 1.8), ("a", 2.2), ("w", 1.4)),
            (("s", 2.0), ("d", 2.6), ("w", 1.8)),
        )

    @staticmethod
    def korean_event_escape_routes_for_stage(
            station, *, incomplete_boss_objective=False, incomplete_reward_objective=False,
            sleeping_door=False, retry=0):
        # Keep the fresh event-room attempt on its established route. A saved
        # retry may return to the same spawn after a stalled search even when
        # the sleeping-door marker was not readable, so vary its bounded path
        # instead of repeating the same approach indefinitely.
        event_retry = station == "event" and retry > (1 if sleeping_door else 0)
        defer_forward = (incomplete_boss_objective
                         or (incomplete_reward_objective and retry > 0)
                         or event_retry)
        return DivergentUniverse.korean_event_escape_routes(
            defer_forward=defer_forward, retry=retry if defer_forward else 0,
        )

    @staticmethod
    def should_probe_truncated_boss_exit(stage, process_stage, current_stage):
        # A fresh automation process may open directly into a saved run, so it
        # has no current_stage even when the partial HUD header is readable.
        return not stage and (process_stage or not current_stage)

    def check_stage(self, stage=None, *, last_progress=None):
        if du.game_language(cfg) == "ko_KR":
            stage = stage or self.korean_frame().stage()
            if not stage:
                return
            current, total = str(stage.current), str(stage.total)
            plane = "一二三"[stage.plane - 1]
            station_id = stage.station
            station = du.STATION_BY_ID[station_id]
        else:
            if not self.stage_visible():
                return
            if result := auto.find_element("./assets/images/screen/divergent_universe/show.png", "image", 0.9, crop=(383 / 1920, 57 / 1080, 71 / 1920, 48 / 1080)):
                auto.press_key_down("alt")
                try:
                    time.sleep(1)
                    auto.click_element_with_pos(result)
                    time.sleep(1)
                finally:
                    auto.press_key_up("alt")
                time.sleep(2)
            stage = self._read_zh_stage()
            if not stage:
                return
            current, total, plane, station = stage
            station_id = du.legacy_station_id(station)

        route = du.stage_route(station_id)
        new_stage = f"{current}/{total}|第{plane}位面|{station}"
        if new_stage != self.current_stage:
            resume_after_battle = not self.current_stage and self.process_stage
            self.stage_finish = False
            self.current_stage = new_stage
            log.hr(f"当前阶段 {current}/{total}，第{plane}位面，区域：{station}", 2)
            if route == "battle":
                if du.game_language(cfg) == "ko_KR" and resume_after_battle:
                    # A resumed, already-cleared battle room did not pass
                    # through the live-combat branch that normally records
                    # this marker. Keep following its exit on later frames.
                    self._korean_post_battle_progress = (int(current), int(total))
                    self.process_battle_stage_finish()
                else:
                    self.process_battle_stage(
                        station_override=station_id, expected_station=station_id,
                        expected_progress=(int(current), int(total)),
                    )
            elif route == "walk" and resume_after_battle and du.game_language(cfg) == "ko_KR":
                self.process_battle_stage_finish()
            elif route == "walk":
                auto.press_mouse()
                time.sleep(2)
                for _ in range(100):
                    if self.check_click_close() or self.check_title():
                        time.sleep(2)
                    else:
                        break
                auto.press_key("w", 2)
                self.process_battle_stage_finish()
            elif route == "event":
                self.process_event_stage(last_progress=last_progress)
            elif route == "forge":
                self.search_korean_forge_exit(cfg.get_game_hotkey("hotkey_interact", "f"))
            else:
                if du.game_language(cfg) == "ko_KR":
                    raise RuntimeError(f"자동 이동을 지원하지 않는 구역입니다 ({station_id}).")
                log.info("检测到暂不支持的区域类型")
                self.unsupported_area = True
                if station_id == "adventure":
                    time.sleep(5)
                    if self.check_click_close():
                        log.info("检测到冒险区域且存在教学弹窗，尝试关闭")
                        time.sleep(2)
                        for _ in range(10):
                            if not auto.click_element("关闭", "text", crop=(926 / 1920, 869 / 1080, 65 / 1920, 38 / 1080)):
                                auto.click_element((1811 / 1920, 461 / 1080, 70 / 1920, 94 / 1080), "crop")
                                time.sleep(2)
                            else:
                                time.sleep(2)
                                break
                        else:
                            if not self.stage_visible():
                                log.error("多次尝试关闭冒险教学弹窗失败")
                                raise RuntimeError("多次尝试关闭冒险教学弹窗失败")
                self.process_leave()

        elif self.stage_finish:
            # 选中特定 “惊世奇迹” 例如 “财猫面具·破” 以后，存在 bug，虽然不计算区域进度，但是左上角的区域类型不会变化
            # 此时只需要暂离，重新进入，左上角就会显示正确的区域类型
            # 火箭喷射信标也有类似效果
            log.info("发现阶段完成但区域未变化，可能存在区域类型显示错误")
            if du.game_language(cfg) == "ko_KR":
                # The old HUD can remain visible for a frame after door input.
                return
            self.process_re_enter()
            # 避免区域相同 反复重进
            self.current_stage = ""  # 重置当前关卡阶段

        elif route == "forge" and du.game_language(cfg) == "ko_KR":
            self.search_korean_forge_exit(cfg.get_game_hotkey("hotkey_interact", "f"))
        elif self.process_stage and route in ("battle", "event"):
            self.process_battle_stage_finish()

    def stage_visible(self, max_retries=1):
        if du.game_language(cfg) == "ko_KR":
            return auto.find_element(
                "./assets/images/screen/divergent_universe/ko_stage.png", "image", 0.90,
                crop=du.n150_area(12, 25, 60, 44), scale_range=(0.8, 1.45),
                max_retries=max_retries, retry_delay=0.5,
            )
        return auto.find_element(
            "./assets/images/screen/divergent_universe/stage.png", "image", 0.9,
            crop=(33 / 1920, 52 / 1080, 68 / 1920, 60 / 1080),
            max_retries=max_retries, retry_delay=0.5,
        )

    @latency.traced("decision_prompt")
    def interact_prompt(self, key, *, compact=False, threshold=0.90):
        if du.game_language(cfg) == "ko_KR" and key == "f":
            frame = auto.screenshot
            viewport = du.korean_viewport(frame)
            station = self.current_stage.rsplit("|", 1)[-1] if self.current_stage else ""
            station_id = station if station in du.STATION_BY_ID else du.legacy_station_id(station)
            # Event prompts appear above the combat prompt on the Korean
            # viewport. Include that strip only in event and reward rooms.
            area = (du.n150_area(550, 395, 85, 175)
                    if du.stage_route(station_id) == "event"
                    else du.n150_area(550, 470, 85, 100))
            crop = du.area_in_viewport(area, viewport)
            left, top, width, height = crop
            frame_width, frame_height = frame.size
            x0, y0 = int(left * frame_width), int(top * frame_height)
            x1 = int((left + width) * frame_width)
            y1 = int((top + height) * frame_height)
            # find_element's crop parameter only crops during a fresh capture.
            # For take_screenshot=False it matches the whole cached frame, so
            # crop the existing frame explicitly to avoid F-shaped HUD icons.
            auto.screenshot = frame.crop((x0, y0, x1, y1))
            try:
                result = auto.find_element(
                    "./assets/images/screen/divergent_universe/ko_interact_f.png", "image", threshold,
                    crop=(0, 0, 1, 1), scale_range=(0.8, 1.45), take_screenshot=False, relative=True,
                )
            finally:
                auto.screenshot = frame
            if du.legacy_station_id(station) in ("battle", "elite", "boss"):
                self.korean_navigation_diagnostic(
                    "f_prompt", image=auto.screenshot,
                    visible=bool(result), result=result, search_crop=crop,
                    save_image=bool(result),
                )
            return result
        return find_interact_prompt(auto, key, compact=compact)

    def loot_prompt(self):
        if du.game_language(cfg) == "ko_KR":
            return self.korean_frame().find("loot", "loot")
        return auto.find_element(("战利品", "混沌药箱"), "text",
                                 crop=(1205 / 1920, 589 / 1080, 193 / 1920, 49 / 1080), include=True)

    def _read_zh_stage(self):
        keywords = ["战斗", "精英", "事件", "异常", "奖励", "财富", "冒险", "商店", "铸造", "空白", "首领", "休整", "转化"]

        def normalize_station(raw_station):
            station_name = raw_station.strip() if raw_station else "未知"
            if station_name and station_name not in keywords:
                for keyword in keywords:
                    if any(char in keyword for char in station_name):
                        return keyword
            return station_name

        def parse_stage_info(stage_value):
            if not stage_value:
                return None
            stage_info_match = re.match(r"^(\d+)/(\d+)\|第([一二三])位面\|(.+)$", stage_value)
            if not stage_info_match:
                return None
            return stage_info_match.groups()

        stage_match = du.zh_stage(auto.get_single_line_text(crop=du.STAGE_AREA))
        if stage_match:
            current, total, plane_index, station = stage_match
            plane = "一二三"[plane_index - 1]
            station = normalize_station(station)

            if station == "未知":
                previous_stage_info = parse_stage_info(self.current_stage)
                if previous_stage_info:
                    prev_current, prev_total, prev_plane, prev_station = previous_stage_info
                    if (current, total, plane) == (prev_current, prev_total, prev_plane):
                        station = prev_station
                        log.debug(f"区域识别为未知且关卡未变化，沿用上一阶段区域：{station}")

                if station == "未知":
                    for retry in range(3):
                        time.sleep(1)
                        retry_stage_text = auto.get_single_line_text(crop=du.STAGE_AREA)
                        if not retry_stage_text:
                            continue

                        retry_stage_match = du.zh_stage(retry_stage_text)
                        if not retry_stage_match:
                            continue

                        _, _, _, retry_station = retry_stage_match
                        retry_station = normalize_station(retry_station)
                        if retry_station != "未知":
                            station = retry_station
                            log.debug(f"区域识别重试成功（第 {retry + 1} 次）：{station}")
                            break

            return current, total, plane, station

    def find_korean_viewport_element(self, target, find_type, threshold=None, *, capture=False, **kwargs):
        """Run detection inside the centered 4:3 game image in a portrait client."""
        from PIL import Image

        if capture:
            auto.take_screenshot()
        original_image = auto.screenshot
        original_pos = auto.screenshot_pos
        viewport = du.korean_viewport(original_image)
        if viewport == (0, 0, 1, 1):
            return auto.find_element(target, find_type, threshold, take_screenshot=False, **kwargs)
        width, height = original_image.size
        top = round(viewport[1] * height)
        bottom = round((viewport[1] + viewport[3]) * height)
        try:
            auto.screenshot = original_image.crop((0, top, width, bottom))
            if original_pos:
                auto.screenshot_pos = (original_pos[0], original_pos[1] + top,
                                       width, bottom - top)
            return auto.find_element(target, find_type, threshold, take_screenshot=False, **kwargs)
        finally:
            auto.screenshot = original_image
            auto.screenshot_pos = original_pos

    def detect_events(self):
        """使用YOLO检测所有事件目标。"""
        self._korean_question_marker_active = False
        self._korean_question_marker_navigation = False
        self._korean_last_door_candidate = None
        # A color-only marker that rejected F and never opened an event is a
        # room decoration. Keep it ignored across save/re-enter retries for
        # this same stage, otherwise every recovery walks back to it again.
        self._korean_ignored_question_marker = (
            getattr(self, "_korean_ignored_question_marker_stage", None)
            == self.current_stage
        )
        target = {"model_path": "./assets/model/divergent.onnx", "names": ["door", "event"]}
        korean = du.game_language(cfg) == "ko_KR"
        if korean:
            # Event searches can issue many movements without returning to the main loop.
            # Capture each time so detection never reuses the frame from the previous heading.
            auto.take_screenshot()
        detector = self.find_korean_viewport_element if korean else auto.find_element
        station_text = self.current_stage.rsplit("|", 1)[-1] if self.current_stage else None
        current_station = (
            station_text if station_text in du.STATION_BY_ID
            else du.legacy_station_id(station_text) if station_text else None
        )
        # Boss rooms resolve their own enemy and resurrection-device objectives.
        # Searching generic question marks here repeatedly walks to workbenches
        # and other decorations while the boss target remains untouched.
        scan_question_targets = du.stage_route(current_station) == "event"
        color_marker_fallback = None
        if korean and scan_question_targets:
            scan_started = time.monotonic()
            frame = self.korean_frame(
                capture=False,
                areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL,
                       du.KOREAN_UNKNOWN_EVENT_MARKER),
            )
            marker_boxes = frame.unknown_event_boxes()
            self.korean_navigation_diagnostic(
                "event_scan_ocr", image=getattr(frame, "image", auto.screenshot),
                elapsed_ms=round((time.monotonic() - scan_started) * 1000),
                marker_count=len(marker_boxes),
            )
            if marker_boxes and not getattr(self, "_korean_ignored_question_marker", False):
                self._korean_question_marker_navigation = True
                marker = marker_boxes[0]
                view = du.korean_viewport(auto.screenshot)
                self._korean_question_marker_area_ratio = self.calculate_area(marker[0], marker[2]) / max(
                    1, auto.screenshot.size[0] * auto.screenshot.size[1] * view[2] * view[3],
                )
                self._korean_last_door_candidate = None
                targets = [auto.calculate_text_position(box, relative=False) for box in marker_boxes]
                key = cfg.get_game_hotkey("hotkey_interact", "f")
                marker_frame_id = self.korean_navigation_diagnostic(
                    "event_marker_detected", image=getattr(frame, "image", auto.screenshot),
                    save_image=True, marker_source="ocr_unknown_event",
                    candidate_boxes=marker_boxes, targets=targets,
                    interaction_prompt=frame.world_event_prompt(key),
                )
                self._korean_event_trace_target = {"frame_id": marker_frame_id, "boxes": targets,
                                                   "source": "ocr_unknown_event", "stage": self.current_stage}
                log.info(f"OCR로 ??? 사건 표식을 발견해 접근 목표로 등록합니다: {targets}")
                return targets
            sleeping_door_visible = frame.has_sleeping_door() is True
            if sleeping_door_visible:
                log.info("잠든 출구의 노란 표시를 사건 표식으로 오인하지 않도록 색상 후보를 건너뜁니다.")
            marker = None
            if (not getattr(self, "_korean_ignored_question_marker", False)
                    and not sleeping_door_visible):
                marker = du.korean_question_marker(auto.screenshot, du.korean_viewport(auto.screenshot))
            if marker:
                view = du.korean_viewport(auto.screenshot)
                self._korean_question_marker_area_ratio = self.calculate_area(*marker) / max(
                    1, auto.screenshot.size[0] * auto.screenshot.size[1] * view[2] * view[3],
                )
                candidate_image = marker
                screenshot_pos = getattr(auto, "screenshot_pos", None)
                scale = auto.screenshot_scale_factor or 1
                offset_x, offset_y = (screenshot_pos[:2]
                                      if isinstance(screenshot_pos, (tuple, list)) else (0, 0))
                marker = (
                    (round(marker[0][0] / scale) + offset_x, round(marker[0][1] / scale) + offset_y),
                    (round(marker[1][0] / scale) + offset_x, round(marker[1][1] / scale) + offset_y),
                )
                key = cfg.get_game_hotkey("hotkey_interact", "f")
                interaction_prompt = frame.world_event_prompt(key)
                marker_frame_id = self.korean_navigation_diagnostic(
                    "event_marker_detected", image=auto.screenshot, save_image=True,
                    marker_source="color_question_marker", candidate=marker,
                    candidate_image=candidate_image, candidate_screen=marker,
                    coordinate_space="candidate=screen; candidate_image=screenshot_pixels",
                    screenshot_pos=screenshot_pos, screenshot_scale_factor=scale,
                    screenshot_size=auto.screenshot.size,
                    interaction_prompt=interaction_prompt,
                )
                self._korean_event_trace_target = {"frame_id": marker_frame_id, "boxes": [marker],
                                                   "source": "color_question_marker", "stage": self.current_stage}
                if interaction_prompt:
                    self._korean_question_marker_navigation = True
                    self._korean_question_marker_active = True
                    self._korean_last_door_candidate = None
                    log.info(f"상호작용 문구가 함께 보이는 물음표 표식을 사건 후보로 확인합니다: {marker}")
                    return [marker]
                color_marker_fallback = marker
                log.info("상호작용 안내가 없는 색상 표식은 카드형 사건 후보를 먼저 확인한 뒤 대체 목표로 사용합니다.")
        events = detector({**target, "target_class": "event"}, "yolo_with_multiple_targets", 0.2)
        if not korean:
            return events

        width, height = (size / auto.screenshot_scale_factor for size in auto.screenshot.size)
        viewport = du.korean_viewport(auto.screenshot)
        view_left, view_top, view_width, view_height = du.area_in_viewport((0, 0, 1, 1), viewport)
        view_width *= width
        screenshot_pos = getattr(auto, "screenshot_pos", None)
        screenshot_origin_y = screenshot_pos[1] if isinstance(screenshot_pos, (tuple, list)) else 0
        view_top = screenshot_origin_y + view_top * height
        view_height *= height
        view_bottom = view_top + view_height

        def card_box(box):
            left, top = box[0]
            right, bottom = box[1]
            box_width, box_height = right - left, bottom - top
            # A card clipped to only a few pixels at the viewport edge is not
            # a stable navigation target. The previous width/height ratio
            # admitted a 12px-wide sliver, then camera alignment lost it and
            # restarted the same search loop indefinitely.
            edge_sliver = (
                box_width <= 0.02 * view_width
                and (left <= view_left + 0.01 * view_width
                     or right >= view_left + 0.99 * view_width)
            )
            if edge_sliver:
                return False
            return (0.035 * view_height <= box_height <= 0.75 * view_height
                    and 0.12 * box_height <= box_width <= 0.90 * box_height
                    and box_width <= 0.38 * view_width
                    and bottom < view_top + 0.82 * view_height)

        cards = [event for event in events or () if card_box(event)]
        if cards:
            viewport = du.korean_viewport(auto.screenshot)
            viewport_area = auto.screenshot.size[0] * auto.screenshot.size[1] * viewport[2] * viewport[3]
            self._korean_event_card_area_ratio = max(
                (self.calculate_area(*card) for card in cards), default=0,
            ) / max(1, viewport_area)
            log.debug(f"사건 카드 검출 좌표 {cards}")
            return cards
        if events:
            log.debug(f"카드 형태와 맞지 않는 검출 무시 {events}")

        # Side views often lower event confidence, and the door itself can be out of frame.
        # Recheck at a bounded lower threshold; use door proximity only when a door was seen.
        door = detector({**target, "target_class": "door"}, "yolo", 0.30)
        if door:
            self._korean_last_door_candidate = door
        weak_events = detector({**target, "target_class": "event"}, "yolo_with_multiple_targets", 0.12)
        if door:
            door_x = (door[0][0] + door[1][0]) / 2
            door_y = (door[0][1] + door[1][1]) / 2
            cards = [event for event in weak_events or () if card_box(event)
                     and 0.025 * width <= abs((event[0][0] + event[1][0]) / 2 - door_x) <= 0.30 * width
                     and abs((event[0][1] + event[1][1]) / 2 - door_y) <= 0.16 * height]
        else:
            cards = [event for event in weak_events or () if card_box(event)]
        if cards:
            viewport = du.korean_viewport(auto.screenshot)
            viewport_area = auto.screenshot.size[0] * auto.screenshot.size[1] * viewport[2] * viewport[3]
            self._korean_event_card_area_ratio = max(
                (self.calculate_area(*card) for card in cards), default=0,
            ) / max(1, viewport_area)
            self._korean_last_door_candidate = None
            log.info(f"출구 주변에서 측면 사건 카드 위치 재확인 {cards}")
            return cards

        if color_marker_fallback:
            # A yellow circular mural can look like the world-event orb. Do
            # not let a color-only guess mask a Korean OCR/YOLO event card;
            # use it only after both card detectors fail on this fresh frame.
            self._korean_question_marker_navigation = True
            self._korean_last_door_candidate = None
            log.info("사건 카드 후보가 없어 색상 표식을 대체 접근 목표로 등록합니다. 상호작용 안내 전에는 F를 누르지 않습니다.")
            return [color_marker_fallback]

        return []

    def follow_korean_door_candidate(self):
        """Consume a door detected during event search before the camera moves away."""
        candidate = getattr(self, "_korean_last_door_candidate", None)
        self._korean_last_door_candidate = None
        if not candidate or time.monotonic() < getattr(self, "_korean_event_door_retry_at", 0.0):
            return False, False
        station_text = self.current_stage.rsplit("|", 1)[-1] if self.current_stage else None
        current_station = (
            station_text if station_text in du.STATION_BY_ID
            else du.legacy_station_id(station_text) if station_text else None
        )
        if current_station == "boss":
            if getattr(self, "_korean_door_locked", False):
                return False, False
            log.info("보스 구역의 실제 출구 후보를 확인합니다. 방정식 수는 출구 조건으로 사용하지 않습니다.")
        log.info(f"사건 탐색 중 감지된 문 목표를 즉시 추적합니다: {candidate}")
        completed = self.process_random_door(initial_result=candidate)
        if getattr(self, "_korean_door_locked", False):
            # The same blocked exit can remain in view while a room objective
            # is pending. Give event/objective search one camera sweep before
            # retrying that already-confirmed locked candidate.
            self._korean_event_door_retry_at = time.monotonic() + 20.0
            log.info("잠긴 출구를 이동 목표에서 제외하고 남은 사건을 찾습니다.")
            return False, False
        return True, completed

    def route_around_korean_boundary(self, *, preferred_side=None):
        """Move laterally until a red laser boundary leaves the forward view."""
        if not du.korean_boundary_ahead(auto.screenshot):
            return True
        attempts = getattr(self, "_korean_boundary_detours", 0)
        # A red boundary that survives several short detours is not a useful
        # pathfinding signal. Bound the total time spent on this obstacle so
        # stage-level recovery can ESC, leave, and resume the saved run.
        if attempts >= 4:
            raise KoreanNavigationStalled("붉은 레이저 경계의 양쪽 우회로를 확인하지 못했습니다.")
        if preferred_side in ("a", "d"):
            self._korean_boundary_preferred_side = preferred_side
        preferred = getattr(self, "_korean_boundary_preferred_side", "a")
        # Recovery owns side changes. Do not invert the chosen side again
        # based on attempt parity, or every retry can cancel the recovery flip.
        side = preferred
        self._korean_boundary_detours = attempts + 1
        max_steps = 16
        # Back away from nearby props before probing around a detected barrier.
        if auto.press_key("s", 0.65) is False:
            raise RuntimeError("레이저 우회 전 후진 입력을 보내지 못했습니다.")
        auto.take_screenshot()
        if not du.korean_boundary_ahead(auto.screenshot):
            log.info("짧게 후진해 레이저가 시야에서 사라졌지만, 통과로 판정하지 않고 측면 통로를 확인합니다.")
        else:
            log.info(f"붉은 레이저 경계가 전방을 막아 {side} 방향으로 끝을 찾습니다 ({attempts + 1}/4, 최대 {max_steps}걸음).")
        clear_frames = 0
        stalled_side_steps = 0
        stalled_forward_steps = 0
        for step in range(max_steps):
            self.check_korean_navigation_watchdog()
            before_side_view = du.korean_boss_view_sample(auto.screenshot)
            if auto.press_key(side, 0.45) is False:
                raise RuntimeError("레이저 경계를 우회하는 옆 이동을 보내지 못했습니다.")
            auto.take_screenshot()
            after_side_view = du.korean_boss_view_sample(auto.screenshot)
            if before_side_view is not None and after_side_view is not None:
                if np.median(np.abs(after_side_view - before_side_view)) <= 3:
                    stalled_side_steps += 1
                    if stalled_side_steps >= 2:
                        log.info(f"{side.upper()} 측면 이동 두 번 동안 화면 변화가 없어 벽 막힘으로 판단하고 반대쪽을 확인합니다.")
                        return False
                else:
                    stalled_side_steps = 0
            if du.korean_boundary_ahead(auto.screenshot):
                clear_frames = 0
                continue
            clear_frames += 1
            if clear_frames < 2:
                continue
            before_forward_view = du.korean_boss_view_sample(auto.screenshot)
            if auto.press_key("w", 2.5) is False:
                raise RuntimeError("경계 바깥으로 나온 뒤 전진 입력을 보내지 못했습니다.")
            auto.take_screenshot()
            after_forward_view = du.korean_boss_view_sample(auto.screenshot)
            if before_forward_view is not None and after_forward_view is not None:
                if np.median(np.abs(after_forward_view - before_forward_view)) <= 3:
                    stalled_forward_steps += 1
                    log.info(
                        f"레이저는 시야에서 벗어났지만 W 전진 중 화면 변화가 없어 "
                        f"벽 막힘 가능성을 확인합니다 ({stalled_forward_steps}회)."
                    )
                    if stalled_forward_steps >= 1:
                        clear_frames = 0
                        continue
                else:
                    stalled_forward_steps = 0
            if du.korean_boundary_ahead(auto.screenshot):
                clear_frames = 0
                log.info(f"{side} 방향 이동 뒤 전진 경로에서 레이저를 다시 확인해 우회를 계속합니다 ({step + 1}/{max_steps}).")
                continue
            time.sleep(0.12)
            auto.take_screenshot()
            if du.korean_boundary_ahead(auto.screenshot):
                clear_frames = 0
                log.info(f"{side} 방향 전진 뒤 재확인에서 레이저가 다시 보여 우회를 계속합니다 ({step + 1}/{max_steps}).")
                continue
            self._korean_boundary_detours = 0
            self._korean_boundary_preferred_side = side
            self._korean_boundary_route_cleared_at = time.monotonic()
            log.info(f"{side} 방향으로 이동한 뒤 전진 경로에서도 레이저가 사라진 것을 확인했습니다 ({step + 1}/{max_steps}).")
            return True
        log.info(f"{side} 방향 {max_steps}걸음 뒤에도 레이저 경계가 보여 반대편을 확인합니다.")
        return False

    def route_around_korean_boundary_both_sides(self, *, preferred_side=None):
        preferred = preferred_side or getattr(self, "_korean_boundary_preferred_side", "a")
        if self.route_around_korean_boundary(preferred_side=preferred):
            return True
        other = "d" if preferred == "a" else "a"
        log.info(f"{preferred.upper()} 우회가 막혀 반대쪽 {other.upper()} 통로도 확인합니다.")
        return self.route_around_korean_boundary(preferred_side=other)

    @staticmethod
    def korean_camera_alignment_delta(offset):
        """Use a visible screen offset to make a bounded, useful camera correction."""
        if not offset:
            return 0
        amount = min(100, max(16, abs(int(offset)) // 4))
        return amount if offset > 0 else -amount

    def find_closest_event(self, events, screen_center_x):
        """从事件列表中找到距离屏幕中心最近的事件。"""
        if not events:
            return None
        closest = None
        min_dist = float('inf')
        for top_left, bottom_right in events:
            center_x = (top_left[0] + bottom_right[0]) // 2
            dist = abs(center_x - screen_center_x)
            if dist < min_dist:
                min_dist = dist
                closest = (top_left, bottom_right)
        return closest

    def calculate_area(self, top_left, bottom_right):
        """根据左上角和右下角坐标计算区域面积。"""
        width = max(0, bottom_right[0] - top_left[0])
        height = max(0, bottom_right[1] - top_left[1])
        return width * height

    def open_korean_world_event(self, frame, stage):
        key = cfg.get_game_hotkey("hotkey_interact", "f")
        prompt = frame.world_event_prompt(key)
        if stage is None and self.current_stage:
            progress_text = self.current_stage.split("|", 1)[0]
            try:
                expected_progress = tuple(map(int, progress_text.split("/")))
            except ValueError:
                expected_progress = None
            if expected_progress:
                stage = frame.stage(expected_progress=expected_progress)
        current_station = du.legacy_station_id(self.current_stage.rsplit("|", 1)[-1]) if self.current_stage else None
        current_route = du.stage_route(stage.station) if stage else (du.stage_route(current_station) if current_station else None)
        investigation_label = frame.world_investigation_prompt() is True
        if (not prompt and current_route == "event" and investigation_label
                and self.interact_prompt(key, compact=True, threshold=0.65)):
            # Saved runs can return to a reward room after its initial event
            # search has ended. Recheck the visible F/조사 prompt in the main
            # loop so the required objective can resume without another reload.
            prompt = "key"
        verified_nearby = time.monotonic() - getattr(self, "_korean_verified_event_prompt", 0) <= 2.0
        if not prompt and verified_nearby:
            prompt = "key"
        if not prompt:
            return False
        self._korean_verified_event_prompt = 0
        # A distinct prompt in a verified event station is sufficient. If the
        # stage line is missing, require the interaction key beside the label.
        if prompt != "key" and current_route not in ("event", "forge"):
            crop = du.n150_area(495, 333, 164, 180)
            if key.lower() == "f":
                key_visible = auto.find_element(
                    "./assets/images/screen/divergent_universe/ko_interact_f.png", "image",
                    0.90, crop=crop, scale_range=(0.6, 1.45),
                )
            else:
                key_visible = find_key_prompt(auto, key.lower(), crop, scale_range=(0.6, 1.45))
            if not key_visible:
                return False
        attempts, last_pressed = self._korean_world_event
        now = time.monotonic()
        if attempts and now - last_pressed < 1.5:
            return True
        if attempts >= 2:
            raise KoreanNavigationStalled("사건 안내가 그대로입니다. 상호작용 키를 두 번 눌렀지만 사건이 열리지 않았습니다.")
        input_image = getattr(frame, "image", auto.screenshot)
        input_frame_id = self.korean_navigation_diagnostic(
            "event_interaction_input", image=input_image, save_image=True,
            key=key, prompt=prompt, investigation_prompt=investigation_label,
            input_attempt=attempts + 1,
        )
        self._korean_event_trace_interaction = input_frame_id
        input_result = auto.press_key(key)
        self.korean_navigation_diagnostic(
            "event_interaction_input_result", image=input_image, frame_id=input_frame_id,
            save_image=True, input_frame_id=input_frame_id, key=key,
            dispatched=input_result is not False, input_attempt=attempts + 1,
        )
        if input_result is False:
            raise RuntimeError("사건 상호작용 키를 보내지 못했습니다.")
        self._korean_world_event = attempts + 1, now
        log.info(f"사건 안내 확인. 상호작용 키 입력 ({attempts + 1}/2)")
        if investigation_label:
            self.korean_navigation_diagnostic(
                "event_investigation_input", image=getattr(frame, "image", auto.screenshot),
                save_image=True, key=key, input_result=input_result,
                interaction_label="조사", input_attempt=attempts + 1,
            )
        return True

    @latency.traced("decision_event")
    def nearby_korean_event(self, key, *, known_event_target=False):
        # OCR starts to the right of the prompt icon, which can be read as part of "사건".
        # Require a clear F match in general; for a close, visually confirmed
        # question marker in an event room, the icon can be dimmer than OCR's
        # usual threshold and the target plus stage provide independent guards.
        current_station = du.legacy_station_id(self.current_stage.rsplit("|", 1)[-1]) if self.current_stage else None
        current_route = du.stage_route(current_station) if current_station else None
        forge_target = current_station == "forge"
        event_route = current_route == "event"
        objective_route = event_route or current_station == "boss"
        # Event rooms can show a dim F icon before YOLO locks onto the card;
        # the Korean world-event OCR label still gates interaction when the target is unknown.
        close_question_marker = False
        if (known_event_target and objective_route
                and getattr(self, "_korean_question_marker_navigation", False)
                and hasattr(auto.screenshot, "size")):
            marker = du.korean_question_marker(auto.screenshot, du.korean_viewport(auto.screenshot))
            if marker:
                image_width, image_height = auto.screenshot.size
                viewport = du.korean_viewport(auto.screenshot)
                marker_area = self.calculate_area(*marker)
                viewport_area = image_width * image_height * viewport[2] * viewport[3]
                close_question_marker = marker_area >= 0.04 * viewport_area
            else:
                close_question_marker = getattr(self, "_korean_question_marker_area_ratio", 0) >= 0.04
        # Boss rooms contain optional objective/event cards too. The stage HUD
        # remains "boss" while those cards are active, so event_route alone
        # incorrectly kept the dim F prompt at the distant-target threshold.
        card_area_threshold = 0.09 if event_route else 0.025
        close_event_card = (known_event_target and current_route in ("event", "battle")
                            and getattr(self, "_korean_event_card_area_ratio", 0) >= card_area_threshold)
        threshold = (
            0.55 if forge_target or close_question_marker or close_event_card
            else 0.65 if event_route and not known_event_target else 0.75
        )
        prompt_started = time.monotonic()
        key_visible = self.interact_prompt(key, compact=True, threshold=threshold)
        if known_event_target:
            prompt_state = (self.current_stage, bool(key_visible), threshold)
            changed = prompt_state != getattr(self, "_korean_event_trace_prompt", None)
            self._korean_event_trace_prompt = prompt_state
            self.korean_event_trace(
                "event_prompt_decision", image=auto.screenshot, key=key,
                evidence=changed,
                input_frame_id=getattr(self, "_korean_event_trace_input", None),
                key_visible=bool(key_visible), threshold=threshold,
                elapsed_ms=round((time.monotonic() - prompt_started) * 1000),
            )
        if not key_visible:
            return None
        areas = (du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL)
        if forge_target or objective_route:
            areas += (du.KOREAN_UNKNOWN_EVENT_MARKER,)
        ocr_started = time.monotonic()
        frame = self.korean_frame(areas=areas)
        if known_event_target:
            self.korean_event_trace(
                "event_prompt_ocr", image=getattr(frame, "image", auto.screenshot), key=key,
                input_frame_id=getattr(self, "_korean_event_trace_input", None),
                world_prompt=frame.world_event_prompt(key),
                investigation_prompt=frame.world_investigation_prompt(),
                elapsed_ms=round((time.monotonic() - ocr_started) * 1000),
            )
        if frame.world_event_prompt(key):
            self._korean_verified_event_prompt = time.monotonic()
            return frame
        try:
            interactable_rows = list(frame.world_interactable_rows())
        except TypeError:
            interactable_rows = []
        visible_workbench = any(
            "창조물작업대" in du.compact(text).replace(" ", "")
            for _, (text, confidence) in interactable_rows
            if confidence >= du.MIN_CONFIDENCE
        )
        if visible_workbench:
            log.info("F 안내가 창조물 작업대에서 나온 것을 확인해 사건 목표로 상호작용하지 않습니다.")
            return None
        frame_stage = frame.stage()
        frame_route = du.stage_route(frame_stage.station) if frame_stage else None
        if (event_route
                and not getattr(self, "_korean_ignored_investigation_prompt", False)
                and frame.world_investigation_prompt() is True):
            self._korean_verified_event_prompt = time.monotonic()
            return frame
        if (known_event_target and frame_route in ("event", "forge")) or (
                close_question_marker and frame_route == "battle") or (
                close_event_card and frame_route == "battle") or (
                (forge_target or objective_route) and frame.unknown_event_marker()):
            if objective_route and frame.unknown_event_marker():
                self._korean_question_marker_active = True
            if (known_event_target and not frame.world_event_prompt(key)
                    and (close_question_marker or close_event_card)):
                self._korean_weak_target_prompt = True
            self._korean_verified_event_prompt = time.monotonic()
            return frame
        return None

    def approach_korean_forge(self, key):
        """Approach the forge exit without scanning or interacting with events."""
        for _ in range(3):
            door_candidate = self.detect_random_door(threshold=0.01)
            if door_candidate:
                self.process_random_door(initial_result=door_candidate)
                return [], None
            if du.korean_boundary_ahead(auto.screenshot):
                self.route_around_korean_boundary()
                continue
            if auto.press_key("w", 0.35) is False:
                raise RuntimeError("주조 구역 접근 이동을 보내지 못했습니다.")

        door_candidate = self.detect_random_door(threshold=0.01)
        if door_candidate:
            self.process_random_door(initial_result=door_candidate)
            return [], None
        if du.korean_boundary_ahead(auto.screenshot):
            self.route_around_korean_boundary()
        return [], None

    def search_korean_forge_exit(self, key):
        """Sweep forge-room exits periodically without searching for event targets."""
        now = time.monotonic()
        if now >= getattr(self, "_korean_forge_next_exit_scan", 0):
            self._korean_forge_next_exit_scan = now + 25
            log.info("주조 구역에서 사건 카드보다 출구를 찾기 위해 360도 시야를 탐색합니다.")
            if self.scan_korean_battle_exit(door_threshold=0.30):
                log.info("주조 구역 360도 탐색에서 출구에 진입했습니다.")
                return True
        self.approach_korean_forge(key)
        return False

    def scan_korean_forge_target_side(self, key):
        """Check the opposite camera view for the question marker without guessing an F press."""
        window = Screenshot.get_window(cfg.game_title_name)
        turn_camera = getattr(auto.input_handler, "turn_camera", None)
        if not window or not turn_camera or not turn_camera(window._hWnd, 640):
            return [], None
        frame = self.korean_frame(areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_EVENT_LABEL,
                                         du.KOREAN_UNKNOWN_EVENT_MARKER))
        if not frame.unknown_forge_marker():
            return [], None
        nearby = self.nearby_korean_event(key)
        return ([], nearby) if nearby else ([], None)

    def korean_event_trace(self, event, *, image=None, evidence=True, **details):
        """Bound image writes per station; never run OCR just for diagnostics."""
        stage = self.current_stage
        if getattr(self, "_korean_event_trace_stage", None) != stage:
            self._korean_event_trace_stage = stage
            self._korean_event_trace_images = 0
            self._korean_event_trace_input = None
        count = getattr(self, "_korean_event_trace_images", 0)
        limit = 12 if event.startswith("event_approach") else 20
        save = evidence and count < limit and callable(getattr(image, "save", None))
        if save:
            self._korean_event_trace_images = count + 1
        return self.korean_navigation_diagnostic(event, image=image, save_image=save, **details)

    def korean_event_move(self, key, duration, *, purpose):
        """Link an approach input to its result and the next captured frame."""
        started = time.monotonic()
        target = getattr(self, "_korean_event_trace_target", None)
        if target and target.get("stage") != self.current_stage:
            target = None
        frame_id = self.korean_event_trace(
            "event_approach_input", image=auto.screenshot, key=key, duration=duration,
            purpose=purpose, target=target,
        )
        self._korean_event_trace_input = frame_id
        result = auto.press_key(key, duration)
        self.korean_navigation_diagnostic(
            "event_approach_input_result", frame_id=frame_id, input_frame_id=frame_id,
            key=key, dispatched=result is not False,
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        if result is not False:
            # Capture only while the bounded evidence budget remains. The normal
            # detector still performs its own capture and decisions unchanged.
            if getattr(self, "_korean_event_trace_images", 0) < 12:
                try:
                    auto.take_screenshot()
                    self.korean_event_trace(
                        "event_approach_observation", image=auto.screenshot,
                        input_frame_id=frame_id, key=key, purpose=purpose,
                        elapsed_ms=round((time.monotonic() - started) * 1000),
                    )
                except Exception:
                    log.debug("사건 접근 진단 화면 저장 실패", exc_info=True)
        return result

    def approach_korean_event_target(self, *, visual_marker=False):
        """Walk toward a confirmed event prompt and sidestep when the target stops growing."""
        if visual_marker and du.korean_boundary_ahead(auto.screenshot):
            self.route_around_korean_boundary()
            return
        if self.korean_event_move("w", 0.65, purpose="approach") is False:
            raise RuntimeError("사건 목표 접근 이동을 보내지 못했습니다.")
        self._korean_event_low_prompt_steps += 1

        target = {"model_path": "./assets/model/divergent.onnx", "names": ["door", "event"],
                  "target_class": "event"}
        if visual_marker:
            auto.take_screenshot()
            fresh_events = None
        else:
            fresh_events = self.find_korean_viewport_element(target, "yolo", 0.12, capture=True)
        # Single-target YOLO returns one ((x1, y1), (x2, y2)) box; multi-target
        # detection returns a list of boxes. Normalize both shapes before sizing.
        if (isinstance(fresh_events, (tuple, list)) and len(fresh_events) == 2
                and all(isinstance(point, (tuple, list)) and len(point) == 2
                        and all(isinstance(coord, (int, float)) for coord in point)
                        for point in fresh_events)):
            fresh_events = [fresh_events]
        current_area = max((self.calculate_area(*box) for box in fresh_events or ()), default=None)
        if current_area is None:
            marker = du.korean_question_marker(auto.screenshot, du.korean_viewport(auto.screenshot))
            if marker:
                current_area = self.calculate_area(*marker)
            elif visual_marker or getattr(self, "_korean_question_marker_navigation", False):
                viewport = du.korean_viewport(auto.screenshot)
                width, height = auto.screenshot.size
                current_area = (getattr(self, "_korean_question_marker_area_ratio", 0)
                                * width * height * viewport[2] * viewport[3]) or None
        previous_area = getattr(self, "_korean_event_approach_area", None)
        if current_area is not None:
            stalled = previous_area is not None and current_area < previous_area * 1.05
            self._korean_event_approach_stalls = getattr(self, "_korean_event_approach_stalls", 0) + 1 if stalled else 0
            self._korean_event_approach_area = current_area
        elif previous_area is not None:
            self._korean_event_approach_stalls = getattr(self, "_korean_event_approach_stalls", 0) + 1

        if getattr(self, "_korean_event_approach_stalls", 0) >= 2:
            detours = getattr(self, "_korean_event_approach_detours", 0)
            side = "a" if detours % 2 == 0 else "d"
            if visual_marker:
                if current_area and current_area >= 0.07 * auto.screenshot.width * auto.screenshot.height:
                    if not getattr(self, "_korean_marker_obstacle_checked", False):
                        auto.press_mouse()
                        self._korean_marker_obstacle_checked = True
                        log.info("가까운 표식 앞에 부술 수 있는 장애물이 있는지 한 번 확인합니다.")
                        time.sleep(0.35)
                # Backing up first repeatedly returned to the same wall. Move
                # around it, then advance; the next frame reacquires the marker.
                moved = (self.korean_event_move(side, 1.15, purpose="detour") is not False
                         and self.korean_event_move("w", 0.85, purpose="detour_forward") is not False)
            else:
                moved = (self.korean_event_move(side, 0.55, purpose="detour") is not False
                         and self.korean_event_move("w", 0.75, purpose="detour_forward") is not False)
            if not moved:
                raise RuntimeError("사건 앞 장애물을 돌아 이동하지 못했습니다.")
            self._korean_event_approach_detours = detours + 1
            self._korean_event_approach_stalls = 0
            self._korean_event_approach_area = None
            log.info(f"사건 접근이 정체되어 {side} 방향으로 우회합니다.")
        log.info(f"사건 접근 진행 ({self._korean_event_low_prompt_steps}/16), 목표 상자 면적={current_area}")

    def process_event_stage(self, *, last_progress=None, station_override=None,
                            skip_exit_candidates=False):
        korean = du.game_language(cfg) == "ko_KR"
        # Keep movement independent of capture and inference latency on Korean PC.
        stable_mode = korean or get_control_backend(cfg) == "cloud" or cfg.weekly_divergent_stable_mode
        window = Screenshot.get_window(cfg.game_title_name)
        turn_camera = getattr(auto.input_handler, "turn_camera", None)
        win_x, _, width, height = Screenshot.get_window_region(window)
        screen_center_x = win_x + width // 2
        tolerance = width // 12
        fine_tolerance = width // 15
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")

        event_count = 0
        timeout_retries = 0
        search_cycles = 0
        color_candidate_rejected = False
        self._korean_ignored_question_marker = (
            getattr(self, "_korean_ignored_question_marker_stage", None)
            == self.current_stage
        )
        self._korean_event_low_prompt_steps = 0
        self._korean_event_approach_area = None
        self._korean_event_approach_stalls = 0
        self._korean_event_approach_detours = 0
        self._korean_marker_obstacle_checked = False
        self._korean_question_marker_area_ratio = 0
        self._korean_event_card_area_ratio = 0
        self._korean_weak_target_prompt = False
        ignored_investigation_stages = getattr(
            self, "_korean_ignored_investigation_stages", set(),
        )
        # A failed interaction only suppresses this prompt for the current
        # search pass. Saved-run recovery can return to the same room with a
        # live F prompt, so do not carry that suppression into a new pass.
        ignored_investigation_stages.discard(self.current_stage)
        self._korean_ignored_investigation_stages = ignored_investigation_stages
        self._korean_ignored_investigation_prompt = self.current_stage in ignored_investigation_stages
        self._korean_door_probe_view = 0
        self._korean_events_complete = False
        self._korean_boundary_detours = 0
        self._korean_boundary_preferred_side = "a"
        self._korean_enemy_seen_during_door_approach = False
        if korean:
            station_text = self.current_stage.rsplit("|", 1)[-1] if self.current_stage else None
            current_station = station_override or (
                station_text if station_text in du.STATION_BY_ID
                else du.legacy_station_id(station_text) if station_text else None
            )
        def find_korean_event_exit_candidate():
            if korean and getattr(self, "_korean_sleeping_door_suppressed", False):
                return False, False
            if korean and skip_exit_candidates:
                log.info("walk 구역에서 이미 실패한 출구는 건너뛰고 남은 사건 표식만 찾습니다.")
                return False, False
            return self.follow_korean_door_candidate()

        def try_korean_event_exit():
            if korean and (skip_exit_candidates
                           or getattr(self, "_korean_sleeping_door_suppressed", False)):
                return False
            return self.process_random_door()

        while event_count < 5:
            if korean:
                self.check_korean_navigation_watchdog()
                if getattr(self, "_korean_enemy_seen_during_door_approach", False):
                    log.info("문 접근 중 적 이름표를 확인했습니다. 사건 탐색을 멈추고 전투 탐색으로 돌아갑니다.")
                    return
                loop_frame = self.korean_frame()
                self._korean_sleeping_door_suppressed = self.korean_sleeping_door_checkpoint_unchanged(loop_frame)
                if loop_frame.is_route_selection():
                    log.info("다음 행선지 선택 화면이 열려 사건 탐색을 반환합니다.")
                    return
            if (korean and last_progress is not None
                    and time.monotonic() - last_progress >= KOREAN_NAVIGATION_TIMEOUT):
                raise KoreanNavigationStalled("12분 동안 같은 사건 구역의 진도를 확인하지 못했습니다.")
            log.info(f"事件处理第 {event_count + 1}/5 轮（超时重试 {timeout_retries}/3）")

            # 检测所有事件
            time.sleep(1 if korean else 4)
            nearby_event = self.nearby_korean_event(interact_key) if korean else None
            events = [] if nearby_event else self.detect_events()
            if korean and not events and not nearby_event:
                door_found, door_completed = find_korean_event_exit_candidate()
                if door_completed:
                    return
                if door_found:
                    # Keep the camera on a door just seen; the next loop rechecks
                    # its label/prompt before considering any other heading.
                    continue
                # Captured probe frames showed 320px was only a small pan. Use a
                # larger turn candidate and retain probe images to verify the view.
                if window and turn_camera:
                    focus_recovered = False
                    current_screenshot = getattr(auto, "screenshot", None)
                    probe_before = (current_screenshot.copy()
                                    if search_cycles == 0 and callable(getattr(current_screenshot, "copy", None))
                                    else None)
                    probe_prefix = None
                    door_focus = False
                    for heading in range(4):
                        if korean:
                            self.check_korean_navigation_watchdog()
                        turned = turn_camera(window._hWnd, 1280)
                        if not turned and not focus_recovered:
                            focus_recovered = True
                            from module.game import get_game_controller
                            turned = (get_game_controller().switch_to_game()
                                      and turn_camera(window._hWnd, 1280))
                        if not turned:
                            log.info("게임 창을 전면으로 되돌리지 못해 사건 카메라 탐색을 중단합니다.")
                            break
                        log.info(f"빠른 전방위 카메라 수색 {heading + 1}/4")
                        time.sleep(0.05)
                        events = self.detect_events()
                        current_screenshot = getattr(auto, "screenshot", None)
                        if search_cycles == 0 and callable(getattr(current_screenshot, "save", None)):
                            try:
                                from datetime import datetime
                                from pathlib import Path

                                probe_dir = Path(paths.error_screenshots_dir())
                                probe_dir.mkdir(parents=True, exist_ok=True)
                                if probe_prefix is None:
                                    probe_prefix = datetime.now().strftime("camera_probe_%Y%m%d_%H%M%S_%f")
                                    if probe_before is not None:
                                        probe_before.save(probe_dir / f"{probe_prefix}_before.png")
                                current_screenshot.save(probe_dir / f"{probe_prefix}_turn{heading + 1}.png")
                            except OSError:
                                log.debug("카메라 회전 검증 스크린샷 저장 실패", exc_info=True)
                        if not events:
                            door_found, door_completed = find_korean_event_exit_candidate()
                            if door_completed:
                                return
                            if door_found:
                                door_focus = True
                                break
                            nearby_event = self.nearby_korean_event(interact_key)
                        if events or nearby_event:
                            break
                    if door_focus:
                        continue
                if not events and not nearby_event:
                    if (time.monotonic() >= getattr(self, "_korean_event_door_retry_at", 0.0)
                            and try_korean_event_exit()):
                        return
                    nearby_event = self.nearby_korean_event(interact_key)
                    if not nearby_event:
                        search_cycles += 1
                        if search_cycles <= 3:
                            tilt_camera = getattr(auto.input_handler, "tilt_camera", None)
                            if window and tilt_camera:
                                # Sample below the original view, then above it.
                                # A horizontal sweep alone can miss the whole street.
                                pitch = {1: 240, 2: -480, 3: 240}[search_cycles]
                                if tilt_camera(window._hWnd, pitch):
                                    self._korean_door_probe_view = search_cycles
                                    log.info(f"다음 수색에서 카메라 높이도 바꿉니다 ({pitch:+d}).")
                                    time.sleep(0.15)
                            sleeping_event = (
                                current_station == "event"
                                and getattr(self, "_korean_sleeping_door_suppressed", False)
                            )
                            retry = max(
                                getattr(self, "_korean_recovery_attempts", {}).get(
                                    self.current_stage, 0,
                                ),
                                self.load_korean_event_retry_attempt(current_station)
                                if sleeping_event else 0,
                            )
                            escape_routes = self.korean_event_escape_routes_for_stage(
                                current_station,
                                sleeping_door=sleeping_event,
                                retry=retry,
                            )
                            route = escape_routes[search_cycles - 1]
                            log.info(f"빠른 카메라 탐색에서 사건 미발견 ({search_cycles}/3). 막힌 벽에서 다른 방향으로 크게 이탈합니다: {route}")
                            target_found = False
                            for key, duration in route:
                                remaining = duration
                                segment_input_frame_id = None
                                input_count = 0
                                while remaining > 0:
                                    if korean:
                                        self.check_korean_navigation_watchdog()
                                        from module.game import get_game_controller
                                        import win32gui

                                        controller = get_game_controller()
                                        target_hwnd = controller.get_window_handle()
                                        focused = self.ensure_korean_input_window(
                                            controller, win32gui.GetForegroundWindow,
                                            background=getattr(auto.input_handler, "is_background", False),
                                        )
                                        if not focused:
                                            self.korean_navigation_diagnostic(
                                                "wall_escape_focus_failed", key=key,
                                                remaining=round(remaining, 2),
                                                foreground=win32gui.GetForegroundWindow(),
                                            )
                                            raise KoreanNavigationStalled(
                                                "벽 이탈 이동을 보내기 전 스타레일 창 포커스를 확인하지 못했습니다.",
                                            )
                                    pulse = min(0.45, remaining)
                                    foreground_before = win32gui.GetForegroundWindow()
                                    finishes_segment = remaining <= pulse
                                    input_frame_id = self.korean_wall_escape_input_diagnostic(
                                        key, pulse, target_hwnd, foreground_before,
                                        save_image=input_count == 0 or finishes_segment,
                                    )
                                    if segment_input_frame_id is None:
                                        segment_input_frame_id = input_frame_id
                                    dispatched = auto.press_key(key, pulse)
                                    self.korean_wall_escape_result_diagnostic(
                                        input_frame_id,
                                        foreground_after=win32gui.GetForegroundWindow(),
                                        dispatched=dispatched,
                                    )
                                    if dispatched is False:
                                        raise RuntimeError("벽에서 빠져나오기 위한 이동 입력을 보내지 못했습니다. 탐사 진도를 보존했습니다.")
                                    remaining = max(0, remaining - pulse)
                                    # Use only the fast detector after each short pulse.
                                    # Full OCR is reserved for a positive door candidate,
                                    # so character movement does not pause for several seconds.
                                    door = self.detect_random_door(threshold=0.30)
                                    self.korean_wall_escape_observation_diagnostic(
                                        segment_input_frame_id, key, target_hwnd,
                                        door_candidate=door,
                                        save_image=bool(door) or remaining <= 0,
                                    )
                                    input_count += 1
                                    if door and not (
                                            korean and (skip_exit_candidates
                                            or getattr(self, "_korean_sleeping_door_suppressed", False)
                                             or getattr(self, "_korean_door_locked", False))):
                                        log.info(f"우회 이동 중 문 후보를 감지했습니다: {door}")
                                        if self.process_random_door(initial_result=door):
                                            return
                                    elif door:
                                        log.debug("현재 목표 진도가 바뀔 때까지 잠금 또는 수면 확인된 출구 후보를 건너뜁니다.")
                                nearby_event = self.nearby_korean_event(interact_key)
                                events = [] if nearby_event else self.detect_events()
                                if nearby_event or events:
                                    log.info("우회 이동 직후 사건 목표를 다시 확인해 경로 이동을 멈춥니다.")
                                    target_found = True
                                    break
                            if target_found:
                                continue
                            continue
                        raise KoreanNavigationStalled("사건 카드와 통과할 수 있는 어디로나 문을 찾지 못했습니다.")
            if not events and not nearby_event:
                log.info("未检测到任何事件，尝试向前移动后重试")
                auto.press_key("w", 1)
                events = self.detect_events()
                if not events:
                    log.info("未检测到任何事件，尝试向前移动后重试")
                    auto.press_key("w", 1)
                    events = self.detect_events()
                    if not events:
                        log.info("未检测到任何事件，事件处理完成")
                        self.process_stage = True
                        return

            event_length = len(events or ())
            if nearby_event:
                log.info("카드 검출 없이 가까운 사건의 상호작용 안내를 확인했습니다.")
            else:
                log.info(f"检测到 {event_length} 个事件")
                top_left, bottom_right = self.find_closest_event(events, screen_center_x)
                event_center_x = (top_left[0] + bottom_right[0]) // 2
            marker_approach = bool(events and getattr(self, "_korean_question_marker_navigation", False))

            # 左右移动，将事件对齐到屏幕中心
            if marker_approach and not nearby_event and abs(event_center_x - screen_center_x) > tolerance:
                if korean and window and turn_camera:
                    delta = self.korean_camera_alignment_delta(event_center_x - screen_center_x)
                    if turn_camera(window._hWnd, delta):
                        time.sleep(0.15)
                        auto.take_screenshot()
                        log.info("방향 화살표를 한 번 정렬했습니다. 재탐지 실패로 목표를 버리지 않고 제한 접근을 계속합니다.")
            elif not nearby_event and abs(event_center_x - screen_center_x) > tolerance:
                key = "a" if event_center_x < screen_center_x else "d"
                log.debug(f"事件在屏幕{'左边' if key == 'a' else '右边'}，正在调整位置")
                if stable_mode:
                    start_time = time.monotonic()
                    while time.monotonic() - start_time < 10:
                        if korean and window and turn_camera:
                            # Recheck the target after each wider correction to avoid tiny pans.
                            delta = self.korean_camera_alignment_delta(event_center_x - screen_center_x)
                            if not turn_camera(window._hWnd, delta):
                                break
                        else:
                            auto.press_key(key, wait_time=0.15)
                        events = self.detect_events()
                        if not events:
                            break
                        closest = self.find_closest_event(events, screen_center_x)
                        if not closest:
                            break
                        top_left, bottom_right = closest
                        event_center_x = (top_left[0] + bottom_right[0]) // 2
                        if abs(event_center_x - screen_center_x) <= tolerance:
                            log.debug("事件已调整到屏幕中间")
                            break
                else:
                    auto.press_key_down(key)
                    try:
                        start_time = time.monotonic()
                        while time.monotonic() - start_time < 10:
                            time.sleep(0.1)
                            events = self.detect_events()
                            if not events:
                                break
                            closest = self.find_closest_event(events, screen_center_x)
                            if not closest:
                                break
                            top_left, bottom_right = closest
                            event_center_x = (top_left[0] + bottom_right[0]) // 2
                            if abs(event_center_x - screen_center_x) <= tolerance:
                                log.debug("事件已调整到屏幕中间")
                                break
                    finally:
                        auto.press_key_up(key)
            elif not nearby_event:
                log.debug("事件已在屏幕中间")

            if korean and not events and not nearby_event:
                timeout_retries += 1
                log.info("정렬 중 사건 카드가 시야에서 사라져 전진을 보류합니다.")
                if timeout_retries >= 3:
                    raise KoreanNavigationStalled("이동 중 사건 카드의 위치를 다시 확인하지 못했습니다.")
                continue

            # 向事件走去，边走边检测交互键和事件位置
            event_interacted = False

            timeout = 60 if stable_mode else 15
            area_growth_ratio = 1.08

            if not stable_mode:
                auto.press_key_down("w")

            area_window_start_time = time.monotonic()
            area_window_start_value = None
            area_window_latest_value = None
            area_window_detections = 0
            has_f_or_adjusted_in_window = False
            marker_turns = 0

            try:
                start_time = time.monotonic()
                while time.monotonic() - start_time < timeout:
                    if korean and not nearby_event:
                        nearby_event = self.nearby_korean_event(
                            interact_key, known_event_target=bool(events or marker_approach))
                    if nearby_event or (not korean and self.interact_prompt(interact_key, compact=True)):
                        has_f_or_adjusted_in_window = True
                        log.debug("检测到交互键提示")
                        if not stable_mode:
                            auto.press_key_up("w")
                        if korean:
                            frame = nearby_event
                            nearby_event = None
                            investigation_prompt_action = frame.world_investigation_prompt() is True
                            frame_stage = frame.stage()
                            # A weak image-only F match can occur while the card is still far away.
                            # Walk in short bounded steps until OCR confirms the prompt or the
                            # card is close enough that the fallback interaction is justified.
                            if (frame.world_event_prompt(interact_key) is None
                                    and frame.world_investigation_prompt() is not True
                                    and not getattr(self, "_korean_weak_target_prompt", False)
                                    and frame_stage
                                    and du.stage_route(frame_stage.station) == "event"
                                    and self._korean_event_low_prompt_steps < 16):
                                self.approach_korean_event_target()
                                self._korean_verified_event_prompt = 0
                                continue
                            self._korean_event_low_prompt_steps = 0
                            opened = self.open_korean_world_event(frame, frame_stage)
                        else:
                            opened = auto.find_element("事件", "text", crop=(1205 / 1920, 589 / 1080, 193 / 1920, 49 / 1080), include=True)
                            if opened:
                                auto.press_key(interact_key)
                        if opened:
                            time.sleep(2)
                            event_start_time = time.monotonic()
                            # for _ in range(100):
                            weak_target_prompt = getattr(self, "_korean_weak_target_prompt", False)
                            self._korean_weak_target_prompt = False
                            event_timeout = (12 if weak_target_prompt else 180) if korean else 30 * 60
                            event_screen_seen = False
                            event_stage_confirmed = False
                            interaction_result_logged = False
                            korean_stage_observations = 0
                            while time.monotonic() - event_start_time < event_timeout:
                                if korean:
                                    frame = self.korean_frame()
                                    event_screen = frame.is_event()
                                    if not event_screen_seen and event_screen:
                                        event_screen_seen = True
                                        log.info("상호작용 뒤 사건 화면 열림 확인")
                                    on_stage = frame.stage()
                                    if not interaction_result_logged:
                                        self.korean_navigation_diagnostic(
                                            "event_interaction_result",
                                            image=getattr(frame, "image", auto.screenshot),
                                            save_image=True, event_screen=event_screen,
                                            stage=on_stage,
                                            close_popup=bool(frame.find("close_popup")),
                                            investigation_prompt=frame.world_investigation_prompt(),
                                            input_frame_id=getattr(self, "_korean_event_trace_interaction", None),
                                        )
                                        interaction_result_logged = True
                                    handled = self.check_click_close(frame) or self.check_title(frame) or self.check_auto_battle()
                                else:
                                    handled = self.check_click_close() or self.check_title() or self.check_auto_battle()
                                    on_stage = not handled and self.stage_visible()
                                if handled and self.stage_finish:
                                    return
                                if not handled and on_stage and not (korean and event_screen):
                                    if korean:
                                        korean_stage_observations += 1
                                        if korean_stage_observations < 3:
                                            log.info(
                                                f"사건 상호작용 뒤 구역 HUD가 보여 화면 전환을 더 기다립니다 "
                                                f"({korean_stage_observations}/3)."
                                            )
                                            time.sleep(2)
                                            continue
                                        event_stage_confirmed = True
                                    break
                                if handled or (korean and frame.is_event()):
                                    korean_stage_observations = 0
                                time.sleep(2)
                            event_interacted = (
                                not korean or (event_screen_seen and event_stage_confirmed)
                            )
                            if not event_interacted:
                                log.info("상호작용 입력 뒤 사건 화면을 확인하지 못했습니다.")
                                if getattr(self, "_korean_question_marker_active", False):
                                    self._korean_ignored_question_marker = True
                                    self._korean_ignored_question_marker_stage = self.current_stage
                                    log.info("상호작용되지 않은 물음표 장식은 이 구역에서 제외하고 다른 사건을 찾습니다.")
                                elif (investigation_prompt_action
                                      and self.korean_investigation_prompt_exhausted(
                                          getattr(self, "_korean_world_event", (0, 0))[0]
                                      )):
                                    self._korean_ignored_investigation_prompt = True
                                    self._korean_ignored_investigation_stages.add(self.current_stage)
                                    log.info("조사 안내에서 2회 상호작용 뒤에도 사건 화면이 열리지 않아 같은 안내를 제외하고 다른 표식을 찾습니다.")
                                elif investigation_prompt_action:
                                    log.info("조사 안내 상호작용 뒤 화면 전이가 없어 제한된 재시도를 이어갑니다.")
                                elif weak_target_prompt and events:
                                    self.approach_korean_event_target()
                                    self._korean_world_event = (0, 0)
                            break
                        else:
                            if not stable_mode:
                                auto.press_key_down("w")
                            time.sleep(0.5)

                    # 细微调整方向
                    events = self.detect_events()
                    if korean and events and getattr(self, "_korean_question_marker_navigation", False):
                        marker_approach = True
                        if self._korean_event_low_prompt_steps >= 16:
                            self._korean_ignored_question_marker = True
                            self._korean_ignored_question_marker_stage = self.current_stage
                            log.info("물음표 표식에서 제한 접근 후에도 안내가 없어 이 표식을 건너뛰고 다른 방향을 탐색합니다.")
                            break
                        left, right = self.find_closest_event(events, screen_center_x)
                        offset = (left[0] + right[0]) // 2 - screen_center_x
                        if abs(offset) > fine_tolerance and window and turn_camera:
                            if marker_turns >= 10:
                                log.info("사건 표식 중심을 잡지 못해 다른 위치에서 다시 확인합니다.")
                                break
                            marker_turns += 1
                            delta = self.korean_camera_alignment_delta(offset)
                            if not turn_camera(window._hWnd, delta):
                                break
                            time.sleep(0.15)
                            continue
                        marker_turns = 0
                        self.approach_korean_event_target(visual_marker=True)
                        has_f_or_adjusted_in_window = True
                        continue
                    if events:
                        closest = self.find_closest_event(events, screen_center_x)
                        if closest:
                            top_left, bottom_right = closest
                            current_area = self.calculate_area(top_left, bottom_right)
                            area_window_latest_value = current_area
                            area_window_detections += 1
                            if area_window_start_value is None:
                                area_window_start_value = current_area

                            event_center_x = (top_left[0] + bottom_right[0]) // 2
                            offset = event_center_x - screen_center_x
                            if abs(offset) > fine_tolerance:
                                adjust_key = "a" if offset < 0 else "d"
                                # has_f_or_adjusted_in_window = True
                                if stable_mode:
                                    auto.press_key_down("w")
                                try:
                                    auto.press_key(adjust_key, wait_time=0.15)
                                finally:
                                    if stable_mode:
                                        auto.press_key_up("w")
                            elif stable_mode and korean:
                                if auto.press_key("w", 0.65) is False:
                                    raise RuntimeError("사건 카드 접근 이동을 보내지 못했습니다.")
                            elif stable_mode:
                                auto.press_key("w")
                    else:
                        if korean:
                            nearby_event = self.nearby_korean_event(
                                interact_key, known_event_target=bool(marker_approach or events))
                            if nearby_event:
                                continue
                            if marker_approach and self._korean_event_low_prompt_steps < 16:
                                if du.korean_boundary_ahead(auto.screenshot):
                                    log.info("사건 표식이 사라지고 구역 경계만 보여 시야를 다시 탐색합니다.")
                                    break
                                log.info("방향 화살표 재탐지가 끊겼지만 목표를 유지해 차단선 확인 후 짧게 접근합니다.")
                                self.approach_korean_event_target(visual_marker=True)
                                has_f_or_adjusted_in_window = True
                                continue
                            log.info("전진 중 사건 카드 검출이 끊겨 위치를 다시 확인합니다.")
                            break
                        if timeout_retries > 1 and self.detect_random_door:
                            has_f_or_adjusted_in_window = True
                            # 可能将随意门识别成事件了，尝试一次直接找门
                            if try_korean_event_exit():
                                log.info("中断事件处理，已检测到随意门并成功进入")
                                return

                    enough_observations = not korean or area_window_detections >= 3
                    if enough_observations and time.monotonic() - area_window_start_time >= 2:
                        area_growth_ok = (
                            area_window_start_value is not None
                            and area_window_latest_value is not None
                            and area_window_latest_value >= area_window_start_value * area_growth_ratio
                        )
                        log.debug(
                            f"事件区域面积增长检测 - 起始值: {area_window_start_value}, 最新值: {area_window_latest_value}, 增长率: {area_window_latest_value / area_window_start_value if area_window_start_value else 'N/A'}, 是否满足增长条件: {area_growth_ok}")

                        if (not has_f_or_adjusted_in_window) and (not area_growth_ok):
                            log.info("可能遇到可破坏物遮挡，尝试攻击")
                            auto.press_key_up("w")
                            auto.press_mouse()
                            time.sleep(2)
                            has_interaction = False
                            for _ in range(100):
                                if self.check_click_close() or self.check_title():
                                    has_interaction = True
                                    time.sleep(2)
                                else:
                                    break
                            if self.stage_finish:
                                return
                            if has_interaction:
                                start_time = time.monotonic()
                            else:
                                start_time += 2

                            if not stable_mode:
                                auto.press_key_down("w")

                        area_window_start_time = time.monotonic()
                        area_window_start_value = area_window_latest_value
                        area_window_detections = 0
                        has_f_or_adjusted_in_window = False

            finally:
                if not stable_mode:
                    auto.press_key_up("w")

            if event_interacted:
                # 事件交互后视角会变化，且不容易判断是否还有其他事件
                # 重进关卡是最简单粗暴的解决办法，能大大提高稳定性
                log.info("事件交互成功")
                if korean:
                    self._korean_world_event = (0, 0.0)

                # 如果只有一个事件且检测到了随意门，尝试一下直接去找门
                if event_length <= 1:
                    time.sleep(2)  # 事件卡消失要一定时间
                    timeout = 40 if stable_mode else 10
                    if self.detect_random_door and self.process_random_door(timeout=timeout):
                        log.info("中断事件处理，已检测到随意门并成功进入")
                        return

                if self.stage_finish or self.process_re_enter():
                    return
                event_count += 1
                if korean and event_count >= 5:
                    self._korean_events_complete = True
                    self._korean_door_locked = False
                    log.info("5번째 사건 처리를 마쳐 출구 추적을 허용합니다.")
                timeout_retries = 0
            else:
                timeout_retries += 1
                if timeout_retries >= 3:
                    if korean:
                        raise KoreanNavigationStalled("사건 상호작용을 세 번 시도했지만 다음 화면을 확인하지 못했습니다.")
                    log.info("事件连续超时3次，尝试离开关卡")
                    self.process_leave()
                    return
                if korean:
                    log.info(f"사건 상호작용 미확인 ({timeout_retries}/3). 현재 구역에서 다시 탐색합니다.")
                    if self.has_stage_changed():
                        return
                    if marker_approach:
                        side = "d" if timeout_retries == 1 else "a"
                        log.info(f"이전 접근 위치에서 벗어나 새 위치에서 사건을 수색합니다 ({side}).")
                        if auto.press_key("s", 0.55) is False or auto.press_key(side, 1.0) is False:
                            raise RuntimeError("사건 수색 위치를 바꾸지 못했습니다.")
                        self._korean_event_approach_area = None
                        self._korean_event_approach_stalls = 0
                        if timeout_retries == 2 and not color_candidate_rejected:
                            color_candidate_rejected = True
                            self._korean_ignored_question_marker = True
                            self._korean_ignored_question_marker_stage = self.current_stage
                            timeout_retries = 0
                            log.info("색상만으로 잡은 표식에서 사건이 열리지 않아 카드와 ??? 글자를 수색합니다.")
                    continue
                log.info(f"事件超时（第 {timeout_retries}/3 次），重新进入关卡重试")

                if self.interact_prompt(interact_key) and self.loot_prompt():
                    log.info(f"检测到{auto.matched_text}，尝试点击")
                    auto.press_key(interact_key)
                    time.sleep(2)
                    for _ in range(100):
                        if self.check_click_close() or self.check_title():
                            time.sleep(2)
                        else:
                            break

                time.sleep(1)
                auto.press_mouse()
                time.sleep(2)
                for _ in range(100):
                    if self.check_click_close() or self.check_title():
                        time.sleep(2)
                    else:
                        break

                if self.stage_finish or self.process_re_enter():
                    return

        log.info("事件处理超过5轮，尝试离开关卡")
        if korean:
            raise KoreanNavigationStalled("사건 처리 뒤 통과할 수 있는 출구를 찾지 못했습니다.")
        self.process_leave()

    def resume_korean_battle_pause(self):
        # OCR commonly drops the visible space in this button label.
        if not auto.find_element("전투계속하기", "text", max_retries=1, include=True):
            return False
        if not auto.click_element("전투계속하기", "text", max_retries=2, include=True):
            raise RuntimeError("전투 일시정지 화면에서 전투 계속하기를 누르지 못했습니다.")
        log.info("전투 일시정지 화면을 감지해 전투를 재개합니다.")
        return True

    def recover_korean_navigation(self, recovered_stages, reason, *, resume_exit=False, stage=None):
        if du_observer.verify_room_once():
            raise RuntimeError(f"Checkpoint verification stopped at the first navigation failure: {reason}")
        # Do not leave a live fight just because navigation recovery was
        # requested. Combat time is excluded from the 15-minute stall timer.
        combat, _ = du.korean_battle_controls(auto.screenshot)
        if combat:
            log.info("전투 중에는 구역 정체 복구를 보류하고 전투를 계속합니다.")
            return
        if not self.current_stage and stage:
            station = du.STATION_BY_ID.get(stage.station, stage.station)
            self.current_stage = f"{stage.current}/{stage.total}|第{stage.plane}位面|{station}"
        stage = self.current_stage
        stage_started_at = getattr(self, "_korean_navigation_stage_started_at", None)
        elapsed = time.monotonic() - stage_started_at if stage_started_at is not None else None
        confirmed_blockage = isinstance(reason, KoreanBoundaryBlocked) and stage not in recovered_stages
        exhausted_search = isinstance(reason, KoreanSearchExhausted)
        if not (confirmed_blockage or exhausted_search) and elapsed is not None and elapsed < KOREAN_NAVIGATION_TIMEOUT:
            remaining = int(KOREAN_NAVIGATION_TIMEOUT - elapsed)
            log.info(
                f"구역 체류 {int(elapsed)}초/{KOREAN_NAVIGATION_TIMEOUT}초: "
                f"12분 전에는 저장 후 재진입하지 않고 출구 탐색을 계속합니다. (남은 {remaining}초)"
            )
            self._korean_boundary_detours = 0
            preferred = getattr(self, "_korean_boundary_preferred_side", "a")
            self._korean_boundary_preferred_side = "a" if preferred == "d" else "d"
            return
        frame = self.korean_frame()
        wish_title = frame.find("title", "wish")
        if isinstance(wish_title, tuple) and wish_title[:1] == ("wish",):
            log.info("구역 복구 전에 대기 중인 기적 선택을 완료합니다.")
            self.process_wish()
            after = self.korean_frame()
            still_wish = after.find("title", "wish")
            if isinstance(still_wish, tuple) and still_wish[:1] == ("wish",):
                raise RuntimeError("기적 선택 팝업을 닫지 못해 현재 탐사 상태를 보존하고 중지합니다.")
            self._korean_navigation_stage_started_at = time.monotonic()
            if self.current_stage:
                self.save_korean_stage_timer(self.current_stage)
            log.info("기적 선택을 완료해 같은 구역 진행을 갱신했습니다. 출구 탐색을 이어갑니다.")
            return
        if frame.is_event() is True:
            log.info("복구 전에 열린 사건 화면을 기존 사건 처리기로 진행합니다.")
            self.check_title(frame)
            after = self.korean_frame()
            if after.is_event() is True:
                self._korean_navigation_stage_started_at = time.monotonic()
                if self.current_stage:
                    self.save_korean_stage_timer(self.current_stage)
                log.info("사건 화면이 계속 열려 있어 같은 구역 상태를 보존하고 사건 처리를 이어갑니다.")
                return
            self._korean_navigation_stage_started_at = time.monotonic()
            if self.current_stage:
                self.save_korean_stage_timer(self.current_stage)
            log.info("사건 화면 진행을 확인해 같은 구역 출구 탐색으로 돌아갑니다.")
            return
        station_card_title = frame.find("title", "station_card")
        if isinstance(station_card_title, tuple) and station_card_title[:1] == ("station_card",):
            log.info("구역 카드 선택 화면이 복구 중 열려 있어 먼저 선택을 완료합니다.")
            self.check_title(frame)
            after = self.korean_frame()
            still_station_card = after.find("title", "station_card")
            if isinstance(still_station_card, tuple) and still_station_card[:1] == ("station_card",):
                raise RuntimeError("구역 카드 선택을 완료하지 못해 현재 탐사 상태를 보존하고 중지합니다.")
            self._korean_navigation_stage_started_at = time.monotonic()
            if self.current_stage:
                self.save_korean_stage_timer(self.current_stage)
            log.info("구역 카드 선택을 완료해 같은 구역 진행을 갱신했습니다. 출구 탐색을 이어갑니다.")
            return
        attempts_by_stage = getattr(self, "_korean_recovery_attempts", None)
        if attempts_by_stage is None:
            attempts_by_stage = self._korean_recovery_attempts = {}
        attempts = attempts_by_stage.get(stage, 0)
        if stage:
            try:
                progress, _plane, station = stage.split("|", 2)
                expected_progress = tuple(map(int, progress.split("/", 1)))
                attempts = max(
                    attempts,
                    self.load_korean_retry_attempt(expected_progress, station),
                )
            except (ValueError, TypeError):
                pass
        if not stage:
            raise RuntimeError(f"{reason} 현재 탐사 진도를 보존하고 중지합니다.")
        if attempts >= KOREAN_STAGE_MAX_RECOVERIES:
            progress = stage.split("|", 1)[0]
            raise RuntimeError(
                f"{progress} 구역에서 저장 재진입을 {attempts}회 시도해 한도에 도달했습니다. "
                "현재 탐사 진도를 보존하고 중지합니다."
            )
        if confirmed_blockage:
            log.info("레이저 양쪽이 막힌 것을 확인해 저장 후 재진입을 시도합니다.")
        log.info(
            f"{reason} 저장된 탐사에서 나갔다가 다시 들어갑니다 "
            f"({stage}, {attempts + 1}번째)."
        )
        self._korean_navigation_leave_pending = True
        try:
            reloaded = self.reload_korean_stage()
        finally:
            self._korean_navigation_leave_pending = False
        if reloaded == "workbench_closed":
            self._korean_navigation_recovered_at = time.monotonic()
            self._korean_navigation_stage_started_at = self._korean_navigation_recovered_at
            attempts_by_stage[stage] = attempts
            recovered_stages.discard(stage)
            if stage:
                try:
                    progress, plane, station = stage.split("|", 2)
                    current, total = progress.split("/", 1)
                    self.save_korean_stage_timer(f"{current}/{total}|{plane}|{station}")
                except ValueError:
                    pass
            self.current_stage = ""
            self.process_stage = resume_exit
            self.stage_finish = False
            self._korean_door_attempts = (None, 0)
            self._korean_world_event = (0, 0.0)
            self._korean_verified_event_prompt = 0
            self._korean_boundary_detours = 0
            du_observer.navigation_recovered(stage)
            log.info("작업대 화면만 닫힌 것을 확인해 현재 4/13 구역을 유지하고 출구 탐색을 계속합니다.")
            return
        if reloaded == "battle_resumed":
            self._korean_navigation_recovered_at = time.monotonic()
            log.info("전투 일시정지 화면을 감지해 전투를 재개합니다. 저장 재진입은 하지 않습니다.")
            return
        if not reloaded:
            raise RuntimeError("ESC 메뉴에서 저장 후 나가기 항목을 확인하지 못했습니다.")
        # A recovery is counted only after reload_korean_stage has verified the
        # saved run and the expected room. Failed menu navigation, a resumed
        # battle, or closing an unrelated workbench does not spend a re-entry.
        attempts_by_stage[stage] = attempts + 1
        recovered_stages.add(stage)
        ignored_investigation_stages = getattr(
            self, "_korean_ignored_investigation_stages", None,
        )
        if ignored_investigation_stages is not None:
            ignored_investigation_stages.discard(stage)
        self._korean_ignored_investigation_prompt = False
        self._korean_navigation_recovered_at = time.monotonic()
        self._korean_navigation_stage_started_at = self._korean_navigation_recovered_at
        du_observer.navigation_recovered(stage)
        if stage:
            try:
                progress, plane, station = stage.split("|", 2)
                current, total = progress.split("/", 1)
                self.save_korean_stage_timer(f"{current}/{total}|{plane}|{station}")
                self.save_korean_retry_attempt(stage, attempts + 1)
            except ValueError:
                pass
        self.current_stage = ""
        self.process_stage = resume_exit
        self.stage_finish = False
        self._korean_door_attempts = (None, 0)
        self._korean_door_locked = False
        self._korean_door_probed_stage = None
        # A verified save reload creates a new scene even when the HUD still
        # reports the same room. Recheck sleeping doors in that scene instead
        # of suppressing every candidate using the previous view's checkpoint.
        self._korean_sleeping_door_checkpoint = None
        self._korean_sleeping_door_missing_frames = 0
        self._korean_sleeping_door_suppressed = False
        self._korean_event_door_retry_at = 0.0
        self._korean_post_battle_door_rejected_progress = None
        self._korean_post_battle_objective_retry_at = 0.0
        self._korean_world_event = (0, 0.0)
        self._korean_verified_event_prompt = 0
        self._korean_boundary_detours = 0
        preferred = getattr(self, "_korean_boundary_preferred_side", "a")
        self._korean_boundary_preferred_side = "a" if preferred == "d" else "d"
        self._korean_forge_next_exit_scan = 0

    def reload_korean_stage(self):
        heading_area = du.n150_area(712, 16, 235, 27)
        exit_area = du.n150_area(700, 651, 192, 41)
        finish_area = du.n150_area(700, 696, 192, 41)
        exits = None
        confirmation_open = False
        for attempt in range(3):
            frame = self.korean_frame()
            deferred_choice = frame.deferred_purchase_event_choice()
            if (isinstance(deferred_choice, (tuple, list))
                    and len(deferred_choice) == 2):
                if not auto.click_element_with_pos(deferred_choice):
                    return False
                log.info("구매 비용이 없는 사건의 구매 연기 선택지를 눌러 복구를 이어갑니다.")
                time.sleep(0.5)
                frame = self.korean_frame()
                if frame.deferred_purchase_event_choice():
                    log.info("사건 선택 화면이 그대로 남아 있어 자원 사용 없이 복구를 중단합니다.")
                    return False
            leave_buttons = frame.leave_confirmation_buttons()
            if isinstance(leave_buttons, dict) and leave_buttons:
                if not self.check_title(frame):
                    return False
                confirmation_open = True
                break
            # ESC must reach StarRail; after a failed automation run the helper
            # window can still own focus while the game remains visible.
            from module.game import get_game_controller
            if not get_game_controller().switch_to_game(force=True):
                log.info(f"게임 창 포커스를 다시 가져오지 못했습니다 ({attempt + 1}/3).")
                continue
            # Background input can report the game as usable without raising it.
            # Recovery needs the actual menu visible before OCR can verify it.
            if auto.press_key("esc", wait_time=0.55) is False:
                continue
            time.sleep(1.5)
            frame = self.korean_frame(areas=(heading_area, exit_area, finish_area))
            leave_buttons = frame.leave_confirmation_buttons()
            if isinstance(leave_buttons, dict) and leave_buttons:
                if not self.check_title(frame):
                    return False
                confirmation_open = True
                break
            headings = {du.compact(text) for _, (text, score) in frame.in_area(heading_area)
                        if score >= du.MIN_CONFIDENCE}
            finish = {du.compact(text) for _, (text, score) in frame.in_area(finish_area)
                      if score >= du.MIN_CONFIDENCE}
            exits = [box for box, (text, score) in frame.in_area(exit_area)
                     if du.compact(text) in {"나가기", "저장후나가기"} and score >= du.MIN_CONFIDENCE]
            if (len(exits) == 1 and "종료및결산" in finish
                    and any("차분화우주" in title and "연산" in title for title in headings)):
                break
            if auto.find_element("전투계속하기", "text", max_retries=1, include=True):
                if not auto.click_element("전투계속하기", "text", max_retries=2, include=True):
                    return False
                return "battle_resumed"
            exits = None
            log.info(f"저장 후 나가기 메뉴를 다시 확인합니다 ({attempt + 1}/3).")
        if not confirmation_open and not exits:
            return False
        if not confirmation_open and not auto.click_element_with_pos(auto.calculate_text_position(exits[0], relative=False)):
            return False
        # Depending on where the lobby returns after leaving a run, the game
        # can show its DU lobby or mode page directly. Waiting only for the
        # overworld entrance misses those valid screens and used to terminate
        # recovery even though the save was still present.
        frame = None
        deadline = time.monotonic() + 90
        expected_stage, _started_at = self.load_korean_saved_stage() if confirmation_open else (None, None)
        while time.monotonic() < deadline:
            candidate = self.korean_frame()
            if (confirmation_open and expected_stage
                    and not (candidate.find("mode_page") or candidate.find("lobby_start")
                            or candidate.find("world_entry"))):
                observed_stage = candidate.stage(expected_progress=expected_stage.progress)
                if observed_stage and observed_stage.progress == expected_stage.progress:
                    log.info("퇴장 확인 뒤 로비 이동 없이 저장된 현재 구역 HUD가 돌아왔습니다.")
                    return "workbench_closed"
            if candidate.leave_confirmation_buttons():
                self.check_title(candidate)
                time.sleep(0.5)
                continue
            if candidate.find("mode_page") or candidate.find("lobby_start"):
                frame = candidate
                break
            if candidate.find("world_entry", "open"):
                frame = candidate
                break
            time.sleep(0.5)
        if not frame:
            raise RuntimeError("탐사에서 나온 뒤 차분화 우주 로비·모드 화면·입구를 확인하지 못했습니다.")
        restored = self.continue_korean_saved_run(frame)
        expected, expected_plane, station = self.current_stage.split("|", 2)
        expected_station = station if station in du.STATION_BY_ID else du.legacy_station_id(station)
        if (restored.station != expected_station
                or (expected_plane.isdigit() and restored.plane != int(expected_plane))
                or f"{restored.current}/{restored.total}" != expected):
            raise RuntimeError("다시 입장한 화면에서 같은 탐사 구역을 확인하지 못했습니다.")
        return True

    @staticmethod
    def korean_boss_marker_turn(marker_offset):
        # Live screenshots showed a 95px camera turn moving the marker about
        # half a screen; halve the previous scale to avoid crossing its center.
        return round(marker_offset * 190)

    @staticmethod
    def korean_boss_marker_stagnation(previous_abs_offset, marker_offset, stagnant_turns):
        """Count marker turns that fail to bring the marker closer to center."""
        if previous_abs_offset is None:
            return 0
        # Camera corrections shrink with the marker offset. A fixed screen-width
        # tolerance incorrectly calls the final, still-converging turns stagnant.
        return stagnant_turns + 1 if abs(marker_offset) >= previous_abs_offset * 0.90 else 0

    @staticmethod
    def korean_boss_marker_is_actionable(marker, boundary):
        """A red marker on a laser boundary is a warning, not a boss target."""
        return marker is not None and not boundary

    def korean_resurrection_attempt_state(self, objective_progress, *, stage_key=None):
        # These attempts are scoped to the room; the equation counter is not
        # a boss objective and must not reset their retry budget.
        key = stage_key if stage_key is not None else self.current_stage
        if getattr(self, "_korean_resurrection_attempt_key", None) != key:
            self._korean_resurrection_attempt_key = key
            self._korean_resurrection_attempts = {"interactions": 0, "approaches": 0}
        return self._korean_resurrection_attempts

    @staticmethod
    def korean_resurrection_device_search_allowed(attempts):
        return attempts.get("approaches", 0) < 8

    def next_korean_boss_detour_side(self, stage_progress):
        """Alternate the first boss sidestep after a saved-room search fails."""
        previous_progress, previous_side = getattr(self, "_korean_boss_detour_side", (None, None))
        side = (
            ("a" if previous_side == "d" else "d")
            if previous_progress == tuple(stage_progress) and previous_side in {"a", "d"}
            else "d"
        )
        self._korean_boss_detour_side = tuple(stage_progress), side
        return side

    def process_korean_battle_approach(
            self, window, turn_camera, *, station="boss", expected_station=None,
            expected_progress=None):
        # A fresh combat-navigation pass gets one bounded chance to approach a
        # visible exit, even when an earlier pass probed the same stage.
        self._korean_door_probed_stage = None
        target_name = {"boss": "보스", "elite": "정예 적", "battle": "적"}[station]
        camera_steps = 0
        boss_untracked_attack_probes = 0
        scans_since_move = 0
        recovery_moves = 0
        blocked_forward_probes = 0
        boundary_escape_cycles = 0
        wall_escape_attempts = 0
        elite_pitch_adjusted = False
        elite_position_changed = False
        approach_steps = 0
        blocked_steps = 0
        detours = 0
        before_approach = None
        missed_after_attack = False
        attacked = False
        logged_truncated_boss_stage = False
        logged_boss_hud_jitter = False
        boss_marker_detour_side = None
        # The caller only enters this routine after the run loop has already
        # confirmed the saved stage. Keep that evidence when this smaller OCR
        # crop intermittently misses the HUD; otherwise the approach loop can
        # burn all 72 passes without moving or scanning for enemies.
        stage_verified = bool(expected_progress and expected_station == station)
        saw_enemy = False
        logged_stage_hud_dropout = False
        aim_offsets = iter((320, -640, 320))
        focus_recovered = False
        marker_turns = 0
        marker_stagnant_turns = 0
        last_marker_abs_offset = None
        ignore_stagnant_boss_marker = False
        next_battle_exit_probe_at = 0.0
        battle_exit_sweep_checked = False
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")
        objective_progress = None
        progress = self.current_stage.split("|", 1)[0]
        expected_progress = expected_progress or (tuple(map(int, progress.split("/"))) if progress else None)
        expected_station = expected_station or station
        boss_detour_side = (
            self.next_korean_boss_detour_side(expected_progress)
            if station == "boss" and expected_progress else None
        )
        elite_retry = self.load_korean_retry_attempt(expected_progress, station) if station == "elite" and expected_progress else 0

        def turn(delta=0):
            nonlocal focus_recovered
            frame_id = self.korean_navigation_diagnostic(
                "camera_input_start", image=auto.screenshot, delta=delta, save_image=True,
            )
            if turn_camera(window._hWnd, delta):
                self.korean_navigation_diagnostic("camera_input_end", frame_id=frame_id, delta=delta,
                                                  accepted=True)
                self._korean_diag_capture_next_frame = True
                return True
            if focus_recovered:
                self.korean_navigation_diagnostic("camera_input_end", frame_id=frame_id, delta=delta,
                                                  accepted=False)
                self._korean_diag_capture_next_frame = True
                return False
            from module.game import get_game_controller

            focus_recovered = True
            log.info(f"게임 창을 전면으로 되돌린 뒤 {target_name} 탐색을 이어갑니다.")
            recovered = get_game_controller().switch_to_game() and turn_camera(window._hWnd, delta)
            self.korean_navigation_diagnostic("camera_input_end", frame_id=frame_id, delta=delta,
                                              accepted=bool(recovered), focus_recovered=True)
            self._korean_diag_capture_next_frame = True
            return recovered

        active_frame_id = None

        def press_key(key, duration=None):
            frame_id = self.korean_navigation_diagnostic(
                "movement_input_start", image=auto.screenshot, key=key, duration=duration,
                save_image=True,
            )
            result = auto.press_key(key, duration) if duration is not None else auto.press_key(key)
            self.korean_navigation_diagnostic(
                "movement_input_end", frame_id=frame_id, key=key,
                duration=duration, accepted=result is not False,
            )
            self._korean_diag_capture_next_frame = True
            return result

        def press_mouse():
            frame_id = self.korean_navigation_diagnostic(
                "attack_input_start", image=auto.screenshot, save_image=True,
            )
            result = auto.press_mouse()
            self.korean_navigation_diagnostic(
                "attack_input_end", frame_id=frame_id, accepted=result is not False,
            )
            self._korean_diag_capture_next_frame = True
            return result

        # Event/objective fallback must run well before the 15-minute room
        # watchdog. On the CPU OCR fallback a full 18-view sweep can outlast
        # the watchdog, causing every saved retry to restart the same partial
        # boss scan before it ever reaches objective handling.
        scan_delta = 320 if station == "elite" else 640
        camera_scan_limit = 16 if station == "elite" else 8
        for _ in range(72):
            self.check_korean_navigation_watchdog()
            auto.take_screenshot()
            combat, auto_state = du.korean_battle_controls(auto.screenshot)
            if combat:
                if getattr(self, "_korean_battle_exit_rejected_progress", None) == expected_progress:
                    self._korean_battle_exit_rejected_progress = None
                    self._korean_battle_exit_rejected_until = 0.0
                self.process_stage = True
                self.observe_korean_combat(auto_state)
                log.info(f"{target_name} 전투 진입 확인")
                return
            battle_areas = (
                du.n150_area(0, 0, 490, 124),
                du.n150_area(27, 4, 138, 24),
                du.KOREAN_WORLD_ENEMY_AREA,
            )
            if station == "boss":
                battle_areas += (
                    du.KOREAN_WORLD_EVENT_PROGRESS,
                    du.KOREAN_WORLD_INTERACTABLE_AREA,
                )
            frame = self.korean_frame(capture=False, areas=battle_areas)
            if frame.is_route_selection() is True:
                self.check_title(frame)
                return
            if isinstance(frame.find("mask_level_popup", "level_up"), tuple):
                return
            self.check_korean_navigation_watchdog()
            stage = None
            if station == "boss" and expected_progress:
                truncated_progress = (
                    expected_progress if stage_verified else frame.truncated_boss_progress()
                )
                if truncated_progress == expected_progress:
                    # On resumed runs the tiny stage HUD intermittently loses
                    # the station suffix. The distinct boss header plus the
                    # caller's verified saved progress is enough to keep the
                    # bounded navigation loop moving instead of OCR-spinning.
                    stage_matches_expected = True
                    if not stage_verified and not logged_truncated_boss_stage:
                        log.info(
                            f"보스 HUD 이름이 잘린 프레임을 저장 진행도 "
                            f"{expected_progress[0]}/{expected_progress[1]}로 복구했습니다."
                        )
                        logged_truncated_boss_stage = True
                else:
                    saved_boss_stage = self.restore_saved_boss_stage(frame, log_recovery=False)
                    if (saved_boss_stage and saved_boss_stage.progress == expected_progress
                            and saved_boss_stage.station == expected_station):
                        stage_matches_expected = True
                        if not logged_truncated_boss_stage:
                            log.info(
                                f"부분 보스 HUD를 저장 진행도 "
                                f"{expected_progress[0]}/{expected_progress[1]}로 복구했습니다."
                            )
                            logged_truncated_boss_stage = True
                    else:
                        stage = frame.stage(expected_progress=expected_progress)
                        stage_matches_expected = bool(stage and stage.station == expected_station)
            else:
                # This loop already starts from a verified saved stage and
                # checks the small HUD crop on every pass. Enlarging the full
                # header after each transient miss adds a 400x2000 OCR call
                # that can take tens of seconds on the CPU fallback.
                stage = frame.stage(
                    expected_progress=expected_progress, retry_enlarged=False,
                )
                stage_matches_expected = bool(stage and stage.station == expected_station)
                if stage_matches_expected:
                    stage_verified = True
                elif stage is None and stage_verified:
                    # OCR can briefly lose the small 6/13 HUD while the saved
                    # battle room remains active. Keep navigating after the
                    # stage was verified instead of spinning without input.
                    stage_matches_expected = True
                    if not logged_stage_hud_dropout:
                        log.info("저장 진행도를 확인한 뒤 HUD OCR이 잠시 끊겼습니다. 현재 전투 구역 탐색을 이어갑니다.")
                        logged_stage_hud_dropout = True
            if (not stage_matches_expected and station == "boss" and stage is None
                    and expected_progress):
                # Once this invocation has verified its saved boss stage, keep
                # moving through transient OCR misses instead of parsing each
                # frame again without sending movement input.
                stage_matches_expected = True
                if not logged_boss_hud_jitter:
                    log.info("저장된 보스 진행도는 이미 확인됐습니다. HUD OCR이 빠진 프레임에서도 같은 구역 탐색을 이어갑니다.")
                    logged_boss_hud_jitter = True
            if not stage_matches_expected:
                self.korean_frame(capture=False, areas=(du.PROBES["disconnect"].area,))
                time.sleep(0.25)
                continue
            if stage and stage.station != expected_station:
                return
            enemy = frame.world_enemy()
            if enemy and getattr(self, "_korean_battle_exit_rejected_progress", None) == expected_progress:
                self._korean_battle_exit_rejected_progress = None
                self._korean_battle_exit_rejected_until = 0.0
            if not stage and attacked:
                reward = self.korean_frame(capture=False)
                if reward.find("title", "blessing"):
                    self.process_stage = True
                    self._korean_post_battle_progress = expected_progress
                    log.info("전투 뒤 축복 선택을 확인해 이동을 멈추고 보상 처리로 전환합니다.")
                    return
                if (not enemy or not expected_progress
                        or frame.stage_header_shows_progress(expected_progress) is not True):
                    time.sleep(0.25)
                    continue

            objective_progress = None
            active_frame_id = self.korean_navigation_diagnostic(
                "battle_perception", image=frame.image,
                stage_detected=(stage.current, stage.total, stage.station) if stage else None,
                expected_progress=expected_progress,
                objective=objective_progress,
                enemy=enemy,
                save_image=bool(enemy) or getattr(self, "_korean_diag_capture_next_frame", False),
            )
            self._korean_diag_capture_next_frame = False
            if station == "battle" and stage and not enemy and time.monotonic() >= next_battle_exit_probe_at:
                exit_result = self.try_korean_battle_exit(frame, stage, timeout=25)
                if exit_result:
                    return
                if exit_result is False:
                    # An attempted door approach may have moved the camera.
                    next_battle_exit_probe_at = time.monotonic() + 20
                    continue
            if station == "boss":
                self.korean_resurrection_attempt_state(
                    objective_progress,
                    stage_key=(expected_progress, expected_station),
                )
            target = frame.world_interactable_target() if not enemy else None
            if station == "boss" and target == "부활장치":
                attempts = getattr(self, "_korean_resurrection_attempts", {"interactions": 0, "approaches": 0})
                resurrection_interactions = attempts["interactions"]
                resurrection_approaches = attempts["approaches"]
                if not self.korean_resurrection_device_search_allowed(attempts):
                    log.info("이 구역/목표에서 부활 장치 접근 한도를 이미 사용해 적/목표 탐색으로 넘어갑니다.")
                    target = None
                if target is not None:
                    target_position = frame.world_interactable_target_position()
                    if target_position:
                        _target_name, target_x = target_position
                        screen_center = frame.resolution[0] / 2
                        offset = target_x - screen_center
                        boundary = du.korean_boundary_ahead(frame.image, target_x=target_x)
                        if boundary:
                            side = "a" if target_x < screen_center else "d"
                            log.info(f"부활 장치가 화면 {side}쪽에 있어 목표 방향 레이저 우회를 먼저 합니다.")
                            cleared = self.route_around_korean_boundary_both_sides(preferred_side=side)
                            if not cleared:
                                attempts["approaches"] = 8
                                resurrection_approaches = 8
                                target = None
                                log.info("부활 장치의 양쪽 접근로가 막혀 있음을 확인했습니다. 같은 장치 재탐색을 멈추고 적/목표 탐색으로 넘깁니다.")
                            else:
                                attempts["approaches"] += 1
                                continue
                        if target is not None and abs(offset) > frame.resolution[0] * 0.10:
                            if not turn(round(offset / frame.resolution[0] * 380)):
                                break
                            log.info(f"부활 장치 이름표 방향으로 카메라를 맞춥니다 ({offset:+.0f}px).")
                            attempts["approaches"] += 1
                            time.sleep(0.25)
                            continue
                        if (target is not None and resurrection_interactions < 2
                                and self.interact_prompt(interact_key, compact=True, threshold=0.55)):
                            if press_key(interact_key) is False:
                                raise RuntimeError("부활 장치 상호작용 키를 보내지 못했습니다.")
                            attempts["interactions"] += 1
                            log.info(
                                f"보스 구역에서 부활 장치와 F 안내를 확인해 상호작용합니다 "
                                f"({attempts['interactions']}/2)."
                            )
                            time.sleep(0.5)
                            auto.take_screenshot()
                            combat, _ = du.korean_battle_controls(auto.screenshot)
                            if combat:
                                self.process_stage = True
                                log.info("부활 장치 상호작용 후 전투 진입을 확인했습니다.")
                                return
                            continue
                        if resurrection_approaches >= 8:
                            target = None
                        else:
                            if press_key("w", 0.45) is False:
                                break
                            log.info(f"부활 장치에 짧게 접근합니다 ({resurrection_approaches + 1}/8).")
                            attempts["approaches"] += 1
                            time.sleep(0.25)
                            continue

            body_center = None
            if station == "elite" and (
                    (enemy and "영구" in enemy[0])
                    or any("포효" in text and "영구" in text for _box, (text, _) in
                           frame.in_area(du.KOREAN_WORLD_ENEMY_AREA))):
                body_center = du.korean_roaring_coffin_center(frame.image)
                if body_center is not None:
                    enemy = (enemy[0] if enemy else "포효의 영구", body_center)
                    log.debug(f"정예 이름표 대신 실제 적 몸체 위치로 조준합니다 ({body_center:.2f}).")
            if enemy:
                saw_enemy = True
            target_marker = (
                du.korean_boss_target_marker(frame.image)
                if (station == "boss"
                    and isinstance(getattr(frame.image, "size", None), tuple)
                    and len(frame.image.size) == 2
                    and not ignore_stagnant_boss_marker) else None
            )
            # Check the lane to the detected marker. The centered lane can be
            # clear while a red boundary crosses a marker near either screen
            # edge, which otherwise makes warning graphics actionable as a
            # distant boss marker.
            boundary = du.korean_boundary_ahead(
                frame.image,
                target_x=(target_marker * frame.image.size[0] if target_marker is not None else None),
            )
            self.korean_navigation_diagnostic(
                "battle_perception", image=frame.image, frame_id=active_frame_id,
                stage_detected=(stage.current, stage.total, stage.station) if stage else None,
                expected_progress=expected_progress,
                objective=objective_progress,
                enemy=enemy,
                boundary=boundary,
                red_marker_x=target_marker,
                save_image=target_marker is not None or bool(enemy),
            )
            if station == "boss" and enemy and target_marker is not None and boundary:
                # A boss marker beyond the laser is stronger direction evidence
                # than the centered nameplate. Do not keep attacking from the
                # blocked side after the bounded detours have been exhausted.
                if detours >= 2:
                    raise KoreanBoundaryBlocked(
                        f"{target_name} 앞 레이저 경계를 우회하지 못했습니다."
                    )
                if boss_marker_detour_side is None:
                    boss_marker_detour_side = "a" if target_marker < 0.5 else "d"
                side = (boss_marker_detour_side if detours == 0
                        else ("d" if boss_marker_detour_side == "a" else "a"))
                log.info(
                    f"보스 방향 표식 앞 레이저 경계를 확인해 {side} 방향으로 우회합니다 "
                    f"({detours + 1}/2)."
                )
                if (press_key("s", 0.75) is False
                        or not turn(-320 if side == "a" else 320)
                        or press_key(side, 1.15 if detours == 0 else 1.65) is False):
                    break
                detours += 1
                attacked = False
                approach_steps = 0
                before_approach = None
                blocked_steps = 0
                time.sleep(0.25)
                continue
            if self.korean_boss_marker_is_actionable(target_marker, boundary):
                marker_offset = target_marker - 0.5
                if abs(marker_offset) > 0.10:
                    marker_stagnant_turns = self.korean_boss_marker_stagnation(
                        last_marker_abs_offset, marker_offset, marker_stagnant_turns,
                    )
                    if (marker_stagnant_turns >= 2
                            or marker_turns >= KOREAN_BOSS_MARKER_MAX_TURNS):
                        ignore_stagnant_boss_marker = True
                        log.warning(
                            "보스 방향 표식 보정 뒤에도 중앙에 가까워지지 않아 "
                            "배경 오검출로 보고 추적을 중단합니다. 일반 목표 탐색으로 전환합니다."
                        )
                    else:
                        if not turn(self.korean_boss_marker_turn(marker_offset)):
                            break
                        marker_turns += 1
                        last_marker_abs_offset = abs(marker_offset)
                        log.info(
                            f"보스 목표 빨간 해골 방향표시를 따라 카메라를 맞춥니다 "
                            f"({marker_offset:+.2f}, {marker_turns}/{KOREAN_BOSS_MARKER_MAX_TURNS})."
                        )
                        time.sleep(0.25)
                        continue
                if (target_marker is not None and not ignore_stagnant_boss_marker
                        and not boundary and approach_steps < 8):
                    approach_steps += 1
                    if press_key("w", 0.55) is False:
                        break
                    press_mouse()
                    time.sleep(0.25)
                    auto.take_screenshot()
                    combat, _ = du.korean_battle_controls(auto.screenshot)
                    if combat:
                        self.process_stage = True
                        log.info("보스 목표 방향표시를 따라 전진·공격한 뒤 전투 진입을 확인했습니다.")
                        return
                    log.info(f"보스 목표 방향표시를 따라 짧게 접근합니다 ({approach_steps}/8).")
                    scans_since_move = 0
                    continue
            # Track the environment even when OCR cannot find a nameplate.
            # Otherwise repeated W presses into a nearby wall look like fresh
            # search attempts forever because no movement baseline exists.
            view = du.korean_boss_view_sample(frame.image)
            if before_approach is not None and view is not None:
                blocked_steps = blocked_steps + 1 if np.median(np.abs(view - before_approach)) <= 3 else 0
                if blocked_steps:
                    log.info(f"W 접근 뒤 화면 변화가 없어 벽/장애물 막힘으로 판정합니다 ({blocked_steps}/2).")
                before_approach = None
            if enemy and boundary and attacked and (station != "elite" or blocked_steps >= 2):
                if detours >= 2:
                    raise KoreanBoundaryBlocked(f"레이저 경계 너머의 {target_name}에게 접근하지 못했습니다.")
                preferred = getattr(self, "_korean_boundary_preferred_side", "a")
                side = preferred if detours == 0 else ("d" if preferred == "a" else "a")
                turn_delta = -320 if side == "a" else 320
                log.info(f"공격 뒤에도 레이저 경계가 남아 후진한 뒤 {side} 방향으로 우회합니다 ({detours + 1}/2).")
                if (press_key("s", 0.75) is False or not turn(turn_delta)
                        or press_key(side, 1.15) is False):
                    break
                detours += 1
                before_approach = None
                blocked_steps = 0
                attacked = False
                time.sleep(0.25)
                continue
            if (detours < 2 and (blocked_steps >= 2 or approach_steps >= 3 * (detours + 1))
                    and not enemy and not attacked):
                if station == "boss":
                    step = boss_detour_side if detours == 0 else ("d" if boss_detour_side == "a" else "a")
                    duration = 1.15 if detours == 0 else 1.65
                else:
                    step, duration = ("d", 1.15) if detours == 0 else ("a", 1.65)
                if blocked_steps >= 2:
                    wall_escape_attempts += 1
                    log.info(
                        f"W 정체 감지: S 후진·시야 회전·측면 이동({step}) 후 W를 재시도합니다 "
                        f"({wall_escape_attempts}/2)."
                    )
                    if (press_key("s", 0.75) is False or not turn(640)
                            or press_key(step, duration) is False):
                        break
                    auto.take_screenshot()
                    before_approach = du.korean_boss_view_sample(auto.screenshot)
                    if press_key("w", 0.85) is False:
                        break
                    press_mouse()
                    time.sleep(0.25)
                    auto.take_screenshot()
                    combat, _ = du.korean_battle_controls(auto.screenshot)
                    if combat:
                        self.process_stage = True
                        log.info("S 후진·측면 우회·W 재시도 후 전투 진입을 확인했습니다.")
                        return
                elif not turn() or press_key(step, duration) is False:
                    break
                detours += 1
                blocked_steps = 0
                scans_since_move = 6
                log.info(f"접근 중 이름표를 놓쳐 옆으로 우회. 이동 {step} {duration:.2f}초 ({detours}/2)")
                time.sleep(0.25)
                continue
            if not enemy:
                if (station == "elite" and not elite_position_changed
                        and (camera_steps == 0 or blocked_steps > 0) and elite_retry):
                    elite_position_changed = True
                    side = "d" if elite_retry % 2 else "a"
                    if (not turn() or press_key("s", 1.6) is False
                            or press_key(side, 0.75) is False or not turn(2560)):
                        break
                    log.info(f"정예 구역 재입장 {elite_retry}회: {side} 방향으로 이동해 다른 위치에서 다시 탐색합니다.")
                    camera_steps = 0
                    scans_since_move = 0
                    before_approach = None
                    time.sleep(0.25)
                    continue
                if (station == "elite" and not elite_pitch_adjusted and scans_since_move >= 2
                        and getattr(self, "_korean_elite_pitch_stage", None) != expected_progress):
                    elite_pitch_adjusted = True
                    tilt_camera = getattr(auto.input_handler, "tilt_camera", None)
                    if tilt_camera and tilt_camera(window._hWnd, 280):
                        self._korean_elite_pitch_stage = expected_progress
                        log.info("정예 적이 시야에 없어 카메라를 아래로 내려 지면과 통로를 확인합니다.")
                        camera_steps = 0
                        scans_since_move = 0
                        before_approach = None
                        time.sleep(0.25)
                        continue
                if attacked and not missed_after_attack:
                    missed_after_attack = True
                    time.sleep(0.25)
                    continue
                attacked = False
                if ((scans_since_move >= 6 or blocked_steps > 0)
                        and not (station == "battle" and camera_steps < camera_scan_limit
                                 and blocked_steps == 0)):
                    if boundary:
                        log.info("전투 목표 탐색 중 레이저 경계를 확인해 측면 우회합니다.")
                        if not self.route_around_korean_boundary_both_sides():
                            # Side sweeps can fail when the barrier spans the
                            # whole plaza. Still try the requested forward
                            # escape in short, observed bursts instead of
                            # cycling A/D without ever pressing W.
                            blocked_forward_probes += 1
                            boundary_escape_cycles += 1
                            log.info(
                                f"양쪽 측면 우회 실패 후 W 전진 탈출을 확인합니다 "
                                f"({blocked_forward_probes}/2)."
                            )
                            if press_key("w", 1.25) is False:
                                break
                            auto.take_screenshot()
                            combat, _ = du.korean_battle_controls(auto.screenshot)
                            if combat:
                                self.process_stage = True
                                log.info("W 전진 직후 전투 진입을 확인했습니다.")
                                return
                            if not du.korean_boundary_ahead(auto.screenshot):
                                blocked_forward_probes = 0
                                log.info("W 전진으로 레이저 경계가 시야에서 사라졌습니다. 목표 접근을 재개합니다.")
                                if press_mouse() is False:
                                    break
                                # A laser disappearing from the camera is not
                                # proof that the character left the wall. After
                                # repeated failed side sweeps, back away and
                                # reorient before trying another approach.
                                if boundary_escape_cycles >= 2:
                                    log.info(
                                        "레이저 시야 이탈이 반복돼 벽에 붙은 것으로 판단합니다. "
                                        "후진·재정렬·재접근으로 위치를 복구합니다."
                                    )
                                    if (press_key("s", 1.8) is False
                                            or not turn(640)
                                            or press_key("w", 2.0) is False):
                                        break
                                    press_mouse()
                                    boundary_escape_cycles = 0
                                    auto.take_screenshot()
                                    combat, auto_state = du.korean_battle_controls(auto.screenshot)
                                    if combat and auto_state is not None:
                                        self.process_stage = True
                                        log.info("후진·재정렬 뒤 적 전투 진입을 확인했습니다.")
                                        return
                            elif blocked_forward_probes >= 2:
                                log.info(
                                    "양쪽 측면과 W 전진이 모두 막혀 있어 정면으로 반복 돌진하지 않습니다. "
                                    "후진·카메라 재정렬 뒤 다른 방향으로 재접근합니다."
                                )
                                if (press_key("s", 1.8) is False
                                        or not turn(640)
                                        or press_key("w", 2.0) is False):
                                    break
                                press_mouse()
                                auto.take_screenshot()
                                combat, auto_state = du.korean_battle_controls(auto.screenshot)
                                if combat and auto_state is not None:
                                    self.process_stage = True
                                    log.info("양쪽 우회 실패 후 위치 복구 과정에서 전투 진입을 확인했습니다.")
                                    return
                                blocked_forward_probes = 0
                                boundary_escape_cycles = 0
                                wall_escape_attempts = 0
                                detours += 1
                                camera_steps = 0
                                scans_since_move = 0
                                time.sleep(0.25)
                                continue
                            camera_steps = 0
                            scans_since_move = 0
                            detours += 1
                            time.sleep(0.25)
                            continue
                        # The boundary helper's W tap only clears the laser
                        # edge. Continue toward the pending combat objective,
                        # then issue one basic attack to trigger nearby combat.
                        if press_key("w", 1.25) is False:
                            break
                        press_mouse()
                        time.sleep(0.25)
                        auto.take_screenshot()
                        combat, _ = du.korean_battle_controls(auto.screenshot)
                        if combat:
                            self.process_stage = True
                            log.info("레이저 우회 후 W 접근과 기본 공격으로 전투 진입을 확인했습니다.")
                            return
                        log.info("레이저 바깥으로 나온 뒤 W 접근·기본 공격을 했지만 전투 화면이 없어 재탐색합니다.")
                        boundary_escape_cycles += 1
                        if boundary_escape_cycles >= 2:
                            log.info(
                                "우회 성공 판정 뒤에도 전투가 열리지 않아 경로가 막혔을 수 있습니다. "
                                "후진·재정렬·재접근으로 위치를 복구합니다."
                            )
                            if (press_key("s", 1.8) is False
                                    or not turn(640)
                                    or press_key("w", 2.0) is False):
                                break
                            press_mouse()
                            boundary_escape_cycles = 0
                            wall_escape_attempts = 0
                            auto.take_screenshot()
                            combat, auto_state = du.korean_battle_controls(auto.screenshot)
                            if combat and auto_state is not None:
                                self.process_stage = True
                                log.info("후진·재정렬 뒤 적 전투 진입을 확인했습니다.")
                                return
                        elif wall_escape_attempts < 2:
                            wall_escape_attempts += 1
                            log.info(
                                f"전투 진입이 없어 벽/모서리 막힘을 풀기 위해 S 후진, "
                                f"시야 회전, W 재진입을 시도합니다 ({wall_escape_attempts}/2)."
                            )
                            if press_key("s", 0.9) is False or not turn(640):
                                break
                            if press_key("w", 1.6) is False:
                                break
                            press_mouse()
                            time.sleep(0.25)
                            auto.take_screenshot()
                            combat, _ = du.korean_battle_controls(auto.screenshot)
                            if combat:
                                self.process_stage = True
                                log.info("S 후진·시야 회전·W 재진입 뒤 전투 진입을 확인했습니다.")
                                return
                        detours += 1
                        recovery_moves = 0
                        camera_steps = 0
                        scans_since_move = 0
                    elif recovery_moves < 2:
                        recovery_moves += 1
                        scans_since_move = 0
                        if station == "battle":
                            if recovery_moves >= 2:
                                log.info(
                                    "두 번의 적 탐색에도 이름표가 없어 "
                                    "후진 후 카메라를 90도 돌려 옆 통로로 탐색합니다."
                                )
                                if (press_key("s", 1.8) is False
                                        or not turn(640)
                                        or press_key("w", 2.0) is False):
                                    break
                                press_mouse()
                                auto.take_screenshot()
                                combat, auto_state = du.korean_battle_controls(auto.screenshot)
                                if combat and auto_state is not None:
                                    self.process_stage = True
                                    log.info("후진·재정렬·전진 탐색 뒤 적 전투 진입을 확인했습니다.")
                                    return
                                recovery_moves = 0
                            else:
                                side = getattr(self, "_korean_battle_search_side", "d")
                                self._korean_battle_search_side = "a" if side == "d" else "d"
                                log.info(
                                    "적이 안 보여 "
                                    f"벽/장벽에서 {side} 측면 이동 후 재탐색합니다 ({recovery_moves}/2)."
                                )
                                if not turn() or press_key(side, 1.10) is False:
                                    break
                            before_approach = None
                            camera_steps = 0
                            time.sleep(0.25)
                            continue
                        log.info(f"경계 표시가 없는 방향으로 짧게 이동 후 {target_name} 탐색 ({recovery_moves}/2)")
                        probe_duration = 0.65
                        if station == "elite":
                            if not turn(960 if recovery_moves == 1 else -1600):
                                break
                            time.sleep(0.25)
                            auto.take_screenshot()
                            if du.korean_boundary_ahead(auto.screenshot):
                                continue
                            probe_duration = 1.6
                            view = du.korean_boss_view_sample(auto.screenshot)
                        before_approach = view
                        if not turn() or press_key("w", probe_duration) is False:
                            break
                    elif detours < 2:
                        step, duration = ("d", 1.10) if detours == 0 else ("a", 1.65)
                        log.info(
                            f"{target_name} 이름표가 360도 탐색과 전진 뒤에도 없어 "
                            f"장애물/막힌 길을 벗어나 측면 우회 후 재탐색합니다 ({step}, {detours + 1}/2)."
                        )
                        if not turn() or press_key(step, duration) is False:
                            break
                        if press_key("w", 0.85) is False:
                            break
                        detours += 1
                        recovery_moves = 0
                        camera_steps = 0
                        scans_since_move = 0
                    else:
                        if camera_steps >= camera_scan_limit or not turn(scan_delta):
                            break
                        camera_steps += 1
                        scans_since_move += 1
                        log.info(f"{target_name} 이름표 재확인. 우회 후 시야 이동 {camera_steps}/{camera_scan_limit}")
                else:
                    if camera_steps >= camera_scan_limit or not turn(scan_delta):
                        break
                    camera_steps += 1
                    scans_since_move += 1
                    log.info(f"{target_name} 이름표 탐색. 시야 이동 {camera_steps}/{camera_scan_limit}")
                    # A saved boss room can show the boss model before its
                    # Korean nameplate or direction marker becomes readable.
                    # Probe with the resource-free basic attack at two bounded
                    # points in the sweep, and accept combat only after the HUD
                    # confirms that the input engaged an enemy.
                    if (station == "boss" and boss_untracked_attack_probes < 2
                            and camera_steps in (4, camera_scan_limit)):
                        boss_untracked_attack_probes += 1
                        press_mouse()
                        time.sleep(0.25)
                        auto.take_screenshot()
                        combat, _ = du.korean_battle_controls(auto.screenshot)
                        if combat:
                            self.process_stage = True
                            log.info("보스 이름표 없이 기본 공격을 시도한 뒤 전투 진입을 확인했습니다.")
                            return
                if (station == "battle" and expected_station == station and expected_progress
                        and camera_steps >= camera_scan_limit
                        and not battle_exit_sweep_checked):
                    # A full nameplate sweep can finish without either an
                    # enemy or a detector-visible door. Check the exit from
                    # the swept views before moving and restarting the sweep.
                    battle_exit_sweep_checked = True
                    cleared_before = getattr(self, "_korean_boundary_route_cleared_at", 0.0)
                    if self.scan_korean_battle_exit(door_threshold=0.30):
                        return
                    if getattr(self, "_korean_boundary_route_cleared_at", 0.0) > cleared_before:
                        return
                time.sleep(0.25)
                continue

            missed_after_attack = False
            name, x = enemy

            offset = x - 0.5
            if abs(offset) > 0.10:
                if not turn(round(offset * 380)):
                    break
                time.sleep(0.25)
                continue
            if detours < 2 and (blocked_steps >= 2 or approach_steps >= 4 * (detours + 1)):
                if station == "boss":
                    first_side = "a" if boss_detour_side == "d" else "d"
                    step = first_side if detours == 0 else ("d" if first_side == "a" else "a")
                    duration = 1.10 if detours == 0 else 1.60
                else:
                    step, duration = ("a", 1.10) if detours == 0 else ("d", 1.60)
                if not turn() or press_key(step, duration) is False:
                    break
                detours += 1
                blocked_steps = 0
                attacked = False
                log.info(f"접근을 바꿔 옆으로 우회. 이동 {step} {duration:.2f}초 ({detours}/2)")
                time.sleep(0.25)
                auto.take_screenshot()
                combat, _ = du.korean_battle_controls(auto.screenshot)
                if combat:
                    self.process_stage = True
                    return
                detour_frame = self.korean_frame(capture=False, areas=(
                    du.n150_area(27, 4, 138, 24), du.PROBES["disconnect"].area,
                ))
                detour_stage = detour_frame.stage(expected_progress=expected_progress)
                if (detour_stage and detour_stage.station == station
                        and not du.korean_boundary_ahead(detour_frame.image)):
                    if not turn() or press_key("w", 0.65) is False:
                        break
                    log.info("우회한 방향으로 짧게 전진")
                continue
            if not attacked:
                if not turn():
                    break
                if station == "boss" and approach_steps == 0:
                    approach_steps += 1
                    before_approach = view
                    log.info("보스 이름표가 정면에 보여 공격 전에 짧게 전진합니다.")
                    if press_key("w", 0.55 if boundary else 0.85) is False:
                        break
                log.info(f"{target_name} 이름표 확인. 공격 시도 ({name})")
                press_mouse()
                attacked = True
                time.sleep(0.8)
            elif approach_steps < 8:
                approach_steps += 1
                before_approach = view
                log.info(f"{target_name} 이름표를 보면서 짧게 접근 ({approach_steps}/8)")
                aim_delta = next(aim_offsets, 0) if body_center is None and approach_steps in (2, 4, 6) else 0
                if aim_delta:
                    log.info(f"이름표와 실제 표적 방향이 다를 수 있어 카메라를 돌려 접근합니다 ({aim_delta:+d}).")
                if not turn(aim_delta):
                    break
                if station == "elite" and aim_delta:
                    time.sleep(0.25)
                    auto.take_screenshot()
                    before_approach = du.korean_boss_view_sample(auto.screenshot)
                approach_duration = 0.85 if station == "elite" else (0.48 if aim_delta else 0.35)
                if press_key("w", approach_duration) is False:
                    break
                attacked = False
                time.sleep(0.25)
            else:
                break

        if station in ("elite", "boss") and stage_verified and not saw_enemy and camera_steps >= camera_scan_limit:
            verified_post_battle = (
                station == "elite" and expected_progress
                and tuple(expected_progress) == getattr(self, "_korean_post_battle_progress", None)
                and not frame.world_enemy()
            )
            if frame.has_sleeping_door() is True and not verified_post_battle:
                raise KoreanSearchExhausted("잠자는 문이 있고 적을 찾지 못했습니다.")
            log.info("적이 한 바퀴 탐색에도 보이지 않아 저장 복구 전에 출구를 확인합니다.")
            cleared_before = getattr(self, "_korean_boundary_route_cleared_at", 0.0)
            if self.scan_korean_battle_exit(door_threshold=0.30):
                return
            if getattr(self, "_korean_boundary_route_cleared_at", 0.0) > cleared_before:
                return
            raise KoreanSearchExhausted("적과 통과 가능한 출구를 모두 찾지 못했습니다.")
        raise KoreanNavigationStalled(f"{target_name} 이름표 또는 전투 진입을 확인하지 못했습니다.")

    def check_korean_boss_exit_candidate(self):
        # Glowing exits can be partially occluded by the boss HUD/effects.
        # Accept a weak door candidate here, then let process_random_door
        # approach it and require the actual interaction prompt before entry.
        door = self.detect_random_door(threshold=0.01)
        return bool(door and self.process_random_door(initial_result=door))

    def process_battle_stage(self, *, station_override=None, expected_station=None, expected_progress=None):
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")
        station = station_override or du.legacy_station_id(self.current_stage.rsplit("|", 1)[-1])
        is_boss = station == "boss"
        if station in ("boss", "elite", "battle") and du.game_language(cfg) == "ko_KR" and get_control_backend(cfg) == "local":
            # Screenshot/OCR-only resume paths may reach combat before an
            # input method has triggered Automation's lazy initialization.
            if getattr(auto, "input_handler", None) is None:
                auto._init_input()
            input_handler = auto.input_handler
            turn_camera = getattr(input_handler, "turn_camera", None)
            if not callable(turn_camera) and getattr(input_handler, "is_background", False):
                move_relative = getattr(input_handler, "mouse_move_relative", None)
                if callable(move_relative):
                    turn_camera = lambda _hwnd, delta: move_relative(delta)
            window = Screenshot.get_window(cfg.game_title_name)
            missing = []
            if not window:
                missing.append("게임 창")
            if not callable(turn_camera):
                missing.append("카메라 입력")
            if missing:
                reason = ", ".join(missing)
                log.error(f"한국어 전투 카메라 탐색을 시작할 수 없어 구형 공격 루프를 차단합니다: {reason} 없음")
                raise RuntimeError(
                    f"한국어 전투 탐색을 시작할 수 없습니다. {reason} 연결을 확인한 뒤 다시 실행해 주세요."
                )
            return self.process_korean_battle_approach(
                window, turn_camera, station=station, expected_station=expected_station,
                expected_progress=expected_progress,
            )
        forward_attempts = 0
        for _ in range(3):
            time.sleep(2)
            enemy_crop = (675 / 1920, 41 / 1080, 274 / 1920, 37 / 1080)
            sprint = get_control_backend(cfg) != "cloud" and not cfg.weekly_divergent_stable_mode
            auto.press_key_down("w")
            try:
                time.sleep(0.2)
                if sprint:
                    auto.press_key_down("shift")
                start_time = time.monotonic()
                while time.monotonic() - start_time < 3:
                    if du.game_language(cfg) == "ko_KR":
                        if self.detect_korean_world_enemy():
                            log.info("한국어 적 이름표를 확인했습니다.")
                            break
                    elif auto.find_element("./assets/images/screen/divergent_universe/enemy.png", "image", 0.9, crop=enemy_crop):
                        log.info("检测到敌对目标")
                        break
                else:
                    log.info("未检测到敌对目标")
                time.sleep(0.8)
            finally:
                try:
                    auto.press_key_up("w")
                finally:
                    if sprint:
                        auto.press_key_up("shift")

            if self.interact_prompt(interact_key) and self.loot_prompt():
                log.info(f"检测到{auto.matched_text}，尝试点击")
                auto.press_key(interact_key)
                time.sleep(2)
                for _ in range(100):
                    if self.check_click_close() or self.check_title():
                        time.sleep(2)
                    else:
                        break
                if self.stage_finish or self.process_re_enter():
                    return
                continue

            log.info("尝试进入战斗")
            for _ in range(5):
                auto.press_mouse()
                time.sleep(0.5)
                if not self.stage_visible():
                    break
            for _ in range(100):
                if self.check_click_close() or self.check_title():
                    time.sleep(2)
                else:
                    break

            if self.stage_finish:
                return

            # 进入战斗失败，尝试重新进入
            if self.stage_visible():
                auto.press_key("s")
                log.info("尝试进入战斗")
                for _ in range(5):
                    auto.press_mouse()
                    time.sleep(0.5)
                    if not self.stage_visible():
                        break
                for _ in range(100):
                    if self.check_click_close() or self.check_title():
                        time.sleep(2)
                    else:
                        break
                if self.stage_finish:
                    return
                on_stage = self.stage_visible(max_retries=2 if is_boss else 1)
                if is_boss:
                    while on_stage and forward_attempts < 5:
                        forward_attempts += 1
                        log.info(f"前进 1 秒接近首领（{forward_attempts}/5）")
                        moved = auto.press_key("w", 1)
                        on_stage = self.stage_visible(max_retries=2)
                        if on_stage and moved is not False:
                            auto.press_mouse()
                            time.sleep(1)
                            on_stage = self.stage_visible(max_retries=2)
                    if not on_stage:
                        self.process_stage = True
                        return
                if on_stage:
                    if self.process_re_enter():
                        return
                    continue
            else:
                self.process_stage = True
                return
        log.info("多次尝试进入战斗失败")
        self.process_stage = True

    def process_battle_stage_finish(self):
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")
        korean = du.game_language(cfg) == "ko_KR"
        ui_wait_attempts = 6 if korean else 100
        ui_wait_delay = 0.5 if korean else 2
        time.sleep(2)
        self.process_stage = False

        current_stage = getattr(self, "current_stage", "")
        exit_threshold = (
            0.01 if korean and ("boss" in current_stage or "首领" in current_stage or "보스" in current_stage)
            else 0.30
        )
        if korean and self.scan_korean_battle_exit(door_threshold=exit_threshold):
            log.info("전투 종료 후 360도 시야 탐색에서 출구를 찾아 진입했습니다.")
            return

        if self.interact_prompt(interact_key) and self.loot_prompt():
            log.info(f"检测到{auto.matched_text}，尝试点击")
            auto.press_key(interact_key)
            time.sleep(2)
            for _ in range(ui_wait_attempts):
                if self.check_click_close() or self.check_title():
                    time.sleep(ui_wait_delay)
                else:
                    break

        if self.process_random_door():
            return

        if self.interact_prompt(interact_key) and self.loot_prompt():
            log.info(f"检测到{auto.matched_text}，尝试点击")
            auto.press_key(interact_key)
            time.sleep(2)
            for _ in range(ui_wait_attempts):
                if self.check_click_close() or self.check_title():
                    time.sleep(ui_wait_delay)
                else:
                    break
            if self.stage_finish or self.process_re_enter():
                return
            if self.process_random_door():
                return

        auto.press_mouse()
        time.sleep(2)
        for _ in range(ui_wait_attempts):
            if self.check_click_close() or self.check_title():
                time.sleep(ui_wait_delay)
            else:
                break

        if self.process_random_door():
            return

        auto.press_key("a", 0.5)
        time.sleep(0.2)
        auto.press_key("w", 0.5)
        if self.process_random_door():
            return

        auto.press_mouse()
        time.sleep(2)
        for _ in range(ui_wait_attempts):
            if self.check_click_close() or self.check_title():
                time.sleep(ui_wait_delay)
            else:
                break
        if self.stage_finish or self.process_re_enter():
            return
        auto.press_key("w", 2)
        if self.process_random_door():
            return

        auto.press_key("d", 0.5)
        time.sleep(0.2)
        auto.press_key("w", 1)
        time.sleep(0.2)
        auto.press_key("a", 0.5)
        if self.process_random_door():
            return

        auto.press_mouse()
        time.sleep(2)
        for _ in range(ui_wait_attempts):
            if self.check_click_close() or self.check_title():
                time.sleep(ui_wait_delay)
            else:
                break
        if self.stage_finish or self.process_re_enter():
            return
        auto.press_key("w", 2)
        if self.process_random_door(stable_mode=True):
            return

        auto.press_key("a", 0.5)
        time.sleep(0.2)
        auto.press_key("w", 0.5)
        if self.process_random_door(stable_mode=True):
            return

        auto.press_key("d", 0.5)
        time.sleep(0.2)
        auto.press_key("w", 1)
        time.sleep(0.2)
        auto.press_key("a", 0.5)
        if self.process_random_door(stable_mode=True):
            return

        if du.game_language(cfg) == "ko_KR":
            raise KoreanNavigationStalled("현재 구역에서 출구를 찾지 못했습니다.", resume_exit=True)
        self.process_leave()

    def process_leave(self):
        if du.game_language(cfg) == "ko_KR":
            if self.korean_frame().is_report():
                return
            raise RuntimeError("현재 구역에서 자동 진행을 계속할 수 없습니다. 탐사 진도를 보존했습니다.")
        log.info("尝试离开当前关卡")
        auto.press_key("esc")
        if du.click_text(auto, cfg, "end_run", "end_run", max_retries=10):
            auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9, max_retries=10)
        else:
            self.stage_finish = True

    def has_stage_changed(self) -> bool:
        """只核对区域编号，交由主循环处理新区域，避免嵌套执行关卡。"""
        previous = re.match(r"^(\d+)/(13|17|20)\|", self.current_stage)
        if not previous:
            return False
        previous_progress = tuple(map(int, previous.groups()))
        last_progress = None
        korean = du.game_language(cfg) == "ko_KR"
        for attempt in range(3):
            if korean:
                stage = du.read_korean_stage(auto)
                progress = stage.progress if stage else None
            else:
                progress = du.zh_progress(auto.get_single_line_text(crop=du.STAGE_AREA))
            if progress:
                if progress == previous_progress:
                    return False
                # 连续两次读到同一新编号才退出旧流程，避免单帧 OCR 误识别。
                if progress == last_progress:
                    log.info(f"区域进度已变化：{previous_progress[0]}/{previous_progress[1]} → {progress[0]}/{progress[1]}，返回主循环处理")
                    return True
                last_progress = progress
            else:
                last_progress = None
            if attempt < 2:
                time.sleep(0.5)
        return False

    def process_re_enter(self) -> bool:
        """重新进入关卡；区域编号已变化时返回 True，调用方应停止旧区域流程。"""
        if du.game_language(cfg) == "ko_KR":
            return self.has_stage_changed()
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")
        log.info("尝试重新进入当前关卡")
        for _ in range(3):
            auto.press_key("esc")
            if auto.click_element("暂离", "text", max_retries=10, crop=(1238 / 1920, 859 / 1080, 562 / 1920, 165 / 1080)):
                screen.wait_for_screen_change("main")
                if self.interact_prompt(interact_key):
                    auto.press_key(interact_key)
                    screen.wait_for_screen_change('divergent_main')
                screen.change_to("divergent_mode_select")
                if du.click_text(auto, cfg, "continue_run", "continue"):
                    if not self.wait_stage_after_continue():
                        raise RuntimeError("重新进入关卡失败")
                    return self.has_stage_changed()
                else:
                    raise RuntimeError("未找到继续进度按钮")
        log.error("多次尝试重新进入关卡失败")
        return False

    def wait_stage_after_continue(self, max_retries: int = 120) -> bool:
        """等待“继续进度”后进入关卡界面，顺带处理跨周确认框（#1175）。

        周期演算每周一 4:00 更新：循环运行跨过这个时间点时，上一次的存档已属于上一周，
        点“继续进度”后游戏会先弹确认框“当前存档非本周演算进度，进度所在玩法已过期，
        仍可获得拟合值和「模拟宇宙」积分，确定继续进度吗？”。
        不处理它就会一直卡在弹窗上，把原本等待关卡界面的 120 次重试耗光，最后误报
        “重新进入关卡失败”；弹窗说明继续进度仍会结算积分，所以这里点“确认”继续原进度。
        """
        # 弹窗在点击“继续进度”后立刻出现，只在开头几秒内探测，避免常态路径反复 OCR
        prompt_deadline = time.monotonic() + 10
        for attempt in range(max_retries):
            if self.stage_visible():
                return True
            # 关卡界面通常一两秒内就会出现，迟迟不出现时优先怀疑这个弹窗
            if (attempt >= 3 and time.monotonic() < prompt_deadline
                    and auto.find_element("当前存档非本周演算进度", "text", max_retries=1, include=True, threshold=0.7)):
                log.info("检测到“当前存档非本周演算进度”提示，点击确认继续进度")
                auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9, max_retries=10,
                                   crop=(1100 / 1920, 630 / 1080, 280 / 1920, 82 / 1080))
                prompt_deadline = time.monotonic() + 10  # 点击没生效时还能再次识别
                continue
            time.sleep(1)
        return False

    def detect_random_door(self, threshold=0.01):
        target = {"model_path": "./assets/model/divergent.onnx", "names": ["door", "event"], "target_class": "door"}
        korean = du.game_language(cfg) == "ko_KR"
        if korean:
            result = self.find_korean_viewport_element(target, "yolo", threshold, capture=True)
            if result and (self.korean_player_model_false_door(result)
                           or self.korean_hud_false_door(result)):
                log.info(f"HUD 또는 캐릭터와 겹치는 문 후보를 오인식으로 제외합니다: {result}")
                self.korean_navigation_diagnostic(
                    "door_candidate_rejected", image=auto.screenshot,
                    candidate=result, threshold=threshold, save_image=True,
                )
                return None
        else:
            result = auto.find_element(target, "yolo", threshold)
        if korean:
            sleeping_marker = du.korean_sleeping_door_visual_marker(auto.screenshot, result)
            stage_key = self.current_stage or ""
            save_sleeping_marker = (
                sleeping_marker
                and getattr(self, "_korean_sleeping_door_diagnostic_stage", None) != stage_key
            )
            if save_sleeping_marker:
                self._korean_sleeping_door_diagnostic_stage = stage_key
            self.korean_navigation_diagnostic(
                "door_candidate", image=auto.screenshot,
                candidate=result, threshold=threshold, sleeping_door_visual=sleeping_marker,
                save_image=bool(result or save_sleeping_marker),
            )
        if result:
            log.info(f"문 YOLO 후보를 찾았습니다 (threshold={threshold:.2f}): {result}")
        return result

    def korean_player_model_false_door(self, result):
        """Reject a door box that covers the centered player in the lower viewport."""
        if not result or du.game_language(cfg) != "ko_KR":
            return False
        image = auto.screenshot
        if image is None or not hasattr(image, "crop"):
            return False
        viewport = du.korean_viewport(image)
        image_width, image_height = image.size
        viewport_top = round(viewport[1] * image_height)
        viewport_height = round(viewport[3] * image_height)
        position = getattr(auto, "screenshot_pos", None)
        origin_x = position[0] if isinstance(position, (tuple, list)) else 0
        origin_y = position[1] if isinstance(position, (tuple, list)) else 0
        top_left, bottom_right = result
        center_x = (top_left[0] + bottom_right[0]) / 2 - origin_x
        center_y = (top_left[1] + bottom_right[1]) / 2 - origin_y
        box_height = bottom_right[1] - top_left[1]
        return (
            0.36 * image_width <= center_x <= 0.64 * image_width
            and center_y >= viewport_top + 0.50 * viewport_height
            and bottom_right[1] - origin_y >= viewport_top + 0.58 * viewport_height
            and box_height >= 0.12 * viewport_height
        )

    def korean_hud_false_door(self, result):
        """Reject small door boxes that overlap the lower-left room counter HUD."""
        if not result or du.game_language(cfg) != "ko_KR":
            return False
        image = auto.screenshot
        if image is None or not hasattr(image, "crop"):
            return False
        viewport = du.korean_viewport(image)
        image_width, image_height = image.size
        viewport_top = round(viewport[1] * image_height)
        viewport_height = round(viewport[3] * image_height)
        position = getattr(auto, "screenshot_pos", None)
        origin_x = position[0] if isinstance(position, (tuple, list)) else 0
        origin_y = position[1] if isinstance(position, (tuple, list)) else 0
        top_left, bottom_right = result
        left, top = top_left[0] - origin_x, top_left[1] - origin_y
        right, bottom = bottom_right[0] - origin_x, bottom_right[1] - origin_y
        center_y = (top + bottom) / 2
        return (
            right - left <= image_width * 0.18
            and bottom - top <= viewport_height * 0.18
            # Low-confidence door detections on the curved floor/platform edge
            # can extend a few pixels beyond the HUD's nominal 24% boundary.
            # Keep the filter wide enough to cover that same lower-left clutter.
            and right <= image_width * 0.27
            and viewport_top + viewport_height * 0.62 <= center_y
            <= viewport_top + viewport_height * 0.92
        )

    def detect_korean_final_boss_exit(self):
        """Ignore weak door-shaped clutter while locating the final exit."""
        return self.detect_random_door(threshold=0.30)

    def process_korean_final_boss_enemy(self, stage, frame):
        """Search for the final boss while its nameplate or target marker is visible."""
        if not stage or stage.progress != (13, 13) or stage.station != "boss":
            return False
        enemy = frame.world_enemy()
        image = frame.image
        image_size = getattr(image, "size", None)
        target_marker = (
            du.korean_boss_target_marker(image)
            if (not enemy and isinstance(image_size, tuple) and len(image_size) == 2)
            else None
        )
        first_saved_approach = (
            getattr(self, "_korean_saved_boss_restored", False)
            and not getattr(self, "_korean_final_boss_approach_attempted", False)
        )
        if not enemy and target_marker is None and not first_saved_approach:
            return False
        self._korean_final_boss_approach_attempted = True
        if enemy:
            log.info(f"13/13 보스 이름표 {enemy[0]} 확인: 출구보다 전투 접근을 우선합니다.")
        elif target_marker is not None:
            log.info("13/13 보스 방향 표식을 확인해 출구보다 전투 접근을 우선합니다.")
        else:
            log.info("저장된 13/13 보스 구역에서 적 이름표가 시야에 없지만, 완료 오판을 막기 위해 보스 탐색을 먼저 시도합니다.")
        self.process_battle_stage(
            station_override="boss", expected_station="boss",
            expected_progress=stage.progress,
        )
        return True

    def detect_korean_world_enemy(self):
        frame = self.korean_frame(areas=(du.KOREAN_WORLD_ENEMY_AREA,))
        return frame.world_enemy()

    def try_korean_battle_exit(self, frame, stage, *, timeout=8):
        """Return None when no door was tried, or whether the approach advanced."""
        if du.stage_route(stage.station) != "battle":
            return None
        if frame.world_enemy():
            if getattr(self, "_korean_battle_exit_rejected_progress", None) == stage.progress:
                self._korean_battle_exit_rejected_progress = None
                self._korean_battle_exit_rejected_until = 0.0
            return None
        rejected_progress = getattr(self, "_korean_battle_exit_rejected_progress", None)
        if rejected_progress == stage.progress:
            if time.monotonic() < getattr(self, "_korean_battle_exit_rejected_until", 0.0):
                return None
            self._korean_battle_exit_rejected_progress = None
        if frame.has_sleeping_door() is True:
            return None
        door = self.detect_random_door(threshold=0.30)
        if not door:
            return None
        log.info(f"{stage.current}/{stage.total} 전투 구역에서 적 이름표가 없어 보이는 출구 문을 확인합니다.")
        started_at = getattr(self, "_korean_navigation_stage_started_at", None)
        boundary_cleared_at = getattr(self, "_korean_boundary_route_cleared_at", 0.0)
        self._korean_navigation_stage_started_at = time.monotonic()

        def reject_unchanged_candidate():
            # A detector box without a prompt or room transition may be a
            # decorative battle-room prop. Do not spend every retry following
            # it; let enemy search continue and retry after a bounded delay.
            if getattr(self, "_korean_boundary_route_cleared_at", 0.0) <= boundary_cleared_at:
                self._korean_battle_exit_rejected_progress = stage.progress
                self._korean_battle_exit_rejected_until = (
                    time.monotonic() + KOREAN_BATTLE_EXIT_RETRY_DELAY
                )

        try:
            if not self.process_random_door(timeout=timeout, initial_result=door):
                reject_unchanged_candidate()
                return False
            for _ in range(4):
                after = self.korean_frame()
                if (after.is_route_selection() or after.is_report()
                        or after.find("mask_level_popup", "level_up")
                        or after.find("mask_level_close", "close")):
                    return True
                observed = after.stage()
                if observed and observed.total == stage.total and observed.current == stage.current + 1:
                    confirmed = self.korean_frame(areas=(du.KOREAN_STAGE_AREA,)).stage(
                        expected_progress=observed.progress,
                    )
                    return bool(confirmed and confirmed.progress == observed.progress)
                time.sleep(0.8)
            reject_unchanged_candidate()
            return False
        except KoreanNavigationStalled:
            reject_unchanged_candidate()
            return False
        finally:
            self._korean_navigation_stage_started_at = started_at

    def follow_korean_post_battle_exit(self, stage):
        """Clear visible world enemies before following the post-battle exit."""
        if (not stage or du.stage_route(stage.station) != "battle"
                or stage.progress != getattr(self, "_korean_post_battle_progress", None)):
            return False
        enemy = self.detect_korean_world_enemy()
        if enemy:
            log.info(f"전투 후 같은 구역에 적 이름표 {enemy[0]}가 남아 있어 출구보다 전투를 먼저 처리합니다.")
            self.process_battle_stage(
                station_override=stage.station, expected_station=stage.station,
                expected_progress=stage.progress,
            )
            return True
        if stage.progress == getattr(self, "_korean_post_battle_door_rejected_progress", None):
            now = time.monotonic()
            if now < getattr(self, "_korean_post_battle_objective_retry_at", 0.0):
                return False
            self._korean_post_battle_door_rejected_progress = None
            self._korean_door_attempts = (None, 0)
            self._korean_door_locked = False
            log.info("전환되지 않은 문은 잠시 보류하고 적을 한 번 더 탐색한 뒤 출구를 다시 확인합니다.")
            self.process_battle_stage(
                station_override=stage.station, expected_station=stage.station,
                expected_progress=stage.progress,
            )
            return True
        verified_post_battle = self.has_verified_korean_post_battle(stage)
        threshold = 0.01 if verified_post_battle else 0.30
        door = self.detect_random_door(threshold=threshold)
        if not door:
            return False
        log.info(f"전투 후 같은 구역({stage.current}/{stage.total})의 출구 문을 사건보다 먼저 추적합니다.")
        if self.process_random_door(initial_result=door):
            after = self.korean_frame()
            if (after.is_route_selection() or after.find("mask_level_popup", "level_up")
                    or after.find("mask_level_close", "close")):
                return True
            observed = after.stage()
            if observed and observed.progress != stage.progress and self.has_stage_changed():
                return True
        self._korean_post_battle_door_rejected_progress = stage.progress
        self._korean_post_battle_objective_retry_at = time.monotonic() + 12.0
        return False

    def retry_korean_walk_exit(self, stage):
        """Repeat exit discovery in walk rooms after the first approach fails."""
        if not stage or du.stage_route(stage.station) != "walk":
            return False
        now = time.monotonic()
        if now < getattr(self, "_korean_walk_next_exit_scan", 0):
            return False
        self._korean_walk_next_exit_scan = now + 20
        log.info("같은 walk 구역에 머물러 있어 출구 후보를 다시 탐색합니다.")
        door = self.detect_random_door(threshold=0.30)
        if door:
            opened = self.process_random_door(initial_result=door)
            if opened and self.confirm_korean_walk_exit_transition(stage):
                return True
            log.info("빛나는 출구 후보가 보이지만 F만으로 이동하지 않아 W로 문까지 접근합니다.")
            if self.pass_korean_walk_exit(stage) and self.confirm_korean_walk_exit_transition(stage):
                return True
            log.info("출구 후보 처리가 구역 전환을 만들지 않아 잠금 목표 확인을 이어갑니다.")
            return False
        if (self.scan_korean_battle_exit(door_threshold=0.30)
                and self.confirm_korean_walk_exit_transition(stage)):
            return True
        log.info("360도 출구 스캔 뒤에도 구역 전환이 없어 목표/전투 처리를 이어갑니다.")
        return False

    def confirm_korean_walk_exit_transition(self, stage):
        after = self.korean_frame()
        if (after.is_route_selection() or after.find("mask_level_popup", "level_up")
                or after.find("mask_level_close", "close")):
            return True
        observed = after.stage()
        return bool(observed and observed.progress != stage.progress and self.has_stage_changed())

    def pass_korean_walk_exit(self, stage):
        """Walk into a visible walk exit and retry F until the stage changes."""
        if not stage or du.stage_route(stage.station) != "walk":
            return False
        key = cfg.get_game_hotkey("hotkey_interact", "f")
        for attempt in range(1, 4):
            if auto.press_key("w", 0.85) is False:
                raise RuntimeError("walk 구역 출구 통과 전진 입력을 보내지 못했습니다.")
            if self.has_stage_changed():
                log.info(f"W 전진 {attempt}회 뒤 walk 구역 출구 진입을 확인했습니다.")
                return True
            if auto.press_key(key) is False:
                raise RuntimeError("walk 구역 출구 통과 후 상호작용 입력을 보내지 못했습니다.")
            if self.has_stage_changed():
                log.info(f"W 전진 후 F 재입력 {attempt}회째에 다음 구역 진입을 확인했습니다.")
                return True
        log.info("분홍 출구를 향해 W/F를 3회 반복했지만 구역이 유지되어 목표 처리를 이어갑니다.")
        return False

    def process_korean_walk_objective(self, stage, frame, last_progress):
        """Handle a visible enemy or retry event search after a rejected exit."""
        if not stage or du.stage_route(stage.station) != "walk":
            return False
        enemy = frame.world_enemy()
        door_progress, door_attempts = getattr(self, "_korean_door_attempts", (None, 0))
        door_rejected = door_progress == stage.progress and door_attempts >= 2
        if not enemy and not door_rejected:
            return False
        if enemy:
            log.info(f"walk 구역에서 적 이름표 {enemy[0]}를 확인해 전투 접근을 시작합니다.")
            self.process_battle_stage(
                station_override="battle", expected_station=stage.station,
                expected_progress=stage.progress,
            )
            return True
        log.info("walk 구역의 출구 상호작용이 실제로 실패해 사건 표식 탐색을 시작합니다.")
        self.process_event_stage(
            last_progress=last_progress, station_override=stage.station,
            skip_exit_candidates=False,
        )
        return True

    def process_korean_reward_enemy(self, stage, frame):
        """Engage a world enemy when its live nameplate is visible."""
        if not stage or stage.station != "reward":
            return False
        enemy = frame.world_enemy()
        if not enemy:
            return False
        log.info(f"보상 구역에서 적 이름표 {enemy[0]}를 확인해 전투 접근을 시작합니다.")
        self.process_battle_stage(
            station_override="battle", expected_station=stage.station,
            expected_progress=stage.progress,
        )
        return True

    @staticmethod
    def uses_korean_battle_door_prompt(stage):
        return bool(stage and (stage.station in ("battle", "elite")
                              or (stage.station == "boss" and stage.current < stage.total)))

    def record_korean_post_battle_reward(self, title, stage):
        if (title != "blessing" or not stage
                or stage.station not in {"battle", "elite"}):
            return False
        self._korean_post_battle_progress = stage.progress
        self._korean_post_battle_door_rejected_progress = None
        return True

    def has_verified_korean_post_battle(self, stage, frame=None):
        return bool(
            stage
            and stage.station in {"battle", "elite"}
            and stage.progress == getattr(self, "_korean_post_battle_progress", None)
            and (frame is None or not frame.world_enemy())
        )

    def korean_stage_route(self, stage):
        if stage:
            return du.stage_route(stage.station)
        if self.current_stage:
            station = du.legacy_station_id(self.current_stage.rsplit("|", 1)[-1])
            if station:
                return du.stage_route(station)
        return "unsupported"

    def open_korean_door(self, frame, stage, *, door_candidate=None, sleeping_marker_override=False):
        verified_post_battle = self.has_verified_korean_post_battle(stage, frame)
        if ((frame.has_sleeping_door() is True or sleeping_marker_override)
                and not verified_post_battle
                and self.korean_stage_route(stage) != "walk"):
            stage_key = (
                (tuple(stage.progress), stage.plane, stage.station)
                if stage else self.current_stage
            )
            self._korean_sleeping_door_checkpoint = (stage_key, None)
            self._korean_sleeping_door_missing_frames = 0
            self._korean_sleeping_door_suppressed = True
            self._korean_door_locked = True
            self._korean_events_complete = False
            log.info("잠든 출구를 실제 화면 상태로 기록하고, 구역 전환 또는 잠금 해제까지 반복 접근을 건너뜁니다.")
            return False
        if verified_post_battle and frame.has_sleeping_door() is True:
            log.info("전투 보상으로 처치를 확인했습니다. 잠든 문은 F 안내가 확인될 때만 출구 후보로 검증합니다.")
        if (stage and du.stage_route(stage.station) == "battle"
                and stage.progress == getattr(self, "_korean_post_battle_door_rejected_progress", None)):
            return False
        key = cfg.get_game_hotkey("hotkey_interact", "f")
        # The HUD counter alone cannot establish whether the door offers interaction.
        prompt = frame.find("world_door", "open") if stage else None
        candidate_near_center = False
        if door_candidate and auto.screenshot:
            width, height = auto.screenshot.size
            left, right = door_candidate
            center_x = (left[0] + right[0]) / 2
            candidate_area = self.calculate_area(left, right)
            candidate_near_center = (
                width > 0 and height > 0
                and abs(center_x - width / 2) <= width * 0.15
                and candidate_area >= width * height * 0.005
                and not self.korean_player_model_false_door(door_candidate)
            )
        visual_prompt_used = False
        visual_prompt_threshold = (
            KOREAN_BATTLE_DOOR_PROMPT_THRESHOLD
            if self.uses_korean_battle_door_prompt(stage) else 0.55
        )
        if (not prompt and stage and candidate_near_center
                and du.stage_route(stage.station) not in ("event", "forge")
                and self.interact_prompt(key, compact=True, threshold=visual_prompt_threshold)):
            # Korean OCR often misses the small door label even when the F
            # prompt is visible. Only accept the visual prompt when a door
            # detector already confirmed a door in this same approach loop.
            prompt = True
            visual_prompt_used = True
            log.info("YOLO 출구 후보와 화면의 F 안내를 함께 확인해 한국어 OCR 누락을 보완합니다.")
        if not stage and not self.current_stage:
            # On resume, use the actual door prompt even when the room header
            # and equation counter are unavailable.
            if (frame.find("world_door", "open")
                    and self.interact_prompt(key, compact=True, threshold=0.55)):
                attempts = getattr(self, "_korean_unknown_stage_door_attempts", 0)
                if attempts >= 2:
                    return False
                if self.korean_door_input(key, stage, "resume_unknown_stage") is False:
                    raise RuntimeError("출구 상호작용 안내가 확인됐지만 키 입력을 보내지 못했습니다.")
                self._korean_unknown_stage_door_attempts = attempts + 1
                log.info(f"구역 HUD 인식 없이 출구 안내를 확인해 F 입력 ({attempts + 1}/2)")
                return True
        if stage:
            station = stage.station
        else:
            saved_station = self.current_stage.rsplit("|", 1)[-1]
            station = saved_station if saved_station in du.STATION_BY_ID else du.legacy_station_id(saved_station)
        stage_progress = stage.progress if stage else frame.truncated_boss_progress()
        if not (prompt if stage else frame.find("world_door", "open")):
            log.debug("현재 프레임에 출구 상호작용 안내가 없어 F 입력을 보내지 않습니다.")
            return False
        progress = stage_progress
        if not progress:
            return False
        if stage and du.game_language(cfg) == "ko_KR":
            self.korean_navigation_diagnostic(
                "door_prompt_decision", image=auto.screenshot,
                save_image=bool(prompt or visual_prompt_used),
                visible=bool(prompt), visual_prompt_used=visual_prompt_used,
                candidate=door_candidate, candidate_near_center=candidate_near_center,
                progress=stage.progress, station=station,
            )
        last_progress, attempts = self._korean_door_attempts
        if last_progress != progress:
            attempts = 0
        # Korean DU battle rooms can contain large decorative pink doors that
        # match the generic door detector. One outer attempt is sufficient:
        # process_random_door already performs its observed W/F follow-through
        # for a real exit. If that fails, let the battle/objective handler run
        # instead of repeatedly pressing F on the same prop.
        max_attempts = 1 if du.stage_route(station) == "battle" else 2
        if attempts >= max_attempts:
            self._korean_door_locked = True
            self._korean_events_complete = False
            log.info(f"어디로나 문 상호작용 {max_attempts}회가 실패해 잠금 처리하고 남은 목표 탐색을 계속합니다.")
            return False
        if self.korean_door_input(key, stage, "door_prompt") is False:
            raise RuntimeError("어디로나 문의 상호작용 키를 보내지 못했습니다.")
        self._korean_door_attempts = progress, attempts + 1
        self._korean_door_locked = False
        log.info(f"어디로나 문 상호작용 ({attempts + 1}/{max_attempts})")
        final_boss_exit = bool(
            stage and station == "boss" and stage.progress == (stage.total, stage.total)
        )
        if (visual_prompt_used or (stage and station in ("battle", "elite"))
                or final_boss_exit):
            for _ in range(4):
                time.sleep(0.5)
                after = self.korean_frame()
                observed_stage = after.stage()
                self.korean_navigation_diagnostic(
                    "door_interaction_observation", image=auto.screenshot, save_image=True,
                    input_frame_id=getattr(self, "_korean_door_last_input_frame_id", None),
                    purpose="door_prompt", stage_after=observed_stage.progress if observed_stage else None,
                )
                if (after.is_route_selection() or after.find("mask_level_popup", "level_up")
                        or after.find("mask_level_close", "close")):
                    return True
                if observed_stage and observed_stage.progress != stage.progress and self.has_stage_changed():
                    return True
            self._korean_events_complete = False
            if station == "boss" or du.stage_route(station) == "battle":
                # A visible F prompt is stronger evidence than an optional
                # room counter. Keep battle exits active until their transition
                # completes, even if the first interaction is delayed.
                self._korean_door_locked = False
                if du.stage_route(station) == "battle":
                    # The game can show F before the character reaches the
                    # door plane. In stable Korean mode W is not held across
                    # frames, so explicitly walk through and retry F.
                    for _ in range(2):
                        if self.korean_door_input("w", stage, "door_follow_through", 1.5) is False:
                            raise RuntimeError("전투 구역 출구를 통과하는 전진 입력을 보내지 못했습니다.")
                        after = self.korean_frame()
                        observed_stage = after.stage()
                        self.korean_navigation_diagnostic(
                            "door_interaction_observation", image=auto.screenshot, save_image=True,
                            input_frame_id=getattr(self, "_korean_door_last_input_frame_id", None),
                            purpose="door_follow_through", stage_after=observed_stage.progress if observed_stage else None,
                        )
                        if (after.is_route_selection() or after.find("mask_level_popup", "level_up")
                                or after.find("mask_level_close", "close")):
                            return True
                        if observed_stage and observed_stage.progress != stage.progress and self.has_stage_changed():
                            return True
                        if self.interact_prompt(key, compact=True, threshold=visual_prompt_threshold):
                            if self.korean_door_input(key, stage, "door_after_follow_through") is False:
                                raise RuntimeError("전투 구역 출구 통과 후 F 재입력을 보내지 못했습니다.")
                            time.sleep(0.5)
                            after = self.korean_frame()
                            observed_stage = after.stage()
                            self.korean_navigation_diagnostic(
                                "door_interaction_observation", image=auto.screenshot, save_image=True,
                                input_frame_id=getattr(self, "_korean_door_last_input_frame_id", None),
                                purpose="door_follow_through_f",
                                stage_after=observed_stage.progress if observed_stage else None,
                            )
                            if (after.is_route_selection() or after.find("mask_level_popup", "level_up")
                                    or after.find("mask_level_close", "close")):
                                return True
                            if (observed_stage and observed_stage.progress != stage.progress
                                    and self.has_stage_changed()):
                                return True
                log.info("전투 구역 출구의 F 안내를 확인했지만 전환이 늦어 출구 통과 W/F를 재시도합니다.")
            else:
                self._korean_door_locked = True
                self._korean_visual_exit_rejected = stage.progress
                log.info("F 이미지 안내 후에도 구역이 바뀌지 않아 출구 진입으로 보지 않고 사건 처리를 계속합니다.")
            return False
        return True

    def korean_sleeping_door_checkpoint_unchanged(self, frame, *, observed_stage=_UNREAD_STAGE):
        checkpoint = getattr(self, "_korean_sleeping_door_checkpoint", None)
        if not checkpoint:
            return False
        checkpoint_stage, _checkpoint_equations = checkpoint
        if observed_stage is _UNREAD_STAGE:
            observed_stage = frame.stage()
        if (self.korean_stage_route(observed_stage) == "walk"
                or (isinstance(checkpoint_stage, tuple) and len(checkpoint_stage) >= 3
                    and du.stage_route(checkpoint_stage[2]) == "walk")):
            self._korean_sleeping_door_checkpoint = None
            self._korean_sleeping_door_missing_frames = 0
            self._korean_event_door_retry_at = 0.0
            self._korean_door_locked = False
            self._korean_sleeping_door_suppressed = False
            log.info("walk 구역의 출구는 실제 F 안내로 확인하도록 잠든 문 제외 상태를 해제합니다.")
            return False
        current_stage = (
            (tuple(observed_stage.progress), observed_stage.plane, observed_stage.station)
            if observed_stage else checkpoint_stage if isinstance(checkpoint_stage, tuple)
            else self.current_stage
        )
        if self.has_verified_korean_post_battle(observed_stage, frame):
            return False
        if current_stage != checkpoint_stage:
            self._korean_sleeping_door_checkpoint = None
            self._korean_sleeping_door_missing_frames = 0
            self._korean_event_door_retry_at = 0.0
            self._korean_door_locked = False
            log.info("구역이 바뀌어 잠든 출구 제외 상태를 해제합니다.")
            return False
        sleeping = frame.has_sleeping_door()
        if sleeping is True or sleeping is None:
            self._korean_sleeping_door_missing_frames = 0
            return True
        if frame.find("world_door", "open"):
            self._korean_sleeping_door_checkpoint = None
            self._korean_sleeping_door_missing_frames = 0
            self._korean_event_door_retry_at = 0.0
            self._korean_door_locked = False
            log.info("열린 출구의 상호작용 안내를 확인해 잠든 출구 제외 상태를 해제합니다.")
            return False
        self._korean_sleeping_door_missing_frames = (
            getattr(self, "_korean_sleeping_door_missing_frames", 0) + 1
        )
        log.info("잠든 문 표식이 화면에서 사라졌지만 카메라 시야 변경일 수 있어 제외 상태를 유지합니다.")
        return True

    def step_through_nearby_korean_door(self):
        """Only take a short follow-through step when the door fills a nearby view."""
        result = self.detect_random_door(threshold=0.30)
        if not result:
            return False
        window = Screenshot.get_window(cfg.game_title_name)
        win_x, _, width, height = Screenshot.get_window_region(window)
        top_left, bottom_right = result
        area = self.calculate_area(top_left, bottom_right)
        if area < width * height * 0.18:
            return False
        center_x = (top_left[0] + bottom_right[0]) // 2
        screen_center_x = win_x + width // 2
        if center_x < screen_center_x - width // 12:
            key = "a"
        elif center_x > screen_center_x + width // 12:
            key = "d"
        else:
            key = None
        if key and auto.press_key(key, 0.20) is False:
            raise RuntimeError("가까운 문 방향으로 조정 입력을 보내지 못했습니다.")
        if auto.press_key("w", 0.60) is False:
            raise RuntimeError("가까운 문 통과 입력을 보내지 못했습니다.")
        return True

    def scan_korean_battle_exit(self, *, door_threshold=0.01):
        window = Screenshot.get_window(cfg.game_title_name)
        turn_camera = getattr(auto.input_handler, "turn_camera", None)
        if window and turn_camera:
            viewpoints = (None, ("s", 0.55), ("d", 0.55))
            for position, movement in enumerate(viewpoints, start=1):
                self.check_korean_navigation_watchdog()
                if movement:
                    key, duration = movement
                    if auto.press_key(key, duration) is False:
                        log.warning("출구 시야 확보를 위한 짧은 위치 이동 입력이 실패했습니다.")
                        continue
                    time.sleep(0.25)
                    log.info(f"출구가 가려졌을 가능성에 대비해 시야 위치를 변경했습니다 ({position}/3).")
                for view in range(4):
                    self.check_korean_navigation_watchdog()
                    if not turn_camera(window._hWnd, 1280):
                        return False
                    time.sleep(0.15)
                    auto.take_screenshot()
                    log.info(f"전투 후 출구를 찾기 위해 카메라를 90도씩 회전합니다 ({position}차 위치, {view + 1}/4).")
                    result = self.detect_random_door(threshold=door_threshold)
                    self.check_korean_navigation_watchdog()
                    if result:
                        cleared_before = getattr(self, "_korean_boundary_route_cleared_at", 0.0)
                        if self.process_random_door(initial_result=result):
                            return True
                        if getattr(self, "_korean_boundary_route_cleared_at", 0.0) > cleared_before:
                            log.info("레이저 우회 통로를 확보했습니다. 시야/위치를 되돌리지 않고 출구 접근을 이어갑니다.")
                            return False
        return False

    @latency.traced("decision_door")
    def process_random_door(self, stable_mode=False, timeout=None, *, initial_result=None):
        if self.stage_finish:
            return True
        korean = du.game_language(cfg) == "ko_KR"
        stage_hint = None
        if self.current_stage:
            stage_hint = du.legacy_station_id(self.current_stage.rsplit("|", 1)[-1])
        if (korean and not initial_result and stage_hint not in {"boss", "shop"}
                and du.korean_boundary_ahead(auto.screenshot)):
            log.info("문 후보 앞의 붉은 레이저 경계를 확인해 직진을 멈추고 옆길로 우회합니다.")
            self.route_around_korean_boundary()
            return False
        interact_key = cfg.get_game_hotkey("hotkey_interact", "f")
        verify_door = False
        battle_exit_approach = False
        if korean:
            frame = self.korean_frame()
            stage = frame.stage()
            stage_route = self.korean_stage_route(stage)
            verified_post_battle = self.has_verified_korean_post_battle(stage, frame)
            if (self.korean_sleeping_door_checkpoint_unchanged(frame, observed_stage=stage)
                    and not verified_post_battle):
                log.info("같은 구역에서 잠든 출구 체크포인트가 유지되어 해당 문 후보를 건너뜁니다.")
                return False
            sleeping_door = (
                frame.has_sleeping_door() is True
                and stage_route != "walk"
            )
            if (not sleeping_door and stage_route != "walk" and initial_result
                    and du.korean_sleeping_door_visual_marker(auto.screenshot, initial_result)):
                sleeping_door = True
            if sleeping_door and not verified_post_battle:
                # Record the same stage-scoped checkpoint as open_korean_door.
                # Without it, event searches rediscover and retry this door on
                # every camera sweep, preventing other room objectives from
                # getting a chance to run.
                self.open_korean_door(frame, stage, sleeping_marker_override=True)
                return False
            if sleeping_door and verified_post_battle:
                self._korean_door_locked = False
                log.info("축복 보상으로 완료한 전투 구역의 잠든 출구 후보를 F 안내 검증에 넘깁니다.")
            if self.close_korean_workbench_panel(frame):
                self._korean_door_locked = False
                return False
            if self.close_korean_character_reset_panel(frame):
                self._korean_door_locked = False
                return False
            if initial_result:
                interactable = frame.world_interactable_target_position()
                if (isinstance(interactable, (tuple, list)) and len(interactable) == 2
                        and interactable[0] in {"창조물작업대", "부활장치"}
                        and abs((initial_result[0][0] + initial_result[1][0]) / 2 - interactable[1])
                        <= max(96, frame.resolution[0] * 0.14)):
                    log.info(f"{interactable[0]}와 겹치는 문 YOLO 후보를 제외합니다.")
                    return False
            if not stage and self.current_stage:
                try:
                    progress_text, _plane_text, station_text = self.current_stage.split("|", 2)
                    current, total = map(int, progress_text.split("/", 1))
                    station = du.legacy_station_id(station_text)
                    if station:
                        stage = du.Stage(current, total, 0, station)
                        log.debug(f"HUD OCR 누락: 저장 중인 {current}/{total} {station} 구역을 출구 판정에 재사용합니다.")
                except (ValueError, TypeError):
                    pass
            battle_exit_approach = self.uses_korean_battle_door_prompt(stage)
            if stage and du.stage_route(stage.station) == "battle" and isinstance(frame.world_enemy(), tuple):
                self._korean_enemy_seen_during_door_approach = True
                log.info("문에 접근하는 중 적 이름표를 확인해 구역 전투 탐색으로 돌아갑니다.")
                return False
            if (stage and stage.station == "forge"
                    and frame.world_event_prompt(interact_key)):
                self._korean_door_locked = True
                log.info("주조 구역의 F 사건 안내를 출구 후보에서 제외합니다.")
                return False
            if (stage and stage.station == "boss" and stage.progress == (13, 13)
                    and initial_result):
                left, right = initial_result
                door_center = (left[0] + right[0]) / 2
                screenshot_pos = auto.screenshot_pos
                origin_x = screenshot_pos[0] if isinstance(screenshot_pos, (tuple, list)) else 0
                screen_center = origin_x + auto.screenshot.size[0] / 2
                door_side = "a" if door_center < screen_center else "d"
                if door_side != getattr(self, "_korean_boundary_preferred_side", None):
                    self._korean_boundary_detours = 0
                self._korean_boundary_preferred_side = door_side
                log.info(f"최종 보스 출구 후보가 화면 {'왼쪽' if door_center < screen_center else '오른쪽'}에 있어 해당 쪽 우회를 우선합니다.")
            boundary_prompt_threshold = (KOREAN_BATTLE_DOOR_PROMPT_THRESHOLD if battle_exit_approach
                                         else 0.50 if stage and du.stage_route(stage.station) == "battle"
                                         else 0.55)
            boundary_target_x = None
            if initial_result:
                left, right = initial_result
                screenshot_pos = getattr(auto, "screenshot_pos", None)
                origin_x = screenshot_pos[0] if isinstance(screenshot_pos, (tuple, list)) else 0
                boundary_target_x = (left[0] + right[0]) / 2 - origin_x
            boundary_ahead = bool(stage and du.korean_boundary_ahead(
                auto.screenshot, target_x=boundary_target_x,
            ))
            if (initial_result and stage and self.korean_player_model_false_door(initial_result)):
                log.info("중앙 하단의 큰 문 후보는 캐릭터 오인식으로 보고 건너뜁니다.")
                return False
            # The final-boss exit prompt can be visible while a red laser
            # effect remains in view. A confirmed F prompt means the exit is
            # reachable; do not walk sideways away from that door.
            if boundary_ahead:
                exit_prompt = self.interact_prompt(
                    interact_key, compact=True, threshold=boundary_prompt_threshold,
                )
                # The boss/shop hub can show a full-width red environmental
                # strip that remains on screen while the camera follows the
                # player. A confirmed boss-exit prompt means the door is
                # reachable, so keep tracking it instead of walking sideways.
                # A door detector candidate in a battle room is not enough to
                # cross a laser boundary: require the visible interaction
                # prompt before skipping the boundary route.
                prompt_blocks_detour = (
                    not exit_prompt and stage.station != "shop"
                )
                if prompt_blocks_detour:
                    area_name = "주조" if stage.station == "forge" else "현재"
                    log.info(f"{area_name} 구역에서 출구 앞 붉은 레이저 경계를 감지해 사건 탐색 없이 옆으로 우회합니다.")
                    self.route_around_korean_boundary()
                    return False
            if self.open_korean_door(frame, stage, door_candidate=initial_result):
                return True
            if (stage and getattr(self, "_korean_visual_exit_rejected", None) == stage.progress):
                return False
            if getattr(self, "_korean_door_locked", False):
                probe_view = (stage.progress, getattr(self, "_korean_door_probe_view", 0)) if stage else None
                if not (initial_result and stage and self.current_stage
                        and getattr(self, "_korean_door_probed_stage", None) != probe_view):
                    return False
                self._korean_door_probed_stage = probe_view
                verify_door = True
                log.info("출구 후보에 접근해 가까운 상호작용 안내와 진입 가능 여부를 확인합니다.")
        if korean or get_control_backend(cfg) == "cloud" or cfg.weekly_divergent_stable_mode:
            stable_mode = True
        window = Screenshot.get_window(cfg.game_title_name)
        win_x, _, width, height = Screenshot.get_window_region(window)
        screen_center_x = win_x + width // 2
        if stable_mode and stage and stage.station == "boss":
            tolerance = max(20, width // 20)
        else:
            tolerance = width // 10  # 屏幕宽度10%作为容差

        result = initial_result
        if result is None:
            low_confidence_event_exit = bool(
                korean and stage and du.stage_route(stage.station) == "event"
            )
            result = self.detect_random_door(
                threshold=0.01 if low_confidence_event_exit else (0.30 if korean else 0.01),
            )
        if not result:
            log.debug("未检测到随意门")
            return False

        top_left, bottom_right = result
        door_center_x = (top_left[0] + bottom_right[0]) // 2

        if verify_door:
            turn = getattr(auto.input_handler, "turn_camera", None)
            nearby_door = False
            for step in range(11):
                self.check_korean_navigation_watchdog()
                frame = self.korean_frame(areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_DOOR_LABEL,
                                                 du.KOREAN_WORLD_EVENT_LABEL))
                if self.open_korean_door(frame, frame.stage() or stage, door_candidate=initial_result):
                    return True
                door = self.detect_random_door(threshold=0.30)
                using_last_candidate = False
                if not door:
                    if step > 4:
                        break
                    # A door can leave the detector after camera alignment even
                    # though the character has not reached it. Keep the confirmed
                    # candidate briefly and advance in the now-aligned view.
                    door = initial_result
                    using_last_candidate = True
                left, right = door
                offset = 0 if using_last_candidate else (left[0] + right[0]) // 2 - screen_center_x
                nearby_door = (
                    abs(offset) <= tolerance
                    and (self.calculate_area(left, right) >= width * height * 0.015
                         or (using_last_candidate and step >= 4))
                )
                if step == 10:
                    break
                if abs(offset) > tolerance:
                    delta = max(55, min(300, abs(offset) // 3))
                    if not turn or not turn(window._hWnd, delta if offset > 0 else -delta):
                        break
                elif auto.press_key("w", 0.45) is False:
                    break
            if nearby_door:
                # Reconfirm the interaction on the final frame. A nearby detector
                # box alone also matches sleeping decorative doors in event rooms.
                prompt_frame = self.korean_frame()
                prompt_stage = prompt_frame.stage() or stage
                if self.open_korean_door(
                        prompt_frame, prompt_stage, door_candidate=initial_result):
                    return True
                if prompt_frame.has_sleeping_door() is True:
                    log.info("잠든 출구에는 안내 없이 추가 상호작용 입력을 보내지 않습니다.")
                    return False
                if not prompt_frame.find("world_door", "open"):
                    close_prompt_threshold = (
                        KOREAN_BATTLE_DOOR_PROMPT_THRESHOLD if battle_exit_approach
                        else 0.45 if korean and prompt_stage and prompt_stage.station == "boss"
                        else 0.55
                    )
                    if not self.interact_prompt(
                            interact_key, compact=True, threshold=close_prompt_threshold):
                        log.info("문에 가까이 왔지만 F 안내가 없어 입력하지 않고 사건 탐색으로 돌아갑니다.")
                        return False
                    if auto.press_key(interact_key) is False:
                        raise RuntimeError("화면의 F 안내를 확인했지만 키 입력을 보내지 못했습니다.")
                    log.info("가까운 문과 화면의 F 안내를 함께 확인해 상호작용합니다.")
                    time.sleep(0.6)
                    for _ in range(4):
                        frame = self.korean_frame()
                        if (frame.is_route_selection() or frame.find("mask_level_popup", "level_up")
                                or frame.find("mask_level_close", "close")):
                            self._korean_door_locked = False
                            return True
                        observed_stage = frame.stage()
                        if observed_stage and observed_stage.progress != stage.progress:
                            if self.has_stage_changed():
                                self._korean_door_locked = False
                                return True
                        time.sleep(0.5)
                log.info("확인한 출구에서 구역이 바뀌지 않아 사건 탐색을 계속합니다.")
                return False

        if abs(door_center_x - screen_center_x) <= tolerance:
            log.debug("随意门已在屏幕中间")
        else:
            key = "a" if door_center_x < screen_center_x else "d"
            log.debug(f"随意门在屏幕{'左边' if key == 'a' else '右边'}，正在调整位置")

            if stable_mode:
                start_time = time.monotonic()
                turn = getattr(auto.input_handler, "turn_camera", None) if korean else None
                while time.monotonic() - start_time < 10:
                    self.check_korean_navigation_watchdog()
                    if korean:
                        # Rotate the view toward a distant exit instead of
                        # strafing away from a door near the screen edge.
                        if stage and stage.station == "boss" and turn:
                            # Keep the player on the current path while aiming
                            # at the physical exit; strafing toward a side-view
                            # door can push the player into the shop facade.
                            offset = door_center_x - screen_center_x
                            delta = max(55, min(240, abs(offset) // 3))
                            if not turn(window._hWnd, delta if offset > 0 else -delta):
                                return False
                        elif stage and stage.station == "boss":
                            offset = door_center_x - screen_center_x
                            key = "a" if offset < 0 else "d"
                            auto.press_key(key, wait_time=0.45)
                        elif turn:
                            offset = door_center_x - screen_center_x
                            delta = max(55, min(240, abs(offset) // 3))
                            if not turn(window._hWnd, delta if offset > 0 else -delta):
                                return False
                        else:
                            key = "a" if door_center_x < screen_center_x else "d"
                            auto.press_key(key, wait_time=0.15)
                    else:
                        auto.press_key(key, wait_time=0.15)
                    result = self.detect_random_door()
                    if korean and not result:
                        result = self.detect_random_door()
                    if not result:
                        if (korean and stage and stage.station == "boss" and not battle_exit_approach
                                and self.interact_prompt(interact_key, compact=True, threshold=0.45)):
                            log.info("보스 출구가 화면 중앙 접근 중 YOLO에서 사라졌지만 F 안내가 보여 문 추적을 계속합니다.")
                            break
                        if (korean and stage and stage.progress == (5, 13)
                                and stage.station == "event"):
                            if auto.press_key("w", 0.45) is False:
                                raise RuntimeError("5/13 출구 쪽 전진 입력이 실패했습니다.")
                        return False
                    top_left, bottom_right = result
                    door_center_x = (top_left[0] + bottom_right[0]) // 2
                    if abs(door_center_x - screen_center_x) <= tolerance:
                        log.debug("随意门已调整到屏幕中间")
                        break
            else:
                auto.press_key_down(key)
                try:
                    start_time = time.monotonic()
                    while time.monotonic() - start_time < 10:
                        if korean:
                            self.check_korean_navigation_watchdog()
                        time.sleep(0.1)
                        result = self.detect_random_door()
                        if not result:
                            return False
                        top_left, bottom_right = result
                        door_center_x = (top_left[0] + bottom_right[0]) // 2
                        if abs(door_center_x - screen_center_x) <= tolerance:
                            log.debug("随意门已调整到屏幕中间")
                            break
                finally:
                    auto.press_key_up(key)

        # 向随意门走去，边走边检测交互键和门的位置
        door_crop = (1146 / 1920, 585 / 1080, 57 / 1920, 57 / 1080)

        if stable_mode and stage and stage.station == "forge":
            # The Korean forge exit is a narrow physical door; the usual 1/15
            # tolerance leaves a visible ~30 px miss uncorrected and the player
            # walks past its interaction plane.
            fine_tolerance = max(12, width // 40)
        elif stable_mode:
            fine_tolerance = width // 15
        else:
            fine_tolerance = width // 12  # 屏幕宽度10%作为容差

        if not stable_mode:
            auto.press_key_down("w")
            # time.sleep(0.2)
            # auto.press_key_down("shift")
        # else:
        #     auto.press_key("w", 1.5)

        if timeout is None:
            timeout = 60 if stable_mode else 15

        previous_door_area = None
        centered_stalls = 0
        next_door_label_probe = 0.0
        prompt_threshold = (KOREAN_BATTLE_DOOR_PROMPT_THRESHOLD if battle_exit_approach
                            else 0.45 if korean and stage and stage.station == "boss"
                            else 0.55 if korean else 0.90)
        try:
            start_time = time.monotonic()
            # time.sleep(1)
            while time.monotonic() - start_time < timeout:
                if korean:
                    self.check_korean_navigation_watchdog()
                if self.interact_prompt(interact_key, compact=True, threshold=prompt_threshold):
                    if not stable_mode:
                        auto.press_key_up("w")
                    if korean:
                        frame = self.korean_frame()
                        if frame.has_sleeping_door() is True:
                            return False
                        if self.open_korean_door(frame, frame.stage() or stage, door_candidate=result):
                            return True
                        if (stage and getattr(self, "_korean_visual_exit_rejected", None) == stage.progress):
                            if du.stage_route(stage.station) == "walk" and self.pass_korean_walk_exit(stage):
                                return True
                            return False
                        if stage and du.stage_route(stage.station) == "walk":
                            if self.pass_korean_walk_exit(stage):
                                return True
                        if stage and stage.station == "boss" and not battle_exit_approach:
                            # In the Korean final-boss room the exit prompt can
                            # be visible before the door sprite grows large
                            # enough for the generic proximity-area heuristic.
                            # Use that prompt as the interaction signal itself.
                            if auto.press_key(interact_key) is False:
                                raise RuntimeError("보스 구역 출구 F 입력을 보내지 못했습니다.")
                            log.info("보스 출구 앞에서 짧게 전진하며 상호작용을 다시 시도합니다.")
                            for _ in range(4):
                                exit_door = self.detect_korean_final_boss_exit()
                                if exit_door:
                                    left, right = exit_door
                                    door_offset = (left[0] + right[0]) // 2 - screen_center_x
                                    if abs(door_offset) > tolerance:
                                        turn = getattr(auto.input_handler, "turn_camera", None)
                                        delta = max(45, min(120, abs(door_offset) // 3))
                                        if not turn or not turn(window._hWnd, delta if door_offset > 0 else -delta):
                                            raise RuntimeError("보스 구역 출구 카메라 정렬 입력을 보내지 못했습니다.")
                                # Boss exits can sit at the top of a long stairway.
                                # A short tap repeatedly re-triggers F from too far away;
                                # advance far enough to reach the interaction plane.
                                if auto.press_key("w", 1.5) is False:
                                    raise RuntimeError("보스 구역 출구 통과 전진 입력을 보내지 못했습니다.")
                                if auto.press_key(interact_key) is False:
                                    raise RuntimeError("보스 구역 출구 F 입력을 보내지 못했습니다.")
                                time.sleep(0.5)
                                after = self.korean_frame()
                                if (after.is_report() or after.is_route_selection()
                                        or after.find("mask_level_popup", "level_up")
                                        or after.find("mask_level_close", "close")):
                                    return True
                                observed_stage = after.stage()
                                if observed_stage and observed_stage.progress != stage.progress:
                                    if self.has_stage_changed():
                                        return True
                                time.sleep(0.5)
                            return False
                        if stage and stage.station == "forge":
                            if auto.press_key(interact_key) is False:
                                raise RuntimeError("주조 구역 출구의 상호작용 키 입력이 실패했습니다.")
                            time.sleep(0.35)
                            if self.has_stage_changed():
                                log.info("주조 구역 출구 안내를 인식해 F 입력 후 다음 구역 진행을 확인했습니다.")
                                return True
                            if auto.press_key("w", 3.0) is False:
                                raise RuntimeError("주조 구역 출구를 통과하는 전진 입력이 실패했습니다.")
                            time.sleep(0.35)
                            if self.has_stage_changed():
                                log.info("주조 구역 출구 안내에서 F 입력 후 앞으로 통과해 다음 구역 진행을 확인했습니다.")
                                return True
                        door = None
                    else:
                        door = auto.find_element("./assets/images/screen/divergent_universe/door.png", "image", 0.9, crop=door_crop)

                    if door:
                        for _ in range(5):
                            auto.press_key(interact_key)
                        time.sleep(2)
                        if self.stage_visible():
                            return False
                        self.stage_finish = True
                        log.info("成功进入随意门")
                        return True
                    if not stable_mode:
                        auto.press_key_down("w")
                        time.sleep(0.5)

                # 检测随意门位置，细微调整方向
                result = self.detect_random_door()
                if korean and not result:
                    result = self.detect_random_door()
                if not result:
                    return False
                top_left, bottom_right = result
                door_center_x = (top_left[0] + bottom_right[0]) // 2
                offset = door_center_x - screen_center_x
                if (korean and self.calculate_area(top_left, bottom_right) >= width * width * 0.075
                        and time.monotonic() >= next_door_label_probe):
                    frame = self.korean_frame(capture=False, areas=(du.KOREAN_STAGE_AREA, du.KOREAN_WORLD_DOOR_LABEL))
                    if frame.has_sleeping_door() is True:
                        return False
                    if self.open_korean_door(frame, frame.stage() or stage, door_candidate=result):
                        return True
                    next_door_label_probe = time.monotonic() + 1
                    if (stage and stage.station == "boss" and not battle_exit_approach and abs(offset) <= tolerance
                            and self.calculate_area(top_left, bottom_right) >= width * width * 0.10
                            and time.monotonic() >= getattr(self, "_korean_next_boss_exit_probe", 0)):
                        self._korean_next_boss_exit_probe = time.monotonic() + 10
                        if auto.press_key(interact_key) is False:
                            raise RuntimeError("가까운 보스 구역 출구의 상호작용 입력을 보내지 못했습니다.")
                        if auto.press_key("w", 2.0) is False:
                            raise RuntimeError("보스 구역 출구 상호작용 뒤 통과 입력을 보내지 못했습니다.")
                        log.info("가까운 보스 구역 출구에 F 입력 후 앞으로 통과. 정산 화면을 확인합니다.")
                        for _ in range(4):
                            time.sleep(0.6)
                            after = self.korean_frame()
                            if after.is_report() or after.find("mask_level_popup", "level_up") or after.is_route_selection():
                                return True
                        continue

                if abs(offset) > fine_tolerance:
                    previous_door_area = None
                    centered_stalls = 0
                    adjust_key = "a" if offset < 0 else "d"
                    if (korean and stage and stage.progress == (5, 13)
                            and stage.station == "event"):
                        turn = getattr(auto.input_handler, "turn_camera", None)
                        if turn:
                            delta = max(45, min(180, abs(offset) // 3))
                            if not turn(window._hWnd, delta if offset > 0 else -delta):
                                return False
                        if auto.press_key("w", 0.45) is False:
                            raise RuntimeError("5/13 출구 정면으로 전진하지 못했습니다.")
                    elif stable_mode:
                        auto.press_key_down("w")
                    try:
                        auto.press_key(adjust_key, wait_time=0.15)
                    finally:
                        if stable_mode:
                            auto.press_key_up("w")
                else:
                    if korean:
                        door_area = self.calculate_area(top_left, bottom_right)
                        minimum_nearby_area = (width * height * 0.015
                                               if stage and stage.station == "reward"
                                               else width * height * 0.025
                                               if stage and stage.station == "forge"
                                               else width * width * 0.12)
                        if (door_area >= minimum_nearby_area and previous_door_area is not None
                                and door_area <= previous_door_area * 1.03):
                            centered_stalls += 1
                        else:
                            centered_stalls = 0
                        previous_door_area = door_area
                        if centered_stalls >= 3:
                            if stage and stage.station in ("forge", "reward"):
                                if auto.press_key(interact_key) is False:
                                    raise RuntimeError("구역 출구 문 상호작용 입력이 실패했습니다.")
                                time.sleep(0.35)
                                if self.has_stage_changed():
                                    log.info("구역 출구 문에 F 입력 후 다음 구역 진행을 확인했습니다.")
                                    return True
                                if stage.station == "forge" and self.nearby_korean_event(interact_key):
                                    log.info("주조 구역 문 입력 뒤 사건 안내가 확인되어 이 후보를 제외합니다.")
                                    return False
                                if auto.press_key("w", 0.75) is False:
                                    raise RuntimeError("구역 출구를 통과하는 전진 입력이 실패했습니다.")
                                if self.has_stage_changed():
                                    log.info("주조 구역 출구를 향해 전진한 뒤 다음 구역 진행을 확인했습니다.")
                                    return True
                                centered_stalls = 0
                                previous_door_area = None
                                log.info("출구 문에서 진행 안내가 없어 전진 통과를 시도합니다.")
                                continue
                            if stage and stage.progress == (5, 13) and stage.station == "event":
                                if auto.press_key("w", 0.60) is False:
                                    raise RuntimeError("5/13 출구를 통과하는 전진 입력이 실패했습니다.")
                                centered_stalls = 0
                                previous_door_area = None
                                log.info("5/13 출구가 정면에 있지만 가까워지지 않아 앞으로 통과를 재시도합니다.")
                                continue
                            for attempt in range(2):
                                if auto.press_key(interact_key) is False:
                                    raise RuntimeError("가까운 어디로나 문의 상호작용 키 입력을 보내지 못했습니다.")
                                time.sleep(0.35)
                                if stage and stage.station == "forge" and self.has_stage_changed():
                                    log.info("주조 구역 출구에 F 입력 후 다음 구역 진행을 확인했습니다.")
                                    return True
                                if stage and du.stage_route(stage.station) not in ("event", "forge") and self.has_stage_changed():
                                    return True
                                if attempt == 0:
                                    frame = self.korean_frame()
                                    if frame.world_event_prompt(interact_key):
                                        log.info("가까운 문 옆에서 사건 안내를 확인했습니다.")
                                        return False
                            log.info("가까운 어디로나 문에 상호작용 안내가 없어 전진을 중단합니다.")
                            return False
                    if stable_mode:
                        if battle_exit_approach:
                            if auto.press_key("w", 0.8) is False:
                                return False
                        else:
                            auto.press_key("w")
        finally:
            if not stable_mode:
                auto.press_key_up("w")
                # auto.press_key_up("shift")
        return False

    def check_title(self, frame=None):
        korean = du.game_language(cfg) == "ko_KR"
        if korean:
            frame = frame or self.korean_frame()
            if frame.is_equation_archive():
                close_area = du.n150_area(983, 44, 22, 22)
                if not auto.click_element(close_area, "crop", take_screenshot=False):
                    raise RuntimeError("방정식 목록 화면의 닫기 버튼을 누르지 못했습니다.")
                time.sleep(0.3)
                after = self.korean_frame()
                if after.is_equation_archive():
                    raise RuntimeError("방정식 목록 닫기 입력 후에도 같은 화면이 남아 있습니다.")
                self._korean_selection = None
                log.info("방정식 보관함 화면을 닫고 저장된 탐사를 이어갑니다.")
                return True
            leave_buttons = frame.leave_confirmation_buttons()
            if isinstance(leave_buttons, dict) and leave_buttons:
                choice = "confirm" if getattr(self, "_korean_navigation_leave_pending", False) else "cancel"
                position = leave_buttons.get(choice)
                clicked = bool(position and auto.click_element_with_pos(position))
                if not clicked:
                    # Background mouse protection can reject a click when the
                    # physical cursor moved after the OCR frame was captured.
                    # Re-read the dialog before retrying so a stale coordinate
                    # can never confirm a different screen.
                    refreshed = self.korean_frame()
                    refreshed_buttons = refreshed.leave_confirmation_buttons()
                    refreshed_position = (
                        refreshed_buttons.get(choice)
                        if isinstance(refreshed_buttons, dict) else None
                    )
                    if refreshed_position:
                        clicked = bool(auto.click_element_with_pos(refreshed_position))
                if clicked:
                    log.info(
                        "12분 저장 재시도에서 나가기 확인을 선택합니다."
                        if choice == "confirm" else
                        "일반 진행 중 우발적으로 열린 나가기 확인을 취소합니다."
                    )
                    return True
                if choice == "cancel" and auto.press_key("esc") is not False:
                    log.info("나가기 확인의 취소 버튼을 못 찾아 Esc로 취소했습니다.")
                    return True
                raise RuntimeError("탐사 나가기 확인창을 안전하게 처리하지 못했습니다.")
            if self.handle_korean_train_supply(frame):
                return True
            found = frame.find("title")
            if not found and any(
                    du.compact(text) == "기물버리기" and score >= 0.40
                    for _, (text, score) in frame.in_area(du.KOREAN_AREAS["title"])):
                found = ("discard_curio", None)
            if not found and frame.station_card_replacement_kind:
                found = ("station_card", None)
            if not found and frame.is_route_selection():
                found = ("next_station", None)
            if not found and frame.mask_confirmation():
                found = ("mask", None)
            if not found and (frame.is_event() or self.pending_korean_event_confirmation(frame)):
                found = ("event", None)
        else:
            found = du.find_text(auto, cfg, "title")
        if not found:
            if korean:
                # A resumed cycle run can open on the save-management panel. Leave that
                # panel without choosing settlement, which would end the saved exploration.
                rows = frame.in_area(du.KOREAN_EVENT_PANEL)
                labels = {du.compact(text) for _, (text, score) in rows if score >= du.MIN_CONFIDENCE}
                if {"차분화우주:주기연산", "나가기", "종료및결산"} <= labels:
                    if not auto.click_element("나가기", "text", max_retries=2, include=True):
                        raise RuntimeError("저장된 주기 연산 화면에서 나가기 선택을 확인하지 못했습니다.")
                    self._korean_selection = None
                    log.info("저장된 주기 연산을 유지하고 관리 화면에서 나왔습니다.")
                    return True
                self._korean_selection = None
            return False

        title, _ = found
        if korean:
            if title != "event":
                self._korean_event_choice = None
                self._korean_event_progress = None
            if title != "next_station":
                self._korean_route_pending = None
            if title != "station_card":
                self._korean_card_replacement_confirm = None
            self.process_korean_title(title, frame)
            return True
        log.info(f"检测到差分宇宙界面：{title}")
        handlers = {
            "mask": self.process_mask,
            "equation": self.process_equation,
            "blessing": self.process_blessing,
            "curio": self.process_relic_selection,
            "discard_curio": self.process_relic_discard,
            "destroy_curio": self.process_relic_destroy,
            "wish": self.process_wish,
            "next_station": self.process_next_station,
            "event": self.process_event,
            "station_card": self.process_station_card,
            "save": self.process_save_management,
            "chaos_box": self.process_chaos_box,
            "talent": self.process_talent_management,
        }
        advances_stage = title in ("next_station", "station_card")
        if advances_stage:
            self.stage_finish = True
        handlers[title]()
        return True

    def check_korean_event_progress(self, frame, now):
        actions, text = frame.event_progress_text()
        if self._korean_event_progress is None:
            self._korean_event_progress = now, now, actions, text
            return
        started, changed, previous_actions, previous_text = self._korean_event_progress
        if now - started > 1200:
            raise RuntimeError("사건 대화가 20분 안에 끝나지 않았습니다.")
        new_action = bool(set(actions) - set(previous_actions))
        new_text = text and previous_text and SequenceMatcher(None, previous_text, text, autojunk=False).ratio() < 0.92
        if new_action or new_text:
            self._korean_event_progress = started, now, actions, text
            log.info("사건 다음 페이지 확인")
        elif not previous_text and text:
            self._korean_event_progress = started, changed, actions, text
        if not (new_action or new_text) and now - changed > 45:
            raise RuntimeError("사건 화면이 45초 동안 진행되지 않았습니다.")

    def process_korean_title(self, title, frame):
        if title == "event":
            self._korean_world_event = (0, 0.0)
        if title == "blessing":
            self.process_stage = True
        now = time.monotonic()
        if title == "event":
            self.check_korean_event_progress(frame, now)
        reward_sample = (du.korean_reward_card_sample(frame.image)
                         if title in {"blessing", "equation", "curio"} else None)
        if self._korean_selection is None or self._korean_selection[0] != title:
            self._korean_selection = title, now
            self._korean_reward_before_confirm = None
            self._n150_card_selected_title = None
            log.info(f"차분화 우주 선택 화면 {title}")
        elif (reward_sample is not None and self._korean_reward_before_confirm is not None
                and np.mean(np.abs(reward_sample - self._korean_reward_before_confirm)) >= 12):
            self._korean_selection = title, now
            self._korean_reward_before_confirm = None
            # Each bonus blessing choice is a new card set even though the
            # selection title remains "blessing". Require a fresh card click
            # before confirming it; otherwise the confirm button stays disabled.
            self._n150_card_selected_title = None
            retries = getattr(self, "_n150_confirm_retries", {})
            retries[title] = 0
            self._n150_confirm_retries = retries
            if self._n150_last_confirm and self._n150_last_confirm[0] == title:
                elapsed = (now - self._n150_last_confirm[1]) * 1000
                log.debug(f"N150 {title} 확인 클릭→다음 카드 화면 감지={elapsed:.0f}ms")
                self._n150_last_confirm = None
            log.info(f"다음 {title} 카드 구성 확인")
        elif title != "event" and now - self._korean_selection[1] > KOREAN_SELECTION_TIMEOUT:
            if title == "next_station":
                pending_before = self._korean_route_pending
                if pending_before:
                    self.confirm_korean_route(frame)
                    if self._korean_route_pending != pending_before:
                        return
                cards = [station for station, _ in frame.route_choices()]
                confirm = "인식함" if frame.route_confirmation() else "인식하지 못함"
                raise RuntimeError(f"다음 행선지를 확정하지 못했습니다. 인식한 카드 {cards}, 확인 버튼 {confirm}.")
            if title == "station_card" and frame.station_card_replacement_kind:
                selected = "인식함" if frame.has_selected_station_card() else "인식하지 못함"
                confirm = "인식함" if frame.card_replacement_confirmation() else "인식하지 못함"
                raise RuntimeError(f"구역 변경 화면에서 진행하지 못했습니다. 선택된 카드 {selected}, 확인 버튼 {confirm}.")
            raise RuntimeError(f"선택 화면에서 진행하지 못했습니다 ({title}).")

        if title == "mask":
            confirmation = frame.mask_confirmation() or frame.find("mask_action", "confirm")
            if confirmation:
                if not auto.click_element_with_pos(confirmation[1]):
                    raise RuntimeError("가면 선택 화면의 확인 버튼을 클릭하지 못했습니다.")
                last_confirm = getattr(self, "_n150_last_confirm", None)
                if not last_confirm or last_confirm[0] != title:
                    self._n150_last_confirm = title, now
                    self._korean_selection = title, now
                return
            mask = frame.find("mask_action", "choose_mask")
            if mask:
                names = [(box, text) for box, (text, score) in frame.in_area(du.n150_area(85, 355, 255, 340))
                         if du.compact(text).endswith("가면") and score >= du.MIN_CONFIDENCE]
                if names:
                    auto.click_element_with_pos(auto.calculate_text_position(names[0][0], relative=False))
                else:
                    auto.click_element_with_pos(mask[1])
            return

        if title in {"shop", "workbench"}:
            log.info("작업대/상점 화면은 목표로 상호작용하지 않고 저장 구역의 재개·시간 초과 처리를 기다립니다.")
            return

        if title == "talent":
            self.process_korean_talent_management()
            return

        if title == "event":
            self.process_korean_event(frame)
            return

        if title == "next_station":
            self.process_korean_station(frame)
            return
        if title == "discard_curio":
            if not self._korean_discard_selected:
                if not auto.click_element(du.n150_area(405, 225, 215, 330), "crop"):
                    raise RuntimeError("기물 버리기 화면에서 중앙 기물을 선택하지 못했습니다.")
                self._korean_discard_selected = True
                log.info("기물 버리기 화면에서 중앙 기물 선택")
                return
            confirmation = frame.find("discard_confirm", "discard")
            if not confirmation:
                buttons = [box for box, (text, score) in frame.in_area(du.KOREAN_AREAS["discard_confirm"])
                           if du.compact(text).endswith("버리기") and score >= 0.40]
                if len(buttons) == 1:
                    confirmation = ("discard", auto.calculate_text_position(buttons[0], relative=False))
            if confirmation:
                if not auto.click_element_with_pos(confirmation[1]):
                    raise RuntimeError("기물 버리기 확인 버튼을 클릭하지 못했습니다.")
                self._korean_discard_selected = False
                log.info("선택된 기물 버리기 확인 입력")
                return
            log.info("기물 버리기 선택 상태를 확인했습니다. 확인 버튼을 다시 찾습니다.")
            return

        confirm = {
            "equation": "equation_confirm", "blessing": "blessing_confirm",
            "curio": "curio_confirm", "wish": "wish_confirm", "station_card": "card_confirm",
        }.get(title)
        if confirm is None:
            raise RuntimeError(f"지원하지 않는 선택 화면입니다 ({title}).")
        if title == "station_card":
            if frame.station_card_replacement_kind:
                self.process_korean_card_replacement(frame)
                return
            if frame.find("shop_card_upgrade", "upgrade"):
                self.process_korean_shop_card_upgrade(frame)
                return
            confirmation = frame.find(confirm, "confirm")
            if (confirmation and frame.has_selected_station_card()
                    and not frame.selected_shop_card()):
                if not auto.click_element_with_pos(confirmation[1]):
                    raise RuntimeError("이미 선택된 구역 카드의 확인을 클릭하지 못했습니다.")
                self._n150_last_confirm = title, now
                log.info("이미 선택된 구역 카드를 확인했습니다.")
                return
            if not frame.find("card_upgrade"):
                return
            choice = du.n150_area(62, 166, 95, 80)
        else:
            # Click the leftmost visible card title. Normalized card crops can
            # drift when the game window is letterboxed or DPI-scaled, and OCR
            # sometimes misses the first title.
            card_rows = frame.in_area(du.n150_area(100, 320, 840, 160))
            candidates = [
                (box, text, score) for box, (text, score) in card_rows
                if score >= du.MIN_CONFIDENCE and du.compact(text)
            ]
            if not candidates:
                if title == "blessing" and du.korean_reward_cards_visible(frame.image):
                    # The blessing heading and confirm button remain reliable
                    # when CPU OCR is overloaded, but it can drop every card
                    # title. The cards keep a fixed layout in the Korean DU
                    # viewport, so select the left card by its title position;
                    # the existing refreshed-frame check still gates confirm.
                    viewport = getattr(frame, "viewport", None)
                    if not isinstance(viewport, (tuple, list)) or len(viewport) != 4:
                        viewport = du.korean_viewport(frame.image)
                    x, y, width, height = du.area_in_viewport(
                        du.n150_area(230, 350, 50, 35), viewport,
                    )
                    choice = (
                        (x + width / 2) * frame.resolution[0],
                        (y + height / 2) * frame.resolution[1],
                    )
                    card_name = "OCR 누락 왼쪽 카드"
                    log.warning("축복 카드 제목 OCR을 읽지 못해 화면 위치로 왼쪽 카드를 선택합니다.")
                else:
                    # The game briefly hides cards between consecutive bonus
                    # choices. Clear the per-title selection latch so an
                    # identical next card set is selected again after it appears.
                    if title in {"blessing", "equation", "curio"}:
                        self._n150_card_selected_title = None
                    log.warning(f"{title} 선택 화면에서 첫 카드 제목을 찾지 못해 확인 입력을 보류합니다.")
                    return
            else:
                box, card_name, _ = min(
                    candidates,
                    key=lambda item: (
                        abs(sum(point[1] for point in item[0]) / 4 - frame.resolution[1] * 0.48),
                        sum(point[0] for point in item[0]) / 4,
                    ),
                )
                choice = auto.calculate_text_position(box, relative=False)
            last_confirm = getattr(self, "_n150_last_confirm", None)
            previous_reward_confirm = (
                title in {"blessing", "equation", "curio"} and last_confirm and last_confirm[0] == title
            )
            if previous_reward_confirm and now - last_confirm[1] < 2:
                return
            if getattr(self, "_n150_card_selected_title", None) != title or previous_reward_confirm:
                if not auto.click_element_with_pos(choice):
                    return
                self._n150_card_selected_title = title
                log.info(f"{title} 왼쪽 OCR 카드 선택: {du.compact(card_name)}")
        if title == "station_card":
            confirmation = frame.find(confirm, "confirm")
            if confirmation:
                # Korean game captures can include large black letterbox bands.
                # The card area is relative to the 1024x768 game viewport, so
                # convert it to screenshot coordinates before sending the click.
                viewport = getattr(frame, "viewport", None)
                if not isinstance(viewport, (tuple, list)) or len(viewport) != 4:
                    viewport = du.korean_viewport(frame.image)
                x, y, width, height = du.area_in_viewport(choice, viewport)
                screen_width, screen_height = frame.resolution
                box = [
                    [x * screen_width, y * screen_height],
                    [(x + width) * screen_width, y * screen_height],
                    [(x + width) * screen_width, (y + height) * screen_height],
                    [x * screen_width, (y + height) * screen_height],
                ]
                selected = auto.click_element_with_pos(
                    auto.calculate_text_position(box, relative=False)
                )
            else:
                selected = False
        else:
            selected = True
        if selected:
            time.sleep(0.30)
            button_area = du.KOREAN_AREAS.get(confirm, du.PROBES[confirm].area)
            refreshed = du.KoreanFrame(auto, areas=(du.KOREAN_AREAS["title"], button_area))
            button = refreshed.find(confirm, "confirm")
            if button:
                started = time.monotonic()
                if auto.click_element_with_pos(button[1]):
                    self._n150_last_confirm = title, started
                    self._korean_reward_before_confirm = reward_sample
                    if title in {"equation", "blessing", "curio"}:
                        retries = getattr(self, "_n150_confirm_retries", {})
                        retries[title] = 0
                        self._n150_confirm_retries = retries

    def process_korean_card_replacement(self, frame):
        confirmation = frame.card_replacement_confirmation()
        if not confirmation or not frame.has_selected_station_card():
            return
        now = time.monotonic()
        attempts, last_click = self._korean_card_replacement_confirm or (0, 0)
        if attempts and now - last_click < 1.5:
            return
        if attempts >= 2:
            raise RuntimeError("구역 변경 확인을 두 번 눌렀지만 화면이 바뀌지 않았습니다.")
        if not auto.click_element_with_pos(confirmation):
            raise RuntimeError("구역 변경 확인을 클릭하지 못했습니다.")
        self._n150_last_confirm = "station_card", now
        self._korean_card_replacement_confirm = attempts + 1, now
        log.info(f"{frame.station_card_replacement_kind} 구역 변경 확인 입력 ({attempts + 1}/2)")

    def process_korean_shop_card_upgrade(self, frame):
        if frame.selected_shop_card():
            confirmation = frame.find("card_confirm", "confirm")
            if confirmation and auto.click_element_with_pos(confirmation[1]):
                log.info("상점 구역 카드 레벨 +2 확인")
            return

        cards = frame.shop_cards()
        if cards:
            first = min(cards, key=lambda box: box[0][0])
            auto.click_element_with_pos(auto.calculate_text_position(first, relative=False))

    def process_korean_station(self, frame):
        if self._korean_route_pending:
            self.confirm_korean_route(frame)
            return

        priorities = {"boss": 0, "rest": 0, "battle": 1, "elite": 1, "reward": 2, "event": 2,
                      "forge": 3, "shop": 3, "wealth": 3, "abnormal": 3, "blank": 3}
        if cfg.divergent_station_priority_enable:
            for station, name in du.STATION_BY_ID.items():
                if name in cfg.divergent_station_disabled:
                    priorities[station] = 99
                elif name in cfg.divergent_station_priority:
                    priorities[station] = cfg.divergent_station_priority[name]

        choices = frame.route_choices()
        if choices:
            station, pos = min(choices, key=lambda choice: priorities.get(choice[0], 100))
            offset = (0, 0)
            if auto.screenshot is not None:
                width, height = auto.screenshot.size
                viewport_height = height * getattr(frame, "viewport", (0, 0, 1, 1))[3]
                # Click the icon above the station label inside the card's hitbox.
                offset = (-round(width * 0.047), -round(viewport_height * 0.12))
            if not auto.click_element_with_pos(pos, offset=offset):
                return
        elif auto.click_element("./assets/images/screen/divergent_universe/ko_boss_card.png", "image",
                                0.87, crop=du.n150_area(460, 335, 105, 122), scale_range=(0.8, 1.2)):
            station = "boss"
        else:
            return
        self._korean_route_pending = station, 0
        log.info(f"다음 행선지 카드 선택 입력 {station}")
        time.sleep(0.30)
        route = du.KoreanFrame(auto, areas=(du.n150_area(0, 0, 1015, 124),
                                           du.KOREAN_AREAS["station_confirm"]))
        self.confirm_korean_route(route)

    def confirm_korean_route(self, frame):
        confirmation = frame.route_confirmation()
        if not confirmation:
            return
        station, attempts = self._korean_route_pending
        if attempts >= 2:
            self._korean_route_pending = None
            log.info(f"다음 행선지 확인 뒤 화면이 유지되어 {station} 카드를 다시 선택합니다.")
            return
        source, position = confirmation
        before_image = getattr(frame, "image", None)
        if before_image is None:
            before_image = auto.screenshot
        input_frame_id = self.korean_navigation_diagnostic(
            "route_confirmation_input", image=before_image, save_image=True,
            station=station, attempt=attempts + 1, source=source, position=position,
        )
        if attempts == 0:
            dispatched = auto.click_element_with_pos(position)
            if not dispatched:
                raise RuntimeError("다음 행선지 확인 버튼을 찾았지만 클릭을 전송하지 못했습니다.")
        else:
            # Some client setups accept the route card click but ignore mouse
            # clicks on the confirmation control. Keyboard confirm is a safe
            # fallback while the verified route-selection screen is still open.
            dispatched = auto.press_key("enter")
            if dispatched is False:
                raise RuntimeError("다음 행선지 Enter 확인 키 입력을 보내지 못했습니다.")
        self.korean_navigation_diagnostic(
            "route_confirmation_result", frame_id=input_frame_id,
            station=station, attempt=attempts + 1, source=source,
            dispatched=dispatched is not False,
        )
        self._korean_route_pending = station, attempts + 1
        self._korean_route_confirmed_at = time.monotonic()
        method = source if attempts == 0 else "Enter 대체 입력"
        log.info(f"다음 행선지 확인 입력 {station} ({method}, {attempts + 1}/2)")
        time.sleep(0.65)
        auto.take_screenshot()
        self.korean_navigation_diagnostic(
            "route_confirmation_observation", image=auto.screenshot, save_image=True,
            input_frame_id=input_frame_id, station=station, attempt=attempts + 1,
            elapsed_seconds=round(time.monotonic() - self._korean_route_confirmed_at, 3),
        )

    def pending_korean_event_confirmation(self, frame):
        if self._korean_event_choice is None:
            return None
        _, pressed_at = self._korean_event_choice
        if time.monotonic() - pressed_at >= 120:
            self._korean_event_choice = None
            return None
        return frame.event_choice_confirmation()

    def process_korean_talent_management(self):
        """Select and confirm a card on the Korean talent-management screen."""
        middle_card = du.n150_area(445, 142, 134, 370)
        if not auto.click_element(middle_card, "crop", take_screenshot=False):
            raise RuntimeError("인재 관리 단계에서 가운데 구역 카드를 선택하지 못했습니다.")

        time.sleep(0.5)
        frame = self.korean_frame()
        confirmation = frame.find("talent_confirm", "confirm")
        if not confirmation:
            # The next loop will inspect the screen again; never click a generic
            # confirmation button unless the talent screen still guards it.
            return
        if not auto.click_element_with_pos(confirmation[1]):
            raise RuntimeError("인재 관리 단계에서 확인 버튼 입력을 보내지 못했습니다.")
        log.info("인재 관리 단계에서 가운데 구역 카드를 선택하고 확인했습니다.")
        time.sleep(0.8)

    def process_korean_event(self, frame):
        confirmation = self.pending_korean_event_confirmation(frame)
        if confirmation:
            if not auto.click_element_with_pos(confirmation):
                raise RuntimeError("사건 구역 선택 확인을 클릭하지 못했습니다.")
            self._korean_event_choice = None
            log.info("사건 구역 선택 확인 입력")
            return
        if not frame.is_event():
            return
        for action, label in (("confirm", "확인"), ("select", "선택")):
            button = frame.find("event_confirm", action)
            if button:
                if not auto.click_element_with_pos(button[1]):
                    raise RuntimeError(f"사건의 '{label}' 버튼 클릭을 보내지 못했습니다.")
                log.info(f"사건 버튼 입력 {label}")
                return

        if frame.event_choices or frame.event_leave_choice:
            if frame.event_choices:
                station, _, position = frame.event_choices[-1]
                signature = tuple(text for _, text, _ in frame.event_choices)
            else:
                station, position = None, frame.event_leave_choice
                signature = ("떠난다",)
            if self._korean_event_choice and self._korean_event_choice[0] == signature:
                return
            if not auto.click_element_with_pos(position):
                raise RuntimeError("사건 구역 선택지를 클릭하지 못했습니다.")
            self._korean_event_choice = signature, time.monotonic()
            if station:
                log.info(f"사건 구역 선택 입력 {du.STATION_BY_ID[station]}")
            else:
                log.info("사건 선택지 입력")
            return

        if frame.event_control:
            if not auto.click_element_with_pos(frame.event_control):
                raise RuntimeError("사건 진행 버튼 클릭을 보내지 못했습니다.")
            log.info("사건 진행 버튼 이미지 클릭")
            return

        auto.take_screenshot(crop=du.KOREAN_EVENT_PANEL)
        candidates = auto.find_element("./assets/images/screen/divergent_universe/event_option.png",
                                       "image_with_multiple_targets", 0.9, take_screenshot=False)
        if not candidates:
            candidates = auto.find_element("./assets/images/screen/divergent_universe/event_option.png",
                                           "image_with_multiple_targets", 0.9, take_screenshot=False, scale_range=0.6)
        if candidates:
            if not auto.click_element_with_pos(max(candidates, key=lambda box: box[0][1])):
                raise RuntimeError("사건 선택지 클릭을 보내지 못했습니다.")
            log.info("사건 선택지 입력")

    def process_mask(self):
        """
        处理欢愉假面界面：默认选择中间的面具"""
        mask_crop = (396 / 1920, 519 / 1080, 172 / 1920, 485 / 1080)
        mask_positions = [
            (408 / 1920, 529 / 1080, 147 / 1920, 48 / 1080),
            (411 / 1920, 713 / 1080, 144 / 1920, 50 / 1080),
            (413 / 1920, 900 / 1080, 142 / 1920, 51 / 1080),
        ]
        mask_names = []
        found = du.find_text(auto, cfg, "mask_action")
        if found and auto.click_element_with_pos(found[1]):
            if found[0] == "choose_mask":
                if auto.find_element("面具", "text", crop=mask_crop, include=True):
                    for box in auto.ocr_result:
                        text = box[1][0]
                        if text.endswith("面具") and len(text) > 2:
                            log.info(f"检测到面具：{text}")
                            mask_names.append(text)
                    if any(mask_names):
                        for name in mask_names:
                            log.info(f"尝试选择面具：{name}")
                            if auto.click_element(name, "text", crop=mask_crop, include=True):
                                time.sleep(2)
                                return

                # for i, pos in enumerate(mask_positions):
                #     result = auto.get_single_line_text(crop=pos)
                #     if result and result.endswith("面具") and len(result) > 2:
                #         log.info(f"检测到第 {i + 1} 张面具：{result}")
                #         has_mask[i] = True

                # if any(has_mask):
                #     for i, has in enumerate(has_mask):
                #         if has:
                #             log.info(f"尝试选择第 {i + 1} 张面具")
                #             auto.click_element(mask_positions[i], 'crop')
                #             time.sleep(2)
                #             return

                log.info("默认选择中间的面具")
                auto.click_element(mask_positions[1], 'crop')
                time.sleep(2)

    def process_talent_management(self):
        """
        处理人才管理阶段界面：默认选择中间的区域卡片并确认
        """
        card_positions = [
            (570 / 1920, 200 / 1080, 252 / 1920, 520 / 1080),
            (835 / 1920, 200 / 1080, 251 / 1920, 520 / 1080),
            (1097 / 1920, 200 / 1080, 252 / 1920, 520 / 1080),
        ]
        confirm_crop = (551 / 1920, 942 / 1080, 805 / 1920, 62 / 1080)

        time.sleep(2)
        log.info("默认选择中间的区域卡片")
        auto.click_element(card_positions[1], 'crop')
        time.sleep(1)
        auto.click_element('确认', 'text', None, 10, crop=confirm_crop, include=True)
        time.sleep(2)

    def process_equation(self):
        """
        处理选择方程界面：优先选择未收集的方程或已展开的方程
        """
        equation_positions = [
            (281 / 1920, 244 / 1080, 417 / 1920, 607 / 1080),
            (753 / 1920, 243 / 1080, 418 / 1920, 609 / 1080),
            (1222 / 1920, 243 / 1080, 418 / 1920, 606 / 1080),
        ]

        has_choose = False

        time.sleep(2)
        # if auto.click_element(("繁育", "巡猎"), "text", 0.9, crop=(274 / 1920, 790 / 1080, 1371 / 1920, 59 / 1080), include=True):
        #     log.info(f"检测到“{auto.matched_text}”选项，尝试点击")
        #     has_choose = True

        # if not has_choose:
        #     if auto.click_element(("欢愉", "智识"), "text", 0.9, crop=(274 / 1920, 790 / 1080, 1371 / 1920, 59 / 1080), include=True):
        #         log.info(f"检测到“{auto.matched_text}”选项，尝试点击")
        #         has_choose = True

        if not has_choose:
            for pos in equation_positions:
                if auto.click_element("./assets/images/screen/divergent_universe/new_equation.png", "image", 0.9, crop=pos):
                    log.info("检测到 “图鉴未收集” 选项，尝试点击")
                    has_choose = True
                    break

        if not has_choose:
            for pos in equation_positions:
                if auto.click_element("已展开", "text", crop=pos):
                    log.info("检测到 “已展开” 选项，尝试点击")
                    has_choose = True
                    break

        if not has_choose:
            log.info("未检测到优先可选项，默认选择中间的方程")
            auto.click_element(equation_positions[1], 'crop')
            has_choose = True

        time.sleep(1)
        du.click_text(auto, cfg, "equation_confirm", "confirm", max_retries=10)
        time.sleep(2)

    def process_blessing(self):
        """
        处理选择祝福界面：优先选择未收集的祝福或建议选项
        """
        blessing_positions = [
            (280 / 1920, 241 / 1080, 409 / 1920, 611 / 1080),
            (758 / 1920, 242 / 1080, 407 / 1920, 608 / 1080),
            (1236 / 1920, 242 / 1080, 409 / 1920, 610 / 1080),
        ]

        blessing2_positions = [
            (519 / 1920, 241 / 1080, 408 / 1920, 610 / 1080),
            (999 / 1920, 242 / 1080, 405 / 1920, 609 / 1080),
        ]

        has_choose = False

        time.sleep(2)
        # if auto.click_element(("繁育", "巡猎"), "text", 0.9, crop=(274 / 1920, 790 / 1080, 1371 / 1920, 59 / 1080), include=True):
        #     log.info(f"检测到“{auto.matched_text}”选项，尝试点击")
        #     has_choose = True

        # if not has_choose:
        #     if auto.click_element(("欢愉", "智识"), "text", 0.9, crop=(274 / 1920, 790 / 1080, 1371 / 1920, 59 / 1080), include=True):
        #         log.info(f"检测到“{auto.matched_text}”选项，尝试点击")
        #         has_choose = True

        if not has_choose:
            for pos in blessing_positions:
                if auto.click_element("./assets/images/screen/divergent_universe/new_blessing.png", "image", 0.9, crop=pos,):
                    log.info("检测到 “图鉴未收集” 选项，尝试点击")
                    has_choose = True
                    break

        if not has_choose:
            for pos in blessing_positions:
                if auto.click_element("./assets/images/screen/divergent_universe/rec_blessing.png", "image", 0.9, crop=pos):
                    log.info("检测到建议选项，尝试点击")
                    has_choose = True
                    break

        if not has_choose:
            log.info("未检测到优先可选项，默认选择中间的祝福")
            auto.click_element(blessing2_positions[0], 'crop')
            auto.click_element(blessing_positions[1], 'crop')
            has_choose = True

        time.sleep(1)
        du.click_text(auto, cfg, "blessing_confirm", "confirm", max_retries=10)
        time.sleep(2)

    def process_relic_selection(self):
        """
        处理选择奇物界面：优先选择未收集的奇物或建议选项
        """
        relic_positions = [
            (281 / 1920, 242 / 1080, 407 / 1920, 610 / 1080),
            (757 / 1920, 242 / 1080, 410 / 1920, 610 / 1080),
            (1235 / 1920, 242 / 1080, 410 / 1920, 610 / 1080),
        ]
        relic2_positions = [
            (517 / 1920, 242 / 1080, 409 / 1920, 610 / 1080),
            (997 / 1920, 241 / 1080, 405 / 1920, 609 / 1080)
        ]

        time.sleep(2)
        has_choose = False

        for pos in relic_positions:
            if auto.click_element("./assets/images/screen/divergent_universe/new_relic.png", "image", 0.9, crop=pos):
                log.info("检测到 “图鉴未收集” 选项，尝试点击")
                has_choose = True
                break

        if not has_choose:
            log.info("未检测到优先可选项，默认选择中间的奇物")
            auto.click_element(relic2_positions[0], 'crop')
            auto.click_element(relic_positions[1], 'crop')
            has_choose = True

        time.sleep(1)
        du.click_text(auto, cfg, "curio_confirm", "confirm", max_retries=10)
        time.sleep(2)

    def process_relic_discard(self):
        """
        处理丢弃奇物界面：默认选择中间的奇物进行丢弃
        """
        relic_positions = [
            (281 / 1920, 242 / 1080, 407 / 1920, 610 / 1080),
            (757 / 1920, 242 / 1080, 410 / 1920, 610 / 1080),
            (1235 / 1920, 242 / 1080, 410 / 1920, 610 / 1080),
        ]
        relic2_positions = [
            (517 / 1920, 242 / 1080, 409 / 1920, 610 / 1080),
            (997 / 1920, 241 / 1080, 405 / 1920, 609 / 1080)
        ]

        log.info("尝试丢弃中间的奇物")
        auto.click_element(relic2_positions[0], 'crop')
        auto.click_element(relic_positions[1], 'crop')
        time.sleep(1)
        du.click_text(auto, cfg, "discard_confirm", "discard", max_retries=10)
        time.sleep(2)

    def process_relic_destroy(self):
        """处理奇物损毁；只在标题、说明与按钮均符合时选择卡片。"""
        title_crop = (96 / 1920, 63 / 1080, 142 / 1920, 34 / 1080)
        prompt_crop = (520 / 1920, 118 / 1080, 880 / 1920, 65 / 1080)
        button_crop = (1540 / 1920, 934 / 1080, 345 / 1920, 75 / 1080)
        if not auto.find_element("奇物损毁", "text", crop=title_crop, include=False):
            raise RuntimeError("奇物损毁标题已变化，停止点击")
        if not auto.find_element("请选择要摧毁的奇物", "text", crop=prompt_crop, include=False):
            raise RuntimeError("奇物损毁说明未识别，停止点击")
        if not auto.find_element("摧毁", "text", crop=button_crop, include=False):
            raise RuntimeError("奇物损毁按钮未识别，停止点击")

        # 沿用选择/丢弃奇物的方式，先点双选项左侧，再点单/三选项中间。
        # 不用卡名 OCR 判断布局，避免读到相邻卡名后只点击中间空白。
        relic_positions = (
            (517 / 1920, 242 / 1080, 409 / 1920, 610 / 1080),
            (757 / 1920, 242 / 1080, 410 / 1920, 610 / 1080),
        )
        log.info("奇物损毁：尝试选择奇物")
        for pos in relic_positions:
            if not auto.click_element(pos, "crop"):
                raise RuntimeError("奇物损毁卡片点击失败")

        time.sleep(0.5)
        if not auto.click_element("摧毁", "text", max_retries=3, crop=button_crop, include=False):
            raise RuntimeError("奇物损毁：点击摧毁失败")
        # 点击成功不等于处理成功。连续两次确认标题与说明消失，
        # 若按钮未生效或出现未支持弹窗，则明确停止并由顶层保存截图。
        absent_frames = 0
        for _ in range(10):
            time.sleep(1)
            still_title = auto.find_element("奇物损毁", "text", crop=title_crop, include=False)
            still_prompt = auto.find_element("请选择要摧毁的奇物", "text", crop=prompt_crop, include=False)
            absent_frames = 0 if still_title or still_prompt else absent_frames + 1
            if absent_frames >= 2:
                log.info("奇物损毁处理完成，已离开选择界面")
                return
        raise RuntimeError("奇物损毁：点击后界面未退出，停止任务并保留现场")

    def process_wish(self):
        """
        处理愿力满盈界面：优先选择未收集的奇迹或建议选项
        """
        korean = du.game_language(cfg) == "ko_KR"
        wish_positions = [
            (268 / 1920, 244 / 1080, 406 / 1920, 627 / 1080),
            (756 / 1920, 245 / 1080, 408 / 1920, 624 / 1080),
            (1246 / 1920, 245 / 1080, 406 / 1920, 623 / 1080),
        ]
        wish2_positions = [
            (519 / 1920, 257 / 1080, 392 / 1920, 599 / 1080),
            (1008 / 1920, 258 / 1080, 392 / 1920, 598 / 1080),
        ]

        has_choose = False

        time.sleep(2)
        for pos in wish_positions:
            if auto.click_element("./assets/images/screen/divergent_universe/new_wish.png", "image", 0.9, crop=pos):
                log.info("检测到 “图鉴未收集” 选项，尝试点击")
                has_choose = True
                break

        if not has_choose:
            log.info("未检测到优先可选项，默认选择中间的奇迹")
            auto.click_element(wish2_positions[0], 'crop')
            auto.click_element(wish_positions[1], 'crop')
            has_choose = True

        time.sleep(1)
        if korean:
            auto.click_element(
                "확인", "text", max_retries=10,
                crop=du.PROBES["wish_confirm"].area, include=True,
            )
        else:
            auto.click_element('确认', 'text', None, 10, crop=(551 / 1920, 942 / 1080, 805 / 1920, 62 / 1080), include=True)
        time.sleep(2)

    def process_next_station(self):
        korean = du.game_language(cfg) == "ko_KR"
        re_extract_crop = (560 / 1920, 940 / 1080, 374 / 1920, 56 / 1080)

        for _ in range(5):
            time.sleep(2)
            has_priority_station = False

            station_tags = []
            for index in range(1, len(du.STATION_AREAS) + 1):
                found = du.find_text(auto, cfg, f"station_{index}")
                station_tags.append(found[0] if found else None)

            log.debug(f"站点卡标签: {station_tags}")

            if not any(station_tags):
                return

            # 优先级相同时沿用从左到右的选择顺序。
            priority_map = {"boss": 0, "rest": 0, "conversion": 0}
            disabled_stations = set()

            if cfg.divergent_station_priority_enable:
                custom_priority = cfg.divergent_station_priority
                for station_id, name in du.STATION_BY_ID.items():
                    if name in custom_priority:
                        priority_map[station_id] = custom_priority[name]
                    if name in cfg.divergent_station_disabled:
                        disabled_stations.add(station_id)
            else:
                priority_map.update({
                    "battle": 1, "elite": 1, "event": 2, "reward": 2,
                    "abnormal": 2, "forge": 2, "blank": 3, "shop": 3, "wealth": 3,
                })

            # 未识别的站点不参与选择。
            # 禁用的站点优先级设为极高值（仅在没有重抽次数时才会被选择）
            station_priorities = []
            for tag in station_tags:
                if tag is None:
                    station_priorities.append(float('inf'))
                elif tag in disabled_stations:
                    station_priorities.append(99)
                else:
                    if tag in priority_map:
                        has_priority_station = True
                    station_priorities.append(priority_map.get(tag, 100))

            if not has_priority_station and not korean:
                if not auto.find_element("重抽0", "text", crop=re_extract_crop) and not auto.find_element("0", "text", crop=re_extract_crop):
                    auto.click_element(re_extract_crop, 'crop')
                    time.sleep(0.5)
                    if auto.find_element("当前无法重抽", "text", crop=(880 / 1920, 282 / 1080, 157 / 1920, 38 / 1080)):
                        break
                    time.sleep(1)
                    auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9)
                    continue
            break

        selected_index = station_priorities.index(min(station_priorities))
        station = station_tags[selected_index]
        selected = du.click_text(auto, cfg, f"station_{selected_index + 1}", station, max_retries=10)
        if korean and not selected:
            return False
        log.info(f"选择 “{du.STATION_BY_ID[station]}” 站点卡")

        time.sleep(1)
        confirmed = du.click_text(auto, cfg, "station_confirm", "confirm", max_retries=10)
        if korean and not confirmed:
            return False
        time.sleep(2)

        # 4.5 版本新更新的 “贪吃面具” 会在此处弹窗 “本次为最后一次区域选择阶段，之后将无法再进入储蓄间，是否继续？”
        if auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9):
            time.sleep(2)
        return confirmed

    @staticmethod
    def reveal_event_confirm():
        max_drags = 2
        for attempt in range(max_drags + 1):
            # 与后续点击使用相同的识别范围和包含匹配，兼容按钮位置变化及 OCR 合并文字。
            if auto.find_element("确定", "text", max_retries=2, retry_delay=0.5, include=True):
                return True
            if attempt == max_drags:
                break
            # 事件背景和选中框有动画。松手前停顿消除惯性，再重新识别按钮，
            # 避免把背景持续变化误判为列表还在移动。
            if not auto.drag_mouse((1805 / 1920, 820 / 1080), (1805 / 1920, 320 / 1080),
                                   duration=1.2, end_pause=0.25):
                auto.take_screenshot()
                raise RuntimeError("差分宇宙事件选项拖动中断，停止处理")
            time.sleep(1)
        return False

    @staticmethod
    def confirm_event_option():
        # OCR 能识别灰色按钮，输入成功也不代表选项满足条件。
        # 只比较右侧选项内容，排除左侧背景装饰字符的 OCR 波动。
        options_left = auto.screenshot.width * 1320 / 1920
        before = [text for box, (text, _) in auto.ocr_result if box[0][0] >= options_left]
        if not auto.click_element("确定", "text", None, 4, include=True):
            raise RuntimeError("差分宇宙事件确定按钮点击失败")
        absent_frames = 0
        for _ in range(4):
            time.sleep(0.5)
            if not auto.find_element("确定", "text", include=True):
                absent_frames += 1
                if absent_frames >= 2:
                    return True
            else:
                absent_frames = 0
                # 连续事件可能沿用相同布局，内容变化也表示已进入下一页。
                after = [text for box, (text, _) in auto.ocr_result if box[0][0] >= options_left]
                if after != before:
                    return True
        return False

    def process_event(self):
        start_time = time.monotonic()
        while time.monotonic() - start_time < 120:
            time.sleep(1)
            if auto.click_element("./assets/images/screen/divergent_universe/event_next.png", "image", 0.9):
                continue
            if auto.click_element("./assets/images/screen/divergent_universe/event_choose.png", "image", 0.9):
                continue
            if auto.click_element("./assets/images/screen/divergent_universe/event_leave.png", "image", 0.9):
                continue

            matchs = auto.find_element("./assets/images/screen/divergent_universe/event_option.png", "image_with_multiple_targets", 0.9)
            if not matchs:
                return
            # 重入时优先完成已有选择，避免再次点击选项而切换或取消选中态。
            if auto.find_element("确定", "text", include=True) and self.confirm_event_option():
                continue

            has_confirm = False
            for attempt in range(10):
                # 展开选项、确认和拖动都会改变位置，每次选择前都重新定位。
                matchs = auto.find_element("./assets/images/screen/divergent_universe/event_option.png", "image_with_multiple_targets", 0.9)
                if not matchs:
                    break
                # 首次失败后的拖动可能露出新的末项，从当前末项重新向上尝试。
                option_index = len(matchs) - max(1, attempt)
                if option_index < 0:
                    break
                if not auto.click_element_with_pos(matchs[option_index]):
                    raise RuntimeError("差分宇宙事件选项点击失败")
                time.sleep(0.5)
                if not self.reveal_event_confirm():
                    continue
                time.sleep(0.5)
                if self.confirm_event_option():
                    has_confirm = True
                    break
            if has_confirm:
                continue
            raise RuntimeError("差分宇宙事件选项无法确认，停止处理")
        raise RuntimeError("差分宇宙事件处理超时（120秒），停止处理")

    def process_station_card(self):
        if auto.find_element(("删除", "使其变为【空白】区域"), "text", crop=(110 / 1920, 136 / 1080, 1226 / 1920, 48 / 1080), include=True):
            auto.click_element(("冒险", "铸造"), "text", crop=(59 / 1920, 243 / 1080, 1262 / 1920, 786 / 1080), include=True)
        auto.click_element('确定', 'text', None, 10, crop=(1589 / 1920, 919 / 1080, 73 / 1920, 38 / 1080), include=True)
        time.sleep(2)

    def process_save_management(self, save_current_run: bool = False) -> bool:
        # check_title 也会调用此函数；只有从探索成功结果页进入时才执行保存。
        if not save_current_run:
            time.sleep(2)
            return False

        slot_ys = (240, 372, 503, 634)
        empty_icon = "./assets/images/screen/divergent_universe/empty_save_slot.png"

        for index, y in enumerate(slot_ys):
            slot_crop = (150 / 1920, (y - 20) / 1080, 70 / 1920, 40 / 1080)
            if not auto.click_element(slot_crop, "crop"):
                log.warning(f"无法点击第 {index + 1} 个存档位，跳过存档")
                return False
            time.sleep(0.7)

            # 左侧被选中的槽位底色更亮。先确认切换成功，避免把前一槽位误判为空槽。
            auto.take_screenshot()
            image = auto.screenshot.convert("RGB")
            sample_x = round(100 * image.width / 1920)
            brightness = []
            for slot_y in slot_ys:
                sample_y = round(slot_y * image.height / 1080)
                brightness.append(sum(image.getpixel((sample_x, sample_y))) / 3)
            other_brightness = max(value for other_index, value in enumerate(brightness) if other_index != index)
            if brightness[index] < other_brightness + 50:
                log.warning(f"无法确认第 {index + 1} 个存档位已选中，跳过存档")
                return False

            if auto.find_element(
                empty_icon,
                "image",
                0.9,
                crop=(1000 / 1920, 420 / 1080, 230 / 1920, 160 / 1080),
            ):
                log.info(f"找到第 {index + 1} 个空存档位")
                break
        else:
            log.info("四个存档位都未确认为空，跳过本轮存档")
            return False

        if not auto.click_element(
            "保存本轮数据",
            "text",
            max_retries=3,
            crop=(900 / 1920, 690 / 1080, 430 / 1920, 100 / 1080),
            include=True,
        ):
            log.warning("未找到“保存本轮数据”按钮")
            return False

        if not auto.find_element(
            "更改存档名",
            "text",
            max_retries=8,
            crop=(850 / 1920, 380 / 1080, 220 / 1920, 80 / 1080),
            include=True,
        ):
            log.warning("未出现更改存档名窗口")
            return False

        # 保留游戏给出的默认名称。
        if not auto.click_element(
            "确认",
            "text",
            max_retries=3,
            crop=(985 / 1920, 630 / 1080, 380 / 1920, 90 / 1080),
            include=False,
        ):
            log.warning("未找到存档确认按钮")
            return False

        if not auto.find_element(
            ("本轮存档", "本局已存档"),
            "text",
            max_retries=8,
            crop=(900 / 1920, 900 / 1080, 1000 / 1920, 140 / 1080),
            include=True,
        ):
            log.warning("点击确认后，未能确认存档完成")
            return False

        log.info("本轮差分宇宙已存档")
        return True

    def _save_completed_run(self) -> bool:
        opened_save_management = False
        try:
            if not auto.click_element(
                "记录本次存档",
                "text",
                max_retries=3,
                crop=(980 / 1920, 935 / 1080, 400 / 1920, 90 / 1080),
                include=True,
            ):
                log.warning("未找到“记录本次存档”按钮")
                return False
            opened_save_management = True

            if not auto.find_element(
                "存档管理",
                "text",
                max_retries=10,
                crop=(96 / 1920, 63 / 1080, 142 / 1920, 34 / 1080),
                include=True,
            ):
                log.warning("点击记录存档后，未进入存档管理")
                return False

            return self.process_save_management(save_current_run=True)
        except Exception as exc:
            log.error(f"自动记录差分宇宙存档失败：{exc}")
            return False
        finally:
            if opened_save_management:
                for _ in range(3):
                    if auto.find_element(
                        "返回主界面",
                        "text",
                        crop=(573 / 1920, 947 / 1080, 792 / 1920, 85 / 1080),
                        include=True,
                    ):
                        break
                    if not (
                        auto.find_element("存档管理", "text", crop=(96 / 1920, 63 / 1080, 142 / 1920, 34 / 1080), include=True)
                        or auto.find_element("更改存档名", "text", crop=(850 / 1920, 380 / 1080, 220 / 1920, 80 / 1080), include=True)
                    ):
                        log.warning("无法确认当前界面，停止自动关闭存档管理")
                        break
                    auto.press_key("esc")
                    time.sleep(1)

    def process_chaos_box(self):
        time.sleep(2)
        if not auto.click_element('获得', 'text', None, 10, crop=(1105 / 1920, 94 / 1080, 702 / 1920, 858 / 1080), include=True):
            auto.click_element('离开', 'text', None, 10, crop=(1105 / 1920, 94 / 1080, 702 / 1920, 858 / 1080), include=False)
        time.sleep(1)
        auto.click_element('确定', 'text', None, 10, crop=(1105 / 1920, 94 / 1080, 702 / 1920, 858 / 1080), include=False)
        time.sleep(2)

    def observe_korean_combat(self, auto_state):
        du_observer.emit("combat", image=auto.screenshot, auto_battle=auto_state)
        self.check_korean_auto_battle(auto_state)

    def check_korean_auto_battle(self, enabled):
        stage = self.current_stage
        if stage != self._korean_auto_request_stage:
            self._korean_auto_request_stage = stage
            self._korean_auto_request = None
            self._korean_auto_attempts = 0
            self._korean_auto_last_attempt_at = None
        if enabled is True and self._korean_auto_request == "pending":
            log.info("자동 전투 켜짐 확인")
            self._korean_auto_request = "confirmed"
        if (enabled is not False
                or not game_option_enabled(cfg, "auto_battle_detect_enable")):
            return False
        if self._korean_auto_request in {"confirmed", "exhausted"}:
            return False
        now = time.monotonic()
        attempts = getattr(self, "_korean_auto_attempts", 0)
        last_attempt_at = getattr(self, "_korean_auto_last_attempt_at", None)
        if (self._korean_auto_request == "pending" and last_attempt_at is not None
                and now - last_attempt_at < KOREAN_AUTO_BATTLE_RETRY_INTERVAL):
            return False
        if attempts >= KOREAN_AUTO_BATTLE_MAX_ATTEMPTS:
            if self._korean_auto_request != "exhausted":
                log.warning(
                    f"자동 전투가 {attempts}회 입력 뒤에도 꺼져 있습니다. 설정된 자동 전투 입력을 더 보내지 않습니다."
                )
                self._korean_auto_request = "exhausted"
            return False
        self._korean_auto_request = "pending"
        self._korean_auto_attempts = attempts + 1
        self._korean_auto_last_attempt_at = now
        log.info(
            f"자동 전투 꺼짐 확인. 자동 전투 키를 누릅니다 "
            f"({self._korean_auto_attempts}/{KOREAN_AUTO_BATTLE_MAX_ATTEMPTS})."
        )
        if auto.press_key(cfg.get_game_hotkey("hotkey_auto_battle", "v")) is False:
            log.warning("자동 전투 키 입력을 보내지 못했습니다.")
        return True

    def check_auto_battle(self):
        if du.game_language(cfg) == "ko_KR":
            auto.take_screenshot()
            combat, enabled = du.korean_battle_controls(auto.screenshot)
            return combat and self.check_korean_auto_battle(enabled)
        if game_option_enabled(cfg, "auto_battle_detect_enable") and auto.find_element("./assets/images/share/base/not_auto.png", "image", 0.9, crop=(0.0 / 1920, 903.0 / 1080, 144.0 / 1920, 120.0 / 1080)):
            log.info("尝试开启自动战斗")
            auto.press_key(cfg.get_game_hotkey("hotkey_auto_battle", "v"))
            return True
        return False

    def check_click_close(self, frame=None):
        """
        检查并点击 “点击空白处关闭” 或 “点击领取今日补给” 的按钮
        """
        if du.game_language(cfg) == "ko_KR":
            frame = frame or self.korean_frame()
            level_up = frame.find("mask_level_close", "close")
            if level_up and auto.click_element_with_pos(level_up[1]):
                log.info("가면 레벨업 알림 닫기")
                return True
            if first_clear := frame.find("first_clear_close"):
                reward_screen = auto.screenshot
                if auto.click_element_with_pos(first_clear[1]):
                    du_observer.emit("reward_received", image=reward_screen)
                    log.info("첫 클리어 보상 팝업 닫기")
                    return True
            if frame.find("du_update_close"):
                if auto.click_element(du.n150_area(30, 561, 24, 24), "crop", take_screenshot=False):
                    log.info("차분화 우주 업데이트 안내 닫기")
                    return True
            if frame.find("score_reward_popup") and frame.find("score_reward_rules"):
                if auto.click_element(du.n150_area(947, 260, 42, 41), "crop", take_screenshot=False):
                    log.info("점수 보상 화면 닫기")
                    return True
            found = frame.find("close_popup")
            return bool(found and auto.click_element_with_pos(found[1]))
        if auto.click_element(("点击空白处关闭", "点击领取今日补给"), 'text', None, crop=(816 / 1920, 778 / 1080, 284 / 1920, 298 / 1080), include=True):
            log.info(f"检测到 “{auto.matched_text}” 的按钮，尝试点击")
            return True
        return False

    def close_korean_character_reset_panel(self, frame):
        """Close the character-reset menu and keep its interactable out of door handling."""
        if not frame or du.game_language(cfg) != "ko_KR":
            return False
        rows = getattr(frame, "rows", ())
        if not isinstance(rows, (tuple, list)):
            return False
        text = "".join(
            du.compact(label) for _, (label, confidence) in rows
            if confidence >= 0.25
        )
        if "캐릭터초기화" not in text:
            return False
        if not self.check_click_close(frame):
            if auto.press_key("esc") is False:
                log.warning("캐릭터 초기화 패널을 감지했지만 Esc 입력에 실패했습니다.")
                return False
            time.sleep(0.3)
            after = self.korean_frame()
            after_text = "".join(
                du.compact(label) for _, (label, confidence) in getattr(after, "rows", ())
                if confidence >= 0.25
            )
            if "캐릭터초기화" in after_text:
                log.warning("Esc 입력 뒤에도 캐릭터 초기화 패널이 남아 있습니다.")
                return False
        log.info("상점 캐릭터 초기화 패널을 닫고 이 상호작용을 출구 후보에서 제외합니다.")
        return True

    def close_korean_workbench_panel(self, frame):
        """Recognize the workbench screen without activating its leave control."""
        if not frame or du.game_language(cfg) != "ko_KR":
            return False
        rows = getattr(frame, "rows", ())
        if not isinstance(rows, (tuple, list)):
            return False
        text = "".join(
            du.compact(label) for _, (label, confidence) in rows
            if confidence >= 0.30
        )
        panel_words = ("방정식덮어쓰기", "축복덮어쓰기", "축복강화", "남은열량")
        if "창조물작업대" not in text or not any(word in text for word in panel_words):
            return False
        # The visible X opens the exploration-leave prompt; it does not dismiss
        # this screen. Startup handles it as a saved-run recovery state instead.
        return False

    def cancel_korean_leave_confirmation(self, frame):
        """Dismiss an accidental leave prompt without abandoning saved progress."""
        if not frame or du.game_language(cfg) != "ko_KR":
            return False
        buttons = frame.leave_confirmation_buttons()
        if not isinstance(buttons, dict) or not buttons:
            return False
        position = buttons.get("cancel")
        if position and auto.click_element_with_pos(position):
            log.info("미사용 열량 나가기 확인을 취소해 저장 진행을 유지합니다.")
            return True
        if auto.press_key("esc") is not False:
            log.info("나가기 취소 버튼 OCR 누락을 Esc로 닫고 저장 진행을 유지합니다.")
            return True
        return False

    def finish_korean_run(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            frame = self.korean_frame()
            if (frame.find("lobby_start") or frame.find("mode_page")
                    or (self.result is not None and frame.find("world_entry"))):
                if self.result is not None:
                    try:
                        KOREAN_STAGE_TIMER_FILE.unlink(missing_ok=True)
                    except OSError as error:
                        raise RuntimeError("완료된 탐사의 구역 타이머를 초기화하지 못했습니다.") from error
                if self.result is True:
                    self.record_completed_run()
                self._korean_settlement_returned = True
                du_observer.emit("returned", image=auto.screenshot, success=self.result is True)
                log.info("정산 후 차분화 우주 메인 화면 또는 입구 복귀 확인")
                return self.result is True
            self.check_click_close(frame)
            time.sleep(1)
        raise RuntimeError("정산 후 차분화 우주 화면으로 돌아오지 못했습니다.")

    def check_korean_settlement(self, frame):
        result = frame.find("settlement_result")
        button = frame.find("settlement_action", "return_main")
        if not button or not frame.is_report():
            return False
        self.result = result[0] == "success" if result else None
        self.screenshot = auto.screenshot
        if self.result is True:
            du_observer.emit("settled", image=auto.screenshot)
            if frame.has_reported_rewards():
                du_observer.emit("reward_received", image=auto.screenshot,
                                 source="settlement_reward_summary")
                log.info("성공 정산의 획득 보상 항목을 확인했습니다.")
            log.info("차분화 우주 탐사 성공 정산 확인")
        if self.result is None:
            from module.automation.automation import screenshot_retry_timeout
            from utils.screenshot_util import save_error_screenshot

            log.warning("정산 화면에 도착했습니다. 탐사 성공 여부를 확인할 수 없어 완료 횟수를 기록하지 않습니다.")
            with screenshot_retry_timeout(0):
                save_error_screenshot(log)
        if not auto.click_element_with_pos(button[1]):
            raise RuntimeError("정산 화면의 메인 화면으로 돌아가기 버튼을 클릭하지 못했습니다.")
        if self.result is not None:
            log.info("탐사 성공 확인" if self.result else "탐사 중단 확인")
        return True

    def check_click_return(self):
        """
        检查并点击 “终止战斗并结算” 和 “返回主界面” 的按钮
        """
        found = du.find_text(auto, cfg, "settlement_action")
        if found:
            action, result = found
            if action == "abort_battle":
                log.info(f"检测到 “终止战斗并结算” 的按钮，尝试点击")
                auto.click_element_with_pos(result)
                time.sleep(2)
                if not auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9, max_retries=10):
                    auto.press_key("esc")
                return True

            elif action == "return_main":
                log.info(f"检测到 “返回主界面” 的按钮，尝试点击")
                self._check_battle_result()
                if self.result is True and cfg.get_value("divergent_auto_save_enable", True) and not self._save_attempted:
                    self._save_attempted = True
                    self._save_completed_run()
                    found = du.find_text(auto, cfg, "settlement_action", only="return_main", max_retries=3)
                    if not found:
                        log.warning("存档流程后未找到“返回主界面”，等待下一轮界面识别")
                        return True
                    result = found[1]
                time.sleep(2)
                if du.game_language(cfg) == "ko_KR":
                    if not du.click_text(auto, cfg, "settlement_action", "return_main"):
                        return False
                else:
                    auto.click_element_with_pos(result)
                if self.result is not None:
                    log.info(f"本次对局结果：{'成功' if self.result else '失败'}")
                else:
                    log.info("本次对局结果：未知")
                self.end_loop = True

                time.sleep(2)
                for _ in range(30):
                    if du.click_text(auto, cfg, "settlement_action", "return_main"):
                        log.info(f"检测到 “返回主界面” 的按钮，尝试点击")
                        time.sleep(2)
                    else:
                        break
                else:
                    log.warning("多次点击返回主界面失败，请确认是否已成功返回主界面")

                # 没有存档会显示一个弹窗，需要点击确认
                auto.click_element("./assets/images/zh_CN/base/confirm.png", "image", 0.9)

            elif action == "confirm_settlement":
                log.info(f"检测到 “确认结算” 的按钮，尝试点击")
                auto.click_element_with_pos(result)
                return True

        return False

    def _check_battle_result(self):
        """
        检查并记录对局结果
        """
        time.sleep(2)  # 等待分析报告加载完成后再截图
        found = du.find_text(auto, cfg, "settlement_result")
        if found:
            self.result = found[0] == "success"
            self.screenshot = auto.screenshot
        elif du.game_language(cfg) == "ko_KR":
            self.result = None
            self.screenshot = None
