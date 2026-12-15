"""Divergent Universe OCR rules shared by the task and collector replay."""

from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
import re

import numpy as np

from .runtime import game_language, normalize, strings


def crop(x, y, width, height):
    return x / 1920, y / 1080, width / 1920, height / 1080


@dataclass(frozen=True)
class Label:
    id: str
    zh: str
    candidate: str
    variants: tuple[str, ...] = ()


@dataclass(frozen=True)
class Probe:
    area: tuple
    labels: tuple[Label, ...]
    include_zh: bool = False


STATIONS = (
    Label("battle", "战斗", "전투"), Label("elite", "精英", "정예", ("정에", "점에", "점며", "점어")),
    Label("event", "事件", "사건"), Label("abnormal", "异常", "이상", ("이상 현상",)),
    Label("reward", "奖励", "보상"), Label("wealth", "财富", "재물"),
    Label("adventure", "冒险", "모험"), Label("shop", "商店", "상점"),
    Label("forge", "铸造", "주조"), Label("blank", "空白", "공백"),
    Label("encounter", "奇遇", "기연"), Label("boss", "首领", "보스", ("우두머리", "보시")),
    Label("rest", "休整", "휴식", ("정비",)), Label("conversion", "转化", "전환"),
)
STATION_BY_ID = {label.id: label.zh for label in STATIONS}
STAGE_ROUTES = {
    "battle": ("boss", "battle", "elite", "conversion"),
    "walk": ("blank", "rest", "shop", "wealth"),
    "event": ("event", "abnormal", "reward"),
    "forge": ("forge",),
}


def stage_route(station):
    return next((route for route, stations in STAGE_ROUTES.items() if station in stations), "unsupported")


def legacy_station_id(text):
    # Keep the legacy branch order and substring fallback for Chinese OCR.
    ids = (*STAGE_ROUTES["battle"], *STAGE_ROUTES["walk"], *STAGE_ROUTES["event"], "forge", "adventure")
    return next((station for station in ids
                 if STATION_BY_ID[station] in text
                 or next(label for label in STATIONS if label.id == station).candidate in text), None)


PLANES = tuple(Label(f"plane_{i}", f"第{zh}位面", f"제{i}차원")
               for i, zh in enumerate("一二三", 1))
STAGE_AREA = crop(57, 15, 260, 27)
WEEKLY_SCORE_AREA = crop(182, 977, 209, 43)
WEEKLY_SCORE_LIMITS = ("12000", "14000", "18000")
STATION_AREAS = (crop(570, 433, 252, 403), crop(835, 432, 251, 405), crop(1097, 432, 252, 405))

PROBES = {
    "guide_entry": Probe(crop(238, 257, 449, 525), (Label("open", "差分宇宙", "차분화 우주"),)),
    "guide_participate": Probe(crop(684, 278, 981, 656), (
        Label("participate", "前往参与", "참여하러 가기"),
    )),
    "mode": Probe(crop(39, 291, 672, 431), (
        Label("normal", "常规演算", "일반 연산", ("3일반 연산", "0일반 연산", "--일반 연산", "++일반연산", "-+일반연산")), Label("cycle", "周期演算", "주기 연산", ("-+주기 연산",)),
    )),
    "title": Probe(crop(96, 63, 142, 34), (
        Label("mask", "欢愉假面", "환락의 가면"),
        Label("shop", "", "축복 상점", ("방정식 상점",)),
        Label("workbench", "", "창조물 작업대"),
        Label("equation", "选择方程", "방정식을 선택하세요"),
        Label("blessing", "选择祝福", "일반 적 처치! 축복 1회 선택 가능",
              ("축복을 선택하세요", "보스 적 처치! 축복을 1회 선택할 수 있습니다", "정예 적 처치! 축복 1회 선택 가능",
               "스킬 트리의 추가 축복 효과로 축복 1회 추가 선택 가능")),
        Label("curio", "选择奇物", "기물 선택"),
        Label("discard_curio", "丢弃奇物", "기물 버리기"),
        Label("destroy_curio", "奇物损毁", "기물 훼손"),
        Label("wish", "愿力满盈", "당신의 기적을 선택하세요", ("경이로운 기적을 선택하세요",)),
        Label("next_station", "选择下一站", "다음 행선지 선택"),
        Label("event", "事件", "사건", ("B 사건", "2 사건")),
        Label("station_card", "选择站点卡", "스테이션 카드 선택"),
        Label("save", "存档管理", "저장 기록 관리"),
        Label("chaos_box", "混沌药箱", "혼돈의 약상자"),
        Label("talent", "人才管理阶段", "인재 관리 단계"),
    ), True),
    "mask_action": Probe((0, 0, 1, 1), (
        Label("choose_mask", "选择一张面具", "가면을 1개 선택하세요"), Label("confirm", "确定", "확인"),
    )),
    "settlement_action": Probe(crop(573, 947, 792, 85), (
        Label("abort_battle", "终止战斗并结算", "전투 중단 후 정산"),
        Label("return_main", "返回主界面", "메인 화면으로 돌아가기"),
        Label("confirm_settlement", "确认结算", "정산 확인"),
    ), True),
    "weekly_reward_mail": Probe(crop(33, 911, 397, 103), (
        Label("mailed", "奖励已由邮件发放", "보상이 우편으로 발송되었습니다"),
    ), True),
    "settlement_result": Probe((0, 0, 1, 1), (
        Label("success", "探索成功", "탐사 성공"), Label("interrupted", "探索中断", "탐사 중단"),
    ), True),
    "end_previous": Probe(crop(39, 215, 748, 597), (Label("end_run", "结束并结算", "종료 및 결산"),)),
    "end_run": Probe(crop(1238, 859, 562, 165), (Label("end_run", "结束并结算", "종료 및 결산"),)),
    "continue_run": Probe(crop(39, 215, 748, 597), (Label("continue", "继续进度", "진도 계속하기"),)),
    "equation_confirm": Probe(crop(1657, 948, 99, 49), (Label("confirm", "确认", "확인"),), True),
    "blessing_confirm": Probe(crop(1644, 934, 88, 48), (Label("confirm", "确认", "확인"),), True),
    "curio_confirm": Probe(crop(1660, 948, 93, 49), (Label("confirm", "确认", "확인"),), True),
    "discard_confirm": Probe(crop(1695, 948, 69, 50), (Label("discard", "丢弃", "버리기"),), True),
    "talent_confirm": Probe(crop(551, 942, 805, 62), (Label("confirm", "确认", "확인"),), True),
    "station_confirm": Probe(crop(561, 937, 794, 60), (Label("confirm", "确定", "확인"),), True),
    **{f"station_{i}": Probe(area, STATIONS, True) for i, area in enumerate(STATION_AREAS, 1)},
}

def n150_area(x, y, width, height):
    """Coordinates relative to the captured 1024×768 game viewport."""
    return x / 1024, y / 768, width / 1024, height / 768


KOREAN_STAGE_AREA = n150_area(0, 0, 360, 65)
KOREAN_WORLD_EVENT_LABEL = n150_area(642, 398, 222, 54)
KOREAN_WORLD_DOOR_LABEL = n150_area(330, 210, 390, 500)
KOREAN_UNKNOWN_EVENT_MARKER = n150_area(300, 0, 724, 420)
# The Korean HUD shows objective progress (for example 0/3) in the bottom row
# of the upper-left panel. Keep the crop on that row so the door guard can read
# the current objective instead of sampling the world below the panel.
KOREAN_WORLD_EVENT_PROGRESS = n150_area(20, 250, 125, 42)
# Reward rooms show a page counter below the left reward list in the same OCR
# strip as objective progress. Exclude only this footer when the caller has
# verified that the current room is a reward room.
KOREAN_REWARD_PAGE_INDICATOR = n150_area(55, 255, 52, 35)
# Bosses can move to the far left of the viewport after a boundary detour.
# Keep the right edge clear of the party HUD, but include that left-side
# nameplate area; world_enemy() separately filters the persistent objective HUD.
KOREAN_WORLD_ENEMY_AREA = n150_area(0, 4, 865, 500)
KOREAN_WORLD_INTERACTABLE_AREA = n150_area(0, 185, 1024, 465)
KOREAN_WEEKLY_SCORE_AREA = n150_area(70, 673, 190, 60)
KOREAN_EVENT_PANEL = n150_area(620, 58, 404, 696)
KOREAN_AREAS = {
    "mode": n150_area(220, 170, 200, 238),
}
# OCR landmarks from the Korean PC capture. Coordinates are within the game viewport.
PROBES.update({
    "lobby_start": Probe(n150_area(730, 650, 270, 85), (Label("start", "", "게임 시작"),)),
    "lobby_missions": Probe(n150_area(825, 403, 190, 100), (Label("open", "", "안정적 배열"),)),
    "mission_page": Probe(n150_area(25, 32, 160, 49), (Label("open", "", "안정적 배열", ("안정적 배멸",)),)),
    "mode_page": Probe(n150_area(15, 43, 165, 42), (Label("open", "", "모드 선택"),)),
    "launch": Probe(n150_area(785, 644, 225, 88), (
        Label("start", "", "차분화 우주 가동", ("스타 랭크 모드 진입",)),
    )),
    "party": Probe(n150_area(534, 575, 270, 92), (Label("ready", "", "캐릭터 다운로드"),)),
    "world_entry": Probe(n150_area(590, 365, 310, 90), (Label("open", "", "차분화 우주"),)),
    "mask_deck": Probe(n150_area(510, 545, 250, 220), (Label("deck", "", "초기 덱 보기"),)),
    "mask_effect": Probe(n150_area(550, 180, 430, 380), (Label("effect", "", "가면 효과"),)),
    "mask_confirm": Probe(n150_area(735, 545, 280, 220), (Label("confirm", "", "확인"),)),
    "entry_warning": Probe(n150_area(130, 273, 764, 166), (
        Label("no_points", "", "균형 레벨이 현재 난이도를 대폭 초과하여 개방 재료, 적합값 및 점수를 획득할 수 없습니다",
              ("균형레벨이현재난이도를대폭초과하여개방재료적합값및점수를획득할수없습니다",)),
    )),
    "entry_confirm": Probe(n150_area(528, 405, 245, 153), (
        Label("confirm", "", "확인"),
    )),
    "mask_level_popup": Probe(n150_area(550, 335, 380, 220), (
        Label("level_up", "", "가면 레벨업 완료"),
    )),
    "mask_level_close": Probe(n150_area(345, 460, 335, 285), (
        Label("close", "", "빈 곳을 클릭해 닫기"),
    )),
    "close_popup": Probe(n150_area(395, 590, 240, 158), (
        Label("close", "", "빈 곳을 클릭해 닫기", ("빈곳올클릭해닫기",)),
    )),
    "first_clear_reward": Probe(n150_area(417, 72, 188, 54), (Label("reward", "", "첫 클리어 보상 획득"),)),
    "first_clear_close": Probe(n150_area(411, 488, 200, 61), (Label("close", "", "빈 곳을 클릭해 닫기"),)),
    "du_update_notice": Probe(n150_area(304, 255, 335, 36), (
        Label("notice", "", "차분화 우주가 업데이트되었습니다!", ("소차분화우주가업데이트되었습니다!",)),
    )),
    "du_update_close": Probe(n150_area(418, 516, 200, 64), (
        Label("close", "", "빈 곳을 클릭해 닫기", ("빈곳플클릭해닫기", "빈곳몰클릭해닫기")),
    )),
    "score_reward_popup": Probe(n150_area(32, 259, 113, 36), (Label("heading", "", "점수 보상"),)),
    "score_reward_rules": Probe(n150_area(818, 258, 99, 40), (Label("rules", "", "규칙 설명"),)),
    # On the 1024x768 Korean viewport the confirmation button is on the
    # right, around x=506..723. Keep the probe over that button; the previous
    # narrow crop ended before OCR's usual label position.
    "wish_confirm": Probe(n150_area(500, 650, 230, 90), (Label("confirm", "", "확인"),)),
    "card_confirm": Probe(n150_area(795, 635, 170, 113), (Label("confirm", "", "확인"),)),
    "shop_card_upgrade": Probe(n150_area(18, 82, 385, 63), (
        Label("upgrade", "", "[상점] 구역 1개를 지정해 레벨+2", ("상점 구역 1개를 지정해 레벨+2",)),
    )),
    "card_to_blank": Probe(n150_area(0, 0, 725, 150), (
        Label("convert", "", "구역 1개를 지정해 공백 구역으로 변경한다 이후 우주 조각 150개를 획득한다",
              ("구역 1개를 지정해 [공백] 구역으로 변경한다. 이후 우주 조각 150개를 획득한다.",)),
    )),
    "card_upgrade": Probe(n150_area(40, 82, 340, 41), (
        Label("upgrade", "", "구역 1개를 지정해 레벨+1", (
            "[전투] 구역 1개를 지정해 레벨+2", "전투 구역 1개를 지정해 레벨+2",
            "전투 구역 1개물 지정해 레벨+2",
            "[정예] 구역 1개를 지정해 레벨+1", "정예 구역 1개를 지정해 레벨+1",
            "정에 구역 1개들 지정해 레벨+1",
        )),
    )),
    # On the letterboxed 4:3 viewport, the exit sits near screen center and
    # above the stairs. The old right/lower crop sampled the workbench instead.
    "world_door": Probe(n150_area(330, 210, 390, 500), (Label("open", "", "어디로나 문"),)),
    "report_heading": Probe(n150_area(133, 233, 228, 60), (Label("report", "", "적합 레벨", ("적합 레벨>",)),)),
    "report_content": Probe(n150_area(345, 235, 311, 65), (Label("report", "", "차분화 우주 구축 내용"),)),
    "du_header": Probe(n150_area(35, 33, 116, 33), (Label("header", "", "차분화 우주"),)),
    "event_confirm": Probe(KOREAN_EVENT_PANEL, (
        Label("confirm", "", "확인"), Label("select", "", "선택"),
    )),
    "loot": Probe(n150_area(585, 385, 305, 85), (
        Label("loot", "", "진귀한 전리품", ("페진귀한전리품",)),
    )),
    "disconnect": Probe(n150_area(310, 343, 404, 82), (
        Label("disconnected", "", "서버와 연결이 끊겼습니다. 다시 로그인해 주세요",
              ("서버와 연결이 끊겼습니다 다시 로그인해 주세요",)),
        Label("other_device", "", "계정이 다른 기기에서 로그인되어 해당 기기의 접속을 강제 종료합니다"),
    )),
})
PROBES.update({
    "disconnect_confirm": Probe(n150_area(403, 430, 218, 58), (Label("confirm", "", "확인"),), True),
    "game_session": Probe(n150_area(930, 140, 94, 92), (Label("signed_in", "", "로그아웃", ("로그아무", "로그아뭇")),)),
    "game_start": Probe(n150_area(407, 602, 216, 69), (Label("start", "", "게임 시작"),)),
    "game_connect": Probe(n150_area(414, 710, 198, 48), (Label("connect", "", "클릭하여 접속"),)),
    # Saved-run continuation may first show the Express Supply claim overlay.
    "train_supply": Probe(n150_area(350, 535, 330, 115), (
        Label("claim", "", "클릭하여 오늘의 보급품 수령하기",
              ("오늘의 보급품 수령하기",)),
    )),
})
DISCONNECT_PROBE = PROBES["disconnect"]
KOREAN_AREAS.update({
    "title": n150_area(17, 39, 650, 78),
    "mask_action": n150_area(590, 430, 230, 100),
    "end_previous": n150_area(12, 340, 400, 289),
    "continue_run": n150_area(12, 340, 420, 289),
    "equation_confirm": n150_area(840, 657, 148, 72),
    "blessing_confirm": n150_area(832, 648, 148, 77),
    "curio_confirm": n150_area(845, 650, 150, 78),
    "discard_confirm": n150_area(845, 650, 150, 78),
    "talent_confirm": n150_area(385, 665, 250, 60),
    # The Korean route screen places its confirmation control in the lower
    # center-right of the bottom bar.
    "station_confirm": n150_area(490, 635, 250, 113),
    "station_1": n150_area(345, 374, 111, 181),
    "station_2": n150_area(480, 374, 128, 181),
    "station_3": n150_area(624, 374, 124, 181),
    "settlement_action": n150_area(280, 633, 470, 100),
    "settlement_result": n150_area(135, 230, 240, 144),
})

# Screen-local matches for the Korean PC layout.
VERIFIED_KOREAN = {
    "title": {"mask", "equation", "blessing", "curio", "discard_curio", "wish", "next_station", "event", "station_card",
              "shop", "workbench", "talent"},
    "stage": {"plane_1", "plane_2", "plane_3", "battle", "elite", "wealth", "event", "forge", "shop",
              "boss", "reward", "rest", "abnormal", "blank"},
    "mode": {"normal", "cycle"},
    "end_previous": {"end_run"},
    "continue_run": {"continue"},
    "mask_action": {"choose_mask"},
    "settlement_action": {"return_main"},
    "settlement_result": {"success", "interrupted"},
    "disconnect_confirm": {"confirm"},
    "discard_confirm": {"discard"},
    "game_session": {"signed_in"},
    "game_start": {"start"},
    "game_connect": {"connect"},
    "du_header": {"header"},
    "world_door": {"open"},
    "report_heading": {"report"},
    "report_content": {"report"},
    "first_clear_reward": {"reward"},
    "first_clear_close": {"close"},
    "du_update_notice": {"notice"},
    "du_update_close": {"close"},
    "score_reward_popup": {"heading"},
    "score_reward_rules": {"rules"},
    "talent_confirm": {"confirm"},
    **{group: {label.id for label in PROBES[group].labels} for group in (
        "lobby_start", "lobby_missions", "mission_page", "mode_page", "launch", "party", "world_entry",
        "mask_deck", "mask_effect", "mask_confirm", "entry_warning", "entry_confirm", "close_popup", "wish_confirm", "card_confirm", "card_to_blank", "card_upgrade", "event_confirm", "loot", "disconnect",
        "equation_confirm", "blessing_confirm", "curio_confirm", "station_confirm", "shop_card_upgrade",
        "mask_level_popup", "mask_level_close",
        "train_supply",
    )},
    **{f"station_{index}": {"battle", "elite", "event", "reward", "wealth", "shop", "forge", "boss", "rest", "abnormal", "blank"}
       for index in range(1, 4)},
}

# Short tokens only become actionable alongside an independently recognized screen.
KOREAN_GUARDS = {
    "first_clear_close": ("first_clear_reward", "reward"),
    "du_update_close": ("du_update_notice", "notice"),
    "disconnect_confirm": ("disconnect", "disconnected"),
    "game_start": ("game_session", "signed_in"),
    "game_connect": ("game_session", "signed_in"),
    "mask_level_close": ("mask_level_popup", "level_up"),
    "mask_confirm": ("mask_deck", "deck"),
    "entry_confirm": ("entry_warning", "no_points"),
    "equation_confirm": ("title", "equation"),
    "blessing_confirm": ("title", "blessing"),
    "curio_confirm": ("title", "curio"),
    "discard_confirm": ("title", "discard_curio"),
    "wish_confirm": ("title", "wish"),
    "talent_confirm": ("title", "talent"),
    "station_confirm": ("title", "next_station"),
    "card_confirm": ("title", "station_card"),
    "discard_confirm": ("title", "discard_curio"),
    "event_confirm": ("title", "event"),
}


MIN_CONFIDENCE = 0.80
GENERIC_KOREAN = {"확인", "선택", "취소", "닫기", "나가기", "계속", "버리기", "돌아가기"}
PROGRESS = r"[（(]\s*(\d+)\s*/\s*(13|17|20)\s*[)）]"
ZH_STAGE = re.compile(PROGRESS + r"\s*第\s*([一二三])\s*位面(?:\s*[-—－]\s*(.+))?")
KO_STAGE = re.compile(r"(?:1?(?:\[|\())?([0-9]{1,2})/(113|13|17|20)[\])/]?((?:제[123]차원))[-—－]?(.+)")


def compact(text):
    return normalize(text).replace(" ", "")


def korean_label(group, label, registry):
    row = registry.get(f"du.{group}.{label.id}", {})
    if (row.get("status") == "verified" and row.get("zh_CN") == label.zh
            and isinstance(row.get("ko_KR"), str) and compact(row["ko_KR"])):
        return compact(row["ko_KR"]), True
    return compact(label.candidate), label.id in VERIFIED_KOREAN.get(group, ())



def korean_match(group, probe, rows, registry, *, only=None, guarded=False):
    """Return a status and exact OCR hits, including blocked and pending hits."""
    hits = []
    labels = [(label, *korean_label(group, label, registry)) for label in probe.labels]
    for index, (_, (text, confidence)) in enumerate(rows):
        token = compact(text).lstrip("•·※.~×\x60:")
        if group in {"launch", "world_entry"}:
            token = re.sub(r"[\[\]「」『』]", "", token)
        for label, expected, verified in labels:
            match_token = token
            if group == "mode" and label.id == "normal":
                # OCR can prepend multiple decorative symbols from the mode card.
                # Strip only those symbols for this screen-local label.
                match_token = re.sub(r"^[+-]+", "", token)
            # Variants are exact alternatives for the same screen-local label.
            if match_token != expected and match_token not in map(compact, label.variants):
                continue
            if (sum(char.isalnum() for char in token) < 3 or token in GENERIC_KOREAN) and not guarded:
                status = "unsafe_label"
            elif not confidence >= MIN_CONFIDENCE:
                status = "low_confidence"
            else:
                status = "matched" if verified else "candidate"
            hits.append({"id": label.id, "row": index, "status": status})

    if group in {"mode", "title", "settlement_action", "event_confirm"} and only is not None:
        # The same menu can legitimately show both modes. A shared spelling or
        # a second position for the requested mode is still ambiguous.
        requested_rows = {hit["row"] for hit in hits if hit["id"] == only}
        hits = [hit for hit in hits if hit["row"] in requested_rows]
    if len(hits) > 1:
        return "ambiguous", hits
    return (hits[0]["status"] if hits else "missing"), hits


def area_in_viewport(area, viewport):
    left, top, width, height = viewport
    x, y, w, h = area
    return left + x * width, top + y * height, w * width, h * height


def korean_viewport(screenshot):
    # Portrait desktop windows letterbox the 4:3 game viewport vertically.
    # Window chrome can shift that viewport away from the mathematical center,
    # so locate the actual non-black band rather than sampling assumed edges.
    width, height = screenshot.size
    if height > width * 1.2:
        import numpy as np

        center = np.asarray(
            screenshot.crop((width // 4, 0, width * 3 // 4, height)).convert("L"),
            dtype=np.uint8,
        )
        # The game viewport can begin with a dark sky. A higher threshold finds
        # the first bright HUD row instead and crops the stage header away.
        active_rows = np.flatnonzero(center.mean(axis=1) > 2)
        if active_rows.size:
            top, bottom = int(active_rows[0]), int(active_rows[-1]) + 1
            viewport_height = bottom - top
            if (top >= 4 and height - bottom >= 4
                    and 0.60 * width <= viewport_height <= 0.90 * width):
                return 0, top / height, 1, viewport_height / height
        else:
            # Blank replay/test frames carry no pixels from which to infer the
            # offset; retain the known 4:3 fallback for those frames.
            viewport_height = round(width * 3 / 4)
            top = (height - viewport_height) // 2
            return 0, top / height, 1, viewport_height / height
    return 0, 0, 1, 1


def korean_launch_button_center(screenshot):
    """Locate the teal launch pill when its small Korean label is missed by OCR."""
    if screenshot is None or not hasattr(screenshot, "convert"):
        return None
    import cv2
    import numpy as np

    viewport = korean_viewport(screenshot)
    x, y, width, height = area_in_viewport(PROBES["launch"].area, viewport)
    image_width, image_height = screenshot.size
    x0, y0 = round(x * image_width), round(y * image_height)
    x1, y1 = round((x + width) * image_width), round((y + height) * image_height)
    if x1 <= x0 or y1 <= y0:
        return None
    rgb = np.asarray(screenshot.crop((x0, y0, x1, y1)).convert("RGB"))
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    # The launch control has a turquoise outline and play icon. Restrict the
    # search to its known button probe and require one long, thin component;
    # nearby HUD accents and round character portraits cannot satisfy this.
    mask = cv2.inRange(hsv, np.array((75, 60, 80)), np.array((110, 255, 255)))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 3), np.uint8))
    count, _, stats, centers = cv2.connectedComponentsWithStats(mask, 8)
    candidates = []
    for index in range(1, count):
        bx, by, bw, bh, area = map(int, stats[index])
        if (bw >= 0.65 * (x1 - x0) and 0.08 * (y1 - y0) <= bh <= 0.40 * (y1 - y0)
                and bw / max(1, bh) >= 6 and area >= 100
                and 0.25 * (y1 - y0) <= centers[index][1] <= 0.85 * (y1 - y0)):
            candidates.append((area, int(round(x0 + centers[index][0])),
                               int(round(y0 + centers[index][1]))))
    if len(candidates) != 1:
        return None
    _, center_x, center_y = candidates[0]
    return center_x, center_y


def korean_sleeping_door_visual_marker(screenshot, door_candidate=None):
    """Detect the paired golden Z marks above a sleeping door when OCR drops them."""
    if screenshot is None or not hasattr(screenshot, "convert"):
        return False
    import cv2
    import numpy as np

    viewport = korean_viewport(screenshot)
    image = np.asarray(screenshot.convert("RGB"))
    height, width = image.shape[:2]
    left, top, view_width, view_height = viewport
    x0, y0 = round(left * width), round(top * height)
    x1 = round((left + view_width) * width)
    y1 = round((top + view_height) * height)
    if x1 <= x0 or y1 <= y0:
        return False
    hsv = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_RGB2HSV)
    gold = cv2.inRange(hsv, np.array((12, 110, 125)), np.array((48, 255, 255)))
    view_width_px, view_height_px = view_width * width, view_height * height
    view_pixels = view_width_px * view_height_px
    edge_door_bounds = None
    if door_candidate:
        try:
            (door_left, door_top), (door_right, _door_bottom) = door_candidate
            left_edge = door_left <= 0.02 * width and 0 < door_right <= 0.22 * width
            right_edge = door_right >= 0.98 * width and door_left >= 0.78 * width
            if (left_edge or right_edge) and 0.25 * height <= door_top <= 0.90 * height:
                edge_door_bounds = door_left, door_top, door_right
        except (TypeError, ValueError):
            edge_door_bounds = None

    # A large closing kernel joins the two Zs when the camera approaches the
    # door. Keep the existing close-up detector, and also inspect a small-kernel
    # mask so the two marks remain independently measurable after a camera turn.
    for close_size in (9, 3):
        marker_mask = cv2.morphologyEx(
            gold, cv2.MORPH_CLOSE, np.ones((close_size, close_size), np.uint8),
        )
        _, components, stats, _ = cv2.connectedComponentsWithStats(marker_mask)
        candidates = []
        for component, (x, y, box_width, box_height, area) in enumerate(stats[1:], 1):
            center_x = (x + box_width / 2) / view_width_px
            center_y = (y + box_height / 2) / view_height_px
            area_ratio = area / max(1, view_pixels)
            if edge_door_bounds:
                door_left, door_top, door_right = edge_door_bounds
                glyph_center_x = x0 + x + box_width / 2
                glyph_bottom = y0 + y + box_height
                aligned_above_door = (
                    door_left - 0.06 * width <= glyph_center_x <= door_right + 0.06 * width
                    and 0.04 * height <= door_top - glyph_bottom <= 0.40 * height
                )
                compact_z = (
                    area >= 250 and 0.55 <= box_width / max(1, box_height) <= 1.8
                    and 0.035 * width <= box_width <= 0.12 * width
                    and 0.035 * height <= box_height <= 0.12 * height
                )
                if compact_z and aligned_above_door:
                    return True
            height_is_bounded = (
                box_height <= 0.18 * view_height_px
                or (y <= 2 and box_height <= 0.20 * view_height_px)
            )
            if (area < 180 or area_ratio > 0.02
                    or not 0.18 <= center_x <= 0.58
                    or not 0.015 <= center_y <= 0.34
                    or box_width < 0.018 * view_width_px
                    or box_height < 0.018 * view_height_px
                    or box_width > 0.20 * view_width_px
                    or not height_is_bounded):
                continue

            glyph = components[y:y + box_height, x:x + box_width] == component
            top_quarter, _, _, bottom_quarter = np.array_split(glyph, 4)
            diagonal_rows = 0
            for row in np.linspace(0.20, 0.80, 9):
                row_index = min(box_height - 1, max(0, round(row * (box_height - 1))))
                diagonal_x = round((1 - row) * (box_width - 1))
                radius = max(1, round(0.16 * box_width))
                if glyph[row_index, max(0, diagonal_x - radius):
                          min(box_width, diagonal_x + radius + 1)].any():
                    diagonal_rows += 1
            diagonal_z = diagonal_rows >= 6
            full_glyph = (
                box_height <= 2.2 * box_width
                and 0.80 <= box_width / max(1, box_height) <= 1.8
                and diagonal_z
                and np.count_nonzero(top_quarter.any(axis=0)) >= 0.55 * box_width
                and np.count_nonzero(bottom_quarter.any(axis=0)) >= 0.55 * box_width
            )
            clipped_upper_glyph = (
                y <= 0.03 * view_height_px and 0.18 <= center_x <= 0.42
                and 0.035 * view_width_px <= box_width <= 0.20 * view_width_px
                and 0.035 * view_height_px <= box_height <= 0.20 * view_height_px
                # A horizontal gold awning clipped by the top edge can satisfy
                # the size and diagonal-row checks. Sleeping-door Z marks stay
                # compact, even when their upper edge is outside the viewport.
                and 0.70 <= box_width / max(1, box_height) <= 1.8
            )
            compact_lower_glyph = (
                0.23 <= center_x <= 0.55 and 0.16 <= center_y <= 0.36
                and 0.02 * view_width_px <= box_width <= 0.08 * view_width_px
                and 0.025 * view_height_px <= box_height <= 0.08 * view_height_px
                # Narrow vertical gold signs can sit below round wall art and
                # mimic the marker's two-piece layout. The actual lower Z stays
                # roughly square in saved Korean DU views.
                and 0.80 <= box_width / max(1, box_height) <= 1.8
                and diagonal_z
            )
            # After the character backs away, the upper Z is fully visible and
            # no longer touches the viewport edge. Its large bounded shape plus
            # a lower compact Z confirms the same sleeping-door marker.
            unclipped_upper_glyph = (
                0.18 <= center_x <= 0.58 and 0.04 <= center_y <= 0.25
                and box_width >= 0.03 * view_width_px
                and box_height >= 0.035 * view_height_px
                and diagonal_z
            )
            if full_glyph or clipped_upper_glyph or compact_lower_glyph or unclipped_upper_glyph:
                candidates.append((center_x, center_y, box_width, box_height,
                                   clipped_upper_glyph, compact_lower_glyph,
                                   unclipped_upper_glyph))

        if any(
            0.025 <= lower_y - upper_y <= (0.30 if upper_clipped else 0.19)
            and -0.005 <= lower_x - upper_x <= 0.20
            and (upper_width >= 0.035 * view_width_px
                 or upper_height >= 0.03 * view_height_px)
            and ((lower_width >= 0.025 * view_width_px
                  or lower_height >= 0.035 * view_height_px)
                 or (upper_clipped and lower_compact))
            for (upper_x, upper_y, upper_width, upper_height,
                 upper_clipped, _, upper_unclipped) in candidates
            for (lower_x, lower_y, lower_width, lower_height,
                 _, lower_compact, _) in candidates
            if lower_y > upper_y and (upper_clipped or upper_unclipped)
        ):
            return True
    return False

def korean_question_marker(screenshot, viewport=None):
    """Locate a large, bright yellow circular question marker in a Korean DU room."""
    if screenshot is None or not hasattr(screenshot, "crop"):
        return None
    import cv2
    import numpy as np

    viewport = viewport or korean_viewport(screenshot)
    left, top, width, height = area_in_viewport((0, 0, 1, 1), viewport)
    image_width, image_height = screenshot.size
    x0, y0 = round(left * image_width), round(top * image_height)
    x1, y1 = round((left + width) * image_width), round((top + height) * image_height)
    frame = np.asarray(screenshot.crop((x0, y0, x1, y1)).convert("RGB"))
    hsv = cv2.cvtColor(frame, cv2.COLOR_RGB2HSV)
    hue, saturation, value = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    # Saturated orange wall art (such as the cat mural) can form a large,
    # nearly round component. Keep the lower bound in the yellow range so it
    # cannot be mistaken for the world-event marker.
    yellow = ((hue >= 20) & (hue <= 40) & (saturation >= 100) & (value >= 150)).astype("uint8")
    _, labels, components, _ = cv2.connectedComponentsWithStats(yellow)
    view_width, view_height = x1 - x0, y1 - y0
    candidates = []
    for component_id, (bx, by, bw, bh, area) in enumerate(components[1:], start=1):
        ratio = bw / max(1, bh)
        # The fixed top-right HUD has bright yellow circular icons. They can
        # form orb-sized components, so ignore a candidate centered in that
        # overlay region before treating it as a world-space event marker.
        center_x, center_y = bx + bw / 2, by + bh / 2
        if center_x >= 0.72 * view_width and center_y <= 0.18 * view_height:
            continue
        # The orb may be far away, partly hidden by a prop, or clipped by the
        # camera. Its yellow face remains a compact near-round component.
        if (0.045 * view_width <= bw <= 0.60 * view_width
                and 0.065 * view_height <= bh <= 0.90 * view_height
                # Small components touching a viewport edge are often scenery
                # fragments. Keep large, orb-sized clipped markers supported.
                and (
                    not (bx <= 1 or by <= 1 or bx + bw >= view_width - 1
                         or by + bh >= view_height - 1)
                    or (bw >= 0.18 * view_width and bh >= 0.20 * view_height
                        and area >= 0.04 * view_width * view_height)
                )
                # Decorative gold door trim and signs can be large and bright,
                # but their connected components are usually elongated. A
                # complete world marker is approximately round; edge-clipped
                # markers use the separate branch below.
                and 0.70 <= ratio <= 1.55
                and area >= 0.0015 * view_width * view_height
                # Decorative arches can enclose a face and form an orb-sized
                # component; require enough yellow fill to reject those murals.
                and area / max(1, bw * bh) >= 0.29):
            component = (labels[by:by + bh, bx:bx + bw] == component_id).astype("uint8")
            contours, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            perimeter = sum(cv2.arcLength(contour, True) for contour in contours)
            circularity = 4 * np.pi * area / max(1, perimeter * perimeter)
            # Bright poster illustrations can satisfy the color, size, and box
            # fill checks while being a tall irregular patch. The world marker
            # is a compact orb, so require a modest roundness floor.
            if circularity < 0.25:
                continue
            candidates.append((int(area), ((x0 + int(bx), y0 + int(by)),
                                           (x0 + int(bx + bw), y0 + int(by + bh)))))
        # The orb can be so close that the camera clips most of its left or
        # right edge. Allow a tall edge-clipped yellow mass, while requiring a
        # large area and dimensions that exclude ordinary HUD decorations.
        elif ((bx <= 1 or bx + bw >= view_width - 1)
              and 0.18 * view_width <= bw <= 0.48 * view_width
              and 0.55 * view_height <= bh <= 0.98 * view_height
              and 0.20 <= ratio <= 0.65
              and area >= 0.04 * view_width * view_height):
            candidates.append((int(area), ((x0 + int(bx), y0 + int(by)),
                                           (x0 + int(bx + bw), y0 + int(by + bh)))))
    candidates.sort(reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0][0] < 1.4 * candidates[1][0]):
        return None
    return candidates[0][1]


def korean_roaring_coffin_center(image):
    """Locate the elite's gold arm blades and red claws below its fixed nameplate."""
    from PIL import Image

    if not isinstance(image, Image.Image):
        return None
    import cv2
    import numpy as np

    width, height = image.size
    x, y, w, h = area_in_viewport((0.12, 0.18, 0.86, 0.55), korean_viewport(image))
    cropped = image.crop((round(x * width), round(y * height),
                          round((x + w) * width), round((y + h) * height)))
    rgb = np.asarray(cropped.convert("RGB"))
    hue, saturation, value = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV).transpose(2, 0, 1)
    gold = (hue >= 16) & (hue <= 34) & (saturation >= 77) & (value >= 145)
    claws = ((hue <= 8) | (hue >= 165)) & (saturation >= 100) & (value >= 113)
    rows, columns = gold.shape
    if not rows or not columns:
        return None

    _, _, boxes, centers = cv2.connectedComponentsWithStats(gold.astype(np.uint8), 8)
    blades = []
    for (_, _, bw, bh, area), (cx, cy) in zip(boxes[1:], centers[1:]):
        if not (area >= rows * columns * 0.00016 and bh >= rows * 0.025
                and bh >= bw * 0.95 and bh < rows * 0.43):
            continue
        left = max(0, round(cx - columns * 0.065))
        right = min(columns, round(cx + columns * 0.065))
        top = min(rows, round(cy + bh * 0.30))
        bottom = min(rows, round(cy + bh * 2.8))
        if np.count_nonzero(claws[top:bottom, left:right]) >= max(12, area * 0.10):
            blades.append((cx, cy, bh, area))

    matches = []
    for i, (lx, ly, lh, la) in enumerate(blades):
        for rx, ry, rh, ra in blades[i + 1:]:
            if (columns * 0.065 <= abs(rx - lx) <= columns * 0.33
                    and abs(ry - ly) <= max(lh, rh) * 0.70
                    and min(lh, rh) >= max(lh, rh) * 0.48):
                matches.append((min(la, ra), (lx + rx) / (2 * columns)))
    viewport_left, _, viewport_width, _ = korean_viewport(image)
    if not matches:
        edge_candidates = []
        for blade_x, _, _, area in blades:
            relative_x = (x + blade_x / columns * w - viewport_left) / viewport_width
            if relative_x <= 0.25 or relative_x >= 0.75:
                edge_candidates.append((area, relative_x))
        if not edge_candidates:
            return None
        return max(edge_candidates)[1]
    center = max(matches)[1]
    return (x + center * w - viewport_left) / viewport_width


def korean_boss_target_marker(screenshot, viewport=None):
    """Locate the red skull direction marker used for a distant boss objective."""
    if screenshot is None or not hasattr(screenshot, "crop"):
        return None
    import cv2
    import numpy as np

    viewport = viewport or korean_viewport(screenshot)
    left, top, width, height = area_in_viewport((0, 0, 1, 1), viewport)
    image_width, image_height = screenshot.size
    x0, y0 = round(left * image_width), round(top * image_height)
    x1, y1 = round((left + width) * image_width), round((top + height) * image_height)
    rgb = np.asarray(screenshot.crop((x0, y0, x1, y1)).convert("RGB"))
    red, green, blue = rgb.transpose(2, 0, 1).astype(np.int16)
    mask = ((red >= 160) & (red - green >= 70) & (red - blue >= 70)).astype(np.uint8)
    height_px, width_px = mask.shape
    # A real target arrow can touch the horizontal laser boundary. Remove the
    # broad laser rows before connected-component analysis so the arrow above
    # it remains detectable instead of being merged into a panoramic bar.
    red_band_rows = np.flatnonzero(mask.sum(axis=1) >= max(60, int(0.12 * width_px)))
    marker_mask = mask.copy()
    if red_band_rows.size:
        marker_mask[red_band_rows, :] = 0
    count, _, stats, centers = cv2.connectedComponentsWithStats(marker_mask, 8)
    candidates = []
    for index in range(1, count):
        x, y, box_width, box_height, area = map(int, stats[index])
        center_x, center_y = centers[index]
        # Large wall murals can contain isolated skull-like red flecks that
        # individually fit the marker dimensions. A real direction marker is
        # sparse; reject components embedded in a dense patch of red scenery.
        pad_x, pad_y = max(48, width_px // 12), max(64, height_px // 12)
        patch = marker_mask[max(0, int(center_y) - pad_y):min(height_px, int(center_y) + pad_y + 1),
                            max(0, int(center_x) - pad_x):min(width_px, int(center_x) + pad_x + 1)]
        if patch.size and float(patch.mean()) > 0.35:
            continue
        if (area >= 160 and 20 <= box_width <= 90 and 22 <= box_height <= 110
                and 0.45 <= box_width / box_height <= 1.50
                # Live 4/13 captures place the objective skull beside the
                # character around mid-screen; the prior top-only band missed it.
                and 0.20 * height_px <= center_y <= 0.85 * height_px
                ):
            candidates.append((area, center_x / width_px, center_y / height_px))
    if not candidates:
        return None
    # Red lettering on a billboard can split into multiple skull-sized
    # components. A direction marker is a single icon; reject a tight,
    # horizontally aligned cluster rather than steering toward wall art.
    for index, (_, center_x, center_y) in enumerate(candidates):
        for _, other_x, other_y in candidates[index + 1:]:
            if abs(center_x - other_x) <= 0.055 and abs(center_y - other_y) <= 0.06:
                return None
    return max(candidates)[1]


def rows_in_area(rows, resolution, area):
    width, height = resolution
    x, y, w, h = area
    return [
        row for row in rows
        if all(x * width <= px <= (x + w) * width and y * height <= py <= (y + h) * height
               for px, py in row[0])
    ]


@lru_cache(maxsize=2)
def _battle_template(path):
    import cv2
    from utils.image_utils import ImageUtils

    return ImageUtils.read_image("./assets/images/" + path, cv2.IMREAD_GRAYSCALE)


def _classify_korean_auto_button(colors, score, *, contrast=False):
    import cv2

    hsv = cv2.cvtColor(colors, cv2.COLOR_RGB2HSV)
    value = hsv[:, :, 2]
    if contrast:
        raised = cv2.subtract(value, cv2.GaussianBlur(value, (7, 7), 0))
        bright = (raised >= max(12, np.percentile(raised, 85))) & (value >= 100)
    else:
        bright = value >= 155
        if np.count_nonzero(bright) < value.size * 0.12 and score >= 0.75:
            bright = value >= max(75, np.percentile(value, 85))
    if np.count_nonzero(bright) < value.size * 0.12:
        return None
    hues = hsv[bright]
    gold = np.mean((hues[:, 0] >= 12) & (hues[:, 0] <= 43) & (hues[:, 1] > 65))
    if gold >= 0.32:
        return True
    if contrast:
        # On a blue background the icon strokes are visible even when raw
        # template correlation is low. Require both a strong shaped match
        # and a predominantly neutral, non-gold stroke before toggling.
        if gold < 0.10 and np.mean(hues[:, 1] < 55) >= 0.90:
            return False
    else:
        neutral = np.mean(hues[:, 1] < 45)
        blue = np.mean((hues[:, 0] >= 95) & (hues[:, 0] <= 115) & (hues[:, 1] >= 65))
        cool = np.mean((hues[:, 0] >= 90) & (hues[:, 0] <= 135) & (hues[:, 1] >= 25))
        # DU's auto toggle can render with a blue patterned background that
        # dilutes the neutral icon strokes. Keep the shaped match and absence
        # of gold as guards while allowing the low-saturation blue strokes
        # seen in the actual Korean battle HUD to identify off.
        if (neutral >= 0.80
                or (score >= 0.70 and gold < 0.10 and neutral >= 0.30)
                or (score >= 0.75 and gold < 0.10 and blue >= 0.78)
                or (score >= 0.68 and gold < 0.10 and cool >= 0.85)):
            return False
    return None


def korean_reward_card_sample(image):
    from PIL import Image
    import numpy as np

    if not isinstance(image, Image.Image):
        return None
    width, height = image.size
    viewport = korean_viewport(image)
    x, y, w, h = area_in_viewport(n150_area(190, 247, 636, 138), viewport)
    cards = image.crop((int(x * width), int(y * height), int((x + w) * width), int((y + h) * height)))
    return np.asarray(cards.convert("L").resize((64, 24)), dtype=np.int16)


def korean_reward_cards_visible(image):
    """Confirm the blue card panels are present before using a fixed card target."""
    from PIL import Image
    import cv2
    import numpy as np

    if not isinstance(image, Image.Image):
        return False
    viewport = korean_viewport(image)
    width, height = image.size
    panels = (
        n150_area(150, 245, 215, 110),
        n150_area(404, 245, 216, 110),
        n150_area(659, 245, 215, 110),
    )
    visible = 0
    for panel in panels:
        x, y, w, h = area_in_viewport(panel, viewport)
        crop = image.crop((round(x * width), round(y * height),
                           round((x + w) * width), round((y + h) * height)))
        hsv = cv2.cvtColor(np.asarray(crop.convert("RGB")), cv2.COLOR_RGB2HSV)
        blue = ((hsv[:, :, 0] >= 90) & (hsv[:, :, 0] <= 165)
                & (hsv[:, :, 1] >= 35) & (hsv[:, :, 2] >= 45))
        if float(blue.mean()) >= 0.25:
            visible += 1
    return visible >= 2


def korean_boss_view_sample(image):
    from PIL import Image
    import numpy as np

    if not isinstance(image, Image.Image):
        return None
    width, height = image.size
    viewport = korean_viewport(image)
    boxes = (n150_area(253, 115, 160, 405), n150_area(625, 115, 226, 405))
    samples = []
    for box in boxes:
        x, y, w, h = area_in_viewport(box, viewport)
        region = image.crop((int(x * width), int(y * height), int((x + w) * width), int((y + h) * height)))
        samples.append(np.asarray(region.convert("L").resize((32, 48)), dtype=np.int16))
    return np.concatenate(samples, axis=1)


def korean_boundary_ahead(image, *, target_x=None):
    from PIL import Image
    import numpy as np

    if not isinstance(image, Image.Image):
        return False
    # A laser counts as ahead only when it crosses the narrow lane to the
    # tracked exit. Side beams beside an open gap must not trigger endless
    # sidestepping.
    viewport = korean_viewport(image)
    width, height = image.size
    center = 512
    if target_x is not None:
        center = round((target_x / width - viewport[0]) / viewport[2] * 1024)
    center = min(992, max(32, center))
    x, y, w, h = area_in_viewport(n150_area(center - 32, 180, 64, 310), viewport)
    crop = image.crop((int(x * width), int(y * height), int((x + w) * width), int((y + h) * height)))
    red, green, blue = np.asarray(crop.convert("RGB"), dtype=np.int16).transpose(2, 0, 1)
    warning = (red >= 180) & (red - green >= 140) & (red - blue >= 100)
    # Warning stripes can be pale or partly occluded, so the centered lane may
    # contain less than one fifth red pixels per row. Require a short, sustained
    # horizontal run and measure density inside that run, excluding scenery
    # above and below it.
    rows = warning.mean(axis=1) >= 0.10
    edges = np.flatnonzero(np.diff(np.r_[False, rows, False]))
    max_height = max(3, round(crop.height * 0.08))
    for start, end in zip(edges[::2], edges[1::2]):
        if 3 <= end - start <= max_height:
            band = warning[start:end]
            covered_columns = np.count_nonzero(np.any(band, axis=0))
            if (float(band.mean()) >= 0.10
                    and covered_columns >= round(crop.width * 0.25)):
                return True
    return False


def korean_battle_controls(image):
    """Return (combat HUD visible, auto state), with None for uncertain state."""
    import cv2
    import numpy as np

    if not hasattr(image, "crop"):
        return False, None
    viewport = korean_viewport(image)
    x, y, w, h = area_in_viewport(n150_area(910, 9, 114, 47), viewport)
    width, height = image.size
    strip = np.asarray(image.crop((int(x * width), int(y * height),
                                 int((x + w) * width), int((y + h) * height))).convert("RGB"))
    gray = cv2.cvtColor(strip, cv2.COLOR_RGB2GRAY)
    pause = _battle_template("purefiction/battle_pause.png")
    glyph = _battle_template("screen/currency_wars/s2_auto_button.png")
    if pause is None or glyph is None:
        return False, None

    def highlights(values):
        return cv2.subtract(values, cv2.GaussianBlur(values, (7, 7), 0))

    def match(template, region, scales, *, contrast=False):
        if contrast:
            region = highlights(region)
        best = 0, (0, 0), template.shape, 1.0
        for scale in scales:
            scaled = cv2.resize(template, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            if scaled.shape[0] > region.shape[0] or scaled.shape[1] > region.shape[1]:
                continue
            if contrast:
                scaled = highlights(scaled)
            _, score, _, point = cv2.minMaxLoc(cv2.matchTemplate(region, scaled, cv2.TM_CCOEFF_NORMED))
            if score > best[0]:
                best = score, point, scaled.shape, scale
        return best


    unit = height * viewport[3] / 768
    split = int(gray.shape[1] * 0.58)
    pause_score, (pause_x, pause_y), _, scale = match(
        pause, gray[:, split:], tuple(unit * value for value in (0.45, 0.5, 0.55, 0.65, 0.72, 0.8)))
    if pause_score < 0.86:
        return False, None
    pause_x += split
    left = max(0, pause_x - int(67 * unit))
    right = max(left, pause_x - int(22 * unit))
    top = max(0, pause_y - int(7 * unit))
    bottom = min(len(gray), pause_y + int(20 * unit))
    region = gray[top:bottom, left:right]
    scales = tuple(scale * value for value in (0.85, 0.95, 1.05, 1.15, 1.25, 1.35))

    def classify(location, shape, score, *, contrast=False):
        gx, gy = location
        gh, gw = shape
        colors = strip[top + gy:top + gy + gh, left + gx:left + gx + gw]
        return _classify_korean_auto_button(colors, score, contrast=contrast)

    score, point, shape, _ = match(glyph, region, scales)
    if score >= 0.68:
        state = classify(point, shape, score)
        if state is not None:
            return True, state
    if pause_score >= 0.92:
        score, point, shape, _ = match(glyph, region, scales, contrast=True)
        if score >= 0.75:
            return True, classify(point, shape, score, contrast=True)
    return True, None


class KoreanFrame:
    """Read multiple probes from one capture before making a decision."""

    def __init__(self, auto, *, capture=True, areas=()):
        self.auto = auto
        if capture:
            auto.take_screenshot()
        self.image = auto.screenshot
        self.resolution = self.image.size
        self.viewport = korean_viewport(self.image)
        if areas:
            width, height = self.resolution
            regions = []
            for area in areas:
                x, y, w, h = area_in_viewport(area, self.viewport)
                regions.append((int(x * width), int(y * height),
                                int((x + w) * width), int((y + h) * height)))
            auto.perform_ocr(regions=regions)
        else:
            auto.perform_ocr()
        self.rows = auto.ocr_result
        self.registry = strings()

    def in_area(self, area):
        return rows_in_area(self.rows, self.resolution, area_in_viewport(area, self.viewport))

    def find(self, group, only=None):
        probe = PROBES[group]
        rows = self.in_area(KOREAN_AREAS.get(group, probe.area))
        guard = KOREAN_GUARDS.get(group)
        if group == "card_confirm":
            guarded = bool(self.find("title", "station_card") or self.station_card_replacement_kind)
        elif group == "event_confirm":
            guarded = self.is_event()
        elif group == "station_confirm":
            guarded = self.is_route_selection()
        else:
            guarded = bool(guard and self.find(*guard))
        if group.startswith("station_") and group[-1].isdigit():
            guarded = self.is_route_selection()
        if group == "title" and only == "event":
            guarded = bool(self.find("du_header"))
        if guard and not guarded:
            return None
        status, hits = korean_match(group, probe, rows, self.registry, only=only, guarded=guarded)
        if status == "missing" and group == "title" and only in (None, "blessing"):
            # The full-width skill-tree prompt can extend beyond the title probe.
            headings = [box for box, (text, confidence) in self.in_area(n150_area(17, 39, 220, 78))
                        if compact(text) == "축복선택" and confidence >= MIN_CONFIDENCE]
            if any(re.search(r"(?:정예적처치|일반적처치|적처치)[!！]?축복\d+회선택가능", compact(text))
                   and score >= MIN_CONFIDENCE for _box, (text, score) in self.rows):
                return "blessing", None
            if len(headings) == 1:
                return "blessing", self.auto.calculate_text_position(headings[0], relative=False)
        if status == "matched":
            hit = hits[0]
            if only is None or hit["id"] == only:
                return hit["id"], self.auto.calculate_text_position(rows[hit["row"]][0], relative=False)
        if status == "missing" and group == "launch" and only in (None, "start"):
            center = korean_launch_button_center(self.image)
            if center:
                return "start", center
        return None

    def is_equation_archive(self):
        """Recognize the full-screen equation archive, not equation selection."""
        def contains(area, expected):
            return any(
                expected in compact(text) and confidence >= MIN_CONFIDENCE
                for _, (text, confidence) in self.in_area(area)
            )

        # The archive has a distinctive layout: its header, both equation
        # counters, and the two column headings. Reward selection lacks it.
        return (
            contains(n150_area(35, 25, 180, 45), "차분화우주")
            and contains(n150_area(65, 78, 125, 34), "전개완료")
            and contains(n150_area(165, 78, 110, 34), "미전개")
            and contains(n150_area(70, 115, 245, 35), "전개한방정식")
            and contains(n150_area(775, 115, 235, 35), "미전개방정식")
        )

    def is_route_selection(self):
        label = next(label for label in PROBES["title"].labels if label.id == "next_station")
        heading, verified = korean_label("title", label, self.registry)
        header = self.in_area(n150_area(0, 0, 490, 124))
        if verified and any(compact(text).lstrip("•·※.") == heading and score >= MIN_CONFIDENCE
               for _, (text, score) in header):
            return True

        # The route-choice screen can have a clear instruction but a clipped
        # heading/action label. Combine that instruction with either its action
        # bar or reroll control so it is still handled instead of stalling in
        # the previous room.
        recruitment_instruction = any(
            compact(text) == "채용단계구역을선택하세요" and score >= MIN_CONFIDENCE
            for _, (text, score) in self.in_area(n150_area(200, 55, 625, 75))
        )
        if recruitment_instruction:
            deck_view = any(
                compact(text) == "덱보기" and score >= MIN_CONFIDENCE
                for _, (text, score) in self.in_area(n150_area(850, 0, 174, 115))
            )
            station_names = set()
            for label in STATIONS:
                expected, verified = korean_label("station_1", label, self.registry)
                if verified:
                    station_names.update((expected, *map(compact, label.variants)))
            card_rows = [
                box for box, (text, score) in self.in_area(n150_area(130, 330, 770, 240))
                if score >= MIN_CONFIDENCE and compact(text) in station_names
            ]
            centers = []
            width = self.resolution[0] * self.viewport[2]
            for box in card_rows:
                center = sum(point[0] for point in box) / len(box)
                if all(abs(center - previous) >= width * 0.10 for previous in centers):
                    centers.append(center)
            if deck_view and len(centers) >= 2:
                return True

        instruction = any(
            compact(text) == "스테이션카드1장을선택하세요" and score >= MIN_CONFIDENCE
            for _, (text, score) in self.in_area(n150_area(300, 150, 424, 95))
        )
        actions = {compact(text) for _, (text, score) in self.in_area(n150_area(645, 0, 365, 120))
                   if score >= MIN_CONFIDENCE}
        buttons = self.in_area(n150_area(300, 600, 410, 150))
        reroll = any(re.fullmatch(r"다시뽑기[0-9]+", compact(text)) and score >= MIN_CONFIDENCE
                     for _, (text, score) in buttons)
        if instruction and (reroll or {"구역설명", "현재경로보기"} <= actions):
            return True
        # Keep the broader screen signature for clients whose prompt is clipped.
        return {"구역설명", "현재경로보기"} <= actions and reroll

    def route_confirmation(self):
        if not self.is_route_selection():
            return None
        found = self.find("station_confirm", "confirm")
        if found:
            return "문구", found[1]

        if not hasattr(self.image, "crop"):
            return None

        # A selected card enables a single yellow confirmation button.
        # Its position comes from the connected component in this frame.
        import cv2
        import numpy as np

        width, height = self.resolution
        x, y, w, h = area_in_viewport((0.47, 0.80, 0.27, 0.19), self.viewport)
        left, top = int(x * width), int(y * height)
        image = self.image.crop((left, top, int((x + w) * width), int((y + h) * height)))
        hsv = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2HSV)
        yellow = cv2.inRange(hsv, (24, 85, 165), (43, 255, 255))
        _, _, components, _ = cv2.connectedComponentsWithStats(yellow)
        view_width = width * self.viewport[2]
        view_height = height * self.viewport[3]
        boxes = []
        for bx, by, bw, bh, area in components[1:]:
            if (0.14 * view_width <= bw <= 0.29 * view_width
                    and 0.025 * view_height <= bh <= 0.069 * view_height
                    and bw >= 4 * bh and area >= 0.62 * bw * bh):
                x1, y1 = left + int(bx), top + int(by)
                x2, y2 = x1 + int(bw), y1 + int(bh)
                boxes.append([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
        if len(boxes) == 1:
            return "활성 버튼", self.auto.calculate_text_position(boxes[0], relative=False)
        return None

    def route_choices(self):
        if not self.is_route_selection():
            return []
        aliases = {}
        for label in STATIONS:
            if stage_route(label.id) == "unsupported":
                continue
            for group in ("station_1", "station_2", "station_3"):
                expected, verified = korean_label(group, label, self.registry)
                if verified:
                    for spelling in (expected, *map(compact, label.variants)):
                        aliases.setdefault(spelling, set()).add(label.id)

        possible = []
        for box, (text, score) in self.in_area(n150_area(130, 330, 770, 240)):
            matches = aliases.get(compact(text), ())
            if len(matches) == 1 and score >= MIN_CONFIDENCE:
                possible.append((box, next(iter(matches))))
        # Do not click when the same card column contains competing OCR rows.
        # Equal names on different cards are valid and preserve left-to-right order.
        width = self.resolution[0] * self.viewport[2]
        distinct = [(box, station) for box, station in possible
                    if sum(abs(box[0][0] - other[0][0]) < width * 0.06 for other, _ in possible) == 1]
        if not possible and any(
            compact(text) == "스테이션카드1장을선택하세요" and score >= MIN_CONFIDENCE
            for _, (text, score) in self.in_area(n150_area(300, 150, 424, 95))
        ):
            # The single mandatory boss card has a smaller label than the normal hand.
            boss_labels = [
                box for box, (text, score) in self.in_area(n150_area(480, 470, 135, 67))
                if compact(text) == "보스" and score >= 0.55
            ]
            if len(boss_labels) == 1:
                distinct = [(boss_labels[0], "boss")]
        return [(station, self.auto.calculate_text_position(box, relative=False))
                for box, station in sorted(distinct, key=lambda item: item[0][0][0])]

    @cached_property
    def station_card_replacement_kind(self):
        deck_labels = {compact(text) for _, (text, score) in self.in_area(n150_area(0, 10, 260, 525))
                       if score >= MIN_CONFIDENCE}
        if not {"카드더미", "버린카드더미"} <= deck_labels:
            return None
        if self.find("card_to_blank", "convert"):
            return "공백"
        for _, (text, score) in self.in_area(n150_area(0, 12, 725, 118)):
            token = compact(text)
            if (score >= MIN_CONFIDENCE and "공백" in token
                    and "구역으로변경한다" in token
                    and ("우주조각150개" in token or "우주조각275개" in token
                         or "축복2개를획득한다" in token)):
                return "공백"
            if (score >= MIN_CONFIDENCE and "구역" in token and "지정" in token
                    and ("비콘" in token or "비곤" in token) and "부여" in token):
                return "비콘 배정"
        expected = "구역1개를지정하고같은레벨의랜덤구역으로변경한다"
        for _, (text, score) in self.in_area(n150_area(0, 12, 725, 118)):
            token = compact(text).replace(",", "").replace(".", "")
            if (score >= MIN_CONFIDENCE and "지정하고" in token
                    and re.search(r"구역으로[변민]경한다$", token)
                    and SequenceMatcher(None, expected, token).ratio() >= 0.70):
                return "같은 레벨의 랜덤"
        return None

    def card_replacement_confirmation(self):
        found = self.find("card_confirm", "confirm")
        if found:
            return found[1]
        # The active light button and both deck headings corroborate a
        # low-confidence reading of the exact confirmation label.
        if not self.station_card_replacement_kind or not hasattr(self.image, "crop"):
            return None
        labels = [box for box, (text, score) in self.in_area(PROBES["card_confirm"].area)
                  if compact(text) == "확인" and score >= 0.75]
        if len(labels) != 1:
            return None
        box = labels[0]
        left, top = map(int, box[0])
        right, bottom = map(int, box[2])
        padding = max(2, (bottom - top) // 3)
        button = self.image.crop((left - padding, top, right + padding, bottom)).convert("L")
        histogram = button.histogram()
        if sum(histogram[200:]) < button.width * button.height * 0.60:
            return None
        return self.auto.calculate_text_position(box, relative=False)

    def has_selected_station_card(self):
        names = {compact(name) for label in STATIONS for name in (label.candidate, *label.variants)}
        if any(compact(text) in names and score >= MIN_CONFIDENCE
               for _, (text, score) in self.in_area(n150_area(725, 20, 255, 140))):
            return True
        if not hasattr(self.image, "convert"):
            return False
        # Korean DU can omit the low-contrast station name in the detail panel.
        # The active card has a bright cyan outline; confirm that frame visually
        # before allowing the already-selected card to be submitted.
        pixels = np.asarray(self.image.convert("RGB"))
        image_height, image_width = pixels.shape[:2]
        # The selectable station cards begin around y=212 in the Korean DU
        # viewport. The old y=150 crop sampled the gap above the cyan outline,
        # so an already-selected card was rejected on letterboxed captures.
        for card_area in (n150_area(22, 205, 140, 120), n150_area(150, 205, 130, 120)):
            left, top, width, height = area_in_viewport(card_area, self.viewport)
            x = max(0, round(left * image_width))
            y = max(0, round(top * image_height))
            right = min(image_width, round((left + width) * image_width))
            bottom = min(image_height, round((top + height) * image_height))
            border = pixels[y:min(bottom, y + max(6, round((bottom - y) * 0.10))), x:right]
            if border.size == 0:
                continue
            red, green, blue = border[..., 0], border[..., 1], border[..., 2]
            cyan = ((green > 180) & (blue > 130)
                    & (green > red * 1.3) & (blue > red * 1.15))
            if int(cyan.sum()) >= 40:
                return True
        return False

    def selected_shop_card(self):
        return any(compact(text) == "상점" and confidence >= MIN_CONFIDENCE
                   for _, (text, confidence) in self.in_area(n150_area(720, 124, 280, 56)))

    def shop_cards(self):
        return [box for box, (text, confidence) in self.in_area(n150_area(0, 162, 725, 123))
                if compact(text) == "상점" and confidence >= MIN_CONFIDENCE]

    def mask_confirmation(self):
        effect = self.find("mask_effect", "effect")
        if not effect:
            effect = any(
                "가면효과" in compact(text) and score >= 0.30
                for _, (text, score) in self.in_area(n150_area(550, 180, 430, 380))
            )
        if not effect:
            return None
        confirmation = self.find("mask_confirm", "confirm")
        if confirmation:
            return confirmation
        # The live modal's Korean OCR confidence drops under memory pressure.
        # The effect panel plus the button's fixed region uniquely identify it.
        buttons = [box for box, (text, score) in self.in_area(n150_area(735, 545, 280, 220))
                   if compact(text) == "확인" and score >= 0.30]
        if len(buttons) == 1:
            return "confirm", self.auto.calculate_text_position(buttons[0], relative=False)
        return None

    def has_sleeping_door(self):
        """Recognize the explicit sleeping-door marker in the world view."""
        text_marker = any(
            confidence >= 0.45 and re.fullmatch(r"z{2,4}", compact(label).casefold())
            for _, (label, confidence) in self.in_area(n150_area(130, 65, 770, 575))
        )
        return text_marker or korean_sleeping_door_visual_marker(self.image)

    def world_enemy(self):
        width, height = self.resolution
        rows = []
        for box, (text, confidence) in self.in_area(KOREAN_WORLD_ENEMY_AREA):
            if confidence >= MIN_CONFIDENCE:
                xs, ys = zip(*box)
                label = compact(text).strip("'\"‘’“”[]「」『』")
                label = re.sub(r"(?<=[가-힣])[:·`]+(?=[가-힣])", "", label)
                if label in {"T등대", "1등대", "1듬대", "듬대"}:
                    label = "등대"
                if label in {
                    "창조물작업대", "부활장치", "어디로나문",
                    "당신의기적을선택하세요", "경이로운기적을선택하세요",
                }:
                    # These labels belong to objects with an interaction prompt
                    # or to a selection overlay, not a world enemy nameplate.
                    continue
                rows.append((label, min(xs), max(xs), sum(ys) / len(ys)))

        level = r"l[vwy]?[.]?\d{1,3}"
        def outside_objective_hud(left, right, y):
            center_x = (left + right) / (2 * width)
            center_y = y / height
            # The shop's objective panel occupies the upper-left corner and
            # contains enemy names such as "유적 마법사". Those labels are not
            # overhead world nameplates and must not start battle navigation.
            return not (center_x < 0.26 and center_y < 0.40)

        hits = [(text, (left + right) / (2 * width)) for text, left, right, y in rows
                if outside_objective_hud(left, right, y)
                and re.fullmatch(level + r"[_:.-]?[가-힣]{2,}", text, re.IGNORECASE)]
        has_level = any(re.fullmatch(level, text, re.IGNORECASE) for text, *_ in rows)
        if not hits and not has_level:
            # The enemy-name OCR can survive when the small Lv prefix does not.
            # Only accept a single long Hangul label in the top enemy area;
            # nameplates can appear left of screen center when the camera turns.
            unlabeled = [
                (text, (left + right) / (2 * width))
                for text, left, right, y in rows
                if outside_objective_hud(left, right, y)
                if re.fullmatch(r"[가-힣]{4,}", text)
            ]
            if len(unlabeled) == 1:
                hits = unlabeled
        if not hits:
            for value, left, right, y in rows:
                if (not outside_objective_hud(left, right, y)
                        or not re.fullmatch(level, value, re.IGNORECASE)):
                    continue
                hits.extend(
                    (value + name, (left + name_right) / (2 * width))
                    for name, name_left, name_right, name_y in rows
                    if re.fullmatch(r"(?:[가-힣]{3,}|등대)", name)
                    and outside_objective_hud(name_left, name_right, name_y)
                    and -0.005 * width <= name_left - right <= 0.045 * width
                    and abs(name_y - y) <= 0.022 * height
                )
        return hits[0] if len(hits) == 1 else None

    def world_event_prompt(self, key):
        labels = []
        for _, (text, confidence) in self.in_area(n150_area(500, 333, 463, 180)):
            token = compact(text).strip("•·:|!lI").lower()
            if confidence < MIN_CONFIDENCE:
                continue
            if token == "사건":
                labels.append("label")
            elif re.fullmatch(re.escape(key.lower()) + r"[→➜▷▸▶:>]*사건", token):
                labels.append("key")
        return labels[0] if len(labels) == 1 else None

    def world_investigation_prompt(self):
        return any(
            compact(text).strip("•·:|!lI") == "조사" and confidence >= 0.8
            for _, (text, confidence) in self.in_area(KOREAN_WORLD_EVENT_LABEL)
        )

    def leave_confirmation_buttons(self):
        text = "".join(compact(label) for _, (label, confidence) in self.rows
                      if confidence >= 0.35)
        if "정말나가시겠습니까" not in text:
            return {}
        buttons = {}
        for box, (label, confidence) in self.rows:
            if confidence < 0.35:
                continue
            token = compact(label)
            if token.endswith("취소"):
                buttons["cancel"] = self.auto.calculate_text_position(box, relative=False)
            elif token.endswith("확인"):
                buttons["confirm"] = self.auto.calculate_text_position(box, relative=False)
        return buttons

    def world_interactable_target(self):
        # OCR can see both the objective device and a nearby workbench in the
        # same frame. Returning None for multiple matches made the objective
        # interaction branch silently skip the resurrection device.
        labels = {
            compact(text).replace(" ", "")
            for box, (text, confidence) in self.world_interactable_rows()
            if confidence >= MIN_CONFIDENCE
        }
        if any(any(part in label for part in ("부활장치", "부활장", "활장치", "활장"))
               for label in labels):
            return "부활장치"
        if "창조물작업대" in labels:
            return "창조물작업대"
        return None

    def world_interactable_rows(self):
        """Return world labels while excluding the top-left objective list."""
        viewport_x, viewport_y, viewport_w, viewport_h = self.viewport
        width, height = self.resolution
        for box, result in self.in_area(KOREAN_WORLD_INTERACTABLE_AREA):
            text, confidence = result
            label = compact(text).replace(" ", "")
            left_clipped_resurrection = label.startswith(("활장치", "활장"))
            xs = [point[0] for point in box]
            ys = [point[1] for point in box]
            center_x = (sum(xs) / len(xs)) / width
            center_y = (sum(ys) / len(ys)) / height
            relative_x = (center_x - viewport_x) / viewport_w
            relative_y = (center_y - viewport_y) / viewport_h
            if relative_x < 0.28 and relative_y < 0.38 and not left_clipped_resurrection:
                continue
            yield box, result

    def world_interactable_target_position(self):
        """Return the prioritized interactable and its screen-space center."""
        candidates = {}
        for box, (text, confidence) in self.world_interactable_rows():
            label = compact(text).replace(" ", "")
            resurrection_label = any(
                part in label for part in ("부활장치", "부활장", "활장치", "활장")
            )
            if confidence < MIN_CONFIDENCE or (not resurrection_label and label != "창조물작업대"):
                continue
            xs = [point[0] for point in box]
            target = "부활장치" if resurrection_label else label
            candidates.setdefault(target, sum(xs) / len(xs))
        for label in ("부활장치", "창조물작업대"):
            if label in candidates:
                return label, candidates[label]
        return None

    def unknown_event_marker(self):
        return bool(self.unknown_event_boxes())

    def unknown_event_boxes(self):
        """Return OCR boxes for the floating ??? label above an unknown event card."""
        return [box for box, (text, confidence) in self.rows
                if compact(text) == "???" and confidence >= 0.50]

    def unknown_forge_marker(self):
        return self.unknown_event_marker()

    def equation_activation_progress(self, *, reward_room=False):
        """Read the activated-equation count shown in the Korean DU HUD."""
        page_area = (area_in_viewport(KOREAN_REWARD_PAGE_INDICATOR, self.viewport)
                     if reward_room else None)
        for box, (text, confidence) in self.in_area(KOREAN_WORLD_EVENT_PROGRESS):
            if reward_room:
                image_width, image_height = self.resolution
                center_x = sum(point[0] for point in box) / len(box) / image_width
                center_y = sum(point[1] for point in box) / len(box) / image_height
                page_left, page_top, page_width, page_height = page_area
                if (page_left <= center_x <= page_left + page_width
                        and page_top <= center_y <= page_top + page_height):
                    continue
            if confidence < 0.35:
                continue
            match = re.search(r"([0-5])\s*[/／|]\s*([1-5])", compact(text))
            if match and int(match.group(1)) <= int(match.group(2)):
                return int(match.group(1)), int(match.group(2))
        return None

    def world_event_progress(self, *, reward_room=False):
        """Deprecated compatibility alias; the HUD value counts equations."""
        return self.equation_activation_progress(reward_room=reward_room)

    def event_progress_text(self):
        rows = self.in_area(KOREAN_EVENT_PANEL)
        lines = [compact(text) for _, (text, score) in rows if score >= MIN_CONFIDENCE]
        actions = tuple(sorted({line for line in lines if line in {"선택", "확인"}}))
        return actions, "".join(lines)

    @cached_property
    def has_event_options_header(self):
        return any(compact(text) == "축복및방정식보기" and score >= MIN_CONFIDENCE
                   for _, (text, score) in self.in_area(n150_area(620, 15, 404, 100)))

    @cached_property
    def event_leave_choice(self):
        if not self.has_event_options_header:
            return None
        choices = [box for box, (text, score) in self.in_area(n150_area(700, 215, 290, 455))
                   if score >= MIN_CONFIDENCE and re.fullmatch(r"[+✦✧★☆※*#]+떠난다", compact(text))]
        return self.auto.calculate_text_position(choices[0], relative=False) if len(choices) == 1 else None

    def event_choice_confirmation(self):
        if not self.has_event_options_header:
            return None
        rows = self.in_area(KOREAN_EVENT_PANEL)
        status, hits = korean_match("event_confirm", PROBES["event_confirm"], rows,
                                    self.registry, only="confirm", guarded=True)
        if status == "matched":
            return self.auto.calculate_text_position(rows[hits[0]["row"]][0], relative=False)
        return None

    def deferred_purchase_event_choice(self):
        """Return the explicitly no-purchase event option, if uniquely visible."""
        if not self.has_event_options_header:
            return None
        choices = [
            position for _, description, position in self.event_choices
            if "늦게구매하여할인혜택을누린다" in description.split("|", 1)[0]
        ]
        return choices[0] if len(choices) == 1 else None

    @cached_property
    def event_choices(self):
        if not self.has_event_options_header:
            return []
        stations = {compact(label.candidate): label.id for label in STATIONS}
        stations.update({"전튀": "battle", "주죄": "forge"})
        rows = [(box, compact(text)) for box, (text, score)
                in self.in_area(n150_area(570, 58, 454, 696)) if score >= MIN_CONFIDENCE]
        rows.sort(key=lambda row: row[0][0][1])
        width, height = self.resolution
        viewport_height = height * self.viewport[3]
        choices = []
        unmarked_choices = []
        for index, (heading, title) in enumerate(rows[:-1]):
            marked = title.startswith(("+", "✦", "✧", "★", "☆", "※", "*"))
            if (len(title) < 7 and not marked) or title.startswith(("[", "【")):
                continue
            x, y = heading[0]
            description = []
            for box, text in rows[index + 1:]:
                bx, by = box[0]
                marked_short_title = text.startswith(("+", "✦", "✧", "★", "☆", "※", "*")) and len(text) < 7
                if by - y > viewport_height * 0.10 or marked_short_title:
                    break
                if abs(bx - x) <= width * 0.045:
                    description.append((by, text))
            if (not description
                    or not viewport_height * 0.012 <= description[0][0] - y
                    <= viewport_height * 0.055):
                continue
            effect = "".join(text for _, text in description)
            reward = re.search(r"[\[【]([가-힣]{2,3})[\]】]?구역", effect)
            station = stations.get(reward[1]) if reward and "획득" in effect else None
            # The star identifies an option even when its effect is not a
            # station reward. The description disambiguates identical stations.
            marked = marked or title in {
                "무기를재주조한다", "무기를단련한다", "무기를정밀단조한다",
            }
            if marked or station:
                position = self.auto.calculate_text_position(heading, relative=False)
                choice = (station, title + "|" + effect, position)
                choices.append(choice)
                unmarked_choices.append((x, y, choice))
            elif title and description:
                # Some event cards use a star-shaped icon that OCR omits. Only
                # treat an unmarked heading as a choice when the options panel
                # contains another similarly aligned, separately grouped card.
                position = self.auto.calculate_text_position(heading, relative=False)
                unmarked_choices.append((x, y, (station, title + "|" + effect, position)))
        if not choices:
            paired = [
                choice for x, y, choice in unmarked_choices
                if any(
                    abs(x - other_x) <= width * 0.045
                    and abs(y - other_y) >= viewport_height * 0.10
                    for other_x, other_y, _ in unmarked_choices
                    if (x, y) != (other_x, other_y)
                )
            ]
            if len(paired) >= 2:
                choices = paired
        if len(choices) == 1 and choices[0][0] is None:
            _, description, _ = choices[0]
            explicit_reward = re.search(r"(?:축복|방정식|기물|우주조각).{0,16}(?:획득|얻는다)", description)
            if (not explicit_reward
                    and not re.fullmatch(r"[+✦✧★☆※*]옆에있는거울을줍는다\|기물획득(?:계시|기도)의석경", description)):
                return []
        return choices

    def is_event(self):
        if self.event_choices or self.event_leave_choice:
            return True
        header = self.find("du_header")
        event_title = self.find("title", "event")
        if header and event_title:
            return True
        # The Korean event scene can render its heading as two OCR rows
        # ("차분화 우주" then "사건"). The full-screen artwork choice has no
        # event button yet, so requiring event_control here leaves the task
        # navigating the world while the event screen is open.
        if header and any(
                compact(text) in {"사건", "B사건", "2사건"}
                and score >= MIN_CONFIDENCE
                for _, (text, score) in self.in_area(KOREAN_AREAS["title"])):
            return True
        if any(compact(text) == "차분화우주사건" and score >= MIN_CONFIDENCE
               for _, (text, score) in self.in_area(KOREAN_AREAS["title"])):
            return True
        narrators = [box[0] for box, (text, score) in self.in_area(n150_area(620, 58, 225, 502))
                     if compact(text) in {"시뮬레이션우주", "시물레이션우주"} and score >= MIN_CONFIDENCE]
        if header and narrators:
            return True
        # A clipped header can be replaced by aligned speaker tags on
        # separate dialogue blocks, never by a generic choice label alone.
        width, height = self.resolution
        if any(abs(x - px) <= width * 0.025 and abs(y - py) >= height * 0.05
               for i, (x, y) in enumerate(narrators) for px, py in narrators[:i]):
            return True
        heading = any(re.fullmatch(r"(?:[B0-9]{1,2})?사건[:：]?", compact(text))
                      and score >= MIN_CONFIDENCE
                      for _, (text, score) in self.in_area(n150_area(12, 20, 400, 106)))
        return bool(heading and self.event_control)

    @cached_property
    def event_control(self):
        from pathlib import Path
        import cv2
        import numpy as np
        from utils.image_utils import ImageUtils

        if not hasattr(self.image, "crop"):
            return None
        width, height = self.resolution
        x, y, w, h = area_in_viewport(KOREAN_EVENT_PANEL, self.viewport)
        left, top = int(x * width), int(y * height)
        panel = self.image.crop((left, top, int((x + w) * width), int((y + h) * height)))
        pixels = cv2.cvtColor(np.asarray(panel.convert("RGB")), cv2.COLOR_RGB2BGR)
        templates = Path("assets/images/screen/divergent_universe")
        # A dialogue can keep its next-page chevron visible above the event
        # options. Prefer actionable choices so that the chevron does not
        # shadow the visible leave/choose controls and stall the event loop.
        for icon in ("event_choose", "event_leave", "event_next"):
            template = ImageUtils.read_image(templates / f"{icon}.png")
            if template is None or any(size > room for size, room in zip(template.shape, pixels.shape)):
                continue
            score, (gx, gy) = ImageUtils.scale_and_match_template(pixels, template, 0.90, (0.425, 1.025))
            if score >= 0.90:
                # The first few pixels remain inside the glyph at every scale.
                px, py = left + gx, top + gy
                box = ((px + 3, py + 3), (px + 7, py + 3), (px + 7, py + 7), (px + 3, py + 7))
                return self.auto.calculate_text_position(box, relative=False)
        return None

    def is_report(self):
        return bool(self.find("report_heading") and self.find("report_content"))

    def has_reported_rewards(self):
        """Require multiple explicit, positive reward amounts on the success report."""
        if not self.is_report():
            return False
        labels = ("획득한기물", "획득한축복", "획득개방재료", "획득적합값")
        rows = [
            compact(text) for _, (text, confidence) in self.rows
            if confidence >= MIN_CONFIDENCE
        ]
        confirmed = 0
        for index, token in enumerate(rows):
            label = next((item for item in labels if item in token), None)
            if not label:
                continue
            suffix = token.split(label, 1)[1]
            amounts = [suffix, *rows[index + 1:index + 3]]
            for amount in amounts:
                if amount != suffix and any(other in amount for other in labels):
                    break
                match = re.search(r"\d+", amount)
                if match and int(match.group()) > 0:
                    confirmed += 1
                    break
        return confirmed >= 2

    def difficulty(self, wanted):
        levels = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5}
        area = n150_area(430, 70, 567, 75)
        hits = []
        for _, (text, score) in self.in_area(area):
            # RapidOCR reads the single Roman I as the Arabic digit 1.
            match = re.search(r"난이도(I{1,3}|IV|V|[1-5])$", compact(text))
            if match and score >= MIN_CONFIDENCE:
                value = match[1]
                hits.append(int(value) if value.isdecimal() else levels[value])
        if hits:
            return hits == [wanted]
        if not hasattr(self.image, "crop") or not self.find("launch", "start"):
            return False
        if not any("난이도" in compact(text) and score >= MIN_CONFIDENCE
                   for _, (text, score) in self.in_area(area)):
            return False

        # The active difficulty button has a white fill when OCR drops the numeral.
        from PIL import ImageStat

        width, height = self.resolution
        selected = []
        for level in range(1, 6):
            x, y, w, h = area_in_viewport(n150_area(56, 103 + (level - 1) * 58, 24, 24), self.viewport)
            sample = self.image.crop((int(x * width), int(y * height),
                                      int((x + w) * width), int((y + h) * height))).convert("RGB")
            channels = ImageStat.Stat(sample).median
            # Unselected buttons can be bright where the colored artwork shows through.
            if min(channels) >= 190 and max(channels) - min(channels) <= 30:
                selected.append(level)
        return selected == [wanted]

    def truncated_boss_progress(self):
        hits = []
        stage_rows = self.in_area(KOREAN_STAGE_AREA)
        for _, (text, confidence) in stage_rows:
            token = compact(text).lstrip("•·\x60:*+")
            match = KO_STAGE.fullmatch(token)
            if match and match[4].rstrip(":") in {"보", "보스"}:
                if confidence < MIN_CONFIDENCE:
                    continue
                current = int(match[1])
                total = 13 if match[2] == "113" else int(match[2])
            else:
                # The portrait HUD can make OCR merge the slash: 9/13 becomes
                # "913". Recover both one- and two-digit current stages.
                compact_match = re.fullmatch(
                    r"(\d{1,2})(13|17|20)제[123]차원[-—－]?(?:보스?)", token,
                )
                if not compact_match:
                    continue
                current, total = int(compact_match[1]), int(compact_match[2])
            if 1 <= current <= total:
                hits.append((current, total))
        if not hits:
            # Full-screen OCR may place the tiny HUD header just outside the
            # estimated letterboxed viewport. The compact boss header is
            # distinctive enough to recover from any OCR region.
            for _, (text, _) in self.rows:
                token = compact(text).lstrip("•·\x60:*+")
                compact_match = re.fullmatch(
                    r"(\d{1,2})(13|17|20)제[123]차원[-—－]?(?:보스?)", token,
                )
                if compact_match:
                    current, total = int(compact_match[1]), int(compact_match[2])
                    if 1 <= current <= total:
                        hits.append((current, total))
        return hits[0] if len(hits) == 1 else None

    def stage_header_shows_progress(self, progress):
        current, total = progress
        pattern = rf"^[\[(]?{current}(?:[/1\[｜|])?{total}[\])]?[\-—]?제[123]차"
        return any(
            confidence >= 0.45 and re.match(pattern, compact(label).lstrip("•·`:*+"))
            for _, (label, confidence) in self.in_area(KOREAN_STAGE_AREA)
        )

    def stage(self, *, expected_progress=None, retry_enlarged=True):
        status, hits = korean_stage(self.in_area(KOREAN_STAGE_AREA), self.registry, expected_progress=expected_progress)
        if status == "matched":
            return hits[0][2]

        if not retry_enlarged:
            return None

        # The task captures the centered game viewport as 4:3 even when the
        # actual client window is portrait. Full-frame OCR can still miss this
        # tiny HUD label, so always retry just the stage crop enlarged.
        from PIL import Image, ImageOps

        # Include a little surrounding context and boost the low-contrast HUD
        # before enlarging; the counter is easily segmented from the plane name.
        crop_area = n150_area(0, 0, 500, 100)
        left, top, width, height = area_in_viewport(crop_area, self.viewport)
        x0, y0 = int(left * self.resolution[0]), int(top * self.resolution[1])
        x1, y1 = int((left + width) * self.resolution[0]), int((top + height) * self.resolution[1])
        source = self.auto.screenshot
        if not hasattr(source, "crop"):
            return None
        previous_rows = getattr(self.auto, "ocr_result", None)
        try:
            raw_header = source.crop((x0, y0, x1, y1))
            header = ImageOps.autocontrast(raw_header.convert("L"))
            self.auto.screenshot = header.resize(
                ((x1 - x0) * 4, (y1 - y0) * 4), Image.Resampling.LANCZOS,
            )
            self.auto.perform_ocr()
            status, hits = korean_stage(self.auto.ocr_result or (), self.registry,
                                        expected_progress=expected_progress)
        finally:
            self.auto.screenshot = source
            if previous_rows is not None:
                self.auto.ocr_result = previous_rows
        return hits[0][2] if status == "matched" else None

    def score(self):
        status, hits = weekly_score_hits(self.in_area(KOREAN_WEEKLY_SCORE_AREA))
        return hits[0] if status == "candidate" else None


def find_text(auto, config, group, *, only=None, max_retries=1):
    """Resolve a screen-local ID and its position using the current capture."""
    probe = PROBES[group]
    if game_language(config) == "zh_CN":
        labels = tuple(label for label in probe.labels if label.zh and (only is None or label.id == only))
        text = tuple(label.zh for label in labels)
        pos = auto.find_element(text[0] if len(text) == 1 else text, "text", crop=probe.area,
                                include=probe.include_zh, max_retries=max_retries)
        if pos:
            for label in labels:
                if len(labels) == 1 or auto.matched_text == label.zh:
                    return label.id, pos
        return None

    import time

    for attempt in range(max_retries):
        found = KoreanFrame(auto).find(group, only)
        if found:
            return found
        if attempt + 1 < max_retries:
            time.sleep(1)
    return None


def click_text(auto, config, group, only, max_retries=1):
    if game_language(config) == "zh_CN":
        probe = PROBES[group]
        label = next(label for label in probe.labels if label.id == only)
        return auto.click_element(label.zh, "text", crop=probe.area, include=probe.include_zh,
                                  max_retries=max_retries)
    found = find_text(auto, config, group, only=only, max_retries=max_retries)
    return bool(found and auto.click_element_with_pos(found[1]))


@dataclass(frozen=True)
class Stage:
    current: int
    total: int
    plane: int
    station: str

    @property
    def progress(self):
        return self.current, self.total


def zh_stage(text):
    match = ZH_STAGE.search(text or "")
    if not match:
        return None
    current, total, plane_text, station = match.groups()
    plane = "一二三".index(plane_text) + 1
    if total == "13":
        for index, rooms in enumerate((range(1, 5), range(5, 10), range(10, 14)), 1):
            if current in map(str, rooms):
                plane = index
                break
    return current, total, plane, station


def zh_progress(text):
    match = re.search(PROGRESS, text or "")
    if match:
        current, total = map(int, match.groups())
        if 1 <= current <= total:
            return current, total
    return None


def weekly_score(text, *, korean=False):
    """Read the known score format. Korean layout and limits need game evidence."""
    if korean:
        text = compact(text)
    parts = text.split("/")
    if len(parts) != 2 or parts[1] not in WEEKLY_SCORE_LIMITS:
        return None
    current, limit = parts
    if korean:
        if not current.isdecimal() or len(current) > len(limit) or int(current) > int(limit):
            return None
    elif not current.isdigit():
        return None
    return current, limit


def weekly_score_hits(rows):
    hits = []
    for index, (_, (text, confidence)) in enumerate(rows):
        score = weekly_score(text, korean=True)
        if score:
            current, limit = map(int, score)
            hits.append({
                "row": index,
                "status": "candidate" if confidence >= MIN_CONFIDENCE else "low_confidence",
                "state": "quota_reached" if current == limit else "points_remaining",
                "current": current,
                "limit": limit,
            })
    if len(hits) > 1:
        return "ambiguous", hits
    return (hits[0]["status"] if hits else "missing"), hits


def korean_stage(rows, registry, *, expected_progress=None):
    hits = []
    for index, (_, (text, confidence)) in enumerate(rows):
        token = compact(text).lstrip("•·\x60:*+")
        forge_noise = re.match(r"^[\[(]?(11413|101113|101713|011113|11113|01113)[\])]?(?=제[123]차원[-—－]?주조)", token)
        if forge_noise:
            token = f"11/13" + token[forge_noise.end():]
        if expected_progress:
            known_current, known_total = expected_progress
            known_prefixes = (f"1{known_current}1{known_total}", f"{known_current}{known_total}")
            # At enlarged OCR scale the leading HUD marker can be read as 2.
            prefixed_battle = re.match(
                rf"^[\[(]?2{known_current}{known_total}[\])]?(?=제[123]차원[-—－]?전투)", token,
            )
            if prefixed_battle:
                token = f"{known_current}/{known_total}" + token[prefixed_battle.end():]
            if known_current >= 10:
                known_prefixes += (f"1{known_current}/{known_total}", f"1{known_current}{known_total}")
            if (known_current, known_total) == (11, 13):
                known_prefixes += ("11413", "101713", "101113", "011113", "11113", "01113")
            for prefix in known_prefixes:
                compact_hud = re.match(rf"^[\[(]?{prefix}[\])]?(?=제)", token)
                if compact_hud:
                    if prefix in ("11413", "101713", "101113", "011113", "11113", "01113") and not re.match(r"제[123]차원[-—－]?주조", token[compact_hud.end():]):
                        continue
                    token = f"{known_current}/{known_total}" + token[compact_hud.end():]
                    break
        separator = re.match(r"^[\[(]?([1-9])1(13|17|20)[\])]?(?=제)", token)
        if separator and (separator[1] != "1" or token[separator.end():].startswith("제1차원")):
            token = f"{separator[1]}/{separator[2]}" + token[separator.end():]
        else:
            # The forge HUD can omit the slash on its two-digit stage (11/13 -> 1113),
            # or OCR can mistake that slash for a 7 (11/13 -> 11713).
            compact_hud = re.match(r"^[\[(]?(\d{1,2})7?(13|17|20)[\])]?(?=제)", token)
            if compact_hud:
                current, total = int(compact_hud[1]), int(compact_hud[2])
                suffix = token[compact_hud.end():]
                if (10 <= current <= total
                        and re.match(r"제[123]차원[-—－]?주조", suffix)):
                    token = f"{current}/{total}" + token[compact_hud.end():]
        match = KO_STAGE.fullmatch(token)
        if not match:
            embedded = [candidate for candidate in KO_STAGE.finditer(token)
                        if not token[candidate.end():]]
            if len(embedded) == 1:
                match = embedded[0]
        if not match:
            continue
        current, total, plane_text, station_text = match.groups()
        total = 13 if total == "113" else int(total)
        current_number = int(current)
        if not 1 <= current_number <= total:
            if not (current.startswith("1") and len(current) == 2
                    and (int(current[1]), total) == expected_progress):
                continue
            current_number = int(current[1])
        current = current_number
        for plane_index, plane in enumerate(PLANES, 1):
            expected_plane, plane_verified = korean_label("stage", plane, registry)
            if compact(plane_text) != expected_plane:
                continue
            for station in STATIONS:
                expected_station, station_verified = korean_label("stage", station, registry)
                if compact(station_text) not in {expected_station, *map(compact, station.variants)}:
                    continue
                if not confidence >= MIN_CONFIDENCE:
                    status = "low_confidence"
                else:
                    status = "matched" if plane_verified and station_verified else "candidate"
                hits.append((status, index, Stage(current, total, plane_index, station.id)))
    if len(hits) > 1:
        return "ambiguous", hits
    return (hits[0][0] if hits else "missing"), hits


def read_korean_stage(auto):
    return KoreanFrame(auto).stage()
