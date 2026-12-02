"""Divergent Universe OCR rules shared by the task and collector replay."""

from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
import re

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
    Label("battle", "战斗", "전투"), Label("elite", "精英", "정예", ("정에", "점에")),
    Label("event", "事件", "사건"), Label("abnormal", "异常", "이상"),
    Label("reward", "奖励", "보상"), Label("wealth", "财富", "재물"),
    Label("adventure", "冒险", "모험"), Label("shop", "商店", "상점"),
    Label("forge", "铸造", "주조"), Label("blank", "空白", "공백"),
    Label("encounter", "奇遇", "기연"), Label("boss", "首领", "보스", ("우두머리",)),
    Label("rest", "休整", "휴식", ("정비",)), Label("conversion", "转化", "전환"),
)
STATION_BY_ID = {label.id: label.zh for label in STATIONS}
STAGE_ROUTES = {
    "battle": ("boss", "battle", "elite", "conversion"),
    "walk": ("blank", "rest", "shop", "wealth"),
    "event": ("event", "abnormal", "reward", "forge"),
}


def stage_route(station):
    return next((route for route, stations in STAGE_ROUTES.items() if station in stations), "unsupported")


def legacy_station_id(text):
    # Keep the legacy branch order and substring fallback for Chinese OCR.
    ids = (*STAGE_ROUTES["battle"], *STAGE_ROUTES["walk"], *STAGE_ROUTES["event"], "adventure")
    return next((station for station in ids if STATION_BY_ID[station] in text), None)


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
        Label("normal", "常规演算", "일반 연산", ("3일반 연산", "0일반 연산", "--일반 연산")), Label("cycle", "周期演算", "주기 연산", ("-+주기 연산",)),
    )),
    "title": Probe(crop(96, 63, 142, 34), (
        Label("mask", "欢愉假面", "환락의 가면"),
        Label("shop", "", "축복 상점", ("방정식 상점",)),
        Label("workbench", "", "창조물 작업대"),
        Label("equation", "选择方程", "방정식을 선택하세요"),
        Label("blessing", "选择祝福", "일반 적 처치! 축복 1회 선택 가능",
              ("보스 적 처치! 축복을 1회 선택할 수 있습니다", "정예 적 처치! 축복 1회 선택 가능")),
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
    "station_confirm": Probe(crop(561, 937, 794, 60), (Label("confirm", "确定", "확인"),), True),
    **{f"station_{i}": Probe(area, STATIONS, True) for i, area in enumerate(STATION_AREAS, 1)},
}

def n150_area(x, y, width, height):
    """Coordinates relative to the captured 1024×768 game viewport."""
    return x / 1024, y / 768, width / 1024, height / 768


KOREAN_STAGE_AREA = n150_area(10, 4, 275, 34)
KOREAN_WORLD_EVENT_LABEL = n150_area(642, 398, 222, 54)
KOREAN_WORLD_DOOR_LABEL = n150_area(642, 398, 245, 62)
KOREAN_WORLD_ENEMY_AREA = n150_area(175, 4, 690, 310)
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
    "launch": Probe(n150_area(785, 644, 225, 88), (Label("start", "", "차분화 우주 가동"),)),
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
    "close_popup": Probe(n150_area(395, 590, 240, 158), (Label("close", "", "빈 곳을 클릭해 닫기"),)),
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
    "wish_confirm": Probe(n150_area(453, 651, 118, 77), (Label("confirm", "", "확인"),)),
    "card_confirm": Probe(n150_area(795, 635, 170, 113), (Label("confirm", "", "확인"),)),
    "shop_card_upgrade": Probe(n150_area(18, 82, 385, 63), (
        Label("upgrade", "", "[상점] 구역 1개를 지정해 레벨+2", ("상점 구역 1개를 지정해 레벨+2",)),
    )),
    "card_to_blank": Probe(n150_area(0, 0, 725, 150), (
        Label("convert", "", "구역 1개를 지정해 공백 구역으로 변경한다 이후 우주 조각 150개를 획득한다",
              ("구역 1개를 지정해 [공백] 구역으로 변경한다. 이후 우주 조각 150개를 획득한다.",)),
    )),
    "card_upgrade": Probe(n150_area(40, 82, 340, 41), (Label("upgrade", "", "구역 1개를 지정해 레벨+1"),)),
    "world_door": Probe(n150_area(550, 374, 345, 134), (Label("open", "", "어디로나 문"),)),
    "report_heading": Probe(n150_area(133, 233, 228, 60), (Label("report", "", "적합 레벨", ("적합 레벨>",)),)),
    "report_content": Probe(n150_area(345, 235, 311, 65), (Label("report", "", "차분화 우주 구축 내용"),)),
    "du_header": Probe(n150_area(35, 33, 116, 33), (Label("header", "", "차분화 우주"),)),
    "event_confirm": Probe(KOREAN_EVENT_PANEL, (
        Label("confirm", "", "확인"), Label("select", "", "선택"),
    )),
    "loot": Probe(n150_area(585, 385, 305, 85), (
        Label("loot", "", "진귀한 전리품", ("페진귀한전리품",)),
    )),
    "disconnect": Probe(n150_area(340, 343, 360, 82), (
        Label("disconnected", "", "서버와 연결이 끊겼습니다. 다시 로그인해 주세요",
              ("서버와 연결이 끊겼습니다 다시 로그인해 주세요",)),
    )),
})
PROBES.update({
    "disconnect_confirm": Probe(n150_area(403, 430, 218, 58), (Label("confirm", "", "확인"),), True),
    "game_session": Probe(n150_area(930, 140, 94, 92), (Label("signed_in", "", "로그아웃", ("로그아무", "로그아뭇")),)),
    "game_start": Probe(n150_area(407, 602, 216, 69), (Label("start", "", "게임 시작"),)),
    "game_connect": Probe(n150_area(414, 710, 198, 48), (Label("connect", "", "클릭하여 접속"),)),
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
    "station_confirm": n150_area(290, 604, 480, 146),
    "station_1": n150_area(345, 374, 111, 181),
    "station_2": n150_area(480, 374, 128, 181),
    "station_3": n150_area(624, 374, 124, 181),
    "settlement_action": n150_area(280, 633, 470, 100),
    "settlement_result": n150_area(135, 230, 240, 144),
})

# Screen-local matches for the Korean PC layout.
VERIFIED_KOREAN = {
    "title": {"mask", "equation", "blessing", "curio", "wish", "next_station", "event", "station_card",
              "shop", "workbench"},
    "stage": {"plane_1", "plane_2", "plane_3", "battle", "elite", "wealth", "event", "forge", "shop",
              "boss", "reward", "rest", "abnormal", "blank"},
    "mode": {"normal", "cycle"},
    "end_previous": {"end_run"},
    "continue_run": {"continue"},
    "mask_action": {"choose_mask"},
    "settlement_action": {"return_main"},
    "settlement_result": {"success", "interrupted"},
    "disconnect_confirm": {"confirm"},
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
    **{group: {label.id for label in PROBES[group].labels} for group in (
        "lobby_start", "lobby_missions", "mission_page", "mode_page", "launch", "party", "world_entry",
        "mask_deck", "mask_effect", "mask_confirm", "entry_warning", "entry_confirm", "close_popup", "wish_confirm", "card_confirm", "card_to_blank", "card_upgrade", "event_confirm", "loot", "disconnect",
        "equation_confirm", "blessing_confirm", "curio_confirm", "station_confirm", "shop_card_upgrade",
        "mask_level_popup", "mask_level_close",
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
    "station_confirm": ("title", "next_station"),
    "card_confirm": ("title", "station_card"),
    "event_confirm": ("title", "event"),
}


MIN_CONFIDENCE = 0.80
GENERIC_KOREAN = {"확인", "선택", "취소", "닫기", "나가기", "계속", "버리기", "돌아가기"}
PROGRESS = r"[（(]\s*(\d+)\s*/\s*(13|17|20)\s*[)）]"
ZH_STAGE = re.compile(PROGRESS + r"\s*第\s*([一二三])\s*位面(?:\s*[-—－]\s*(.+))?")
KO_STAGE = re.compile(r"(?:1?(?:\[|\())?([0-9]{1,2})/(113|13|17|20)[\])]?((?:제[123]차원))[-—－]?(.+)")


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
            # Variants are exact alternatives for the same screen-local label.
            if token != expected and token not in map(compact, label.variants):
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
    # The N150 sample has a 1024×768 viewport centered in its 1024×1280 client.
    if screenshot.size == (1024, 1280):
        strips = (screenshot.crop((256, y, 768, y + 4)).convert("L") for y in (128, 1152))
        if all(strip.getextrema()[1] <= 8 for strip in strips):
            return 0, 256 / 1280, 1, 768 / 1280
    return 0, 0, 1, 1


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


def korean_boundary_ahead(image):
    from PIL import Image
    import numpy as np

    if not isinstance(image, Image.Image):
        return False
    x, y, w, h = area_in_viewport(n150_area(270, 180, 475, 310), korean_viewport(image))
    width, height = image.size
    crop = image.crop((int(x * width), int(y * height), int((x + w) * width), int((y + h) * height)))
    red, green, blue = np.asarray(crop.convert("RGB"), dtype=np.int16).transpose(2, 0, 1)
    warning = (red >= 160) & (red - green >= 70) & (red - blue >= 70)
    return float(warning.mean(axis=1).max()) >= 0.30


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

    def match(template, region, scales):
        best = 0, (0, 0), template.shape, 1.0
        for scale in scales:
            scaled = cv2.resize(template, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            if scaled.shape[0] > region.shape[0] or scaled.shape[1] > region.shape[1]:
                continue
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
    score, (gx, gy), (gh, gw), _ = match(glyph, gray[top:bottom, left:right], tuple(scale * value for value in (0.85, 0.95, 1.05, 1.15, 1.25, 1.35)))
    if score < 0.68:
        return True, None
    colors = strip[top + gy:top + gy + gh, left + gx:left + gx + gw]
    hsv = cv2.cvtColor(colors, cv2.COLOR_RGB2HSV)
    value = hsv[:, :, 2]
    bright = value >= 155
    if np.count_nonzero(bright) < gh * gw * 0.12 and score >= 0.78:
        # In dark arenas even the disabled glyph can be below the fixed cutoff.
        bright = value >= max(75, np.percentile(value, 85))
    if np.count_nonzero(bright) < gh * gw * 0.12:
        return True, None
    hues = hsv[bright]
    gold = np.mean((hues[:, 0] >= 12) & (hues[:, 0] <= 43) & (hues[:, 1] > 65))
    neutral = np.mean(hues[:, 1] < 45)
    blue = np.mean((hues[:, 0] >= 95) & (hues[:, 0] <= 115) & (hues[:, 1] >= 65))
    if gold >= 0.32:
        return True, True
    if neutral >= 0.80 or (score >= 0.78 and gold < 0.10 and blue >= 0.78):
        return True, False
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
        if status == "matched":
            hit = hits[0]
            if only is None or hit["id"] == only:
                return hit["id"], self.auto.calculate_text_position(rows[hit["row"]][0], relative=False)
        return None

    def is_route_selection(self):
        label = next(label for label in PROBES["title"].labels if label.id == "next_station")
        heading, verified = korean_label("title", label, self.registry)
        header = self.in_area(n150_area(0, 0, 490, 124))
        if verified and any(compact(text).lstrip("•·※.") == heading and score >= MIN_CONFIDENCE
               for _, (text, score) in header):
            return True

        # The upper action bar and the reroll counter identify this screen
        # even when the title is clipped or a decorative icon is merged into it.
        actions = {compact(text) for _, (text, score) in self.in_area(n150_area(645, 0, 365, 120))
                   if score >= MIN_CONFIDENCE}
        if not {"구역설명", "현재경로보기"} <= actions:
            return False
        buttons = self.in_area(n150_area(300, 600, 410, 150))
        return any(re.fullmatch(r"다시뽑기[0-9]+", compact(text)) and score >= MIN_CONFIDENCE
                   for _, (text, score) in buttons)

    def route_confirmation(self):
        if not self.is_route_selection():
            return None
        found = self.find("station_confirm", "confirm")
        if found:
            return "문구", found[1]

        # A selected card enables a single yellow confirmation button.
        # Its position comes from the connected component in this frame.
        import cv2
        import numpy as np

        width, height = self.resolution
        x, y, w, h = area_in_viewport((0.45, 0.80, 0.33, 0.19), self.viewport)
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
        for box, (text, score) in self.in_area(n150_area(255, 336, 525, 223)):
            matches = aliases.get(compact(text), ())
            if len(matches) == 1 and score >= MIN_CONFIDENCE:
                possible.append((box, next(iter(matches))))
        # Do not click when the same card column contains competing OCR rows.
        # Equal names on different cards are valid and preserve left-to-right order.
        width = self.resolution[0] * self.viewport[2]
        distinct = [(box, station) for box, station in possible
                    if sum(abs(box[0][0] - other[0][0]) < width * 0.06 for other, _ in possible) == 1]
        return [(station, self.auto.calculate_text_position(box, relative=False))
                for box, station in sorted(distinct, key=lambda item: item[0][0][0])]

    @cached_property
    def station_card_replacement_kind(self):
        deck_labels = {compact(text) for _, (text, score) in self.in_area(n150_area(0, 10, 260, 285))
                       if score >= MIN_CONFIDENCE}
        if not {"카드더미", "버린카드더미"} <= deck_labels:
            return None
        if self.find("card_to_blank", "convert"):
            return "공백"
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
        names = {compact(label.candidate) for label in STATIONS}
        return any(compact(text) in names and score >= MIN_CONFIDENCE
                   for _, (text, score) in self.in_area(n150_area(725, 20, 255, 140)))

    def selected_shop_card(self):
        return any(compact(text) == "상점" and confidence >= MIN_CONFIDENCE
                   for _, (text, confidence) in self.in_area(n150_area(720, 124, 280, 56)))

    def shop_cards(self):
        return [box for box, (text, confidence) in self.in_area(n150_area(0, 162, 725, 123))
                if compact(text) == "상점" and confidence >= MIN_CONFIDENCE]

    def mask_confirmation(self):
        if self.find("mask_effect", "effect"):
            return self.find("mask_confirm", "confirm")
        return None

    def world_enemy(self):
        width, height = self.resolution
        rows = []
        for box, (text, confidence) in self.in_area(KOREAN_WORLD_ENEMY_AREA):
            if confidence >= MIN_CONFIDENCE:
                xs, ys = zip(*box)
                rows.append((compact(text), min(xs), max(xs), sum(ys) / len(ys)))

        level = r"l[vwy]?[.]?\d{1,3}"
        hits = [(text, (left + right) / (2 * width)) for text, left, right, _ in rows
                if re.fullmatch(level + r"[_:.-]?[가-힣]{2,}", text, re.IGNORECASE)]
        if not hits:
            for value, left, right, y in rows:
                if not re.fullmatch(level, value, re.IGNORECASE):
                    continue
                hits.extend(
                    (value + name, (left + name_right) / (2 * width))
                    for name, name_left, name_right, name_y in rows
                    if re.fullmatch(r"[가-힣]{3,}", name)
                    and -0.005 * width <= name_left - right <= 0.045 * width
                    and abs(name_y - y) <= 0.022 * height
                )
        return hits[0] if len(hits) == 1 else None

    def world_event_prompt(self, key):
        labels = []
        for _, (text, confidence) in self.in_area(n150_area(500, 333, 463, 180)):
            token = compact(text).strip("•·:").lower()
            if confidence < MIN_CONFIDENCE:
                continue
            if token == "사건":
                labels.append("label")
            elif re.fullmatch(re.escape(key.lower()) + r"[→➜▷▸▶:>]*사건", token):
                labels.append("key")
        return labels[0] if len(labels) == 1 else None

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
        choices = []
        for index, (heading, title) in enumerate(rows[:-1]):
            if len(title) < 7 or title.startswith(("[", "【")):
                continue
            x, y = heading[0]
            description = []
            for box, text in rows[index + 1:]:
                bx, by = box[0]
                if by - y > height * 0.10 or text.startswith(("+", "✦", "✧", "★", "☆", "※", "*")):
                    break
                if abs(bx - x) <= width * 0.045:
                    description.append((by, text))
            if not description or not height * 0.012 <= description[0][0] - y <= height * 0.055:
                continue
            effect = "".join(text for _, text in description)
            reward = re.search(r"[\[【]([가-힣]{2,3})[\]】]?구역", effect)
            station = stations.get(reward[1]) if reward and "획득" in effect else None
            # The star identifies an option even when its effect is not a
            # station reward. The description disambiguates identical stations.
            marked = title.startswith(("+", "✦", "✧", "★", "☆", "※", "*"))
            if marked or station:
                position = self.auto.calculate_text_position(heading, relative=False)
                choices.append((station, title + "|" + effect, position))
        if len(choices) == 1 and choices[0][0] is None:
            return []
        return choices

    def is_event(self):
        if self.event_choices or self.event_leave_choice:
            return True
        header = self.find("du_header")
        if header and self.find("title", "event"):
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
        for icon in ("event_next", "event_choose", "event_leave"):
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
        return hits == [wanted]

    def truncated_boss_progress(self):
        hits = []
        for _, (text, confidence) in self.in_area(KOREAN_STAGE_AREA):
            match = KO_STAGE.fullmatch(compact(text).lstrip("•·\x60:*+"))
            if not match or confidence < MIN_CONFIDENCE or match[4].rstrip(":") != "보":
                continue
            current, total = int(match[1]), 13 if match[2] == "113" else int(match[2])
            if 1 <= current <= total:
                hits.append((current, total))
        return hits[0] if len(hits) == 1 else None

    def stage(self, *, expected_progress=None):
        status, hits = korean_stage(self.in_area(KOREAN_STAGE_AREA), self.registry, expected_progress=expected_progress)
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
        match = KO_STAGE.fullmatch(compact(text).lstrip("•·\x60:*+"))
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
