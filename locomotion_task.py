"""
Task logic of the locomotor action-space paradigm (replaces locomotion_processor.py).

Kinematics (velocity, heading, angular velocity) now come from the shared
``phonotaxis.kinematics.Kinematics`` module in the main chain, computed from
capture times.  This module keeps only the task rule:

* contingency: velocity >= ``velocity_threshold`` and
  ``angular_velocity_min`` <= angular velocity <= ``angular_velocity_max``
  (a ``ThresholdDetector``);
* points grow at ``growth_rate``/s while the contingency is met and shrink at
  ``shrink_rate``/s otherwise (never below 0), integrated over the capture
  time between observations, capped at ``max_frame_dt``;
* ``Goalin`` is emitted once per trial, on the first observation where
  points >= ``point_threshold`` (the latch that used to live in the GUI).

Runs on its own thread (``VideoThread.add_task``), on every observation, in
order.  Commands: ``reset(trial)``, ``set_params(...)``.
"""

import threading
from typing import Dict, Optional

import numpy as np

from phonotaxis.detectors import ThresholdDetector
from phonotaxis.pipeline import Event, Observation, TaskOutput
from phonotaxis.task import TaskLogic

#: Saved columns (group 'locomotion'): name -> dtype
LOG_FIELDS = (
    ('timestamps', np.float64),     # wall-clock time of the frame (as before)
    ('frame_id', np.int64),
    ('t_capture_ns', np.int64),
    ('trial', np.int32),
    ('x', np.float64),
    ('y', np.float64),
    ('orientation', np.float64),
    ('velocity', np.float64),
    ('heading', np.float64),
    ('angular_velocity', np.float64),
    ('points', np.float64),
    ('contingency_met', np.bool_),
)


class SessionLog:
    """Growable column log for the whole session (amortised O(1) appends)."""

    def __init__(self, fields, capacity: int = 4096):
        self.fields = fields
        self.n = 0
        self.cols = {name: np.zeros(capacity, dtype=dt) for name, dt in fields}
        self.lock = threading.Lock()

    def append(self, row: Dict):
        with self.lock:
            n = self.n
            if n == len(next(iter(self.cols.values()))):
                for k, a in self.cols.items():
                    g = np.zeros(2 * n, dtype=a.dtype)
                    g[:n] = a
                    self.cols[k] = g
            for k, v in row.items():
                self.cols[k][n] = v
            self.n = n + 1

    def arrays(self) -> Dict[str, np.ndarray]:
        with self.lock:
            return {k: a[:self.n].copy() for k, a in self.cols.items()}

    def tail(self, keys, num: int):
        with self.lock:
            lo = max(0, self.n - num)
            return tuple(self.cols[k][lo:self.n].copy() for k in keys)


class LocomotionTask(TaskLogic):
    name = 'locomotion'

    def __init__(self, velocity_threshold: float = 100.0, angular_velocity_min: float = 2.0,
                 angular_velocity_max: float = 10.0, point_threshold: float = 50,
                 growth_rate: float = 300, shrink_rate: float = 100, max_frame_dt: float = 0.1):
        super().__init__()
        self.contingency = ThresholdDetector('contingency', {})
        self.max_frame_dt = max_frame_dt
        self.log = SessionLog(LOG_FIELDS)
        self.trial = -1
        self.on_set_params(velocity_threshold=velocity_threshold,
                           angular_velocity_min=angular_velocity_min,
                           angular_velocity_max=angular_velocity_max,
                           point_threshold=point_threshold,
                           growth_rate=growth_rate, shrink_rate=shrink_rate)
        self._reset_state()

    def declare_events(self):
        return ['Goalin', 'Goalout']

    # -- commands ------------------------------------------------------------------

    def on_set_params(self, velocity_threshold=None, angular_velocity_min=None,
                      angular_velocity_max=None, point_threshold=None,
                      growth_rate=None, shrink_rate=None):
        for k, v in (('velocity_threshold', velocity_threshold),
                     ('angular_velocity_min', angular_velocity_min),
                     ('angular_velocity_max', angular_velocity_max),
                     ('point_threshold', point_threshold),
                     ('growth_rate', growth_rate), ('shrink_rate', shrink_rate)):
            if v is not None:
                setattr(self, k, float(v))
        self.contingency.update(ranges={
            'velocity': (self.velocity_threshold, None),
            'angular_velocity': (self.angular_velocity_min, self.angular_velocity_max)})

    def _reset_state(self):
        self.points = 0.0
        self.prev_t: Optional[float] = None
        self.goal_reached = False
        self.contingency.update(rearm=True)

    def on_reset(self, trial: Optional[int] = None):
        """New trial: points, goal latch and contingency level cleared (the log is kept)."""
        self._reset_state()
        if trial is not None:
            self.trial = trial

    # -- per observation ---------------------------------------------------------------

    def step(self, obs: Observation) -> TaskOutput:
        self.contingency.process(obs)
        met = self.contingency.active
        t = obs.t_capture_s
        dt = 0.0 if self.prev_t is None else min(max(t - self.prev_t, 0.0), self.max_frame_dt)
        self.prev_t = t
        if met:
            self.points += self.growth_rate * dt
        else:
            self.points = max(0.0, self.points - self.shrink_rate * dt)

        events = []
        if self.points >= self.point_threshold and not self.goal_reached:
            self.goal_reached = True
            events.append(Event('Goalin', obs.frame_id, obs.t_capture_ns, self.name))

        self.log.append({
            'timestamps': obs.wall_time, 'frame_id': obs.frame_id, 't_capture_ns': obs.t_capture_ns,
            'trial': self.trial, 'x': obs.x, 'y': obs.y, 'orientation': obs.orientation,
            'velocity': obs.velocity, 'heading': obs.heading,
            'angular_velocity': obs.angular_velocity, 'points': self.points,
            'contingency_met': met})
        return TaskOutput(obs.frame_id, obs.t_capture_ns, events, vars={
            'timestamp': obs.wall_time, 'velocity': obs.velocity,
            'angular_velocity': obs.angular_velocity, 'points': self.points,
            'contingency_met': met, 'goal_reached': self.goal_reached, 'trial': self.trial})

    # -- data ----------------------------------------------------------------------------

    @property
    def count(self) -> int:
        return self.log.n

    def get_session_log(self) -> Dict[str, np.ndarray]:
        return self.log.arrays()

    def get_history(self, num_points: int = 100):
        """Most recent rows: (timestamps, velocities, angular_velocities, points)."""
        return self.log.tail(('timestamps', 'velocity', 'angular_velocity', 'points'), num_points)

    def append_to_file(self, h5file):
        """Save the per-frame log of the whole session (group 'locomotion', as before)."""
        log = self.get_session_log()
        if len(log['timestamps']) == 0:
            return
        g = h5file.create_group('locomotion')
        for name, arr in log.items():
            g.create_dataset(name, data=arr)
