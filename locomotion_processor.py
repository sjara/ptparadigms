"""
Real-time locomotion processor for locomotor action space paradigm.

This module is designed to be highly modular, thread-safe, and GIL-free.
It does not import any GUI or PyQt modules, making it suitable for running in
a background worker thread. The numeric core is JIT-compiled via Numba with
nogil=True so that ProcessWorker threads achieve true CPU parallelism.
"""

import numpy as np
from typing import Tuple, Dict, Any, Optional
import time
import threading

try:
    from numba import njit
    _NUMBA_AVAILABLE = True
except ImportError:
    _NUMBA_AVAILABLE = False
    def njit(*args, **kwargs):
        """No-op decorator fallback when Numba is not installed."""
        def decorator(func):
            return func
        if len(args) == 1 and callable(args[0]):
            return args[0]
        return decorator

try:
    from phonotaxis.videoworkers import ProcessWorker
    from phonotaxis.resultbus import WorkerResult, SharedBuffer
except ImportError:
    # Fallback to base object if phonotaxis is not on the path
    ProcessWorker = object
    SharedBuffer = object
    WorkerResult = object


# Cython-compatible structure placeholder
class LocomotionState:
    """
    Lightweight, flat state container representing instantaneous kinematics.
    Uses primitive types for easy translation to C-structs/Cython definitions.
    """
    __slots__ = (
        'timestamp', 'x', 'y', 'velocity', 'heading', 
        'angular_velocity', 'contingency_met', 'points', 'orientation'
    )
    
    def __init__(self):
        self.timestamp: float = 0.0
        self.x: float = -1.0
        self.y: float = -1.0
        self.velocity: float = 0.0
        self.heading: float = 0.0
        self.angular_velocity: float = 0.0
        self.contingency_met: bool = False
        self.points: int = 0
        self.orientation: float = 0.0


    def to_dict(self) -> Dict[str, Any]:
        """Convert state to dictionary for convenient logging/Qt signals."""
        return {
            'timestamp': self.timestamp,
            'x': self.x,
            'y': self.y,
            'velocity': self.velocity,
            'heading': self.heading,
            'angular_velocity': self.angular_velocity,
            'contingency_met': self.contingency_met,
            'points': self.points,
            'orientation':self.orientation
        }


# ---------------------------------------------------------------------------
# Numba JIT core — runs entirely without the GIL
# ---------------------------------------------------------------------------

_MIN_DT = 1e-4  # s; guards against duplicate timestamps


@njit(nogil=True)
def _compute_kinematics_core(
    x, y, timestamp, orientation,
    prev_x, prev_y, prev_time, prev_frame_time, prev_heading, prev_orientation,
    hist_x, hist_y, hist_cos, hist_sin, hist_vel, hist_omega,
    hist_ptr, hist_count, smoothing_window,
    vel_thresh, omega_min, omega_max,
    current_points, growth_rate, shrink_rate, max_frame_dt,
):
    """
    Pure-numeric kinematics computation.

    All inputs are scalars or 1-D float64 arrays.  The function mutates
    the history arrays *in place* and returns updated scalar state as a
    flat tuple.

    Two time bases are used:

    * ``prev_time`` is the timestamp of the last *tracked* sample, i.e. the
      sample that ``(prev_x, prev_y, prev_orientation)`` belong to.  Velocity
      and angular velocity are differences over this interval, so they stay
      correct when intermediate frames were skipped (``latest_only``) or lost.
    * ``prev_frame_time`` is the timestamp of the last *processed* frame
      (negative if none).  The point counter is integrated over this
      interval, capped at ``max_frame_dt`` so a stall cannot cause a jump.

    Returns
    -------
    tuple of (velocity, heading, angular_velocity, contingency_met,
              current_points, new_prev_x, new_prev_y, new_prev_orientation,
              new_prev_heading, hist_ptr, hist_count)
    """
    velocity = 0.0
    heading = prev_heading
    angular_velocity = 0.0

    # --- Time since the previous processed frame (for the point counter) ---
    if prev_frame_time >= 0.0:
        frame_dt = timestamp - prev_frame_time
        if frame_dt < 0.0:
            frame_dt = 0.0
        elif frame_dt > max_frame_dt:
            frame_dt = max_frame_dt
    else:
        frame_dt = 0.0

    if x >= 0.0 and y >= 0.0:
        # --- Smooth coordinates and orientation ---
        if smoothing_window > 1:
            idx = hist_ptr % smoothing_window
            hist_x[idx] = x
            hist_y[idx] = y
            hist_cos[idx] = np.cos(2.0 * orientation)
            hist_sin[idx] = np.sin(2.0 * orientation)
            hist_ptr += 1
            if hist_count < smoothing_window:
                hist_count += 1

            n = hist_count
            sx = 0.0
            sy = 0.0
            sc = 0.0
            ss = 0.0
            for i in range(n):
                sx += hist_x[i]
                sy += hist_y[i]
                sc += hist_cos[i]
                ss += hist_sin[i]
            smooth_x = sx / n
            smooth_y = sy / n
            smooth_orientation = np.arctan2(ss / n, sc / n) / 2.0
        else:
            smooth_x = x
            smooth_y = y
            smooth_orientation = orientation

        raw_vel = 0.0
        raw_omega = 0.0

        if prev_x >= 0.0 and prev_y >= 0.0:
            dt = timestamp - prev_time  # since the last tracked sample
            if dt > _MIN_DT:
                dx = smooth_x - prev_x
                dy = smooth_y - prev_y
                distance = np.sqrt(dx * dx + dy * dy)
                raw_vel = distance / dt

                if distance > 0.1:
                    heading = np.arctan2(dy, dx)
                else:
                    heading = prev_heading

                d_orient = smooth_orientation - prev_orientation
                d_orient = (d_orient + np.pi / 2.0) % np.pi - np.pi / 2.0
                raw_omega = abs(d_orient) / dt

        # --- Smooth velocity and angular velocity ---
        if smoothing_window > 1:
            vel_idx = (hist_ptr - 1) % smoothing_window
            hist_vel[vel_idx] = raw_vel
            hist_omega[vel_idx] = raw_omega

            n = hist_count
            sv = 0.0
            so = 0.0
            for i in range(n):
                sv += hist_vel[i]
                so += hist_omega[i]
            velocity = sv / n
            angular_velocity = so / n
        else:
            velocity = raw_vel
            angular_velocity = raw_omega

        new_prev_x = smooth_x
        new_prev_y = smooth_y
        new_prev_orientation = smooth_orientation
    else:
        # Untracked frame: no kinematics, keep the last tracked sample.
        new_prev_x = prev_x
        new_prev_y = prev_y
        new_prev_orientation = prev_orientation

    # --- Contingency check ---
    v_ok = velocity >= vel_thresh
    w_ok = (omega_min <= angular_velocity) and (angular_velocity <= omega_max)
    contingency_met = v_ok and w_ok

    # --- Point accumulation (untracked frames decay like any unmet frame) ---
    if contingency_met:
        current_points += growth_rate * frame_dt
    else:
        current_points = max(0.0, current_points - shrink_rate * frame_dt)

    return (
        velocity, heading, angular_velocity, contingency_met,
        current_points, new_prev_x, new_prev_y, new_prev_orientation,
        heading,  # new_prev_heading
        hist_ptr, hist_count,
    )


# Per-frame session log columns: name -> dtype
_LOG_FIELDS = (
    ('timestamps', np.float64),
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


class LocomotionProcessor:
    """
    Real-time kinematics extraction and point accumulation.

    Threading: ``process_frame``/``__call__`` run on the locomotion
    ProcessWorker thread; ``reset``, ``update_contingency_params``,
    ``get_history`` and ``append_to_file`` may be called from the GUI thread.
    All of them are serialised by ``_lock``.  ``get_latest_state`` uses a
    separate lock so GUI polling never waits on a frame in progress.

    Every processed frame is appended to a growable, column-oriented session
    log (amortised O(1), capacity doubles) that ``reset`` does not clear, so
    the saved data covers the whole session with a per-row trial index.
    """
    def __init__(self, buffer_size: int = 600, smoothing_window: int = 10,
                 max_frame_dt: float = 0.1):
        self.buffer_size = buffer_size  # initial session-log capacity (rows)
        self.smoothing_window = smoothing_window
        self.max_frame_dt = max_frame_dt
        self._lock = threading.Lock()

        # Session log (never cleared by reset())
        self._log_n = 0
        self._log = {name: np.zeros(max(1, buffer_size), dtype=dt) for name, dt in _LOG_FIELDS}
        self.trial = -1  # trial index stamped on each row; set by reset(trial=...)

        # Contingency thresholds (modifiable at runtime)
        self.velocity_threshold = 100.0  # px/s
        self.angular_velocity_min = 2.0  # rad/s
        self.angular_velocity_max = 10.0  # rad/s
        self.point_threshold = 50
        self.growth_rate = 300
        self.shrink_rate = 100

        # Thread-safe latest-state cache for GUI polling
        self._state_lock = threading.Lock()
        self._latest_state: Optional[LocomotionState] = None

        self._alloc_history(smoothing_window)
        self._reset_state()

        # Trigger JIT compilation before the session starts to avoid
        # warmup latency on the first real frame.
        if _NUMBA_AVAILABLE:
            _dummy = np.zeros(smoothing_window, dtype=np.float64)
            _compute_kinematics_core(
                0.0, 0.0, 0.0, 0.0,
                -1.0, -1.0, 0.0, -1.0, 0.0, 0.0,
                _dummy.copy(), _dummy.copy(), _dummy.copy(), _dummy.copy(),
                _dummy.copy(), _dummy.copy(),
                0, 0, smoothing_window,
                100.0, 2.0, 10.0,
                0.0, 300.0, 100.0, 0.1,
            )

    @property
    def count(self) -> int:
        """Number of frames logged this session."""
        return self._log_n

    def _alloc_history(self, smoothing_window: int):
        n = max(1, smoothing_window)
        self._hist_x = np.zeros(n, dtype=np.float64)
        self._hist_y = np.zeros(n, dtype=np.float64)
        self._hist_cos = np.zeros(n, dtype=np.float64)
        self._hist_sin = np.zeros(n, dtype=np.float64)
        self._hist_vel = np.zeros(n, dtype=np.float64)
        self._hist_omega = np.zeros(n, dtype=np.float64)
        self._hist_ptr = 0
        self._hist_count = 0

    def _reset_state(self):
        self.current_points = 0.0
        self.prev_time = 0.0         # time of the last tracked sample
        self.prev_frame_time = -1.0  # time of the last processed frame (<0: none)
        self.prev_x = -1.0
        self.prev_y = -1.0
        self.prev_heading = 0.0
        self.prev_orientation = 0.0
        for a in (self._hist_x, self._hist_y, self._hist_cos, self._hist_sin,
                  self._hist_vel, self._hist_omega):
            a.fill(0)
        self._hist_ptr = 0
        self._hist_count = 0

    def reset(self, trial: Optional[int] = None):
        """Reset kinematic state and points for a new trial (the session log is kept)."""
        with self._lock:
            self._reset_state()
            if trial is not None:
                self.trial = trial
        with self._state_lock:
            self._latest_state = None

    def update_contingency_params(self, 
                                  velocity_threshold: float,
                                  angular_velocity_min: float,
                                  angular_velocity_max: float,
                                  point_threshold: int,
                                  growth_rate: int = 300,
                                  shrink_rate: int = 100,
                                  smoothing_window: Optional[int] = None):
        """Update kinematic thresholds thread-safely."""
        with self._lock:
            self.velocity_threshold = velocity_threshold
            self.angular_velocity_min = angular_velocity_min
            self.angular_velocity_max = angular_velocity_max
            self.point_threshold = point_threshold
            self.growth_rate = growth_rate
            self.shrink_rate = shrink_rate
            if smoothing_window is not None and smoothing_window != self.smoothing_window:
                self.smoothing_window = smoothing_window
                self._alloc_history(smoothing_window)

    def process_frame(self, timestamp: float, centroid: Tuple[int, int], orientation: float = 0.0) -> LocomotionState:
        """
        Process a single incoming video frame's coordinates.

        The heavy numeric work is delegated to ``_compute_kinematics_core``
        which is JIT-compiled by Numba with ``nogil=True``, allowing this
        worker thread to run in parallel with other ProcessWorker threads.
        """
        state = LocomotionState()
        state.timestamp = timestamp
        state.x = float(centroid[0])
        state.y = float(centroid[1])
        state.orientation = orientation
        tracked = state.x >= 0.0 and state.y >= 0.0

        with self._lock:
            result = _compute_kinematics_core(
                state.x, state.y, timestamp, orientation,
                self.prev_x, self.prev_y, self.prev_time, self.prev_frame_time,
                self.prev_heading, self.prev_orientation,
                self._hist_x, self._hist_y, self._hist_cos, self._hist_sin,
                self._hist_vel, self._hist_omega,
                self._hist_ptr, self._hist_count, self.smoothing_window,
                float(self.velocity_threshold), float(self.angular_velocity_min),
                float(self.angular_velocity_max),
                float(self.current_points), float(self.growth_rate),
                float(self.shrink_rate), float(self.max_frame_dt),
            )

            (state.velocity, state.heading, state.angular_velocity,
             contingency_met, self.current_points,
             self.prev_x, self.prev_y, self.prev_orientation,
             self.prev_heading,
             self._hist_ptr, self._hist_count) = result

            state.contingency_met = bool(contingency_met)
            state.points = self.current_points
            if tracked:
                self.prev_time = timestamp
            self.prev_frame_time = timestamp
            self._log_append(state)

        return state

    def _log_append(self, state: LocomotionState):
        """Append one row to the session log (caller holds ``_lock``)."""
        n = self._log_n
        if n == len(self._log['timestamps']):
            for name in self._log:
                grown = np.zeros(2 * n, dtype=self._log[name].dtype)
                grown[:n] = self._log[name]
                self._log[name] = grown
        log = self._log
        log['timestamps'][n] = state.timestamp
        log['trial'][n] = self.trial
        log['x'][n] = state.x
        log['y'][n] = state.y
        log['orientation'][n] = state.orientation
        log['velocity'][n] = state.velocity
        log['heading'][n] = state.heading
        log['angular_velocity'][n] = state.angular_velocity
        log['points'][n] = state.points
        log['contingency_met'][n] = state.contingency_met
        self._log_n = n + 1

    def get_session_log(self) -> Dict[str, np.ndarray]:
        """Copy of all logged columns, one row per processed frame."""
        with self._lock:
            n = self._log_n
            return {name: arr[:n].copy() for name, arr in self._log.items()}

    def get_history(self, num_points: int = 100) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """
        Most recent ``num_points`` rows in chronological order.
        Returns: (timestamps, velocities, angular_velocities, points)
        """
        with self._lock:
            n = self._log_n
            lo = max(0, n - num_points)
            return tuple(self._log[k][lo:n].copy()
                         for k in ('timestamps', 'velocity', 'angular_velocity', 'points'))

    def append_to_file(self, h5file):
        """Save the per-frame locomotion log for the whole session to HDF5 (group 'locomotion')."""
        log = self.get_session_log()
        if len(log['timestamps']) == 0:
            return
        group = h5file.create_group('locomotion')
        for name, arr in log.items():
            group.create_dataset(name, data=arr)

    def __call__(self, msg) -> dict:
        """
        ProcessWorker strategy callable (bus mode).

        Unpacks a contour-tracker ``WorkerResult``, computes kinematics
        via the Numba-accelerated core, and returns a state dict.

        Call signature: ``(WorkerResult) -> dict``
        """
        data = msg.data
        points = data.get('points', ())
        orientations = data.get('orientations', (0.0,))

        centroid = points[0] if points and len(points) > 0 else (-1, -1)
        orientation = orientations[0] if orientations else 0.0

        state = self.process_frame(msg.timestamp, centroid, orientation)

        with self._state_lock:
            self._latest_state = state

        return state.to_dict()

    def get_latest_state(self) -> Optional[LocomotionState]:
        """Retrieve the last calculated locomotion state thread-safely."""
        with self._state_lock:
            return self._latest_state



