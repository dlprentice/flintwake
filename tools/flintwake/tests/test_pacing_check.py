"""A long first frame can consume a whole second without finishing any frame."""
import pytest

from phase2c_verify import assert_paused_pacing, wait_for_wall_clock


def sample(slowest, completed):
    return dict(window_frames=61, worst_frame_index=1, pacing_basis="work_budget_60hz",
                p50_ms=2.3, p95_ms=5.2, p99_ms=slowest, max_ms=slowest, worst_second_frames=completed)


@pytest.mark.parametrize("ms, completed", [(6, 60), (1000, 1), (1000.001, 0), (2630.179, 0)])
def test_only_count_frames_completed_in_the_second(ms, completed):
    assert_paused_pacing(sample(ms, completed))


@pytest.mark.parametrize("ms, completed", [(6, 59), (6, 61), (900, 0), (1000, 0), (1000.001, 1), (2630.179, 60)])
def test_crossing_the_boundary_must_not_hide_a_stall(ms, completed):
    with pytest.raises(AssertionError):
        assert_paused_pacing(sample(ms, completed))


def test_unpaused_check_waits_for_a_complete_interval_and_times_out():
    partial = dict(pacing_basis="work_budget_60hz", window_frames=57)
    complete = dict(pacing_basis="wall_clock", window_frames=63, worst_second_frames=59)

    class Client:
        def __init__(self, *reports):
            self.reports = iter(reports)

        def call_tool(self, tool, arguments):
            assert tool == "scene_info"
            return {"frame_pacing": next(self.reports)}, False, None

    assert wait_for_wall_clock(Client(partial, complete)) == complete
    with pytest.raises(AssertionError, match="No full second"):
        wait_for_wall_clock(Client(partial), timeout=0)
