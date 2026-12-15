"""Progress, evidence and repair policy for normal Divergent Universe."""

import re

ERROR = re.compile(r"Traceback \(most recent call last\)|\| (?:ERROR|CRITICAL) \|.*|차분화 우주 중지[^\r\n]*")
REPAIR_FILES = {"tasks/weekly/divergent_universe.py", "tools/localization/du_recognition.py"}
REPAIR_TEST_FILES = {
    "tests/test_tasks/test_divergent_stage_recovery.py",
    "tests/test_tasks/test_divergent_stale_cycle.py",
    "tests/test_localization/test_du_replay.py",
}
PROTECTED = ("du_observer", "prepare_korean_fresh_exploration", "def check_korean_settlement",
             "def finish_korean_run", "self.result =", "record_completed_run", "M7A_N150_VERIFY_SAVED")
PYTEST = ["tests/test_tasks/test_divergent_stage_recovery.py",
          "tests/test_tasks/test_divergent_stale_cycle.py", "tests/test_harness"]
REPLAY = "tests/test_localization/test_du_replay.py"
TITLE = "차분화 우주 일반 연산"
TASK = "divergent"
MODULE = "tasks/weekly/divergent_universe.py"
PROMPT = "tools/test_harness/repair_prompt.txt"
SUCCESS = "13구역 완료, 정산, 보상 수령 및 복귀 확인"
EVIDENCE = ("settled", "reward_received", "returned")


def valid_room(room):
    return (isinstance(room, (list, tuple)) and len(room) == 2
            and all(type(value) is int for value in room)
            and 1 <= room[0] <= room[1] == 13)


def repairable(reason):
    return not any(word in reason for word in ("연결 끊", "로그인", "서버와", "보상 수령 증거 불충분"))


class CheckpointUnavailable(Exception):
    """The saved exploration cannot reproduce the interrupted room."""


class Progress:
    def __init__(self, now, checkpoint=None):
        self.takeover = checkpoint is not None
        self.checkpoint = tuple(checkpoint) if checkpoint else None
        if self.checkpoint and not valid_room(self.checkpoint):
            raise CheckpointUnavailable("저장 구역 정보가 13구역 일반 연산과 일치하지 않습니다.")
        self.checkpoint_seen = False
        self.takeover_room = None
        self.phase = "startup"
        self.last = self.sample = now
        self.first_combat = None
        self.room = self.objective = None
        self.equations = None
        self.fresh = self.launched = self.settled = self.reward = self.returned = False
        self.visited = set()
        self.goals = {}
        self.total = 13

    def update(self, event, now):
        name = event["event"]
        self.sample = now
        equations = event.get("equations")
        if (isinstance(equations, (list, tuple)) and len(equations) == 2
                and all(isinstance(value, int) and value >= 0 for value in equations)
                and equations[0] <= equations[1]):
            self.equations = list(equations)
        if name == "fresh_ready":
            self.fresh = True
        elif name == "navigation_recovered":
            self.phase = "room"
            self.last = now
        elif name == "launch":
            self.launched = self.fresh and event["mode"] == "normal"
            self.last = now
        elif name == "combat":
            if self.first_combat is None:
                self.first_combat = now
            self.phase = name
        elif name == "room":
            self.phase = name
            room, goal = event.get("room"), event.get("objective")
            if not self.settled and room and 1 <= room[0] <= room[1]:
                if self.takeover and not self.checkpoint_seen and (
                        not valid_room(room) or room[0] < self.checkpoint[0]):
                    raise CheckpointUnavailable("관측한 HUD가 저장된 탐사 진도와 일치하지 않습니다.")
                if self.takeover and not self.checkpoint_seen and room[1] == self.total:
                    self.checkpoint_seen = True
                    self.takeover_room = tuple(room)
                    # The live HUD is the starting point for this takeover.
                    self.visited.update(range(1, room[0]))
                    self.last = now
                if ((self.launched or self.checkpoint_seen)
                        and room[1] == self.total and room[0] == len(self.visited) + 1):
                    self.visited.add(room[0])
                    self.last = now
                    self.first_combat = None
                self.room = room
                self.objective = self.goals.get(tuple(room))
                if goal and 0 <= goal[0] <= goal[1]:
                    if self.objective is None or goal[0] > self.objective[0]:
                        self.last = now if goal[0] > 0 else self.last
                        self.objective = goal
                        self.goals[tuple(room)] = goal
                        if goal[0] > 0:
                            self.first_combat = None
        elif name == "settled":
            self.phase = name
            self.settled = bool(event.get("frame")) and (
                len(self.visited) == self.total or (self.takeover and not self.checkpoint_seen))
            self.last = now
        elif name == "reward_received":
            self.reward = self.settled and not self.returned and bool(event.get("frame"))
        elif name == "returned":
            self.returned = self.reward and event["success"] and bool(event.get("frame"))

    def checkpoint_verified(self):
        return self.checkpoint_seen or (self.takeover and self.settled)

    def done(self):
        return ((self.launched or self.checkpoint_verified())
                and (len(self.visited) == self.total or (self.takeover and not self.checkpoint_seen)) and self.settled
                and self.reward and self.returned)

    def stalled(self, now, limits):
        if now - self.sample >= limits["sample_seconds"]:
            return "화면 관측 중단"
        if self.phase == "combat" and self.first_combat is not None:
            if now - self.first_combat >= limits["combat_seconds"]:
                return "전투 목표 진행 정지"
        elif now - self.last >= limits["progress_seconds"]:
            return "구역 또는 전투 목표 진행 정지"
        return None
