import pytest

from sysgov.cpu import govern


class FakeWorld:
    """Deterministic stand-in for a process group.

    While "running" it burns CPU at ``rate`` cpu-seconds per wall second;
    while stopped it burns nothing.
    """

    def __init__(self, rate, lifetime):
        self.rate = rate
        self.lifetime = lifetime
        self.now = 0.0
        self.consumed = 0.0
        self.running = True
        self.stop_calls = 0
        self.resume_calls = 0

    def is_alive(self):
        return self.now < self.lifetime

    def stop(self):
        self.stop_calls += 1
        self.running = False

    def resume(self):
        self.resume_calls += 1
        self.running = True

    def sample(self):
        return self.consumed

    def sleep(self, seconds):
        self.now += seconds
        if self.running:
            self.consumed += self.rate * seconds

    def clock(self):
        return self.now


def run_world(world, target_percent, ncpu, period=1.0, tick=0.1):
    govern(
        target_percent,
        ncpu=ncpu,
        period=period,
        tick=tick,
        is_alive=world.is_alive,
        stop=world.stop,
        resume=world.resume,
        sample=world.sample,
        sleep=world.sleep,
        clock=world.clock,
    )


def test_govern_holds_average_cpu_to_target():
    ncpu = 4
    world = FakeWorld(rate=ncpu, lifetime=5.0)  # saturates all cores while running
    run_world(world, target_percent=50.0, ncpu=ncpu)
    avg_cpu = world.consumed / world.now
    assert avg_cpu == pytest.approx(0.5 * ncpu, rel=0.1)
    assert world.stop_calls == 5
    assert world.resume_calls >= 5


def test_govern_lower_target_stops_more():
    ncpu = 4
    world = FakeWorld(rate=ncpu, lifetime=5.0)
    run_world(world, target_percent=25.0, ncpu=ncpu)
    avg_cpu = world.consumed / world.now
    # tick granularity can overshoot the quota by at most rate*tick per period
    assert 0.25 * ncpu <= avg_cpu <= 0.25 * ncpu + ncpu * 0.1 + 1e-9


def test_govern_never_stops_when_workload_is_light():
    ncpu = 4
    # 0.3 cpu/s is below the 10% quota of 0.4 cpu/s
    world = FakeWorld(rate=0.3, lifetime=3.0)
    run_world(world, target_percent=10.0, ncpu=ncpu)
    assert world.stop_calls == 0
    assert world.consumed == pytest.approx(0.3 * 3.0, rel=1e-6)


def test_govern_stops_immediately_when_alive_ends():
    world = FakeWorld(rate=8.0, lifetime=0.05)
    run_world(world, target_percent=10.0, ncpu=4, tick=0.1)
    assert world.now >= world.lifetime


@pytest.mark.parametrize("target", [0.0, -1.0, 100.1])
def test_govern_rejects_bad_target(target):
    world = FakeWorld(rate=1.0, lifetime=1.0)
    with pytest.raises(ValueError):
        run_world(world, target_percent=target, ncpu=4)


def test_govern_rejects_bad_timing():
    world = FakeWorld(rate=1.0, lifetime=1.0)
    with pytest.raises(ValueError):
        run_world(world, target_percent=50.0, ncpu=4, period=0.0)
    with pytest.raises(ValueError):
        run_world(world, target_percent=50.0, ncpu=4, tick=-0.1)
    with pytest.raises(ValueError, match="tick must not exceed period"):
        run_world(world, target_percent=50.0, ncpu=4, period=0.2, tick=0.3)
