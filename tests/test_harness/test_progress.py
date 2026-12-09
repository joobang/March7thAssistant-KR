from tools.test_harness.runner import Progress, valid_patch


LIMITS = {"sample_seconds": 300, "combat_seconds": 900, "progress_seconds": 120}


def observe(progress, now, event, **fields):
    progress.update({"event": event, **fields}, now)


def launch(progress):
    observe(progress, 1, "fresh_ready")
    observe(progress, 2, "launch", mode="normal")


def test_reentering_room_without_objective_progress_expires():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 13])
    observe(progress, 4, "room", room=[5, 13], objective=[0, 3])
    observe(progress, 70, "room", room=None)
    observe(progress, 121, "room", room=[5, 13], objective=[0, 3])
    assert progress.stalled(124, LIMITS) == "구역 또는 전투 목표 진행 정지"


def test_extended_combat_and_actual_objective_advancement():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 13], objective=[0, 3])
    observe(progress, 10, "combat")
    observe(progress, 400, "combat")
    assert progress.stalled(421, LIMITS) is None
    observe(progress, 430, "room", room=[1, 13], objective=[1, 3])
    observe(progress, 440, "room", room=[1, 13], objective=[0, 3])
    assert progress.objective == [1, 3]
    assert progress.last == 430


def test_success_requires_each_room_and_reward_evidence():
    progress = Progress(0)
    launch(progress)
    observe(progress, 3, "room", room=[1, 3])
    observe(progress, 4, "room", room=[3, 3])
    assert not progress.done()
    observe(progress, 5, "room", room=[2, 3])
    observe(progress, 6, "room", room=[3, 3])
    observe(progress, 7, "settled", frame="settled.png")
    assert not progress.done()
    observe(progress, 8, "reward_received", frame="reward_received.png")
    assert not progress.done()
    observe(progress, 9, "returned", success=True, frame="returned.png")
    assert progress.done()


def test_repair_scope_guards_evidence_and_result_processing():
    assert not valid_patch("diff --git a/tools/test_harness/runner.py b/tools/test_harness/runner.py\n+x")
    header = "diff --git a/tasks/weekly/divergent_universe.py b/tasks/weekly/divergent_universe.py\n"
    assert not valid_patch(header + '+du_observer.emit("settled")')
    assert valid_patch(header + "-search_radius = 8\n+search_radius = 10")
